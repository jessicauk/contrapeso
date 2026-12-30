# Pendientes para versiones futuras

## Migrar la base de SQLite a Postgres

**Decisión (2026-12-30):** por ahora se queda en SQLite. La base es pequeña
y el proyecto corre como scripts locales.

**Cuándo retomarlo:** si Contrapeso corre en un servidor, si varios procesos
o personas escriben a la vez, o si se quiere un panel web que consulte la base.

**Qué cambiar** (el SQL está en `ingesta.py`, `extractor.py` y `resultados.py`):

- Conexión con `psycopg` (en `requirements.txt`, con versión mínima) y una
  variable nueva, documentada en `.env.example` y el README; parámetros `%s`
  en vez de `?`.
- Ids de posts en `BIGINT` y precios en `DOUBLE PRECISION`.
- Equivalentes de `AUTOINCREMENT`, `INSERT OR IGNORE`, `json_extract`,
  `RAISE(ABORT, ...)` y `PRAGMA database_list` (hoy ubica `anclas/`).
- Excepciones de `sqlite3`, pruebas con bases temporales y documentación.

**Qué cuidar:**

- `datos`, `crudo`, `detalle` y `referencia` siguen siendo `TEXT`: `JSONB`
  reordena las claves y rompería las huellas. Conservar también ids, tipos y orden de columnas.
- Triggers contra `UPDATE`, `DELETE` y también `TRUNCATE`, que no activa los
  de `DELETE`. El script usa un rol con solo `SELECT` e `INSERT` en las tablas
  inmutables. El esquema lo crea aparte otro rol, dueño de las tablas; hoy lo
  crea cada `conectar()`.
- `registrar()` necesita un bloqueo si hay escrituras simultáneas.
- Copiar las filas tal cual, abriendo `ingesta.db` en solo lectura y sin
  recalcular hashes. Después, ajustar la secuencia de ids de `predicciones` al
  id máximo, correr `python resultados.py --verificar` (cubre todas las tablas)
  en ambas bases y comparar conteos y último hash. `ingesta.db` se conserva
  intacta.
