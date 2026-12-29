# Configuración

Todas las variables están documentadas en [.env.example](../.env.example). El
script carga `.env` automáticamente; las variables exportadas en la
terminal tienen prioridad. `.env` está excluido de Git.

## Proveedor de modelo

```dotenv
LLM_PROVIDER=kimi
MOONSHOT_API_KEY=REEMPLAZA_CON_TU_CLAVE_REAL
KIMI_BASE_URL=https://api.moonshot.ai/v1
KIMI_MODEL=kimi-k3
KIMI_ESFUERZO=low
```

Kimi requiere conexión, una clave de su plataforma y saldo para el modelo
elegido. Si falla, no cambia automáticamente a otro servicio. Para volver
al modelo local: `LLM_PROVIDER=ollama`.

`KIMI_BASE_URL` y `OLLAMA_BASE_URL` deben usar `https://`; `http://` solo se
admite hacia `localhost`. Con otra URL el script se niega a correr.

`kimi-k3` siempre razona. `KIMI_ESFUERZO` regula cuánto: `low`
(predeterminado), `high` o `max`; por agente, `<AGENTE>_KIMI_ESFUERZO`. Como
el razonamiento cuenta dentro del límite de salida y se cobra, cada llamada
admite hasta 16 000 tokens y 10 minutos. El techo mensual reserva ese peor
caso antes de llamar, así que la corrida puede detenerse antes de gastar los
5 USD.

En los demás modelos de Kimi, como `kimi-k2.6`, `KIMI_THINKING` activa
(`enabled`) o desactiva (`disabled`) el
razonamiento. Esos tokens cuentan dentro de `max_tokens` y del costo, y
pueden agotar el límite antes de la respuesta. Se puede fijar por agente
con `<AGENTE>_KIMI_THINKING`. Cualquier otro valor detiene la ejecución.

## Modelo por agente

Los agentes `DIRECTOR`, `INVESTIGADOR`, `AUDITOR` y `EXTRACTOR` heredan
`LLM_PROVIDER` por defecto. Para separarlos:

```dotenv
DIRECTOR_LLM_PROVIDER=kimi
DIRECTOR_MODELO=kimi-k3
INVESTIGADOR_LLM_PROVIDER=ollama
INVESTIGADOR_MODELO=llama3.2:3b
```

La antigua variable `MODELO` ya no se usa.

## Costos y topes

- Cada agente que use Kimi necesita `<AGENTE>_PRECIO_ENTRADA_USD_M` y
  `<AGENTE>_PRECIO_SALIDA_USD_M` (USD por millón de tokens). Sin ellos, el
  script se niega a correr. Ollama cuesta cero.
- `contrapeso_m1.py` y `extractor.py` comparten un techo mensual de
  5 USD, registrado en `gastos.jsonl` por agente. El techo se comprueba
  antes de cada llamada al modelo con una estimación del peor caso; si una
  llamada pudiera superarlo, no se hace y la corrida se detiene. Las
  llamadas que fallan sin reportar tokens se registran con su peor caso,
  también los timeouts, que Kimi cobra. Solo se descuentan los rechazos
  anteriores a que el modelo trabaje: clave, permiso, modelo, cupo o formato
  inválidos, o conexión que nunca se abrió. Kimi no documenta si los cobra:
  se supone que no, así que compara de vez en cuando `gastos.jsonl` con tu
  consola. No distingue descuentos de caché ni otros cargos.
- `extractor.py` se detiene si falla la clave, el permiso, el modelo, el cupo
  o la conexión, o tras 3 errores seguidos del proveedor. Los posts
  restantes quedan pendientes, y los que fallaron pasan al final de la cola.
- La ingesta de X requiere `X_BEARER`, `X_PRECIO_POST_USD` y
  `X_PRECIO_USUARIO_USD`, con su propio tope `CONTRAPESO_TOPE_USD`
  (5 por defecto).

## Integración con frameworks

```python
from llm import langchain_llm   # LangChain / LangGraph
from llm import crewai_llm      # CrewAI: Agent(..., llm=crewai_llm())
```

Ambas usan la misma configuración y limitan la salida por llamada, pero no
revisan el techo mensual ni registran el gasto. Las herramientas y la salida
estructurada dependen del modelo; pruébalas en cada flujo.
Documentación: [Ollama](https://docs.ollama.com/api/openai-compatibility),
[Kimi API](https://platform.kimi.ai/docs/overview).
