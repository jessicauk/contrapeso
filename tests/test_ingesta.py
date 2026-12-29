import io
import json
import os
import sqlite3

import requests
import time
import unittest
from contextlib import redirect_stdout
from types import SimpleNamespace
from unittest.mock import patch
from pathlib import Path
import tempfile

import ingesta

conectar = ingesta.conectar  # la original, para cuando se reemplaza en una prueba


class Respuesta:
    def __init__(self, status, cuerpo=None, headers=None):
        self.status_code, self._cuerpo, self.headers = status, cuerpo or {}, headers or {}
        self.text = json.dumps(self._cuerpo)

    def json(self):
        return self._cuerpo


class XFalso:
    """API simulada: usuarios por nombre y posts por user_id, más fallas inyectables."""

    def __init__(self):
        self.headers, self.llamadas, self.fallas = {}, [], {}
        self.usuarios = {"ana": "1", "beto": "2"}
        self.posts = {"1": [{"id": str(i), "text": f"post {i}"} for i in (105, 104, 103)],
                      "2": [{"id": "205", "text": "hola"}]}

    def get(self, url, params=None, timeout=None):
        self.llamadas.append((url, dict(params or {})))
        for clave, respuestas in self.fallas.items():
            if clave in url and respuestas:
                r = respuestas.pop(0)
                if isinstance(r, Exception):
                    raise r
                return r
        if url.endswith("/users/by"):
            nombres = params["usernames"].split(",")
            return Respuesta(200, {"data": [{"id": self.usuarios[n], "username": n.capitalize()}
                                            for n in nombres if n in self.usuarios]})
        uid = url.split("/users/")[1].split("/")[0]
        datos = [{"author_id": uid, **p} for p in self.posts[uid]
                 if not p["id"].isdigit() or int(p["id"]) > int(params.get("since_id", 0))]
        datos = [{k: v for k, v in p.items() if v is not None} for p in datos[: params["max_results"]]]
        return Respuesta(200, {"data": datos, "meta": {"result_count": len(datos)}})


class IngestaTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.con = ingesta.conectar(Path(self.tmp.name) / "t.db")
        self.addCleanup(self.con.close)
        self.api = XFalso()
        self.cuentas = {"ana": "trader verificada", "beto": "analista"}

    def cliente(self, tope=5.0):
        return ingesta.ClienteX(self.con, "tok", 0.01, 0.02, tope, sesion=self.api, dormir=lambda s: None)

    def contar(self):
        return self.con.execute("SELECT COUNT(*) FROM tweets_crudos").fetchone()[0]

    def test_guarda_y_no_duplica(self):
        r = ingesta.correr(self.con, self.cliente(), self.cuentas)
        self.assertEqual(r["nuevos"], {"ana": 3, "beto": 1})
        self.api.posts["1"].insert(0, {"id": "106", "text": "nuevo"})
        r = ingesta.correr(self.con, self.cliente(), self.cuentas)
        self.assertEqual(r["nuevos"], {"ana": 1, "beto": 0})
        self.assertEqual(self.contar(), 5)
        # la segunda corrida usa since_id y no vuelve a buscar el user_id
        ultima = [p for u, p in self.api.llamadas if "/users/1/tweets" in u][-1]
        self.assertEqual(ultima["since_id"], 105)
        busquedas = [p for u, p in self.api.llamadas if u.endswith("/users/by")]
        self.assertEqual(busquedas, [{"usernames": "ana,beto"}])  # una sola llamada, en lote
        self.assertEqual(ingesta.verificar(self.con), [])

    def test_cuenta_que_falla_no_detiene_a_las_demas(self):
        self.api.fallas["/users/1/tweets"] = [Respuesta(403, {"title": "prohibido"})]
        r = ingesta.correr(self.con, self.cliente(), self.cuentas)
        self.assertIn("ana", r["errores"])
        self.assertEqual(r["nuevos"], {"beto": 1})
        self.assertEqual(ingesta.verificar(self.con), [])

    def test_pide_respuestas_pero_no_retuits(self):
        for _ in range(2):  # cuenta nueva y corrida siguiente, con since_id
            ingesta.correr(self.con, self.cliente(), self.cuentas)
        pedidos = [p["exclude"] for u, p in self.api.llamadas if u.endswith("/tweets")]
        self.assertEqual(pedidos, ["retweets"] * 4)

    def paginas(self, *paginas):
        """Respuestas sucesivas de los posts de ana: (posts, next_token)."""
        antes = len(self.llamadas_de_posts(1))
        self.api.fallas["/users/1/tweets"] = [Respuesta(200, {
            "data": [{"id": i, "text": "x", "author_id": "1"} for i in ids],
            "meta": {"result_count": len(ids), "next_token": token}}) for ids, token in paginas]
        with redirect_stdout(io.StringIO()) as salida:
            r = ingesta.correr(self.con, self.cliente(), self.cuentas)
        self.assertIn("beto", r["nuevos"])  # las demás cuentas siguen
        return r["nuevos"]["ana"], len(self.llamadas_de_posts(1)) - antes, salida.getvalue()

    def test_las_paginas_vacias_tienen_limite(self):
        vacias = [([], f"t{i}") for i in range(50)]
        for _ in range(2):  # cuenta nueva sin posts, y otra vez en la corrida siguiente
            nuevos, llamadas, salida = self.paginas(*vacias)
            self.assertEqual((nuevos, llamadas), (0, ingesta.MAX_PAGINAS))
            self.assertIn("páginas", salida)
        self.assertEqual(self.paginas(*[([], "igual")] * 50)[1], 2)  # X repite el token: no avanza

    def test_cuenta_nueva_sigue_hasta_el_primer_post(self):
        self.assertEqual(self.paginas(([], "a"), (["105"], "b"), (["104"], None))[:2], (1, 2))
        self.assertEqual(self.paginas(([], "a"), (["107"], "b"), (["106"], None))[:2], (2, 3))  # con since_id

    def test_el_aviso_dice_si_los_que_faltan_no_se_volveran_a_pedir(self):
        self.paginas((["105"], None))
        self.assertIn("no se volverán a pedir", self.paginas(
            *[([str(200 - i)], f"t{i}") for i in range(10)])[2])
        self.assertNotIn("no se volverán a pedir", self.paginas(*[([], f"t{i}") for i in range(10)])[2])

    def test_una_lista_nula_se_anota_y_no_falla(self):
        self.api.fallas["/users/1/tweets"] = [Respuesta(200, {"data": None, "meta": {"result_count": None}})]
        self.assertEqual(ingesta.correr(self.con, self.cliente(), self.cuentas)["nuevos"], {"ana": 0, "beto": 1})
        self.assertEqual(self.con.execute(
            "SELECT COUNT(*) FROM eventos WHERE tipo = 'llamada_x'").fetchone()[0], 3)

    def test_el_gasto_cuenta_los_posts_aunque_falte_result_count(self):
        self.api.fallas["/users/1/tweets"] = [Respuesta(200, {"data": [
            {"id": "105", "text": "x", "author_id": "1"}]})]
        ingesta.correr(self.con, self.cliente(), {"ana": "trader verificada"})
        self.assertAlmostEqual(ingesta.gastado_este_mes(self.con), 0.02 + 0.01)

    def test_limite_de_tasa_usa_x_rate_limit_reset(self):
        esperas = []
        reset = str(int(time.time()) + 10)
        self.api.fallas["/users/2/tweets"] = [Respuesta(429, headers={"x-rate-limit-reset": reset})]
        x = ingesta.ClienteX(self.con, "tok", 0.01, 0.02, 5, sesion=self.api, dormir=esperas.append)
        r = ingesta.correr(self.con, x, self.cuentas)
        self.assertEqual(r["nuevos"]["beto"], 1)
        self.assertEqual(len(esperas), 1)
        self.assertTrue(5 < esperas[0] <= 12)

    def test_reintenta_red_y_5xx_con_espera_creciente(self):
        esperas = []
        self.api.fallas["/users/2/tweets"] = [requests.ConnectionError("sin red"), Respuesta(503)]
        x = ingesta.ClienteX(self.con, "tok", 0.01, 0.02, 5, sesion=self.api, dormir=esperas.append)
        r = ingesta.correr(self.con, x, self.cuentas)
        self.assertEqual(r["nuevos"]["beto"], 1)
        self.assertEqual(esperas, [2, 4])

    def test_5xx_persistente_falla_solo_esa_cuenta(self):
        self.api.fallas["/users/1/tweets"] = [Respuesta(500)] * ingesta.MAX_INTENTOS
        r = ingesta.correr(self.con, self.cliente(), self.cuentas)
        self.assertIn("500", r["errores"]["ana"])
        self.assertEqual(r["nuevos"], {"beto": 1})

    def test_cuenta_inexistente_no_detiene_a_las_demas(self):
        r = ingesta.correr(self.con, self.cliente(), dict(self.cuentas, fantasma="no existe"))
        self.assertIn("fantasma", r["errores"])
        self.assertEqual(r["nuevos"], {"ana": 3, "beto": 1})
        # solo se cobran las cuentas encontradas
        self.assertAlmostEqual(ingesta.gastado_este_mes(self.con), 2 * 0.02 + 4 * 0.01)

    def test_inmutabilidad(self):
        ingesta.correr(self.con, self.cliente(), self.cuentas)
        for sql in ("DELETE FROM tweets_crudos", "UPDATE tweets_crudos SET texto = 'x'",
                    "DELETE FROM eventos", "UPDATE eventos SET datos = '{}'"):
            with self.assertRaises(sqlite3.IntegrityError, msg=sql):
                self.con.execute(sql)

    def test_una_interrupcion_no_deja_posts_sin_evento(self):
        with patch.object(ingesta, "digesto_tweets", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                ingesta.correr(self.con, self.cliente(), self.cuentas)
        self.con.rollback()  # lo que hace SQLite al cerrar la conexión
        self.assertEqual(self.contar(), 0)
        r = ingesta.correr(self.con, self.cliente(), self.cuentas)  # la siguiente los vuelve a traer
        self.assertEqual(r["nuevos"], {"ana": 3, "beto": 1})
        self.assertEqual((ingesta.verificar(self.con), ingesta.sin_evento(self.con)), ([], []))

    def test_avisa_de_posts_sin_evento(self):
        ingesta.correr(self.con, self.cliente(), self.cuentas)
        self.con.execute("INSERT INTO tweets_crudos VALUES (999, '1', 'ana', NULL, 'x', '{}', '')")
        self.con.commit()
        self.assertEqual(ingesta.verificar(self.con), [])  # la cadena sola no lo ve
        avisos = ingesta.sin_evento(self.con)
        self.assertEqual(len(avisos), 1)
        self.assertIn("999", avisos[0])
        self.assertEqual(self.contar(), 5)  # solo informa

    def test_verificar_muestra_el_aviso_sin_fallar(self):
        ruta = Path(self.tmp.name) / "t.db"
        self.con.execute("INSERT INTO tweets_crudos VALUES (999, '1', 'ana', NULL, 'x', '{}', '')")
        self.con.commit()
        salida = io.StringIO()
        with patch.object(ingesta, "conectar", lambda: conectar(ruta)), redirect_stdout(salida):
            self.assertEqual(ingesta.main(["--verificar"]), 0)
        self.assertIn("Aviso: 1 posts sin su evento", salida.getvalue())
        self.assertNotIn("Cadena íntegra", salida.getvalue())  # no se contradice

    def test_verificar_detecta_alteracion(self):
        ingesta.correr(self.con, self.cliente(), self.cuentas)
        self.con.execute("DROP TRIGGER eventos_sin_update")
        self.con.execute("UPDATE eventos SET datos = '{\"usd\": 0}' WHERE n = 3")
        self.assertTrue(any("alterado" in e for e in ingesta.verificar(self.con)))

    def test_verificar_protege_todas_las_columnas_del_post(self):
        ingesta.correr(self.con, self.cliente(), self.cuentas)
        self.con.execute("DROP TRIGGER tweets_sin_update")
        self.con.commit()
        for columna in ("user_id", "username", "creado", "texto", "crudo", "ingestado"):
            self.assertEqual(ingesta.verificar(self.con), [])
            self.con.execute(f"UPDATE tweets_crudos SET {columna} = '2020-01-01' WHERE id = 104")
            errores = ingesta.verificar(self.con)
            self.assertEqual(len(errores), 1, columna)
            self.assertIn("@ana", errores[0])
            self.con.rollback()
        self.con.execute("ALTER TABLE tweets_crudos ADD COLUMN nueva TEXT")  # no cambia la huella
        self.assertEqual(ingesta.verificar(self.con), [])

    def test_posts_antiguos_se_comparan_con_lo_que_entrego_x(self):
        # eventos anteriores a digesto_filas: solo traen el digesto de id y crudo
        crudos = {7: {"id": "7", "text": "ETH a 4k", "created_at": "2026-10-10T10:00:00.000Z",
                      "author_id": "1"}, 8: {"id": "8"}}
        for i, p in crudos.items():
            self.con.execute("INSERT INTO tweets_crudos VALUES (?, '1', 'ana', ?, ?, ?, '')",
                             (i, p.get("created_at"), p.get("text", ""), json.dumps(p)))
        ingesta.registrar(self.con, "cuenta_ingerida", username="ana", ids_nuevos=[7, 8],
                          digesto=ingesta.digesto_tweets(self.con, [7, 8]), primera_vez=True)
        self.con.execute("DROP TRIGGER tweets_sin_update")
        self.con.commit()
        for i in crudos:
            for columna in ("username", "creado", "texto") + (("user_id",) if i == 7 else ()):
                self.assertEqual(ingesta.verificar(self.con), [])
                self.con.execute(f"UPDATE tweets_crudos SET {columna} = 'otro' WHERE id = ?", (i,))
                self.assertTrue(any(f"del post {i} " in e for e in ingesta.verificar(self.con)), (i, columna))
                self.con.rollback()

    def llamadas_de_posts(self, user_id):
        return [u for u, _ in self.api.llamadas if f"/users/{user_id}/tweets" in u]

    def cuenta_antigua(self, con_posts):
        """Como la dejaban las versiones que no anotaban el identificador en la bitácora."""
        ingesta.sincronizar_cuentas(self.con, {"ana": "trader verificada"})
        self.con.execute("UPDATE cuentas SET user_id = '1' WHERE username = 'ana'")
        if con_posts:
            p = {"id": "7", "text": "x", "author_id": "1"}
            self.con.execute("INSERT INTO tweets_crudos VALUES (7, '1', 'ana', NULL, 'x', ?, '')", (json.dumps(p),))
            ingesta.registrar(self.con, "cuenta_ingerida", username="ana", ids_nuevos=[7],
                              digesto=ingesta.digesto_tweets(self.con, [7]), primera_vez=True)
        self.con.commit()

    def test_un_identificador_cambiado_a_mano_no_se_ingiere(self):
        ingesta.correr(self.con, self.cliente(), self.cuentas)
        self.con.execute("UPDATE cuentas SET user_id = '2' WHERE username = 'ana'")
        self.con.commit()
        antes = len(self.api.llamadas)
        r = ingesta.correr(self.con, self.cliente(), self.cuentas, solo="ana")
        self.assertIn("identificador", r["errores"]["ana"])
        self.assertEqual(len(self.api.llamadas), antes)  # se detecta antes de pagar
        self.assertTrue(any("@ana" in e and "identificador" in e for e in ingesta.verificar(self.con)))

    def test_verificar_compara_toda_la_tabla_de_cuentas(self):
        ingesta.correr(self.con, self.cliente(), self.cuentas)
        for cambio in ("SET razon = 'otra'", "SET activa = 0", "SET user_id = '9'", "SET user_id = NULL"):
            self.assertEqual(ingesta.verificar(self.con), [])
            self.con.execute(f"UPDATE cuentas {cambio} WHERE username = 'ana'")
            self.assertTrue(any("@ana" in e for e in ingesta.verificar(self.con)), cambio)
            self.con.rollback()
        self.con.execute("DELETE FROM cuentas WHERE username = 'ana'")
        self.assertTrue(any("@ana" in e for e in ingesta.verificar(self.con)))
        self.con.rollback()
        self.con.execute("INSERT INTO cuentas VALUES ('intrusa', '9', 'x', 1)")
        self.assertEqual(len([a for a in ingesta.sin_evento(self.con) if "intrusa" in a]), 2)

    def test_altas_retiros_y_cambios_de_razon_verifican(self):
        ingesta.correr(self.con, self.cliente(), self.cuentas)
        for cuentas in ({"ana": "otra razón"}, self.cuentas, {"beto": "analista"}):
            ingesta.sincronizar_cuentas(self.con, cuentas)
            self.assertEqual((ingesta.verificar(self.con), ingesta.sin_evento(self.con)), ([], []))

    def test_cuenta_antigua_se_comprueba_con_el_autor_de_sus_posts(self):
        self.cuenta_antigua(con_posts=True)
        self.assertEqual((ingesta.verificar(self.con), ingesta.sin_evento(self.con)), ([], []))
        r = ingesta.correr(self.con, self.cliente(), {"ana": "trader verificada"})
        self.assertEqual(r["errores"], {})
        self.assertFalse([u for u, _ in self.api.llamadas if u.endswith("/users/by")])  # sin pagar otra búsqueda
        self.con.execute("UPDATE cuentas SET user_id = '2'")
        self.con.commit()
        self.assertTrue(any("@ana" in e for e in ingesta.verificar(self.con)))
        self.assertIn("ana", ingesta.correr(self.con, self.cliente(), {"ana": "trader verificada"})["errores"])
        self.assertEqual(self.llamadas_de_posts(2), [])

    def test_cuenta_antigua_sin_posts_se_vuelve_a_buscar_una_vez(self):
        self.cuenta_antigua(con_posts=False)
        self.assertIn("ana", ingesta.sin_evento(self.con)[0])
        for _ in range(2):
            self.assertEqual(ingesta.correr(self.con, self.cliente(), {"ana": "trader verificada"})["errores"], {})
        self.assertEqual(len([u for u, _ in self.api.llamadas if u.endswith("/users/by")]), 1)
        self.assertEqual((ingesta.verificar(self.con), ingesta.sin_evento(self.con)), ([], []))

    def test_si_x_da_otro_identificador_no_se_acepta(self):
        self.cuenta_antigua(con_posts=False)
        self.api.usuarios["ana"] = "2"  # el nombre pasó a otra persona, o la tabla se alteró
        r = ingesta.correr(self.con, self.cliente(), {"ana": "trader verificada"})
        self.assertIn("identificador", r["errores"]["ana"])
        self.assertEqual(self.con.execute("SELECT user_id FROM cuentas").fetchone()[0], "1")  # no se pisa
        self.assertEqual(self.llamadas_de_posts(1) + self.llamadas_de_posts(2), [])

        busquedas = lambda: len([u for u, _ in self.api.llamadas if u.endswith("/users/by")])
        self.assertEqual(busquedas(), 1)
        r = ingesta.correr(self.con, self.cliente(), {"ana": "trader verificada"})
        self.assertIn("ana", r["errores"])
        self.assertEqual(busquedas(), 1)  # el conflicto quedó anotado: no se vuelve a pagar
        conflicto = json.loads(self.con.execute(
            "SELECT datos FROM eventos WHERE tipo = 'cuenta_conflicto'").fetchone()[0])
        self.assertEqual(conflicto, {"username": "ana", "user_id_esperado": "1", "origen_esperado": "tabla",
                                     "user_id_recibido": "2"})
        # ni borrar el identificador ni retirarla y agregarla sirve para colar el otro
        self.con.execute("UPDATE cuentas SET user_id = NULL WHERE username = 'ana'")
        self.con.commit()
        self.assertTrue(any("@ana" in e for e in ingesta.verificar(self.con)))
        for cuentas in ({"beto": "analista"}, {"ana": "trader verificada"}):
            r = ingesta.correr(self.con, self.cliente(), cuentas)
        self.assertIn("ana", r["errores"])
        self.assertIsNone(self.con.execute("SELECT user_id FROM cuentas WHERE username = 'ana'").fetchone()[0])
        self.api.usuarios["ana"] = "1"
        for cuentas in ({"beto": "analista"}, {"ana": "trader verificada"}):  # retirarla y volver a agregarla
            r = ingesta.correr(self.con, self.cliente(), cuentas)
        self.assertEqual(r["errores"], {})
        self.assertEqual(ingesta.verificar(self.con), [])

    def test_una_tabla_alterada_no_se_legitima_al_ingerir(self):
        ingesta.correr(self.con, self.cliente(), self.cuentas)
        solo_beto = {"beto": "analista"}
        for cambio, cuentas in (
                ("UPDATE cuentas SET razon = 'falsa' WHERE username = 'ana'", self.cuentas),
                ("UPDATE cuentas SET activa = 0 WHERE username = 'ana'", self.cuentas),
                ("UPDATE cuentas SET razon = 'falsa' WHERE username = 'ana'", solo_beto),
                ("DELETE FROM cuentas WHERE username = 'ana'", self.cuentas),
                ("INSERT INTO cuentas VALUES ('ana2', '9', 'x', 1)", self.cuentas)):
            with self.subTest(cambio=cambio, cuentas=list(cuentas)), tempfile.TemporaryDirectory() as d:
                con = ingesta.conectar(Path(d) / "copia.db")
                self.con.backup(con)
                con.execute(cambio)
                con.commit()
                x = ingesta.ClienteX(con, "tok", 0.01, 0.02, 5.0, sesion=self.api, dormir=lambda s: None)
                r = ingesta.correr(con, x, cuentas)
                self.assertEqual(len(r["errores"]), 1)
                self.assertIn("beto", r["nuevos"])  # las demás siguen
                quien = next(iter(r["errores"]))
                self.assertTrue(any(quien in p for p in ingesta.verificar(con) + ingesta.sin_evento(con)))
                tipos = [t for t, datos in con.execute("SELECT tipo, datos FROM eventos WHERE n > ?", (
                    self.con.execute("SELECT MAX(n) FROM eventos").fetchone()[0],))
                    if json.loads(datos).get("username") == quien]
                self.assertEqual(tipos, ["cuenta_error"])
                con.close()

    def test_el_error_muestra_ambos_valores(self):
        ingesta.correr(self.con, self.cliente(), self.cuentas)
        self.con.execute("UPDATE cuentas SET razon = 'falsa' WHERE username = 'ana'")
        error = next(e for e in ingesta.verificar(self.con) if "@ana" in e)
        self.assertIn("falsa", error)
        self.assertIn("trader verificada", error)

    def test_un_evento_con_nombre_no_valido_no_detiene_a_las_demas(self):
        ingesta.correr(self.con, self.cliente(), self.cuentas)
        self.con.execute("DROP TRIGGER eventos_sin_update")
        self.con.execute("UPDATE eventos SET datos = ? WHERE n = (SELECT MIN(n) FROM eventos WHERE tipo = "
                         "'cuenta_alta')", (json.dumps({"username": 1, "razon": "x"}),))
        self.con.commit()
        self.assertIn("beto", ingesta.correr(self.con, self.cliente(), self.cuentas)["nuevos"])
        self.assertTrue(ingesta.verificar(self.con))

    def test_posts_de_varios_autores_no_pagan_otra_busqueda(self):
        self.cuenta_antigua(con_posts=True)
        self.con.execute("INSERT INTO tweets_crudos VALUES (8, '2', 'ana', NULL, '', ?, '')",
                         (json.dumps({"id": "8", "author_id": "2"}),))
        ingesta.registrar(self.con, "cuenta_ingerida", username="ana", ids_nuevos=[8],
                          digesto=ingesta.digesto_tweets(self.con, [8]), primera_vez=False)
        self.con.execute("UPDATE cuentas SET user_id = NULL")
        self.con.commit()
        r = ingesta.correr(self.con, self.cliente(), {"ana": "trader verificada"})
        self.assertIn("ana", r["errores"])
        self.assertEqual(self.api.llamadas, [])
        self.assertTrue(any("@ana" in e for e in ingesta.verificar(self.con)))

    def test_no_se_anota_un_identificador_no_valido(self):
        for malo in (1, "", "1/../2", "\ud800", None):
            self.api.usuarios["ana"] = malo
            r = ingesta.correr(self.con, self.cliente(), self.cuentas)
            self.assertIn("ana", r["errores"], malo)
        ajeno = Respuesta(200, {"data": [{"id": "5", "username": "Otro"}]})
        self.api.fallas["/users/by"] = [ajeno]
        ingesta.correr(self.con, self.cliente(), self.cuentas)
        anotadas = [json.loads(d)["username"] for (d,) in self.con.execute(
            "SELECT datos FROM eventos WHERE tipo = 'cuenta_resuelta'")]
        self.assertEqual(anotadas, ["beto"])
        self.assertEqual(ingesta.verificar(self.con), [])

    def test_un_post_sin_autor_o_con_id_no_valido_no_se_guarda(self):
        for cambio in ({"author_id": None}, {"id": "1\x1b[2J\ud800"}):
            self.api.posts["1"] = [{"id": "105", "text": "x", **cambio}]
            salida = io.StringIO()
            with redirect_stdout(salida):
                r = ingesta.correr(self.con, self.cliente(), {"ana": "trader verificada"})
            self.assertIn("ana", r["errores"])
            self.assertNotIn("\x1b", salida.getvalue())
        self.assertEqual(self.contar(), 0)

    def test_el_texto_de_x_no_llega_crudo_a_la_terminal(self):
        falla = Respuesta(403)
        falla.text = "\x1b[2J\ud800" + "x" * 1000
        self.api.fallas["/users/1/tweets"] = [falla]
        salida = io.StringIO()
        with redirect_stdout(salida):
            r = ingesta.correr(self.con, self.cliente(), self.cuentas)
        self.assertEqual(r["nuevos"], {"beto": 1})
        self.assertNotIn("\x1b", salida.getvalue())

    def test_el_tope_no_oculta_un_identificador_alterado(self):
        ingesta.correr(self.con, self.cliente(), {"ana": "trader verificada"})
        self.con.execute("UPDATE cuentas SET user_id = '2' WHERE username = 'ana'")
        self.con.commit()
        r = ingesta.correr(self.con, self.cliente(tope=0.0001), self.cuentas)
        self.assertTrue(r["tope"])
        self.assertIn("ana", r["errores"])

    def test_un_identificador_borrado_se_recupera_si_x_da_el_mismo(self):
        ingesta.correr(self.con, self.cliente(), self.cuentas)
        self.con.execute("UPDATE cuentas SET user_id = NULL WHERE username = 'ana'")
        self.con.commit()
        self.assertEqual(ingesta.correr(self.con, self.cliente(), self.cuentas)["errores"], {})
        self.assertEqual(ingesta.verificar(self.con), [])

    def test_un_post_de_otro_autor_no_se_guarda(self):
        self.api.posts["1"][1]["author_id"] = "99"
        r = ingesta.correr(self.con, self.cliente(), self.cuentas)
        self.assertIn("ana", r["errores"])
        self.assertEqual(self.contar(), 1)  # solo el de beto

    def test_un_evento_ilegible_se_informa_y_no_detiene_la_revision(self):
        ingesta.correr(self.con, self.cliente(), self.cuentas)
        ingesta.anclar(self.con, ejecutar=lambda *a, **k: SimpleNamespace(returncode=1, stderr="", stdout=""))
        self.con.execute("DROP TRIGGER eventos_sin_update")
        for tipo in ("cuenta_ingerida", "ancla"):
            n, original = self.con.execute("SELECT n, datos FROM eventos WHERE tipo = ? ORDER BY n", (tipo,)).fetchone()
            for datos in ("no es json", "[]", "{}", '{"ids_nuevos": 5, "archivo": 5}',
                          '{"ids_nuevos": [[1]], "archivo": [], "digesto": "", "username": ""}', b"\xff",
                          "[" * 200_000):
                self.con.execute("UPDATE eventos SET datos = ? WHERE n = ?", (datos, n))
                errores = ingesta.verificar(self.con)
                self.assertIn(f"evento {n}: su contenido fue alterado", errores, datos)
                self.assertIn(f"evento {n}: sus datos son ilegibles", errores, datos)
                ingesta.sin_evento(self.con)  # tampoco falla
            self.con.execute("UPDATE eventos SET datos = ? WHERE n = ?", (original, n))
        self.assertEqual(ingesta.verificar(self.con), [])

    def test_verificar_muestra_errores_y_avisos(self):
        ruta = Path(self.tmp.name) / "t.db"
        ingesta.correr(self.con, self.cliente(), self.cuentas)
        self.con.execute("INSERT INTO tweets_crudos VALUES (999, '1', 'ana', NULL, 'x', '{}', '')")
        self.con.execute("DROP TRIGGER eventos_sin_update")
        self.con.execute("UPDATE eventos SET datos = 'x' WHERE n = 1")
        self.con.commit()
        salida = io.StringIO()
        with patch.object(ingesta, "conectar", lambda: conectar(ruta)), redirect_stdout(salida):
            self.assertEqual(ingesta.main(["--verificar"]), 1)
        texto = salida.getvalue()
        self.assertLess(texto.index("NO es íntegra"), texto.index("Aviso: 1 posts"))
        self.assertNotIn("está íntegro", texto)

    def test_informar_no_afirma_integridad_si_no_puede_terminar(self):
        ingesta.correr(self.con, self.cliente(), self.cuentas)
        self.con.execute("DROP TRIGGER eventos_sin_update")
        self.con.execute("UPDATE eventos SET datos = CAST(x'ff' AS TEXT) WHERE n = 2")  # UTF-8 inválido
        salida = io.StringIO()
        with redirect_stdout(salida):
            self.assertEqual(ingesta.informar(self.con, ingesta.verificar, ingesta.sin_evento, "TODO BIEN"), 1)
        self.assertIn("No se pudo completar la verificación", salida.getvalue())
        self.assertNotIn("TODO BIEN", salida.getvalue())

    def test_informar_no_imprime_secuencias_de_terminal(self):
        salida = io.StringIO()
        with redirect_stdout(salida):
            codigo = ingesta.informar(self.con, lambda c: ["@ana\x1b[2J\ud800"], lambda c: [], "")
        self.assertEqual(codigo, 1)
        self.assertIn("@ana\\x1b[2J\\ud800", salida.getvalue())

    def test_verificar_detecta_post_alterado(self):
        ingesta.correr(self.con, self.cliente(), self.cuentas)
        self.con.execute("DROP TRIGGER tweets_sin_update")
        self.con.execute("UPDATE tweets_crudos SET crudo = '{}' WHERE id = 104")
        self.assertTrue(any("@ana" in e for e in ingesta.verificar(self.con)))

    def test_tope_se_revisa_antes_con_peor_caso(self):
        # user lookup 0.02 + peor caso 20 posts * 0.01 = 0.22 > 0.10: no debe salir ninguna llamada de posts
        r = ingesta.correr(self.con, self.cliente(tope=0.10), self.cuentas)
        self.assertIsNotNone(r["tope"])
        self.assertFalse(any("/tweets" in u for u, _ in self.api.llamadas))
        self.assertLessEqual(ingesta.gastado_este_mes(self.con), 0.10)

    def test_precio_o_tope_no_finito_no_corre(self):
        for invalido in ("nan", "inf", "-1"):
            with patch.dict(os.environ, {"X_PRECIO_POST_USD": invalido, "X_PRECIO_USUARIO_USD": "0.01",
                                         "CONTRAPESO_TOPE_USD": invalido}):
                with self.assertRaises(ingesta.ConfigInvalida, msg=invalido):
                    ingesta.leer_precios()
                with self.assertRaises(ingesta.ConfigInvalida, msg=invalido):
                    ingesta.leer_tope()

    def test_cuenta_nueva_solo_trae_lo_reciente(self):
        self.api.posts["1"] = [{"id": str(i), "text": "x"} for i in range(500, 400, -1)]
        r = ingesta.correr(self.con, self.cliente(), self.cuentas, solo="ana")
        self.assertEqual(r["nuevos"], {"ana": ingesta.MAX_POR_CUENTA})
        self.assertEqual(sum("/tweets" in u for u, _ in self.api.llamadas), 1)

    def test_altas_y_retiros_en_bitacora(self):
        ingesta.correr(self.con, self.cliente(), self.cuentas)
        ingesta.correr(self.con, self.cliente(), {"ana": "otra razón"})
        tipos = [t for (t,) in self.con.execute("SELECT tipo FROM eventos")]
        self.assertEqual(tipos.count("cuenta_alta"), 2)
        self.assertIn("cuenta_retirada", tipos)
        self.assertIn("cuenta_razon_cambiada", tipos)

    def test_cuentas_sin_razon_se_rechazan(self):
        ruta = Path(self.tmp.name) / "c.yaml"
        ruta.write_text("cuentas:\n  - username: ana\n    razon: ''\n", encoding="utf-8")
        with self.assertRaises(ingesta.ConfigInvalida):
            ingesta.cargar_cuentas(ruta)

    def test_sin_cuentas_yaml_explica_como_crearlo(self):
        with tempfile.TemporaryDirectory() as d:
            with self.assertRaisesRegex(ingesta.ConfigInvalida, "cp cuentas.example.yaml cuentas.yaml"):
                ingesta.cargar_cuentas(Path(d) / "cuentas.yaml")

    def test_la_muestra_de_cuentas_es_valida(self):
        self.assertEqual(len(ingesta.cargar_cuentas(ingesta.BASE / "cuentas.example.yaml")), 2)


class AnclasTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.con = ingesta.conectar(Path(self.tmp.name) / "t.db")
        self.addCleanup(self.con.close)
        self.anclas = Path(self.tmp.name).resolve() / "anclas"
        for i in range(3):
            ingesta.registrar(self.con, "prueba", i=i)
        sin_ots = patch("ingesta.comando_ots", return_value=None)
        sin_ots.start()
        self.addCleanup(sin_ots.stop)

    def reescribir(self, sql):
        self.con.execute("DROP TRIGGER IF EXISTS eventos_sin_delete")
        self.con.execute("DROP TRIGGER IF EXISTS eventos_sin_update")
        self.con.execute(sql)

    def test_ancla_local_y_verificacion(self):
        ruta = ingesta.anclar(self.con)
        self.assertEqual(ruta.resolve(), self.anclas / "ancla_000003.txt")
        self.assertEqual(ingesta.leer_ancla(ruta)[0], 3)
        self.assertEqual(ingesta.verificar(self.con), [])
        ultimo = self.con.execute("SELECT tipo, datos FROM eventos ORDER BY n DESC LIMIT 1").fetchone()
        self.assertEqual(ultimo[0], "ancla")
        self.assertIn('"sellado_ots": false', ultimo[1])
        # el mismo evento no se ancla dos veces (el último ahora es el 4, "ancla")
        (self.anclas / "ancla_000004.txt").write_text("ocupado")
        with self.assertRaises(ingesta.ConfigInvalida):
            ingesta.anclar(self.con)

    def test_detecta_truncamiento(self):
        ingesta.anclar(self.con)
        self.reescribir("DELETE FROM eventos WHERE n >= 3")
        self.assertEqual(ingesta.verificar(self.con)[0], "ancla_000003.txt: el evento 3 ya no existe "
                                                         "(bitácora truncada)")

    def test_detecta_reescritura_completa(self):
        ingesta.anclar(self.con)
        # reescribe toda la cadena con hashes recalculados: la cadena sola cuadra, el ancla no
        self.reescribir("DELETE FROM eventos")
        for i in range(3):
            ingesta.registrar(self.con, "prueba", i=i * 10)
        errores = ingesta.verificar(self.con)
        self.assertTrue(any("bitácora reescrita" in e for e in errores))
        self.assertTrue(all("cadena" not in e for e in errores))

    def test_detecta_ancla_borrada(self):
        ruta = ingesta.anclar(self.con)
        ruta.unlink()
        self.assertTrue(any("falta el archivo ancla_000003.txt" in e for e in ingesta.verificar(self.con)))

    def test_sello_ots(self):
        llamadas = []

        def ots(cmd, **kw):
            llamadas.append(cmd[1])
            if cmd[1] == "stamp":
                Path(cmd[2] + ".ots").write_bytes(b"ots")
            salida = "Pending confirmation in Bitcoin blockchain" if cmd[1] == "verify" else ""
            return SimpleNamespace(returncode=1 if cmd[1] == "verify" else 0, stdout="", stderr=salida)

        with patch("ingesta.comando_ots", return_value="ots"):
            ingesta.anclar(self.con, ejecutar=ots)
            estado = ingesta.estado_sellos(self.con, ejecutar=ots)
        self.assertEqual(llamadas, ["stamp", "upgrade", "verify"])
        self.assertIn("pendiente de confirmación", estado[0])
        self.assertIn('"sellado_ots": true', self.con.execute(
            "SELECT datos FROM eventos WHERE tipo = 'ancla'").fetchone()[0])

    def test_sin_ots_no_falla(self):
        ingesta.anclar(self.con)
        self.assertEqual(ingesta.estado_sellos(self.con), ["ancla_000003.txt: sin sello externo (solo local)"])


if __name__ == "__main__":
    unittest.main()
