# Agentes

## Crew de análisis (`contrapeso_m1.py`)

Tres agentes de CrewAI revisan una ficha y buscan razones por las que la
tesis podría fallar.

| Agente | Rol | Herramientas | Delega |
|---|---|---|---|
| **Director de Análisis** | Coordina la revisión y entrega el análisis estructurado. No investiga y nunca recomienda comprar ni vender. | Ninguna | Sí, al investigador |
| **Investigador de contraargumentos** | Busca hasta 5 contraargumentos verificables; cada uno cita el archivo exacto de donde sale. | `leer_fuente_permitida` (solo la lista blanca de `fuentes/`) | No |
| **Auditor de análisis** | Lee las fuentes citadas y aprueba o rechaza el análisis (hasta `MAX_RECHAZOS` veces). | `leer_fuente_permitida` | No |

En términos generales, cumplen los roles de orquestador, ejecutor y auditor:

| Rol general | Agente | En la Milpa |
|---|---|---|
| Orquestador | Director | Maíz |
| Ejecutor | Investigador | Frijol |
| Auditor | Auditor | Calabaza |

«Ejecutor» es quien investiga: ningún agente compra, vende ni se conecta a un
exchange.

El auditor no forma parte del crew: actúa como *guardrail* de la tarea, así
que el director no puede delegarle trabajo ni saltárselo. El crew corre en
orden (director → investigador). Después del auditor se aplican una
validación en código (`validar()`) y tu confirmación (s/n) antes de escribir
nada en la ficha.

Cada agente puede usar su propio modelo (ver
[Modelo por agente](configuracion.md#modelo-por-agente)). Comparten los límites `MAX_ITER`,
`MAX_SEGUNDOS`, `MAX_RPM`, `MAX_TOKENS` y el techo mensual de gasto.

## Extractor (`extractor.py`)

No usa CrewAI ni los roles anteriores: hace una llamada al modelo por post, y
otra si la respuesta no pasa la validación. No tiene un agente auditor; quien
revisa la respuesta es el código. Con Ollama la temperatura es 0; Kimi la tiene fija.
Lee los posts de `tweets_crudos` y extrae predicciones verificables, que se
validan con Pydantic y reglas explícitas: el post debe mencionar el activo,
la cita debe incluir el precio objetivo, no se aceptan stops, entradas,
condicionales ni opiniones sobre un precio como predicciones, y el plazo no puede
pasar de 365 días ni contradecir el año que diga el post. Después genera los `fuentes/x-*.md` que usa el investigador.

`ingesta.py`, `resultados.py` y `bitacora.py` no usan ningún modelo.
