"""Persistencia segura de pagos y entregas de Rielx — CORE-003."""

import json
import re
import secrets
import sqlite3
from contextlib import closing
from functools import wraps
from pathlib import Path

from storage_contract import (
    StorageIntegrityError,
    StorageUnavailableError,
)


def _map_sqlite_errors(func):
    """Mapea excepciones de sqlite3 a errores del contrato de almacenamiento."""

    @wraps(func)
    def wrapper(*args, **kwargs):
        try:
            return func(*args, **kwargs)
        except sqlite3.IntegrityError as exc:
            raise StorageIntegrityError(str(exc)) from exc
        except sqlite3.Error as exc:
            raise StorageUnavailableError(str(exc)) from exc

    return wrapper


_CORE003_TABLE_COLUMNS = {
    "consumed_payments": (
        ("tx_hash", "TEXT", 0, 1),
        ("consumed_at", "TEXT", 1, 0),
    ),
    "payment_deliveries": (
        ("tx_hash", "TEXT", 0, 1),
        ("request_id", "TEXT", 1, 0),
        ("resource_id", "TEXT", 1, 0),
        ("status", "TEXT", 1, 0),
        ("response_json", "TEXT", 0, 0),
        ("created_at", "TEXT", 1, 0),
        ("delivered_at", "TEXT", 0, 0),
        ("lease_owner", "TEXT", 0, 0),
        ("lease_expires_at", "INTEGER", 0, 0),
        ("fencing_token", "INTEGER", 1, 0),
        ("attempt_count", "INTEGER", 1, 0),
        ("updated_at", "INTEGER", 1, 0),
    ),
    "payment_delivery_events": (
        ("event_id", "INTEGER", 0, 1),
        ("tx_hash", "TEXT", 1, 0),
        ("previous_status", "TEXT", 0, 0),
        ("new_status", "TEXT", 1, 0),
        ("event_type", "TEXT", 1, 0),
        ("worker_id", "TEXT", 0, 0),
        ("fencing_token", "INTEGER", 1, 0),
        ("previous_attempt_count", "INTEGER", 0, 0),
        ("new_attempt_count", "INTEGER", 1, 0),
        ("created_at", "TEXT", 1, 0),
    ),
    "schema_migrations": (
        ("version", "INTEGER", 0, 1),
        ("name", "TEXT", 1, 0),
        ("applied_at", "TEXT", 1, 0),
    ),
}
_CORE003_TRIGGER_NAMES = frozenset(
    {
        "payment_deliveries_fencing_monotonic",
        "payment_deliveries_status_transition_guard",
        "payment_deliveries_audit_insert",
        "payment_deliveries_audit_update",
        "payment_delivery_events_no_update",
        "payment_delivery_events_no_delete",
    }
)
_CORE003_STATUSES = frozenset(
    {"PENDING", "PROCESSING", "DELIVERED", "RETRYABLE", "FAILED"}
)


def _table_exists(connection, table_name):
    return connection.execute(
        """
        SELECT 1 FROM sqlite_master
        WHERE type = 'table' AND name = ?
        """,
        (table_name,),
    ).fetchone() is not None


def _core003_schema_issues(connection):
    """Comprueba la estructura SQLite sin confiar en el texto del DDL."""

    issues = []
    for table_name, expected_columns in _CORE003_TABLE_COLUMNS.items():
        if not _table_exists(connection, table_name):
            issues.append(f"Falta la tabla CORE-003 {table_name}.")
            continue

        actual_columns = tuple(
            (row[1], row[2].upper(), row[3], row[5])
            for row in connection.execute(f"PRAGMA table_info({table_name})")
        )
        if actual_columns != expected_columns:
            issues.append(
                f"Las columnas o claves de {table_name} no coinciden con CORE-003."
            )

    expected_foreign_keys = {
        "payment_deliveries": ("tx_hash", "consumed_payments", "tx_hash"),
        "payment_delivery_events": (
            "tx_hash",
            "payment_deliveries",
            "tx_hash",
        ),
    }
    for table_name, expected_key in expected_foreign_keys.items():
        actual_keys = {
            (row[3], row[2], row[4])
            for row in connection.execute(f"PRAGMA foreign_key_list({table_name})")
        }
        if actual_keys != {expected_key}:
            issues.append(
                f"Las claves foráneas de {table_name} no coinciden con CORE-003."
            )

    index_names = {
        row[1]
        for row in connection.execute(
            "PRAGMA index_list(payment_delivery_events)"
        )
    }
    if "idx_delivery_events_tx_hash" not in index_names:
        issues.append("Falta idx_delivery_events_tx_hash.")
    else:
        index_columns = tuple(
            row[2]
            for row in connection.execute(
                "PRAGMA index_info(idx_delivery_events_tx_hash)"
            )
        )
        if index_columns != ("tx_hash", "event_id"):
            issues.append(
                "idx_delivery_events_tx_hash no indexa las columnas CORE-003."
            )

    request_id_is_unique = False
    for index in connection.execute("PRAGMA index_list(payment_deliveries)"):
        index_name, is_unique = index[1], bool(index[2])
        index_columns = tuple(
            row[2]
            for row in connection.execute(f"PRAGMA index_info({index_name})")
        )
        if is_unique and index_columns == ("request_id",):
            request_id_is_unique = True
            break
    if not request_id_is_unique:
        issues.append("request_id no conserva su índice UNIQUE CORE-003.")

    trigger_names = {
        row[0]
        for row in connection.execute(
            "SELECT name FROM sqlite_master WHERE type = 'trigger'"
        )
    }
    for trigger_name in _CORE003_TRIGGER_NAMES - trigger_names:
        issues.append(f"Falta el trigger {trigger_name}.")

    foreign_key_violations = connection.execute(
        "PRAGMA foreign_key_check"
    ).fetchall()
    for violation in foreign_key_violations:
        issues.append(
            "foreign_key_check reportó: "
            + ", ".join(str(value) for value in violation)
        )

    return tuple(issues)


def _is_nonempty_text(value):
    return isinstance(value, str) and bool(value.strip())


def _is_strict_json(value):
    if not isinstance(value, str):
        return False

    def reject_constant(constant):
        raise ValueError(f"Constante JSON no estándar: {constant}")

    try:
        json.loads(value, parse_constant=reject_constant)
    except (TypeError, ValueError, json.JSONDecodeError):
        return False
    return True


def _core003_data_issues(connection):
    """Valida los datos certificados sin repararlos ni normalizarlos."""

    issues = []
    consumed_rows = connection.execute("""
        SELECT rowid, tx_hash, consumed_at,
               typeof(tx_hash), typeof(consumed_at)
        FROM consumed_payments
    """).fetchall()
    for rowid, tx_hash, consumed_at, hash_type, consumed_type in consumed_rows:
        if hash_type != "text" or not _is_nonempty_text(tx_hash):
            issues.append(f"consumed_payments rowid={rowid}: tx_hash inválido.")
        if consumed_type != "text" or not _is_nonempty_text(consumed_at):
            issues.append(
                f"consumed_payments rowid={rowid}: consumed_at inválido."
            )

    delivery_rows = connection.execute("""
        SELECT rowid, tx_hash, request_id, resource_id, status, response_json,
               created_at, delivered_at, lease_owner, lease_expires_at,
               fencing_token, attempt_count, updated_at,
               typeof(tx_hash), typeof(request_id), typeof(resource_id),
               typeof(status), typeof(response_json), typeof(created_at),
               typeof(delivered_at), typeof(lease_owner),
               typeof(lease_expires_at), typeof(fencing_token),
               typeof(attempt_count), typeof(updated_at)
        FROM payment_deliveries
    """).fetchall()
    for row in delivery_rows:
        (
            rowid, tx_hash, request_id, resource_id, status, response_json,
            created_at, delivered_at, lease_owner, lease_expires_at,
            fencing_token, attempt_count, updated_at,
            hash_type, request_type, resource_type, status_type, response_type,
            created_type, delivered_type, owner_type, expires_type, fencing_type,
            attempt_type, updated_type,
        ) = row
        identifier = f"payment_deliveries rowid={rowid}, tx_hash={tx_hash!r}"
        for field, value, storage_type in (
            ("tx_hash", tx_hash, hash_type),
            ("request_id", request_id, request_type),
            ("resource_id", resource_id, resource_type),
            ("created_at", created_at, created_type),
        ):
            if storage_type != "text" or not _is_nonempty_text(value):
                issues.append(f"{identifier}: {field} debe ser texto no vacío.")

        if status_type != "text" or status not in _CORE003_STATUSES:
            issues.append(f"{identifier}: status no es CORE-003 válido.")
        if response_json is not None and (
            response_type != "text" or not _is_strict_json(response_json)
        ):
            issues.append(f"{identifier}: response_json inválido.")
        if delivered_at is not None and (
            delivered_type != "text" or not _is_nonempty_text(delivered_at)
        ):
            issues.append(f"{identifier}: delivered_at inválido.")
        for field, value, storage_type in (
            ("fencing_token", fencing_token, fencing_type),
            ("attempt_count", attempt_count, attempt_type),
            ("updated_at", updated_at, updated_type),
        ):
            if storage_type != "integer" or value < 0:
                issues.append(f"{identifier}: {field} debe ser entero no negativo.")

        if status == "PROCESSING":
            if owner_type != "text" or not _is_nonempty_text(lease_owner):
                issues.append(f"{identifier}: lease_owner inválido para PROCESSING.")
            if expires_type != "integer" or lease_expires_at < 0:
                issues.append(
                    f"{identifier}: lease_expires_at inválido para PROCESSING."
                )
        elif lease_owner is not None or lease_expires_at is not None:
            issues.append(f"{identifier}: lease presente fuera de PROCESSING.")

        if status == "DELIVERED":
            if response_json is None or delivered_at is None:
                issues.append(f"{identifier}: DELIVERED requiere respuesta y fecha.")
        elif response_json is not None or delivered_at is not None:
            issues.append(
                f"{identifier}: solo DELIVERED puede tener respuesta o fecha."
            )

    event_rows = connection.execute("""
        SELECT rowid, previous_status, new_status, fencing_token,
               previous_attempt_count, new_attempt_count, created_at,
               typeof(previous_status), typeof(new_status),
               typeof(fencing_token), typeof(previous_attempt_count),
               typeof(new_attempt_count), typeof(created_at)
        FROM payment_delivery_events
    """).fetchall()
    for row in event_rows:
        (
            rowid, previous_status, new_status, fencing_token,
            previous_attempt_count, new_attempt_count, created_at,
            previous_type, new_type, fencing_type, previous_attempt_type,
            new_attempt_type, created_type,
        ) = row
        identifier = f"payment_delivery_events rowid={rowid}"
        if previous_status is not None and (
            previous_type != "text" or previous_status not in _CORE003_STATUSES
        ):
            issues.append(f"{identifier}: previous_status inválido.")
        if new_type != "text" or new_status not in _CORE003_STATUSES:
            issues.append(f"{identifier}: new_status inválido.")
        if fencing_type != "integer" or fencing_token < 0:
            issues.append(f"{identifier}: fencing_token inválido.")
        if previous_attempt_count is not None and (
            previous_attempt_type != "integer" or previous_attempt_count < 0
        ):
            issues.append(f"{identifier}: previous_attempt_count inválido.")
        if new_attempt_type != "integer" or new_attempt_count < 0:
            issues.append(f"{identifier}: new_attempt_count inválido.")
        if created_type != "text" or not _is_nonempty_text(created_at):
            issues.append(f"{identifier}: created_at inválido.")

    return tuple(issues)


def _expect_integrity_error(connection, description, sql, parameters=()):
    try:
        connection.execute(sql, parameters)
    except sqlite3.IntegrityError:
        return
    raise RuntimeError(
        f"La verificación conductual permitió {description}."
    )


def _verify_core003_behaviour(connection):
    """Prueba checks y triggers en un SAVEPOINT que siempre se revierte."""

    token = secrets.token_hex(32).upper()
    request_prefix = f"core003-schema-probe-{token[:16]}"
    probe_hash = token
    connection.execute("SAVEPOINT core003_schema_probe")
    try:
        connection.execute(
            "INSERT INTO consumed_payments (tx_hash) VALUES (?)",
            (probe_hash,),
        )
        connection.execute("""
            INSERT INTO payment_deliveries (
                tx_hash, request_id, resource_id, status
            ) VALUES (?, ?, 'schema-probe', 'PENDING')
        """, (probe_hash, request_prefix))

        event = connection.execute("""
            SELECT event_type, new_status
            FROM payment_delivery_events
            WHERE tx_hash = ?
            ORDER BY event_id DESC LIMIT 1
        """, (probe_hash,)).fetchone()
        if event != ("DELIVERY_CREATED", "PENDING"):
            raise RuntimeError("El trigger de auditoría de inserción no funcionó.")

        connection.execute("""
            UPDATE payment_deliveries SET fencing_token = 1
            WHERE tx_hash = ?
        """, (probe_hash,))
        _expect_integrity_error(
            connection,
            "una reducción de fencing_token",
            "UPDATE payment_deliveries SET fencing_token = 0 WHERE tx_hash = ?",
            (probe_hash,),
        )
        _expect_integrity_error(
            connection,
            "una transición PENDING a DELIVERED",
            """
            UPDATE payment_deliveries
            SET status = 'DELIVERED', response_json = '{}',
                delivered_at = CURRENT_TIMESTAMP
            WHERE tx_hash = ?
            """,
            (probe_hash,),
        )

        connection.execute("""
            UPDATE payment_deliveries
            SET status = 'PROCESSING', lease_owner = 'schema-probe',
                lease_expires_at = 1, fencing_token = 2, attempt_count = 1
            WHERE tx_hash = ?
        """, (probe_hash,))
        event_count = connection.execute("""
            SELECT COUNT(*) FROM payment_delivery_events WHERE tx_hash = ?
        """, (probe_hash,)).fetchone()[0]
        if event_count < 3:
            raise RuntimeError("El trigger de auditoría de actualización no funcionó.")
        event_id = connection.execute("""
            SELECT event_id FROM payment_delivery_events
            WHERE tx_hash = ? ORDER BY event_id LIMIT 1
        """, (probe_hash,)).fetchone()[0]
        _expect_integrity_error(
            connection,
            "la modificación de un evento de auditoría",
            "UPDATE payment_delivery_events SET event_type = 'ALTERED' WHERE event_id = ?",
            (event_id,),
        )
        _expect_integrity_error(
            connection,
            "el borrado de un evento de auditoría",
            "DELETE FROM payment_delivery_events WHERE event_id = ?",
            (event_id,),
        )

        # Aísla los CHECK de payment_deliveries de restricciones derivadas de
        # eventos, ya comprobadas arriba.
        connection.execute("DROP TRIGGER payment_deliveries_audit_insert")
        checks = (
            (
                "JSON inválido",
                """
                INSERT INTO payment_deliveries (
                    tx_hash, request_id, resource_id, status, response_json,
                    delivered_at
                ) VALUES (?, ?, 'schema-probe', 'DELIVERED', 'not-json',
                          CURRENT_TIMESTAMP)
                """,
                (secrets.token_hex(32).upper(), request_prefix + "-json"),
                True,
            ),
            (
                "un timestamp BLOB",
                """
                INSERT INTO payment_deliveries (
                    tx_hash, request_id, resource_id, status, created_at
                ) VALUES (?, ?, 'schema-probe', 'PENDING', ?)
                """,
                (
                    secrets.token_hex(32).upper(),
                    request_prefix + "-blob",
                    sqlite3.Binary(b"timestamp"),
                ),
                True,
            ),
            (
                "un estado no permitido",
                """
                INSERT INTO payment_deliveries (
                    tx_hash, request_id, resource_id, status
                ) VALUES (?, ?, 'schema-probe', 'UNKNOWN')
                """,
                (secrets.token_hex(32).upper(), request_prefix + "-status"),
                True,
            ),
            (
                "un lease inconsistente",
                """
                INSERT INTO payment_deliveries (
                    tx_hash, request_id, resource_id, status
                ) VALUES (?, ?, 'schema-probe', 'PROCESSING')
                """,
                (secrets.token_hex(32).upper(), request_prefix + "-lease"),
                True,
            ),
            (
                "un contador negativo",
                """
                INSERT INTO payment_deliveries (
                    tx_hash, request_id, resource_id, status, attempt_count
                ) VALUES (?, ?, 'schema-probe', 'PENDING', -1)
                """,
                (secrets.token_hex(32).upper(), request_prefix + "-counter"),
                True,
            ),
            (
                "una entrega huérfana",
                """
                INSERT INTO payment_deliveries (
                    tx_hash, request_id, resource_id, status
                ) VALUES (?, ?, 'schema-probe', 'PENDING')
                """,
                (secrets.token_hex(32).upper(), request_prefix + "-foreign-key"),
                False,
            ),
        )
        for description, sql, parameters, has_parent in checks:
            if has_parent:
                connection.execute(
                    "INSERT INTO consumed_payments (tx_hash) VALUES (?)",
                    (parameters[0],),
                )
            _expect_integrity_error(connection, description, sql, parameters)
    finally:
        connection.execute("ROLLBACK TO core003_schema_probe")
        connection.execute("RELEASE core003_schema_probe")


def _verify_core003_database(connection):
    issues = list(_core003_schema_issues(connection))
    issues.extend(_core003_data_issues(connection))
    if issues:
        raise RuntimeError(
            "El esquema o los datos CORE-003 están incompletos, corruptos o "
            "fueron alterados:\n- " + "\n- ".join(issues)
        )
    _verify_core003_behaviour(connection)


def _assert_core003_history(connection):
    user_version = connection.execute("PRAGMA user_version").fetchone()[0]
    migrations = connection.execute(
        "SELECT version, name FROM schema_migrations ORDER BY version"
    ).fetchall()
    if user_version != 1 or migrations != [(1, "CORE-003")]:
        raise RuntimeError(
            "La versión o schema_migrations no corresponde exactamente a "
            "CORE-003. Se rechazó la inicialización."
        )

class PaymentStore:
    """Persistencia SQLite con leases, fencing tokens y auditoría."""

    def __init__(self, database_path="rielx_payments.sqlite3"):
        self.database_path = Path(database_path)
        self._initialize()

    def _connect(self):
        connection = sqlite3.connect(
            self.database_path,
            timeout=10,
            isolation_level="DEFERRED",
        )
        connection.execute("PRAGMA busy_timeout = 10000")
        connection.execute("PRAGMA foreign_keys = ON")
        return connection

    def _initialize(self):
        if not self.database_path.is_file():
            raise RuntimeError(
                "La base CORE-003 no existe. Créela con "
                "create_core003_database del runner."
            )

        with closing(self._connect()) as connection:
            existing_delivery_table = _table_exists(
                connection, "payment_deliveries"
            )
            has_migration_table = _table_exists(
                connection, "schema_migrations"
            )
            user_version = connection.execute(
                "PRAGMA user_version"
            ).fetchone()[0]

            if not existing_delivery_table:
                if has_migration_table or user_version != 0:
                    raise RuntimeError(
                        "La base contiene estado de migración sin el esquema "
                        "CORE-003 completo. Se rechazó la inicialización."
                    )
                raise RuntimeError(
                    "La base no contiene el esquema CORE-003. Ejecute el "
                    "runner antes de abrirla con PaymentStore."
                )
            if not has_migration_table:
                raise RuntimeError(
                    "La base tiene payment_deliveries sin registro "
                    "CORE-003. Ejecute el runner de migraciones; "
                    "PaymentStore no la certifica automáticamente."
                )
            _assert_core003_history(connection)

            connection.execute("BEGIN IMMEDIATE")
            try:
                locked_existing_delivery_table = _table_exists(
                    connection, "payment_deliveries"
                )
                locked_has_migration_table = _table_exists(
                    connection, "schema_migrations"
                )
                if not (
                    locked_existing_delivery_table
                    and locked_has_migration_table
                ):
                    raise RuntimeError(
                        "El esquema CORE-003 cambió durante la "
                        "inicialización. Se rechazó la operación."
                    )
                _assert_core003_history(connection)
                _verify_core003_database(connection)
                connection.commit()
            except BaseException:
                connection.rollback()
                raise

    @staticmethod
    def _normalize_hash(tx_hash):
        if not isinstance(tx_hash, str):
            raise TypeError("tx_hash debe ser texto")

        normalized = tx_hash.strip().upper()
        if not re.fullmatch(r"[A-F0-9]{64}", normalized):
            raise ValueError("Hash XRPL inválido")

        return normalized

    @staticmethod
    def _validate_identifier(value, field):
        if not isinstance(value, str) or not value.strip():
            raise ValueError(f"{field} debe ser texto no vacío")

        value = value.strip()
        if len(value) > 128:
            raise ValueError(f"{field} supera 128 caracteres")

        return value

    @staticmethod
    def _validate_time(value, field):
        if isinstance(value, bool) or not isinstance(value, int):
            raise TypeError(f"{field} debe ser un entero en milisegundos")
        if value < 0:
            raise ValueError(f"{field} no puede ser negativo")
        return value


    def consume_transaction(self, tx_hash):
        normalized = self._normalize_hash(tx_hash)

        with closing(self._connect()) as connection:
            try:
                connection.execute("BEGIN IMMEDIATE")

                cursor = connection.execute(
                    """
                    INSERT OR IGNORE INTO consumed_payments (tx_hash)
                    VALUES (?)
                    """,
                    (normalized,),
                )

                accepted = cursor.rowcount == 1
                connection.commit()
                return accepted

            except Exception:
                connection.rollback()
                raise

    def is_transaction_used(self, tx_hash):
        normalized = self._normalize_hash(tx_hash)

        with closing(self._connect()) as connection:
            result = connection.execute(
                "SELECT 1 FROM consumed_payments WHERE tx_hash = ?",
                (normalized,),
            ).fetchone()

        return result is not None

    @_map_sqlite_errors
    def create_delivery(self, tx_hash, request_id, resource_id):
        normalized = self._normalize_hash(tx_hash)
        request_id = self._validate_identifier(request_id, "request_id")
        resource_id = self._validate_identifier(resource_id, "resource_id")

        with closing(self._connect()) as connection:
            try:
                connection.execute("BEGIN IMMEDIATE")

                cursor = connection.execute(
                    """
                    INSERT OR IGNORE INTO consumed_payments (tx_hash)
                    VALUES (?)
                    """,
                    (normalized,),
                )
                payment_is_new = cursor.rowcount == 1

                existing = connection.execute(
                    """
                    SELECT request_id, resource_id, status, response_json
                    FROM payment_deliveries
                    WHERE tx_hash = ?
                    """,
                    (normalized,),
                ).fetchone()

                if existing:
                    if existing[0] != request_id or existing[1] != resource_id:
                        connection.rollback()
                        return {"result": "conflict"}

                    connection.commit()
                    return {
                        "result": "existing",
                        "request_id": existing[0],
                        "resource_id": existing[1],
                        "status": existing[2],
                        "response": (
                            json.loads(existing[3])
                            if existing[3] is not None else None
                        ),
                    }

                if not payment_is_new:
                    connection.rollback()
                    return {"result": "conflict"}

                connection.execute(
                    """
                    INSERT INTO payment_deliveries (
                        tx_hash, request_id, resource_id, status
                    )
                    VALUES (?, ?, ?, 'PENDING')
                    """,
                    (normalized, request_id, resource_id),
                )
                connection.commit()

                return {
                    "result": "created",
                    "request_id": request_id,
                    "resource_id": resource_id,
                    "status": "PENDING",
                    "response": None,
                }

            except sqlite3.IntegrityError:
                connection.rollback()
                return {"result": "conflict"}
            except Exception:
                connection.rollback()
                raise

    @_map_sqlite_errors
    def claim_delivery(
        self,
        tx_hash,
        worker_id,
        *,
        now_ms,
        lease_duration_ms,
    ):
        normalized = self._normalize_hash(tx_hash)
        worker_id = self._validate_identifier(worker_id, "worker_id")
        now_ms = self._validate_time(now_ms, "now_ms")
        lease_duration_ms = self._validate_time(
            lease_duration_ms, "lease_duration_ms"
        )

        if lease_duration_ms == 0:
            raise ValueError("lease_duration_ms debe ser mayor que cero")

        expires_at = now_ms + lease_duration_ms

        with closing(self._connect()) as connection:
            try:
                connection.execute("BEGIN IMMEDIATE")

                row = connection.execute(
                    """
                    SELECT status, lease_expires_at,
                           fencing_token, attempt_count
                    FROM payment_deliveries
                    WHERE tx_hash = ?
                    """,
                    (normalized,),
                ).fetchone()

                if row is None:
                    connection.rollback()
                    return None

                status, current_expiry, token, attempts = row

                claimable = (
                    status in ("PENDING", "RETRYABLE")
                    or (
                        status == "PROCESSING"
                        and current_expiry is not None
                        and current_expiry <= now_ms
                    )
                )

                if not claimable:
                    connection.rollback()
                    return None

                new_token = token + 1
                new_attempts = attempts + 1

                cursor = connection.execute(
                    """
                    UPDATE payment_deliveries
                    SET status = 'PROCESSING',
                        lease_owner = ?,
                        lease_expires_at = ?,
                        fencing_token = ?,
                        attempt_count = ?,
                        updated_at = ?
                    WHERE tx_hash = ?
                      AND fencing_token = ?
                    """,
                    (
                        worker_id,
                        expires_at,
                        new_token,
                        new_attempts,
                        now_ms,
                        normalized,
                        token,
                    ),
                )

                if cursor.rowcount != 1:
                    connection.rollback()
                    return None

                connection.commit()

                return {
                    "tx_hash": normalized,
                    "lease_owner": worker_id,
                    "lease_expires_at": expires_at,
                    "fencing_token": new_token,
                    "attempt_count": new_attempts,
                }

            except Exception:
                connection.rollback()
                raise

    @_map_sqlite_errors
    def complete_delivery_with_lease(
        self,
        tx_hash,
        worker_id,
        fencing_token,
        response,
        *,
        now_ms,
    ):
        normalized = self._normalize_hash(tx_hash)
        worker_id = self._validate_identifier(worker_id, "worker_id")
        now_ms = self._validate_time(now_ms, "now_ms")

        if (
            isinstance(fencing_token, bool)
            or not isinstance(fencing_token, int)
            or fencing_token < 1
        ):
            raise ValueError("fencing_token inválido")

        if not isinstance(response, dict):
            raise TypeError("response debe ser un diccionario")

        response_json = json.dumps(
            response,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        )

        with closing(self._connect()) as connection:
            try:
                connection.execute("BEGIN IMMEDIATE")

                cursor = connection.execute(
                    """
                    UPDATE payment_deliveries
                    SET response_json = ?,
                        status = 'DELIVERED',
                        delivered_at = CURRENT_TIMESTAMP,
                        lease_owner = NULL,
                        lease_expires_at = NULL,
                        updated_at = ?
                    WHERE tx_hash = ?
                      AND status = 'PROCESSING'
                      AND lease_owner = ?
                      AND fencing_token = ?
                      AND lease_expires_at > ?
                    """,
                    (
                        response_json,
                        now_ms,
                        normalized,
                        worker_id,
                        fencing_token,
                        now_ms,
                    ),
                )

                if cursor.rowcount != 1:
                    connection.rollback()
                    return False

                connection.commit()
                return True

            except Exception:
                connection.rollback()
                raise

    @_map_sqlite_errors
    def get_delivery(self, tx_hash):
        normalized = self._normalize_hash(tx_hash)

        with closing(self._connect()) as connection:
            result = connection.execute(
                """
                SELECT request_id, resource_id, status, response_json,
                       created_at, delivered_at, lease_owner,
                       lease_expires_at, fencing_token, attempt_count,
                       updated_at
                FROM payment_deliveries
                WHERE tx_hash = ?
                """,
                (normalized,),
            ).fetchone()

        if result is None:
            return None

        return {
            "request_id": result[0],
            "resource_id": result[1],
            "status": result[2],
            "response": (
                json.loads(result[3]) if result[3] is not None else None
            ),
            "created_at": result[4],
            "delivered_at": result[5],
            "lease_owner": result[6],
            "lease_expires_at": result[7],
            "fencing_token": result[8],
            "attempt_count": result[9],
            "updated_at": result[10],
        }

    @_map_sqlite_errors
    def get_delivery_events(self, tx_hash):
        normalized = self._normalize_hash(tx_hash)

        with closing(self._connect()) as connection:
            rows = connection.execute(
                """
                SELECT event_id, tx_hash, previous_status, new_status,
                       event_type, worker_id, fencing_token,
                       previous_attempt_count, new_attempt_count, created_at
                FROM payment_delivery_events
                WHERE tx_hash = ?
                ORDER BY event_id
                """,
                (normalized,),
            ).fetchall()

        fields = (
            "event_id",
            "tx_hash",
            "previous_status",
            "new_status",
            "event_type",
            "worker_id",
            "fencing_token",
            "previous_attempt_count",
            "new_attempt_count",
            "created_at",
        )

        return [
            dict(zip(fields, row))
            for row in rows
        ]
