# Contrapeso

Diario de decisiones calibrado para cripto. Registras una decisión con su
tesis y una predicción verificable, tres agentes buscan contraargumentos y
el código comprueba después, con precios reales, si se cumplió. También
ingiere posts de cuentas de X, extrae sus predicciones y lleva el historial
de aciertos de cada cuenta.

Los límites y garantías viven en el código, no en los prompts (marco ASILO:
Aislamiento, Supervisión, Iteración, Límites, Observabilidad).

## Flujo

```
bitacora.py nueva ──► fichas/<id>.json ──► contrapeso_m1.py <id> ──► análisis (guardar s/n)
                                                  ▲
cuentas.yaml ─► ingesta.py ─► ingesta.db ─► extractor.py ─► fuentes/x-*.md
                                   │
                                   └──► resultados.py (precios de Binance) ──► aciertos
```

| Script | Qué hace | Costo |
|---|---|---|
| `bitacora.py` | Crea y muestra tus fichas de decisión | — |
| `contrapeso_m1.py` | Director, investigador y auditor analizan una ficha | LLM |
| `ingesta.py` | Trae posts de X a una base inmutable | API de X |
| `extractor.py` | Extrae predicciones verificables de los posts | LLM |
| `resultados.py` | Resuelve predicciones vencidas con precios de Binance | Gratis |
| `llm.py` | Configuración compartida del modelo (Ollama o Kimi) | — |
| `texto.py` | Delimita el texto ajeno antes de mostrarlo a un modelo | — |

LLM es gratis con Ollama y de pago con Kimi. Los topes están en
[Costos y topes](#costos-y-topes).

## Documentación

- [Agentes](docs/agentes.md): el crew de análisis (director, investigador
  y auditor) y el extractor de predicciones.
- [Configuración](docs/configuracion.md): proveedor de modelo, modelo por
  agente, costos y topes, e integración con frameworks.
- [Archivos generados](docs/archivos.md): qué escribe cada script y qué
  queda fuera de Git.
- [Pendientes](docs/pendientes.md): cambios previstos para versiones futuras.

## Instalación

Requiere Python 3.11 o superior.

```sh
python3.11 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env
cp cuentas.example.yaml cuentas.yaml
```

Ollama es el proveedor predeterminado, con el modelo local `llama3.2:3b`;
no hace falta ninguna clave. Ollama debe estar abierto (la aplicación o
`ollama serve` en otra terminal). En un equipo nuevo:
`ollama pull llama3.2:3b`.

Prueba la conexión:

```sh
python llm.py "Hola, responde en español"
```

Con Kimi, indica el agente cuyo modelo y precios quieres usar; la llamada
cuenta contra el techo mensual:
`python llm.py --agente EXTRACTOR "Hola"`.

## Uso

### 1. Registrar una decisión

```sh
python bitacora.py nueva     # preguntas guiadas
python bitacora.py listar
python bitacora.py ver ID
```

Cada ficha incluye token, acción (`comprar`, `vender`, `mantener`,
`no_comprar`), estado de ánimo, tesis, señales de invalidación y una
predicción de tipo `precio_mayor`, `precio_menor` o `supera_a`, con
probabilidad (0.01–0.99) y fecha de resolución. Se guarda en `fichas/`.

### 2. Analizar la ficha con los agentes

```sh
python contrapeso_m1.py 2026-09-29-NEAR
```

Tres roles de la Milpa: el director (Maíz) delega, el investigador
(Frijol) busca contraargumentos solo en `fuentes/` y el auditor (Calabaza)
revisa el análisis. Si el auditor lo rechaza, el director vuelve a delegar
con sus motivos, hasta `MAX_RECHAZOS` veces. Nada se guarda sin tu
confirmación (s/n).

Los modelos elegidos deben admitir herramientas y la salida estructurada
que se usa.

### 3. Fuentes permitidas

El investigador solo puede leer archivos `.md` de `fuentes/` (lista
blanca). Puedes agregar archivos a mano; anota al inicio de dónde salió el
texto y la fecha, y no uses el prefijo `x-`. Los archivos `x-*.md` los
genera `extractor.py` y se sobrescriben. Más detalles en
[fuentes/LEEME.md](fuentes/LEEME.md).

### 4. Ingerir posts de X

Las cuentas se definen en `cuentas.yaml`, que no se sube a Git; la muestra es
[cuentas.example.yaml](cuentas.example.yaml). Cada una lleva una
`razon` que explique por qué es una fuente confiable.

```sh
python ingesta.py                  # posts nuevos de todas las cuentas
python ingesta.py --cuenta NOMBRE  # solo una cuenta
python ingesta.py --gasto          # gasto del mes contra el tope (no llama a X)
python ingesta.py --verificar      # revisa la cadena de hashes y las anclas
python ingesta.py --anclar         # sella el último hash con OpenTimestamps
```

Cada corrida trae como máximo 20 posts por cuenta. Una cuenta nueva solo trae
los más recientes, nunca el historial completo. No se piden retuits; las
respuestas sí, porque hay autores que continúan su análisis en ellas.

#### Integridad de la base

`ingesta.db` no admite cambios: unos triggers de SQLite abortan cualquier
`UPDATE` o `DELETE` sobre los posts y la bitácora. Cada evento queda
encadenado por SHA-256. Como la cadena por sí sola no detecta que se
reescriba completa, `--anclar` guarda el último hash en `anclas/` y, con
`opentimestamps-client`, lo sella en Bitcoin.

`--verificar`, en los tres scripts, también avisa de filas sin su evento en
la bitácora, por una interrupción o porque se insertaron a mano. La cadena no
las protege. El aviso no cambia el código de salida ni repara nada.

#### Si una cuenta no coincide con la bitácora

El identificador de X de cada cuenta también queda en la bitácora. Si la
tabla `cuentas` no coincide con ella, o X da otro identificador para el mismo
nombre, esa cuenta no se ingiere. Las cuentas antiguas se comprueban con el
autor de sus posts; si no tienen ninguno, se buscan otra vez en X (cuesta una
búsqueda de usuario). En ellas hay un límite: si alguien borró a mano su
identificador, no hay con qué compararlo y se acepta el que dé X.

- **X da otro identificador:** no se repite la búsqueda hasta que retires la
  cuenta de `cuentas.yaml`, corras la ingesta y la agregues de nuevo
  (`cuentas.yaml` necesita al menos otra cuenta). Solo se acepta si X vuelve a
  dar el esperado; si el nombre pasó a otra persona, déjala retirada. Si el
  esperado salió de la tabla y era ese el alterado, vuelve a una copia de la
  base anterior al conflicto.
- **La tabla fue alterada:** `--verificar` muestra qué dice la tabla y qué
  anotó la bitácora. El script no lo repara: vuelve a una copia íntegra de
  `ingesta.db`. Mientras tanto, las demás cuentas se ingieren, pero cada
  corrida termina con código 1.

Antes de volver a una copia, conserva el archivo alterado. Lo posterior a la
copia se pierde, y `--verificar` lo marcará como bitácora truncada si hay un
ancla más reciente. El gasto en X de ese periodo también deja de contar para
el tope: descuéntalo tú de `CONTRAPESO_TOPE_USD`.

### 5. Extraer predicciones

```sh
python extractor.py              # procesa los posts pendientes y escribe fuentes/x-*.md
python extractor.py --fuentes    # solo regenera fuentes/x-*.md (sin LLM)
python extractor.py --listar     # predicciones extraídas
python extractor.py --marcados   # posts que el modelo marcó como instrucciones a una IA
python extractor.py --verificar  # integridad de la cadena, las extracciones y las predicciones
```

Cada corrida procesa hasta 50 posts; si quedan pendientes, vuelve a correrlo.
Si el post no da un plazo, se asignan 30 días; si es vago, como «the next
months», 90.

#### Qué se acepta como predicción

El modelo propone y el código decide. La cita debe ser literal e incluir el
precio objetivo, y el activo debe aparecer en el post. Estos son los motivos
de rechazo más comunes:

| Motivo | Qué descarta | Ejemplo |
|---|---|---|
| `NIVEL_OPERATIVO` | Stops y entradas | «stop loss at 58k» |
| `CONDICIONAL` | Lo que depende de que antes pase otra cosa | «Lose it and 1,445 is next» |
| `VALORACION` | Opiniones sobre un precio | «above $45k is acceptable» |
| `PLAZO_NO_COINCIDE` | Plazos que contradicen el post o vencen a más de 365 días | «above $200,000 in 2029» |
| `CITA_NO_LITERAL` | Citas que no están en el post | — |

Si el post da un año, un trimestre o un mes, la predicción debe vencer dentro
de él; con «before March 2027», antes de que empiece. Un año solo («in 2027»)
cuenta hasta el 31 de diciembre.

Si algo falla, el modelo tiene un segundo intento. Si vuelve a fallar, no se
guarda ninguna predicción de ese post. Estas reglas reconocen frases comunes
en español e inglés, no todas las formas de decirlo: conviene revisar
`--listar` de vez en cuando.

#### Posts que intentan dar órdenes a una IA

Los posts con frases conocidas para eso se aíslan antes de llegar al modelo y
tampoco se escriben en `fuentes/`. Es un filtro parcial: solo reconoce frases
en español e inglés, y no detecta letras imitadas con otros alfabetos.

#### Cambiar las reglas

Si cambias el prompt o las reglas, sube `VERSION` en `extractor.py` para
volver a extraer todos los posts; con Kimi, se vuelven a pagar. Las filas
anteriores se conservan, pero el historial de aciertos solo cuenta la versión
vigente y queda incompleto hasta terminar la re-extracción.

### 6. Resolver resultados

```sh
python resultados.py              # resuelve las predicciones vencidas de ingesta.db
python resultados.py --historial  # aciertos por cuenta
python resultados.py --fichas     # resuelve tus fichas vencidas (pide confirmación)
python resultados.py --verificar  # integridad de predicciones y resultados
```

Usa velas diarias UTC de `TOKENUSDT` desde la API pública de Binance (sin
clave). Solo resuelve cuando el día de resolución ya cerró en UTC. Se
registra si se cumplió al cierre, si el precio tocó el objetivo y si la
predicción era trivial (ya se cumplía el día del post); las triviales no
cuentan como acierto. Si falta un precio, la predicción queda pendiente y
se reintenta en la siguiente corrida.

## Costos y topes

| Gasto | Tope mensual | Dónde se registra |
|---|---|---|
| API de X (`ingesta.py`) | `CONTRAPESO_TOPE_USD`, 5 USD por defecto | `ingesta.db`; se consulta con `python ingesta.py --gasto` |
| Modelo (`contrapeso_m1.py` y `extractor.py`) | 5 USD entre los dos | `gastos.jsonl` |

El tope se revisa antes de cada llamada con el peor caso. Si interrumpes el
extractor a mitad de una llamada, esa llamada se anota con su peor caso,
aunque el proveedor cobre menos. Más detalles en
[Configuración](docs/configuracion.md#costos-y-topes).

## Pruebas

```sh
PYTHONPATH=. python -m unittest discover -s tests   # unitarias
python -m unittest discover -s e2e                  # de punta a punta
```

Las pruebas no llaman a X, Binance ni a ningún modelo. La de punta a punta
corre `ingesta.py`, `extractor.py` y `resultados.py` en una carpeta temporal
contra un servidor falso local; no cubre `contrapeso_m1.py`.

## CI/CD

Cada PR y cada cambio en `main` pasan por GitHub Actions:

| Workflow | Qué revisa |
|---|---|
| `ci.yml` | Linter (ruff), pruebas unitarias en Python 3.11 y 3.13, y prueba de punta a punta |
| `seguridad.yml` | Código (bandit y CodeQL), workflows (zizmor), dependencias (pip-audit), secretos (gitleaks) y archivos privados en Git; también corre cada lunes |
| `publicar.yml` | Con una etiqueta `v*` de `main`, repite todo lo anterior y publica la versión en GitHub Releases |

CodeQL publica sus hallazgos en la pestaña Security, pero por sí solo no
bloquea un PR ni una versión.

Las vulnerabilidades sin corrección disponible se aceptan una por una, con su
motivo, en `.github/vulnerabilidades-aceptadas.txt`.

Para revisar antes de subir:

```sh
pip install -r requirements-dev.txt
ruff check .
bandit -q -ll ./*.py
```
