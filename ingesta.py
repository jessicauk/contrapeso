"""
Contrapeso · Ingesta de posts de X hacia una base inmutable.

Uso:
    python ingesta.py                   # trae los posts nuevos de todas las cuentas
    python ingesta.py --cuenta NOMBRE   # solo una cuenta de cuentas.yaml
    python ingesta.py --gasto           # gasto del mes contra el tope (no llama a X)
    python ingesta.py --verificar       # recalcula la cadena de hashes y revisa las anclas
    python ingesta.py --anclar          # sella el último hash fuera de tu control (OpenTimestamps)

Garantías (en CÓDIGO y en la BASE, no en la disciplina):
    - tweets_crudos y eventos tienen triggers que abortan cualquier UPDATE o DELETE.
    - Cada corrida, alta, retiro o cambio de razón de una cuenta queda en `eventos`,
      encadenado por SHA-256; --verificar detecta cualquier alteración.
    - El tope mensual se revisa ANTES de cada llamada con el peor caso posible.
    - Una cuenta nueva solo trae sus posts más recientes, nunca su historial.
    - Si una cuenta falla, se registra el error y se sigue con las demás.
    - La cadena sola no detecta que se borren los últimos eventos ni que se reescriba completa
      con hashes recalculados. --anclar guarda el último hash en anclas/ y, si está instalado
      opentimestamps-client, lo sella en Bitcoin: una prueba que ni tú puedes modificar.

Variables (.env o exportadas):
    X_BEARER               token Bearer de la API de X (obligatorio para ingerir)
    X_PRECIO_POST_USD      precio por post leído (obligatorio; revísalo en la consola de X)
    X_PRECIO_USUARIO_USD   precio por búsqueda de usuario (obligatorio)
    CONTRAPESO_TOPE_USD    tope de gasto mensual de la ingesta (5 por defecto)
"""
import argparse
import hashlib
import json
import math
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import requests
import yaml
from dotenv import load_dotenv

BASE = Path(__file__).parent
load_dotenv(BASE / ".env")

API = "https://api.x.com/2"
DB = BASE / "ingesta.db"
CUENTAS = BASE / "cuentas.yaml"
MAX_POR_CUENTA = 20           # L. posts máximos por cuenta en cada corrida
MAX_PAGINAS = 5               # L. páginas por cuenta: con el filtro de retuits pueden llegar vacías
MAX_ESPERA_LIMITE = 900       # L. segundos que se acepta esperar a que X libere el límite
MAX_INTENTOS = 3              # I. intentos por llamada ante fallas de red o errores 5xx
TIMEOUT = 30                  # segundos por petición HTTP
TOPE_PREDETERMINADO = 5.00
# Las respuestas sí se traen: hay autores que continúan su análisis respondiéndose a sí mismos, y
# X no documenta si "replies" quitaría también esas. Lo que no se trae ahora no se vuelve a pedir.
EXCLUIR = "retweets"
CAMPOS_TWEET = ("created_at,author_id,conversation_id,lang,public_metrics,referenced_tweets,entities,"
                "note_tweet")  # note_tweet: texto completo de los posts largos
GENESIS = "0" * 64

ESQUEMA = """
CREATE TABLE IF NOT EXISTS tweets_crudos (
    id          INTEGER PRIMARY KEY,      -- id del post en X
    user_id     TEXT NOT NULL,
    username    TEXT NOT NULL,
    creado      TEXT,
    texto       TEXT NOT NULL,
    crudo       TEXT NOT NULL,            -- JSON tal como lo entregó X
    ingestado   TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS eventos (
    n           INTEGER PRIMARY KEY,
    fecha       TEXT NOT NULL,
    tipo        TEXT NOT NULL,
    datos       TEXT NOT NULL,
    hash_prev   TEXT NOT NULL,
    hash        TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS cuentas (
    username    TEXT PRIMARY KEY,         -- en minúsculas
    user_id     TEXT,
    razon       TEXT NOT NULL,
    activa      INTEGER NOT NULL DEFAULT 1
);
CREATE TRIGGER IF NOT EXISTS tweets_sin_update BEFORE UPDATE ON tweets_crudos
    BEGIN SELECT RAISE(ABORT, 'tweets_crudos es inmutable'); END;
CREATE TRIGGER IF NOT EXISTS tweets_sin_delete BEFORE DELETE ON tweets_crudos
    BEGIN SELECT RAISE(ABORT, 'tweets_crudos es inmutable'); END;
CREATE TRIGGER IF NOT EXISTS eventos_sin_update BEFORE UPDATE ON eventos
    BEGIN SELECT RAISE(ABORT, 'eventos es inmutable'); END;
CREATE TRIGGER IF NOT EXISTS eventos_sin_delete BEFORE DELETE ON eventos
    BEGIN SELECT RAISE(ABORT, 'eventos es inmutable'); END;
"""


class ConfigInvalida(Exception):
    pass


class TopeAlcanzado(Exception):
    pass


# ---------------- Base de datos y bitácora encadenada ----------------
def conectar(ruta: Path = DB) -> sqlite3.Connection:
    con = sqlite3.connect(ruta)
    con.executescript(ESQUEMA)
    return con


def ahora() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def calcular_hash(n: int, fecha: str, tipo: str, datos: str, hash_prev: str) -> str:
    contenido = json.dumps([n, fecha, tipo, datos, hash_prev], ensure_ascii=False)
    return hashlib.sha256(contenido.encode("utf-8")).hexdigest()


def registrar(con: sqlite3.Connection, tipo: str, **datos) -> None:
    """Agrega un evento a la cadena. Hace commit para que nada quede a medias."""
    fila = con.execute("SELECT n, hash FROM eventos ORDER BY n DESC LIMIT 1").fetchone()
    n, prev = (fila[0] + 1, fila[1]) if fila else (1, GENESIS)
    fecha = ahora()
    texto = json.dumps(datos, ensure_ascii=False, sort_keys=True)
    con.execute("INSERT INTO eventos VALUES (?, ?, ?, ?, ?, ?)",
                (n, fecha, tipo, texto, prev, calcular_hash(n, fecha, tipo, texto, prev)))
    con.commit()


def digesto_tweets(con: sqlite3.Connection, ids: list[int]) -> str:
    """Huella de los posts de una corrida: si alguien altera el archivo .db a mano, no cuadra."""
    h = hashlib.sha256()
    for i in sorted(ids):
        fila = con.execute("SELECT id, crudo FROM tweets_crudos WHERE id = ?", (i,)).fetchone()
        h.update(json.dumps(fila, ensure_ascii=False).encode("utf-8") if fila else b"FALTA")
    return h.hexdigest()


def digesto_filas(con: sqlite3.Connection, ids: list[int]) -> str:
    """Huella de las filas completas: autor y fecha incluidos, que digesto_tweets() no cubre."""
    # columnas fijas: su orden forma parte de la huella guardada en los eventos, no lo cambies
    filas = [con.execute("SELECT id, user_id, username, creado, texto, crudo, ingestado "
                         "FROM tweets_crudos WHERE id = ?", (i,)).fetchone() for i in sorted(ids)]
    return hashlib.sha256(json.dumps(filas, ensure_ascii=False).encode("utf-8")).hexdigest()


def post_distinto(con: sqlite3.Connection, ids: list[int], username: str) -> int | None:
    """Primer post cuyo autor, fecha o texto no coincide con su evento y con lo que entregó X.
    `ingestado` no se puede comparar: solo lo cubre digesto_filas()."""
    for i in ids:
        user_id, *fila, crudo = con.execute(
            "SELECT user_id, username, creado, texto, crudo FROM tweets_crudos WHERE id = ?", (i,)).fetchone()
        p = json.loads(crudo)
        if (fila != [username, p.get("created_at"), p.get("text", "")]
                or p.get("author_id", user_id) != user_id):
            return i
    return None


# Lo que puede fallar al leer un evento alterado: JSON inválido, campos que faltan o de otro tipo
ILEGIBLE = (ValueError, KeyError, TypeError, OverflowError, RecursionError, OSError,
            sqlite3.InterfaceError, sqlite3.ProgrammingError)


def revisar_eventos(con: sqlite3.Connection, tipo: str, revisar) -> list[str]:
    """Aplica revisar(datos) a cada evento del tipo; devuelve el problema o None.
    Un evento ilegible se informa y no detiene la revisión de los demás."""
    errores = []
    for n, datos in con.execute("SELECT n, datos FROM eventos WHERE tipo = ? ORDER BY n", (tipo,)).fetchall():
        try:
            problema = revisar(json.loads(datos))
        except ILEGIBLE:
            problema = "sus datos son ilegibles"
        if problema:
            errores.append(f"evento {n}: {problema}")
    return errores


def verificar(con: sqlite3.Connection) -> list[str]:
    errores, prev, esperado = [], GENESIS, 1
    for n, fecha, tipo, datos, hash_prev, h in con.execute("SELECT * FROM eventos ORDER BY n"):
        if n != esperado:
            errores.append(f"evento {n}: falta el evento {esperado}")
        if hash_prev != prev:
            errores.append(f"evento {n}: hash_prev no coincide con el evento anterior")
        try:
            intacto = calcular_hash(n, fecha, tipo, datos, hash_prev) == h
        except TypeError:  # un valor binario en lugar de texto
            intacto = False
        if not intacto:
            errores.append(f"evento {n}: su contenido fue alterado")
        prev, esperado = h, n + 1

    def posts(d):
        if digesto_tweets(con, d["ids_nuevos"]) != d["digesto"]:
            return f"los posts de @{d['username']} fueron alterados"
        if "digesto_filas" in d:
            if digesto_filas(con, d["ids_nuevos"]) != d["digesto_filas"]:
                return f"el autor, la fecha u otra columna de los posts de @{d['username']} fue alterada"
            return None
        # eventos anteriores a digesto_filas: se compara con el crudo, que sí está cubierto
        i = post_distinto(con, d["ids_nuevos"], d["username"])
        if i is not None:
            return f"el autor, la fecha o el texto del post {i} no coincide con lo que se registró"
    return (errores + revisar_eventos(con, "cuenta_ingerida", posts) + verificar_cuentas(con)
            + verificar_anclas(con))


# ---------------- Tabla de cuentas contra la bitácora ----------------
# `cuentas` se puede modificar (no tiene triggers), así que lo que vale es lo que anotó la bitácora.
def cuentas_registradas(con: sqlite3.Connection) -> dict[str, dict]:
    """Estado de cada cuenta según sus eventos: razon, activa y, si se anotó, user_id.
    `conflicto` es otro identificador que dio X y se olvida al retirar la cuenta; `esperado`,
    el que se tenía entonces, no se olvida: solo se acepta si X vuelve a dar ese."""
    cuentas = {}
    for tipo, datos in con.execute(
            "SELECT tipo, datos FROM eventos WHERE tipo IN ('cuenta_alta', 'cuenta_reactivada', "
            "'cuenta_razon_cambiada', 'cuenta_retirada', 'cuenta_resuelta', 'cuenta_conflicto') ORDER BY n"):
        try:
            d = json.loads(datos)
            if tipo == "cuenta_resuelta":
                cambio = {"user_id": d["user_id"]}
            elif tipo == "cuenta_conflicto":
                cambio = {"conflicto": d["user_id_recibido"], "esperado": d["user_id_esperado"]}
            elif tipo == "cuenta_retirada":
                cambio = {"activa": 0, "conflicto": None}
            else:
                cambio = {"razon": d["razon"], "activa": 1}
            if isinstance(d["username"], str):
                cuentas.setdefault(d["username"], {}).update(cambio)
        except ILEGIBLE:  # verificar() ya informa de que el evento fue alterado
            continue
    return cuentas


def alteracion(fila, registrada: dict | None) -> str | None:
    """En qué difieren la razón y el estado de la tabla, (razon, activa), de los de la bitácora."""
    if fila is None:
        return "está en la bitácora, pero se borró de la tabla"
    if not registrada or "razon" not in registrada:
        return "está en la tabla, pero no tiene su alta en la bitácora"
    if tuple(fila) != (registrada["razon"], registrada["activa"]):
        return (f"la tabla dice razón {fila[0]!r} y activa {fila[1]!r}, pero la bitácora anotó razón "
                f"{registrada['razon']!r} y activa {registrada['activa']!r}")
    return None


def posts_cubiertos(con: sqlite3.Connection) -> set:
    return claves_cubiertas(con, "cuenta_ingerida", lambda d: [(i,) for i in d["ids_nuevos"]])


def autores_de_posts(con: sqlite3.Connection) -> dict[str, set]:
    """{cuenta: author_id que entregó X}, solo con posts que protege la bitácora."""
    cubiertos, autores = posts_cubiertos(con), {}
    for i, username, crudo in con.execute("SELECT id, username, crudo FROM tweets_crudos"):
        if (i,) in cubiertos:
            try:
                autores.setdefault(username, set()).add(json.loads(crudo)["author_id"])
            except ILEGIBLE:
                continue
    return {u: a for u, a in autores.items() if a}


def problema_id(user_id: str | None, registrada: dict, autores: set) -> str | None:
    """Por qué no se puede confiar en el identificador de X de una cuenta, o None."""
    anotado = registrada.get("user_id", registrada.get("esperado", user_id))
    if anotado != user_id:
        return f"su identificador ({user_id}) no es el que anotó la bitácora ({anotado})"
    if autores - {user_id}:
        return f"su identificador ({user_id}) no es el del autor de sus posts guardados"
    return None


def verificar_cuentas(con: sqlite3.Connection) -> list[str]:
    registradas, autores, errores = cuentas_registradas(con), autores_de_posts(con), []
    filas = {u: resto for u, *resto in con.execute("SELECT username, user_id, razon, activa FROM cuentas")}
    for u, reg in registradas.items():
        if problema := alteracion(filas[u][1:] if u in filas else None, reg):
            errores.append(f"cuenta @{u}: {problema}")
    for u, (uid, _, _) in filas.items():
        problema = problema_id(uid, registradas.get(u, {}), autores.get(u, set()))
        # una cuenta recién dada de alta aún no tiene identificador, y eso no es una alteración
        if problema and (uid is not None or len(autores.get(u, ())) > 1
                         or registradas.get(u, {}).keys() & {"user_id", "esperado"}):
            errores.append(f"cuenta @{u}: {problema}")
    return errores


def filas_sin_evento(con: sqlite3.Connection, nombre: str, consulta: str, cubiertas: set) -> list[str]:
    """Aviso si la consulta devuelve filas que ningún evento cubre."""
    faltan = [f[0] if len(f) == 1 else f for f in con.execute(consulta) if tuple(f) not in cubiertas]
    if not faltan:
        return []
    muestra = ", ".join(map(str, faltan[:5])) + (", ..." if len(faltan) > 5 else "")
    return [f"{len(faltan)} {nombre} sin su evento en la bitácora ({muestra})"]


def claves_cubiertas(con: sqlite3.Connection, tipo: str, claves) -> set:
    """Filas que citan los eventos del tipo. Los ilegibles no cubren nada: verificar() los informa."""
    cubiertas = set()
    for (datos,) in con.execute("SELECT datos FROM eventos WHERE tipo = ?", (tipo,)):
        try:
            cubiertas.update(claves(json.loads(datos)))
        except ILEGIBLE:
            continue
    return cubiertas


def sin_evento(con: sqlite3.Connection) -> list[str]:
    """Filas que la cadena no protege: quedaron de una interrupción o se insertaron a mano.
    Solo informa; la base no se repara."""
    cubiertas, registradas, autores = posts_cubiertos(con), cuentas_registradas(con), autores_de_posts(con)
    con_id = {(u,) for (u,) in con.execute("SELECT username FROM cuentas")
              if "user_id" in registradas.get(u, {}) or u in autores}
    return (filas_sin_evento(con, "posts", "SELECT id FROM tweets_crudos ORDER BY id", cubiertas)
            + filas_sin_evento(con, "cuentas", "SELECT username FROM cuentas ORDER BY username",
                               {(u,) for u in registradas})
            + filas_sin_evento(con, "identificadores de cuentas", "SELECT username FROM cuentas "
                               "WHERE user_id IS NOT NULL ORDER BY username", con_id))


def visible(texto: str) -> str:
    """Escapa los caracteres de control: un dato alterado no debe borrar el informe de la pantalla."""
    return "".join(c if c.isprintable() else ascii(c)[1:-1] for c in texto)


def informar(con: sqlite3.Connection, verificar, sin_evento, integra: str) -> int:
    """Imprime errores y luego avisos. Devuelve el código de salida: 1 solo si hay errores."""
    try:
        errores = verificar(con)
        if errores:
            print("La base NO es íntegra:\n  - " + "\n  - ".join(map(visible, errores)))
        avisos = sin_evento(con)
    except Exception as e:  # p. ej. texto con codificación inválida: nunca se da por íntegra
        print(f"No se pudo completar la verificación, así que la base no se da por íntegra: {visible(str(e))}")
        return 1
    if not errores:  # con avisos no se afirma que todo esté íntegro
        print("Lo registrado en la bitácora está íntegro, pero hay filas fuera de ella." if avisos else integra)
    for a in avisos:
        print(f"Aviso: {visible(a)}. La cadena no puede probar que no se alteraron.")
    return 1 if errores else 0


# ---------------- Anclaje externo ----------------
def carpeta_anclas(con: sqlite3.Connection) -> Path | None:
    """anclas/ junto al archivo de la base (así cada base tiene las suyas)."""
    archivo = con.execute("PRAGMA database_list").fetchone()[2]
    return Path(archivo).parent / "anclas" if archivo else None


def comando_ots() -> str | None:
    """`ots` del entorno virtual (cron no lo activa) o del PATH."""
    local = Path(sys.executable).parent / "ots"
    return str(local) if local.exists() else shutil.which("ots")


def leer_ancla(ruta: Path) -> tuple[int, str]:
    partes = dict(p.split("=", 1) for p in ruta.read_text(encoding="utf-8").strip().split("|")[1:])
    return int(partes["evento"]), partes["hash"]


def anclar(con: sqlite3.Connection, ejecutar=subprocess.run) -> Path:
    """Escribe el último hash en anclas/ancla_<n>.txt y lo sella con OpenTimestamps si se puede.
    El sello prueba que en esa fecha la bitácora ya llegaba a ese hash."""
    fila = con.execute("SELECT n, hash FROM eventos ORDER BY n DESC LIMIT 1").fetchone()
    if not fila:
        raise ConfigInvalida("La bitácora está vacía: no hay nada que anclar.")
    n, h = fila
    carpeta = carpeta_anclas(con)
    carpeta.mkdir(exist_ok=True)
    ruta = carpeta / f"ancla_{n:06d}.txt"
    if ruta.exists():
        raise ConfigInvalida(f"El evento {n} ya está anclado en {ruta.name}.")
    ruta.write_text(f"contrapeso|evento={n}|hash={h}|fecha={ahora()}\n", encoding="utf-8")
    print(f"Ancla escrita: {ruta}")
    sellado, ots = False, comando_ots()
    if ots:
        try:
            r = ejecutar([ots, "stamp", str(ruta)], capture_output=True, text=True, timeout=120)
            sellado = r.returncode == 0
            detalle = (r.stderr or r.stdout).strip()[:300]
        except (OSError, subprocess.TimeoutExpired) as e:
            detalle = str(e)
        print("Sellada con OpenTimestamps. Bitcoin la confirma en unas horas; luego corre --verificar."
              if sellado else f"OpenTimestamps falló: {detalle}. El ancla queda solo local.")
    else:
        print("OpenTimestamps no está instalado: el ancla queda solo local.\n"
              "Instálalo con: pip install opentimestamps-client")
    registrar(con, "ancla", evento_anclado=n, hash=h, archivo=ruta.name, sellado_ots=sellado)
    return ruta


def verificar_anclas(con: sqlite3.Connection) -> list[str]:
    """Lo que la cadena sola no ve: bitácora truncada, reescrita, o anclas borradas."""
    carpeta, errores = carpeta_anclas(con), []
    if not carpeta:
        return errores
    for ruta in sorted(carpeta.glob("ancla_*.txt")):
        try:
            n, h = leer_ancla(ruta)
        except (ValueError, KeyError, OSError):
            errores.append(f"{ruta.name}: archivo de ancla ilegible")
            continue
        fila = con.execute("SELECT hash FROM eventos WHERE n = ?", (n,)).fetchone()
        if fila is None:
            errores.append(f"{ruta.name}: el evento {n} ya no existe (bitácora truncada)")
        elif fila[0] != h:
            errores.append(f"{ruta.name}: el hash del evento {n} cambió (bitácora reescrita)")

    def archivo(d):
        if not (carpeta / d["archivo"]).exists():
            return f"falta el archivo {d['archivo']} en anclas/"
    return errores + revisar_eventos(con, "ancla", archivo)


def estado_sellos(con: sqlite3.Connection, ejecutar=subprocess.run) -> list[str]:
    """Estado en Bitcoin de cada sello .ots. No poder verificar no es lo mismo que alteración."""
    carpeta, ots, lineas = carpeta_anclas(con), comando_ots(), []
    for ruta in sorted(carpeta.glob("ancla_*.txt")) if carpeta and carpeta.exists() else []:
        prueba = ruta.with_name(ruta.name + ".ots")
        if not prueba.exists():
            lineas.append(f"{ruta.name}: sin sello externo (solo local)")
            continue
        if not ots:
            lineas.append(f"{ruta.name}: tiene sello .ots; instala opentimestamps-client para verificarlo")
            continue
        try:
            ejecutar([ots, "upgrade", str(prueba)], capture_output=True, text=True, timeout=120)
            r = ejecutar([ots, "verify", str(prueba)], capture_output=True, text=True, timeout=120)
            salida = (r.stdout + r.stderr).strip()
        except (OSError, subprocess.TimeoutExpired) as e:
            r, salida = None, str(e)
        if r is not None and r.returncode == 0 and "Success" in salida:
            lineas.append(f"{ruta.name}: confirmada en Bitcoin")
        elif "pending" in salida.lower():
            lineas.append(f"{ruta.name}: sello pendiente de confirmación en Bitcoin")
        else:
            ultima = salida.splitlines()[-1][:120] if salida else "sin salida"
            lineas.append(f"{ruta.name}: no se pudo verificar en Bitcoin ({ultima})")
    return lineas


# ---------------- Configuración ----------------
def cargar_cuentas(ruta: Path = CUENTAS) -> dict[str, str]:
    """{username_minúsculas: razon}. Se niega si alguna cuenta no explica por qué está."""
    try:
        datos = yaml.safe_load(ruta.read_text(encoding="utf-8")) or {}
    except FileNotFoundError:
        raise ConfigInvalida(f"Falta {ruta.name}. Créalo con: cp cuentas.example.yaml cuentas.yaml "
                             "y pon tus cuentas.") from None
    cuentas, problemas = {}, []
    for i, c in enumerate(datos.get("cuentas") or [], 1):
        usuario = str((c or {}).get("username") or "").strip().lstrip("@")
        razon = str((c or {}).get("razon") or "").strip()
        if not usuario:
            problemas.append(f"la cuenta #{i} no tiene username")
        elif not razon:
            problemas.append(f"@{usuario} no tiene razon")
        elif usuario.lower() in cuentas:
            problemas.append(f"@{usuario} está repetida")
        else:
            cuentas[usuario.lower()] = razon
    if problemas:
        raise ConfigInvalida("cuentas.yaml no es válido:\n  - " + "\n  - ".join(problemas))
    if not cuentas:
        raise ConfigInvalida("cuentas.yaml no tiene cuentas.")
    return cuentas


def leer_precios() -> tuple[float, float]:
    valores = []
    for var in ("X_PRECIO_POST_USD", "X_PRECIO_USUARIO_USD"):
        crudo = os.getenv(var, "").strip()
        try:
            v = float(crudo)
        except ValueError:
            raise ConfigInvalida(f"Define {var} con el precio vigente en la consola de X.") from None
        if not math.isfinite(v) or v < 0:  # con nan el tope nunca se cumpliría
            raise ConfigInvalida(f"{var} debe ser un número mayor o igual a 0.")
        valores.append(v)
    return valores[0], valores[1]


def leer_tope() -> float:
    try:
        tope = float(os.getenv("CONTRAPESO_TOPE_USD") or TOPE_PREDETERMINADO)
    except ValueError:
        raise ConfigInvalida("CONTRAPESO_TOPE_USD debe ser un número.") from None
    if not math.isfinite(tope) or tope < 0:
        raise ConfigInvalida("CONTRAPESO_TOPE_USD debe ser un número mayor o igual a 0.")
    return tope


def sincronizar_cuentas(con: sqlite3.Connection, cuentas: dict[str, str]) -> dict[str, str]:
    """Toda alta, retiro o cambio de razón respecto a la última corrida queda en la bitácora.
    Si la tabla no coincide con la bitácora, de esa cuenta no se anota nada: un cambio hecho a
    mano no debe quedar registrado como uno normal. Devuelve {username: problema}."""
    previas = {u: (r, a) for u, r, a in con.execute("SELECT username, razon, activa FROM cuentas")}
    registradas = cuentas_registradas(con)
    problemas = {u: f"{p}. No se ingiere; revisa la base con --verificar" for u in previas.keys() | registradas
                 if (p := alteracion(previas.get(u), registradas.get(u)))}
    for usuario, razon in cuentas.items():
        if usuario in problemas:
            continue
        if usuario not in previas:
            con.execute("INSERT INTO cuentas (username, razon) VALUES (?, ?)", (usuario, razon))
            registrar(con, "cuenta_alta", username=usuario, razon=razon)
        elif not previas[usuario][1]:
            con.execute("UPDATE cuentas SET activa = 1, razon = ? WHERE username = ?", (razon, usuario))
            registrar(con, "cuenta_reactivada", username=usuario, razon=razon)
        elif previas[usuario][0] != razon:
            con.execute("UPDATE cuentas SET razon = ? WHERE username = ?", (razon, usuario))
            registrar(con, "cuenta_razon_cambiada", username=usuario,
                      razon_anterior=previas[usuario][0], razon=razon)
    for usuario, (razon, activa) in previas.items():
        if activa and usuario not in cuentas and usuario not in problemas:
            con.execute("UPDATE cuentas SET activa = 0 WHERE username = ?", (usuario,))
            registrar(con, "cuenta_retirada", username=usuario, razon=razon)
    return problemas


# ---------------- Gasto ----------------
def mes_actual() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m")


def gastado_este_mes(con: sqlite3.Connection) -> float:
    total = 0.0
    for fecha, datos in con.execute("SELECT fecha, datos FROM eventos WHERE tipo = 'llamada_x'"):
        if fecha.startswith(mes_actual()):
            total += json.loads(datos)["usd"]
    return total


class ClienteX:
    """Cada llamada revisa el tope con el peor caso ANTES de salir y registra su costo después."""

    def __init__(self, con, token, precio_post, precio_usuario, tope, sesion=None, dormir=time.sleep):
        self.con, self.tope = con, tope
        self.precio_post, self.precio_usuario = precio_post, precio_usuario
        self.sesion = sesion or requests.Session()
        self.sesion.headers["Authorization"] = f"Bearer {token}"
        self.dormir = dormir

    def _get(self, ruta: str, params: dict, peor_caso: float, unidades) -> dict:
        gastado = gastado_este_mes(self.con)
        if gastado + peor_caso > self.tope:
            raise TopeAlcanzado(f"gastado ${gastado:.4f} + peor caso ${peor_caso:.4f} "
                                f"superaría el tope de ${self.tope:.2f}")
        esperado_limite = False
        for intento in range(1, MAX_INTENTOS + 1):
            ultimo = intento == MAX_INTENTOS
            try:
                r = self.sesion.get(f"{API}{ruta}", params=params, timeout=TIMEOUT)
            except requests.RequestException as e:
                if ultimo:
                    raise RuntimeError(f"error de red en {ruta}: {e}") from e
                print(f"  Error de red ({visible(str(e))}); reintento en {2 ** intento} s.")
                self.dormir(2 ** intento)
                continue
            if r.status_code == 429 and not esperado_limite and not ultimo:
                # X no usa Retry-After: x-rate-limit-reset es el epoch en que se libera el límite.
                reset = int(r.headers.get("x-rate-limit-reset", 0) or 0)
                espera = max(reset - time.time(), 0) + 1
                if espera > MAX_ESPERA_LIMITE:
                    break
                print(f"  Límite de tasa de X: espero {espera:.0f} s.")
                self.dormir(espera)
                esperado_limite = True  # una sola espera larga por llamada
                continue
            if 500 <= r.status_code < 600 and not ultimo:
                print(f"  X respondió {r.status_code}; reintento en {2 ** intento} s.")
                self.dormir(2 ** intento)
                continue
            break  # 200, otro 4xx (no tiene caso reintentar) o último intento
        if r.status_code != 200:
            raise RuntimeError(f"X respondió {r.status_code} en {ruta}: {r.text[:300]}")
        cuerpo = r.json()
        usd = unidades(cuerpo)
        registrar(self.con, "llamada_x", ruta=ruta.split("/")[1], usd=round(usd, 6))
        return cuerpo

    def user_ids(self, usernames: list[str]) -> tuple[dict[str, str], dict[str, str]]:
        """Resuelve hasta 100 cuentas en una sola llamada: ({username: id}, {username: error})."""
        cuerpo = self._get("/users/by", {"usernames": ",".join(usernames)},
                           len(usernames) * self.precio_usuario,
                           lambda c: len(c.get("data", [])) * self.precio_usuario)
        dados = {u["username"].lower(): u["id"] for u in cuerpo.get("data", [])}
        ids = {u: dados[u] for u in usernames if id_valido(dados.get(u))}
        errores = {u: "X devolvió un identificador no válido" if u in dados else
                   "X no la encontró o está suspendida" for u in usernames if u not in ids}
        return ids, errores

    def posts(self, user_id: str, since_id: int | None, limite: int) -> list[dict]:
        """Hasta `limite` posts en MAX_PAGINAS. Sin since_id (cuenta nueva) basta la primera página con posts."""
        traidos, token = [], None
        for _ in range(MAX_PAGINAS):
            pedir = max(5, min(100, limite - len(traidos)))  # X exige max_results entre 5 y 100
            params = {"max_results": pedir, "tweet.fields": CAMPOS_TWEET, "exclude": EXCLUIR}
            if since_id:
                params["since_id"] = since_id
            if token:
                params["pagination_token"] = token
            cuerpo = self._get(f"/users/{user_id}/tweets", params, pedir * self.precio_post,
                               lambda c: self.precio_post * max(c.get("meta", {}).get("result_count") or 0,
                                                              len(c.get("data") or [])))
            traidos += cuerpo.get("data") or []
            anterior, token = token, cuerpo.get("meta", {}).get("next_token")
            if not token or token == anterior or len(traidos) >= limite or (traidos and not since_id):
                break
        else:
            print(f"  Se detiene tras {MAX_PAGINAS} páginas; pueden quedar posts más antiguos sin traer"
                  + (" y no se volverán a pedir." if traidos else "."))
        return traidos[:limite]


# ---------------- Ingesta ----------------
OTRO_ID = ("X da otro identificador ({}) para este nombre: puede ser otra persona. No se ingiere. Revisa la base "
           "con --verificar; el README explica cómo volver a buscarla")


def id_valido(valor) -> bool:
    """X entrega los identificadores como texto; otra cosa quedaría mal anotada para siempre."""
    return isinstance(valor, str) and re.fullmatch(r"[0-9]{1,20}", valor) is not None


def ingerir_cuenta(con: sqlite3.Connection, x: ClienteX, username: str) -> int:
    user_id = con.execute("SELECT user_id FROM cuentas WHERE username = ?", (username,)).fetchone()[0]
    since_id = con.execute("SELECT MAX(id) FROM tweets_crudos WHERE user_id = ?", (user_id,)).fetchone()[0]
    nuevos = []
    for p in x.posts(user_id, since_id, MAX_POR_CUENTA):
        if not id_valido(p["id"]):
            raise ValueError("X entregó un post con un id no válido; no se guarda nada de esta cuenta")
        if p.get("author_id") != user_id:
            raise ValueError(f"X entregó el post {p['id']} de otro autor; no se guarda nada de esta cuenta")
        cur = con.execute("INSERT OR IGNORE INTO tweets_crudos VALUES (?, ?, ?, ?, ?, ?, ?)",
                          (int(p["id"]), user_id, username, p.get("created_at"), p.get("text", ""),
                           json.dumps(p, ensure_ascii=False, sort_keys=True), ahora()))
        if cur.rowcount:
            nuevos.append(int(p["id"]))
    # sin commit aquí: lo hace registrar(), y así los posts y su evento entran juntos o no entran
    registrar(con, "cuenta_ingerida", username=username, ids_nuevos=nuevos,
              digesto=digesto_tweets(con, nuevos), digesto_filas=digesto_filas(con, nuevos),
              primera_vez=since_id is None)
    return len(nuevos)


def resolver_ids(con: sqlite3.Connection, x: ClienteX, usernames: list[str], errores: dict) -> None:
    """Busca en lote los user_id que faltan o que nada respalda, y los anota en la bitácora.
    Agrega a `errores` las cuentas que no se deben ingerir, aunque luego se alcance el tope."""
    registradas, autores, faltan = cuentas_registradas(con), autores_de_posts(con), []
    actuales = {u: con.execute("SELECT user_id FROM cuentas WHERE username = ?", (u,)).fetchone()[0]
                for u in usernames}
    for u, uid in actuales.items():
        reg = registradas.get(u, {})
        suyos = autores.get(u, set())
        # antes de pagar nada; sin identificador se puede buscar, salvo que sus posts ya sean de varios
        problema = problema_id(uid, reg, suyos) if uid or len(suyos) > 1 else None
        if problema:
            errores[u] = f"{problema}. No se ingiere; revisa la base con --verificar"
        elif not uid or ("user_id" not in reg and u not in autores):
            if reg.get("conflicto"):  # ya se pagó esa búsqueda
                errores[u] = OTRO_ID.format(reg["conflicto"])
            else:
                faltan.append(u)
    for i in range(0, len(faltan), 100):  # X acepta hasta 100 usernames por llamada
        lote = faltan[i:i + 100]
        try:
            ids, no_encontradas = x.user_ids(lote)
        except TopeAlcanzado:
            raise
        except Exception as e:
            ids, no_encontradas = {}, {u: str(e) for u in lote}
        for u, uid in ids.items():
            reg = registradas.get(u, {})
            esperados = [(reg.get("user_id"), "bitacora"), (reg.get("esperado"), "conflicto_previo"),
                         *((a, "posts") for a in autores.get(u, ())), (actuales[u], "tabla")]
            choque = next(((e, origen) for e, origen in esperados if e and e != uid), None)
            if choque:
                registrar(con, "cuenta_conflicto", username=u, user_id_esperado=choque[0],
                          origen_esperado=choque[1], user_id_recibido=uid)
                errores[u] = OTRO_ID.format(uid)
                continue
            con.execute("UPDATE cuentas SET user_id = ? WHERE username = ?", (uid, u))
            registrar(con, "cuenta_resuelta", username=u, user_id=uid)  # hace commit de ambas cosas
        errores.update(no_encontradas)


def anotar_error(con: sqlite3.Connection, resumen: dict, usuario: str, error: str) -> None:
    error = visible(error)[:500]  # puede traer texto de X
    resumen["errores"][usuario] = error
    registrar(con, "cuenta_error", username=usuario, error=error)
    print(f"@{visible(usuario)}: ERROR {error}")


def correr(con: sqlite3.Connection, x: ClienteX, cuentas: dict[str, str], solo: str | None = None) -> dict:
    sin_id = sincronizar_cuentas(con, cuentas)
    objetivo = [u for u in ([solo] if solo else cuentas) if u not in sin_id]
    registrar(con, "corrida_inicio", cuentas=objetivo)
    resumen = {"nuevos": {}, "errores": {}, "tope": None}
    try:
        resolver_ids(con, x, objetivo, sin_id)
    except TopeAlcanzado as e:
        resumen["tope"], objetivo = str(e), []
        print(f"Tope de gasto alcanzado, se detiene la corrida: {e}")
    for usuario, error in sin_id.items():
        anotar_error(con, resumen, usuario, error)
    for usuario in [u for u in objetivo if u not in sin_id]:
        try:
            resumen["nuevos"][usuario] = n = ingerir_cuenta(con, x, usuario)
            print(f"@{usuario}: {n} posts nuevos")
        except TopeAlcanzado as e:
            resumen["tope"] = str(e)
            print(f"Tope de gasto alcanzado, se detiene la corrida: {e}")
            break
        except Exception as e:  # una cuenta caída no tumba a las demás
            con.rollback()
            anotar_error(con, resumen, usuario, str(e))
    registrar(con, "corrida_fin", nuevos=resumen["nuevos"], errores=list(resumen["errores"]),
              tope=resumen["tope"], gastado_mes=round(gastado_este_mes(con), 6))
    return resumen


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Ingesta de posts de X para Contrapeso.")
    grupo = ap.add_mutually_exclusive_group()
    grupo.add_argument("--cuenta", help="ingerir solo esta cuenta de cuentas.yaml")
    grupo.add_argument("--gasto", action="store_true", help="mostrar el gasto del mes")
    grupo.add_argument("--verificar", action="store_true", help="verificar la cadena y las anclas")
    grupo.add_argument("--anclar", action="store_true", help="sellar el último hash fuera de tu control")
    args = ap.parse_args(argv)
    con = conectar()
    try:
        if args.verificar:
            total = con.execute("SELECT COUNT(*) FROM eventos").fetchone()[0]
            if informar(con, verificar, sin_evento, f"Cadena íntegra: {total} eventos verificados."):
                return 1
            for linea in estado_sellos(con) or ["Sin anclas todavía (corre --anclar)."]:
                print(f"  · {linea}")
            return 0
        if args.anclar:
            anclar(con)
            return 0
        tope = leer_tope()
        if args.gasto:
            g = gastado_este_mes(con)
            print(f"Gasto de la ingesta en {mes_actual()}: ${g:.4f} de ${tope:.2f} "
                  f"(quedan ${max(tope - g, 0):.4f}).")
            return 0
        cuentas = cargar_cuentas()
        solo = args.cuenta.lstrip("@").lower() if args.cuenta else None
        if solo and solo not in cuentas:
            raise ConfigInvalida(f"@{solo} no está en cuentas.yaml.")
        token = os.getenv("X_BEARER", "").strip()
        if not token:
            raise ConfigInvalida("Define X_BEARER con tu token de la API de X.")
        x = ClienteX(con, token, *leer_precios(), tope)
        resumen = correr(con, x, cuentas, solo)
        return 1 if resumen["errores"] or resumen["tope"] else 0
    except ConfigInvalida as e:
        print(e, file=sys.stderr)
        return 2
    finally:
        con.close()


if __name__ == "__main__":
    sys.exit(main())
