"""Validación y ejecución atómica de la migración CORE-003."""

from __future__ import annotations

import json
import hashlib
import os
import sqlite3
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable


@dataclass(frozen=True)
class RegisteredMigration:
    """Migración inmutable que el runner está autorizado a ejecutar."""

    version: int
    name: str
    path: Path
    sha256: str


# El hash se actualiza junto al SQL en una revisión explícita. El runner nunca
# recibe SQL ni rutas de migración desde sus llamadores.
_CORE003_MIGRATION = RegisteredMigration(
    version=1,
    name="CORE-003",
    path=Path(__file__).with_name("001_core003.sql"),
    sha256="b8fa84bde30bdc51db3b5d39e2afd9012d5369d23b4957e2be1e0844e9527bf6",
)
_CORE003_INITIAL_SCHEMA = RegisteredMigration(
    version=1,
    name="CORE-003 initial",
    path=Path(__file__).with_name("000_core003_initial.sql"),
    sha256="e69c6bd48117b8c65dd1bd8f31af309db65ea4b3d4112d28920b7dd85bca5603",
)
_REGISTERED_MIGRATIONS = {_CORE003_MIGRATION.version: _CORE003_MIGRATION}
_LEGACY_DELIVERY_COLUMNS = frozenset(
    {
        "tx_hash",
        "request_id",
        "resource_id",
        "status",
        "response_json",
        "created_at",
        "delivered_at",
    }
)
_LEGACY_PAYMENT_COLUMNS = frozenset({"tx_hash"})
_CORE003_OBJECT_NAMES = frozenset(
    {
        "payment_deliveries_new",
        "payment_delivery_events",
        "idx_delivery_events_tx_hash",
        "payment_deliveries_fencing_monotonic",
        "payment_deliveries_status_transition_guard",
        "payment_deliveries_audit_insert",
        "payment_deliveries_audit_update",
        "payment_delivery_events_no_update",
        "payment_delivery_events_no_delete",
        "schema_migrations",
    }
)


@dataclass(frozen=True)
class CompatibilityIssue:
    """Una fila o forma de esquema que CORE-003 no puede migrar sin pérdida."""

    code: str
    message: str
    row_identifier: str | None = None

    def __str__(self) -> str:
        location = (
            f" [fila={self.row_identifier}]" if self.row_identifier else ""
        )
        return f"{self.code}{location}: {self.message}"


class LegacyDatabaseCompatibilityError(RuntimeError):
    """La base heredada debe repararse manualmente antes de migrar."""

    def __init__(self, issues: Iterable[CompatibilityIssue]):
        self.issues = tuple(issues)
        details = "\n".join(f"- {issue}" for issue in self.issues)
        super().__init__(
            "La base heredada no es compatible con CORE-003; no se aplicó "
            f"ningún DDL.\n{details}"
        )


class ForeignKeyCheckError(RuntimeError):
    """SQLite encontró claves foráneas inválidas antes del commit."""

    def __init__(self, violations: Iterable[tuple[Any, ...]]):
        self.violations = tuple(violations)
        details = ", ".join(
            "(" + ", ".join(str(value) for value in violation) + ")"
            for violation in self.violations
        )
        super().__init__(
            "foreign_key_check falló antes del commit: " + details
        )


class PostCommitWALConfigurationError(RuntimeError):
    """CORE-003 se confirmó, pero no se pudo activar WAL después."""

    def __init__(self, operation: str):
        super().__init__(
            "CORE-003 ya se confirmó durante "
            f"{operation}, pero no se pudo activar WAL después del COMMIT; "
            "la base no fue revertida."
        )


def _table_columns(connection: sqlite3.Connection, table_name: str) -> set[str]:
    return {
        row[1]
        for row in connection.execute(f"PRAGMA table_info({table_name})")
    }


def _table_exists(connection: sqlite3.Connection, table_name: str) -> bool:
    return connection.execute(
        """
        SELECT 1
        FROM sqlite_master
        WHERE type = 'table' AND name = ?
        """,
        (table_name,),
    ).fetchone() is not None


def _row_identifier(row: tuple[Any, ...]) -> str:
    return f"tx_hash={row[0]!r}"


def _is_valid_json(value: Any) -> bool:
    if not isinstance(value, str):
        return False

    def reject_constant(constant: str) -> None:
        raise ValueError(f"Constante JSON no estándar: {constant}")

    try:
        json.loads(value, parse_constant=reject_constant)
    except (TypeError, ValueError, json.JSONDecodeError):
        return False
    return True


def _is_nonempty_text(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip())


def validate_legacy_database(
    connection: sqlite3.Connection,
) -> tuple[CompatibilityIssue, ...]:
    """Lee la base heredada y devuelve incompatibilidades sin cambiarla.

    La validación cubre la forma de esquema que necesita la migración y cada
    restricción semántica introducida por CORE-003. No realiza DDL ni DML.
    """

    issues: list[CompatibilityIssue] = []
    try:
        connection.execute("SELECT json_valid('{}')").fetchone()
    except sqlite3.OperationalError:
        issues.append(
            CompatibilityIssue(
                "SQLITE_JSON_UNAVAILABLE",
                "La biblioteca SQLite no ofrece json_valid(), requerida por "
                "la restricción CORE-003.",
            )
        )

    user_version = connection.execute("PRAGMA user_version").fetchone()[0]
    if user_version != 0:
        issues.append(
            CompatibilityIssue(
                "UNEXPECTED_USER_VERSION",
                "La migración heredada requiere user_version = 0; "
                f"se encontró {user_version}.",
            )
        )

    existing_core003_objects = connection.execute(
        """
        SELECT type, name
        FROM sqlite_master
        WHERE name IN ({placeholders})
        ORDER BY type, name
        """.format(
            placeholders=", ".join("?" for _ in _CORE003_OBJECT_NAMES)
        ),
        tuple(_CORE003_OBJECT_NAMES),
    ).fetchall()
    for object_type, object_name in existing_core003_objects:
        issues.append(
            CompatibilityIssue(
                "CORE003_OBJECT_ALREADY_EXISTS",
                f"Ya existe {object_type} {object_name!r}; la base no es un "
                "origen heredado limpio para CORE-003.",
            )
        )

    if issues:
        return tuple(issues)

    missing_tables = [
        table_name
        for table_name in ("consumed_payments", "payment_deliveries")
        if not _table_exists(connection, table_name)
    ]
    for table_name in missing_tables:
        issues.append(
            CompatibilityIssue(
                "REQUIRED_TABLE_MISSING",
                f"Falta la tabla heredada requerida {table_name!r}.",
            )
        )
    if missing_tables:
        return tuple(issues)

    delivery_columns = _table_columns(connection, "payment_deliveries")
    payment_columns = _table_columns(connection, "consumed_payments")
    for column in sorted(_LEGACY_DELIVERY_COLUMNS - delivery_columns):
        issues.append(
            CompatibilityIssue(
                "DELIVERY_COLUMN_MISSING",
                f"Falta la columna payment_deliveries.{column} requerida "
                "por la migración.",
            )
        )
    for column in sorted(_LEGACY_PAYMENT_COLUMNS - payment_columns):
        issues.append(
            CompatibilityIssue(
                "PAYMENT_COLUMN_MISSING",
                f"Falta la columna consumed_payments.{column} requerida "
                "por la migración.",
            )
        )
    if issues:
        return tuple(issues)

    rows = connection.execute(
        """
        SELECT tx_hash, request_id, resource_id, status,
               response_json, created_at, delivered_at
        FROM payment_deliveries
        ORDER BY tx_hash
        """
    ).fetchall()
    consumed_hashes = {
        row[0]
        for row in connection.execute("SELECT tx_hash FROM consumed_payments")
    }
    seen_hashes: dict[Any, str] = {}
    seen_request_ids: dict[Any, str] = {}

    for row in rows:
        (
            tx_hash,
            request_id,
            resource_id,
            status,
            response_json,
            created_at,
            delivered_at,
        ) = row
        identifier = _row_identifier(row)

        if not _is_nonempty_text(tx_hash):
            issues.append(
                CompatibilityIssue(
                    "DELIVERY_TX_HASH_INVALID",
                    "tx_hash debe ser texto no vacío para la clave primaria "
                    "de CORE-003.",
                    identifier,
                )
            )
        elif tx_hash in seen_hashes:
            issues.append(
                CompatibilityIssue(
                    "DUPLICATE_DELIVERY_TX_HASH",
                    "tx_hash no es único; también aparece en "
                    f"{seen_hashes[tx_hash]}.",
                    identifier,
                )
            )
        else:
            seen_hashes[tx_hash] = identifier

        if not _is_nonempty_text(request_id):
            issues.append(
                CompatibilityIssue(
                    "DELIVERY_REQUEST_ID_INVALID",
                    "request_id debe ser texto no vacío y NOT NULL.",
                    identifier,
                )
            )
        elif request_id in seen_request_ids:
            issues.append(
                CompatibilityIssue(
                    "DUPLICATE_DELIVERY_REQUEST_ID",
                    "request_id no es único; también aparece en "
                    f"{seen_request_ids[request_id]}.",
                    identifier,
                )
            )
        else:
            seen_request_ids[request_id] = identifier

        if not _is_nonempty_text(resource_id):
            issues.append(
                CompatibilityIssue(
                    "DELIVERY_RESOURCE_ID_INVALID",
                    "resource_id debe ser texto no vacío y NOT NULL.",
                    identifier,
                )
            )

        if created_at is None:
            issues.append(
                CompatibilityIssue(
                    "CREATED_AT_NULL",
                    "created_at es NULL y CORE-003 exige texto no vacío.",
                    identifier,
                )
            )
        elif not _is_nonempty_text(created_at):
            issues.append(
                CompatibilityIssue(
                    "CREATED_AT_TYPE_INVALID",
                    "created_at debe ser texto no vacío; CORE-003 no acepta "
                    "BLOB ni valores numéricos.",
                    identifier,
                )
            )

        if delivered_at is not None and not _is_nonempty_text(delivered_at):
            issues.append(
                CompatibilityIssue(
                    "DELIVERED_AT_INVALID",
                    "delivered_at debe ser NULL o texto no vacío; "
                    "CORE-003 no acepta BLOB ni valores numéricos.",
                    identifier,
                )
            )

        if tx_hash not in consumed_hashes:
            issues.append(
                CompatibilityIssue(
                    "ORPHAN_DELIVERY",
                    "La entrega no tiene un consumed_payments correspondiente.",
                    identifier,
                )
            )

        if not isinstance(status, str):
            issues.append(
                CompatibilityIssue(
                    "DELIVERY_STATUS_TYPE_INVALID",
                    "status debe almacenarse como texto.",
                    identifier,
                )
            )

        if status == "PENDING":
            if response_json is not None:
                issues.append(
                    CompatibilityIssue(
                        "PENDING_RESPONSE_JSON_PRESENT",
                        "PENDING debe tener response_json en NULL.",
                        identifier,
                    )
                )
            if delivered_at is not None:
                issues.append(
                    CompatibilityIssue(
                        "PENDING_DELIVERED_AT_PRESENT",
                        "PENDING debe tener delivered_at en NULL.",
                        identifier,
                    )
                )
        elif status == "DELIVERED":
            if response_json is None:
                issues.append(
                    CompatibilityIssue(
                        "DELIVERED_RESPONSE_JSON_MISSING",
                        "DELIVERED requiere response_json no nulo y JSON válido.",
                        identifier,
                    )
                )
            if delivered_at is None:
                issues.append(
                    CompatibilityIssue(
                        "DELIVERED_AT_MISSING",
                        "DELIVERED requiere delivered_at no vacío.",
                        identifier,
                    )
                )
        else:
            issues.append(
                CompatibilityIssue(
                    "UNSUPPORTED_LEGACY_STATUS",
                    "La migración heredada solo admite PENDING o DELIVERED; "
                    f"recibió {status!r}.",
                    identifier,
                )
            )

        if response_json is not None and not isinstance(response_json, str):
            issues.append(
                CompatibilityIssue(
                    "RESPONSE_JSON_TYPE_INVALID",
                    "response_json debe ser NULL o texto JSON.",
                    identifier,
                )
            )
        elif response_json is not None and not _is_valid_json(response_json):
            issues.append(
                CompatibilityIssue(
                    "INVALID_RESPONSE_JSON",
                    "response_json no contiene JSON válido estricto.",
                    identifier,
                )
            )

    return tuple(issues)


def _read_registered_resource(resource: RegisteredMigration) -> str:
    """Devuelve un recurso registrado solo si conserva su huella aprobada."""

    script = resource.path.read_text(encoding="utf-8-sig")
    actual_hash = hashlib.sha256(script.encode("utf-8")).hexdigest()
    if actual_hash != resource.sha256:
        raise RuntimeError(
            f"El recurso registrado {resource.name} no coincide con su "
            "huella aprobada; se rechazó antes de abrir una transacción."
        )
    return script


def _read_registered_migration(version: int) -> str:
    """Devuelve únicamente el contenido exacto de una migración registrada."""

    return _read_registered_resource(_REGISTERED_MIGRATIONS[version])


def _iter_sql_statements(script: str) -> Iterable[str]:
    """Separa sentencias del recurso registrado sin hacer commits implícitos."""

    statement = ""
    for line in script.splitlines():
        statement += line + "\n"
        if sqlite3.complete_statement(statement):
            if statement.strip():
                yield statement
            statement = ""

    if statement.strip():
        raise sqlite3.OperationalError(
            "El script de migración contiene una sentencia SQL incompleta."
        )


def _execute_migration_statement(
    connection: sqlite3.Connection,
    statement: str,
) -> None:
    """Punto único de ejecución de una sentencia del recurso registrado."""

    connection.execute(statement)


def _control_statement_text(statement: str) -> str:
    """Normaliza únicamente los comentarios de la envoltura registrada."""

    return "\n".join(
        line for line in statement.splitlines()
        if not line.lstrip().startswith("--")
    ).strip().upper()


def _execute_registered_migration(
    connection: sqlite3.Connection,
    script: str,
) -> None:
    statements = tuple(_iter_sql_statements(script))
    if (
        len(statements) < 4
        or _control_statement_text(statements[0]) != "PRAGMA FOREIGN_KEYS = ON;"
        or _control_statement_text(statements[1]) != "BEGIN IMMEDIATE;"
        or _control_statement_text(statements[-1]) != "COMMIT;"
    ):
        raise RuntimeError(
            "La migración registrada no conserva su envoltura transaccional "
            "externa esperada."
        )

    # La envoltura protege ejecuciones externas. El runner ya activó claves
    # foráneas y abrió su propia transacción, así que ejecuta solo el cuerpo.
    for statement in statements[2:-1]:
        _execute_migration_statement(connection, statement)


def _enable_wal_after_commit(connection: sqlite3.Connection, operation: str) -> None:
    """Activa WAL solo cuando la creación o migración ya se confirmó."""

    try:
        result = connection.execute("PRAGMA journal_mode = WAL").fetchone()
    except sqlite3.Error as error:
        raise PostCommitWALConfigurationError(operation) from error

    if not result or str(result[0]).lower() != "wal":
        raise PostCommitWALConfigurationError(operation)


def _reserve_new_database_path(database: Path) -> tuple[int, os.stat_result]:
    """Reserva una ruta nueva sin seguir ni reemplazar una existente."""

    try:
        descriptor = os.open(
            database,
            os.O_CREAT | os.O_EXCL | os.O_RDWR,
            0o600,
        )
    except FileExistsError as error:
        raise FileExistsError(
            "La creación CORE-003 requiere una ruta de base inexistente."
        ) from error

    return descriptor, os.fstat(descriptor)


def _reserved_database_path_matches(
    database: Path,
    reservation: os.stat_result,
) -> bool:
    """Comprueba que la ruta sigue designando el archivo reservado."""

    try:
        current = os.lstat(database)
    except FileNotFoundError:
        return False

    return os.path.samestat(reservation, current) and current.st_nlink == 1


def _remove_reserved_database_if_owned(
    database: Path,
    reservation: os.stat_result,
) -> None:
    """Borra solo la ruta que sigue siendo el archivo reservado por el runner."""

    if _reserved_database_path_matches(database, reservation):
        os.unlink(database)


def run_core003_migration(
    database_path: str | Path,
) -> None:
    """Valida y aplica la migración CORE-003 registrada de forma atómica.

    La política es conservadora: cualquier incompatibilidad se informa antes
    de DDL. Nunca normaliza ni elimina datos. No se admiten SQL, rutas ni
    versiones suministradas por quien invoca el runner.
    """

    database = Path(database_path)
    if not database.is_file():
        raise FileNotFoundError(
            "La base heredada debe existir antes de ejecutar CORE-003."
        )

    script = _read_registered_migration(_CORE003_MIGRATION.version)
    connection = sqlite3.connect(database, isolation_level=None)
    try:
        connection.execute("PRAGMA foreign_keys = ON")
        if connection.execute("PRAGMA foreign_keys").fetchone()[0] != 1:
            raise RuntimeError("No se pudo activar PRAGMA foreign_keys.")

        # Diagnóstico rápido sin modificar la base. Se repite bajo bloqueo
        # antes de cualquier DDL para cerrar la ventana de concurrencia.
        issues = validate_legacy_database(connection)
        if issues:
            raise LegacyDatabaseCompatibilityError(issues)

        connection.execute("BEGIN IMMEDIATE")
        try:
            locked_issues = validate_legacy_database(connection)
            if locked_issues:
                raise LegacyDatabaseCompatibilityError(locked_issues)

            _execute_registered_migration(connection, script)
            violations = connection.execute("PRAGMA foreign_key_check").fetchall()
            if violations:
                raise ForeignKeyCheckError(violations)
            connection.commit()
        except BaseException:
            connection.rollback()
            raise
        _enable_wal_after_commit(connection, "la migración heredada")
    finally:
        connection.close()


def create_core003_database(
    database_path: str | Path,
) -> None:
    """Crea una base SQLite nueva y certificada con el recurso CORE-003.

    Esta operación es deliberadamente explícita: una ruta existente nunca se
    sobrescribe ni se considera una base heredada. Use
    :func:`run_core003_migration` para bases existentes con el esquema previo.
    """

    database = Path(database_path)
    script = _read_registered_resource(_CORE003_INITIAL_SCHEMA)
    descriptor, reservation = _reserve_new_database_path(database)
    connection: sqlite3.Connection | None = None
    commit_started = False
    try:
        connection = sqlite3.connect(database, isolation_level=None)
        if not _reserved_database_path_matches(database, reservation):
            raise RuntimeError(
                "La ruta de la base cambió durante su creación exclusiva."
            )

        connection.execute("PRAGMA foreign_keys = ON")
        if connection.execute("PRAGMA foreign_keys").fetchone()[0] != 1:
            raise RuntimeError("No se pudo activar PRAGMA foreign_keys.")

        connection.execute("BEGIN IMMEDIATE")
        try:
            _execute_registered_migration(connection, script)
            violations = connection.execute("PRAGMA foreign_key_check").fetchall()
            if violations:
                raise ForeignKeyCheckError(violations)
            if not _reserved_database_path_matches(database, reservation):
                raise RuntimeError(
                    "La ruta de la base cambió antes de confirmar su creación."
                )
            commit_started = True
            connection.commit()
        except BaseException:
            if connection.in_transaction:
                connection.rollback()
            raise
        _enable_wal_after_commit(connection, "la creación de la base")
    except BaseException:
        if connection is not None:
            connection.close()
            connection = None
        if not commit_started:
            os.close(descriptor)
            descriptor = None
            _remove_reserved_database_if_owned(database, reservation)
        raise
    else:
        connection.close()
    finally:
        if descriptor is not None:
            os.close(descriptor)
