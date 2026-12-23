# Migraciones controladas de Rielx

`core003_runner.py` es la única vía soportada para preparar una base SQLite
CORE-003. La operación es explícita según el estado de la ruta:

```python
from migrations.core003_runner import (
    create_core003_database,
    run_core003_migration,
)

# Una ruta inexistente: crea una base CORE-003 nueva.
create_core003_database(new_database_path)

# Una base heredada ya existente: valida y migra sin normalizar datos.
run_core003_migration(database_path)
```

Ambas funciones ejecutan exclusivamente recursos registrados y con huella
SHA-256. `create_core003_database` rechaza una ruta existente para no
sobrescribir una base; `run_core003_migration` rechaza una ruta inexistente y
solo acepta el esquema heredado compatible.

`PaymentStore` no crea ni migra tablas. Solo abre y valida una base ya
preparada; por eso una ruta nueva se debe crear primero mediante el runner.

`000_core003_initial.sql` y `001_core003.sql` son recursos internos del
runner, no scripts que se deban ejecutar desde el flujo normal de la
aplicación con `sqlite3`, `executescript` u otra herramienta genérica.

SQLite no puede impedir que un consumidor que controla su propia conexión
ejecute deliberadamente un archivo SQL. Por eso `001_core003.sql` conserva su
propia envoltura transaccional y activa claves foráneas: una ejecución externa
es atómica, pero sigue siendo no soportada y no reemplaza al runner.

El runner activa y comprueba las claves foráneas antes de validar o ejecutar
el recurso correspondiente. Para una base heredada primero valida sin cambiar
el journaling; después repite la validación bajo `BEGIN IMMEDIATE`, realiza
`foreign_key_check` y confirma solo si todas las sentencias terminan
correctamente.

WAL se activa únicamente después de un `COMMIT` exitoso, tanto al crear como
al migrar. Si esa configuración posterior falla, el runner lanza
`PostCommitWALConfigurationError`: CORE-003 ya quedó confirmada y no se
intenta revertirla. Al crear una base, el runner reserva la ruta de forma
exclusiva; ante un fallo anterior al intento de `COMMIT`, cierra SQLite y
elimina solo el archivo principal cuya identidad todavía coincide con la
reserva. No elimina archivos auxiliares (`-journal`, `-wal`, `-shm`) porque
no puede atribuirlos con seguridad a esa operación.

La huella SHA-256 detecta alteraciones aisladas del recurso; no es
autenticación independiente si el código del runner y la huella pueden
cambiarse juntos.
