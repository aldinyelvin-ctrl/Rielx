import json
import sqlite3
import tempfile
import threading
import unittest
from contextlib import closing
from pathlib import Path
from unittest import mock

import migrations.core003_runner as core003_runner
from migrations.core003_runner import (
    ForeignKeyCheckError,
    LegacyDatabaseCompatibilityError,
    create_core003_database,
    run_core003_migration,
)
from payment_store import PaymentStore

MIGRATION_PATH = Path(__file__).resolve().parents[1] / "migrations" / "001_core003.sql"


def create_legacy_database(path):
    with closing(sqlite3.connect(path)) as connection:
        connection.execute("PRAGMA foreign_keys = ON")

        connection.executescript("""
            CREATE TABLE consumed_payments (
                tx_hash TEXT PRIMARY KEY,
                consumed_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            );

            CREATE TABLE payment_deliveries (
                tx_hash TEXT PRIMARY KEY,
                request_id TEXT NOT NULL UNIQUE,
                resource_id TEXT NOT NULL,
                status TEXT NOT NULL
                    CHECK (status IN ('PENDING', 'DELIVERED')),
                response_json TEXT,
                created_at TEXT DEFAULT CURRENT_TIMESTAMP,
                delivered_at TEXT,
                FOREIGN KEY (tx_hash)
                    REFERENCES consumed_payments(tx_hash)
            );
        """)

        payments = [
            ("A" * 64,),
            ("B" * 64,),
            ("C" * 64,),
        ]

        connection.executemany(
            "INSERT INTO consumed_payments (tx_hash) VALUES (?)",
            payments,
        )

        connection.execute("""
            INSERT INTO payment_deliveries
                (tx_hash, request_id, resource_id, status)
            VALUES (?, ?, ?, 'PENDING')
        """, ("A" * 64, "request-A", "resource-A"))

        connection.execute("""
            INSERT INTO payment_deliveries
                (tx_hash, request_id, resource_id, status,
                 response_json, delivered_at)
            VALUES (?, ?, ?, 'DELIVERED', ?, CURRENT_TIMESTAMP)
        """, (
            "B" * 64,
            "request-B",
            "resource-B",
            json.dumps({"delivered": True}),
        ))

        connection.commit()


class TestCore003Migration(unittest.TestCase):

    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.temp_dir.name) / "migration_test.sqlite3"
        create_legacy_database(self.db_path)

        self.sql = MIGRATION_PATH.read_text(encoding="utf-8-sig")

    def tearDown(self):
        self.temp_dir.cleanup()

    def connect(self):
        connection = sqlite3.connect(self.db_path)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        return connection

    def assert_rejected_without_ddl(self, *expected_codes):
        with closing(self.connect()) as connection:
            before_rows = [
                tuple(row)
                for row in connection.execute("""
                    SELECT tx_hash, request_id, resource_id, status,
                           response_json, created_at, delivered_at
                    FROM payment_deliveries
                    ORDER BY tx_hash
                """)
            ]

        with self.assertRaises(LegacyDatabaseCompatibilityError) as captured:
            run_core003_migration(self.db_path)

        reported_codes = {issue.code for issue in captured.exception.issues}
        self.assertTrue(set(expected_codes).issubset(reported_codes))

        with closing(self.connect()) as connection:
            self.assertEqual(
                connection.execute("PRAGMA user_version").fetchone()[0],
                0,
            )
            tables = {
                row["name"]
                for row in connection.execute("""
                    SELECT name
                    FROM sqlite_master
                    WHERE type = 'table'
                """)
            }
            self.assertNotIn("payment_delivery_events", tables)
            self.assertNotIn("schema_migrations", tables)
            columns = {
                row["name"]
                for row in connection.execute(
                    "PRAGMA table_info(payment_deliveries)"
                )
            }
            self.assertNotIn("fencing_token", columns)
            self.assertNotIn("lease_owner", columns)
            after_rows = [
                tuple(row)
                for row in connection.execute("""
                    SELECT tx_hash, request_id, resource_id, status,
                           response_json, created_at, delivered_at
                    FROM payment_deliveries
                    ORDER BY tx_hash
                """)
            ]
            self.assertEqual(after_rows, before_rows)

    def update_delivery(self, tx_hash, **values):
        assignments = ", ".join(f"{column} = ?" for column in values)
        with closing(self.connect()) as connection:
            connection.execute(
                f"UPDATE payment_deliveries SET {assignments} WHERE tx_hash = ?",
                (*values.values(), tx_hash),
            )
            connection.commit()

    def assert_legacy_schema_is_intact(self):
        with closing(self.connect()) as connection:
            self.assertEqual(
                connection.execute("PRAGMA user_version").fetchone()[0],
                0,
            )
            tables = {
                row["name"]
                for row in connection.execute("""
                    SELECT name FROM sqlite_master WHERE type = 'table'
                """)
            }
            self.assertEqual(tables, {"consumed_payments", "payment_deliveries"})
            columns = {
                row["name"]
                for row in connection.execute(
                    "PRAGMA table_info(payment_deliveries)"
                )
            }
            self.assertNotIn("fencing_token", columns)
            self.assertNotIn("lease_owner", columns)

    def test_migration_preserves_data_and_creates_core003_schema(self):
        with closing(self.connect()) as connection:
            run_core003_migration(self.db_path)

            self.assertEqual(
                connection.execute("PRAGMA integrity_check").fetchone()[0],
                "ok",
            )
            self.assertEqual(
                connection.execute("PRAGMA foreign_key_check").fetchall(),
                [],
            )
            self.assertEqual(
                connection.execute("PRAGMA user_version").fetchone()[0],
                1,
            )

            migration = connection.execute("""
                SELECT version, name
                FROM schema_migrations
                WHERE version = 1
            """).fetchone()

            self.assertEqual(tuple(migration), (1, "CORE-003"))

            self.assertEqual(
                connection.execute(
                    "SELECT COUNT(*) FROM consumed_payments"
                ).fetchone()[0],
                3,
            )

            self.assertEqual(
                connection.execute(
                    "SELECT COUNT(*) FROM payment_deliveries"
                ).fetchone()[0],
                2,
            )

            pending = connection.execute("""
                SELECT *
                FROM payment_deliveries
                WHERE tx_hash = ?
            """, ("A" * 64,)).fetchone()

            self.assertEqual(pending["status"], "PENDING")
            self.assertEqual(pending["request_id"], "request-A")
            self.assertEqual(pending["resource_id"], "resource-A")
            self.assertEqual(pending["attempt_count"], 0)
            self.assertEqual(pending["fencing_token"], 0)
            self.assertIsNone(pending["lease_owner"])
            self.assertIsNone(pending["lease_expires_at"])

            delivered = connection.execute("""
                SELECT *
                FROM payment_deliveries
                WHERE tx_hash = ?
            """, ("B" * 64,)).fetchone()

            self.assertEqual(delivered["status"], "DELIVERED")
            self.assertEqual(delivered["request_id"], "request-B")
            self.assertEqual(
                json.loads(delivered["response_json"]),
                {"delivered": True},
            )

            columns = {
                row["name"]: row["type"]
                for row in connection.execute(
                    "PRAGMA table_info(payment_deliveries)"
                )
            }

            self.assertEqual(columns["lease_expires_at"], "INTEGER")
            self.assertEqual(columns["updated_at"], "INTEGER")

            events = connection.execute("""
                SELECT COUNT(*)
                FROM payment_delivery_events
            """).fetchone()[0]

            self.assertEqual(events, 2)

    def test_payment_store_reopens_runner_migrated_schema(self):
        run_core003_migration(self.db_path)

        store = PaymentStore(self.db_path)

        self.assertEqual(
            store.get_delivery("A" * 64)["status"],
            "PENDING",
        )

    def test_audit_records_attempt_counts_and_status_transitions(self):
        with closing(self.connect()) as connection:
            run_core003_migration(self.db_path)

            tx_hash = "A" * 64

            connection.execute("BEGIN IMMEDIATE")

            connection.execute("""
                UPDATE payment_deliveries
                SET status = 'PROCESSING',
                    lease_owner = 'worker-1',
                    lease_expires_at = 20000,
                    fencing_token = 1,
                    attempt_count = 1,
                    updated_at = 10000
                WHERE tx_hash = ?
            """, (tx_hash,))

            connection.commit()

            event = connection.execute("""
                SELECT *
                FROM payment_delivery_events
                WHERE tx_hash = ?
                ORDER BY event_id DESC
                LIMIT 1
            """, (tx_hash,)).fetchone()

            self.assertEqual(event["previous_status"], "PENDING")
            self.assertEqual(event["new_status"], "PROCESSING")
            self.assertEqual(event["previous_attempt_count"], 0)
            self.assertEqual(event["new_attempt_count"], 1)

            response = json.dumps({"delivered": True})

            connection.execute("BEGIN IMMEDIATE")

            connection.execute("""
                UPDATE payment_deliveries
                SET status = 'DELIVERED',
                    response_json = ?,
                    delivered_at = CURRENT_TIMESTAMP,
                    lease_owner = NULL,
                    lease_expires_at = NULL,
                    updated_at = 11000
                WHERE tx_hash = ?
            """, (response, tx_hash))

            connection.commit()

            event = connection.execute("""
                SELECT *
                FROM payment_delivery_events
                WHERE tx_hash = ?
                ORDER BY event_id DESC
                LIMIT 1
            """, (tx_hash,)).fetchone()

            self.assertEqual(event["previous_status"], "PROCESSING")
            self.assertEqual(event["new_status"], "DELIVERED")
            self.assertEqual(event["previous_attempt_count"], 1)
            self.assertEqual(event["new_attempt_count"], 1)

    def test_audit_events_are_immutable(self):
        with closing(self.connect()) as connection:
            run_core003_migration(self.db_path)

            event_id = connection.execute("""
                SELECT event_id
                FROM payment_delivery_events
                LIMIT 1
            """).fetchone()["event_id"]

            with self.assertRaises(sqlite3.IntegrityError):
                connection.execute("""
                    UPDATE payment_delivery_events
                    SET event_type = 'MODIFIED'
                    WHERE event_id = ?
                """, (event_id,))

            connection.rollback()

            with self.assertRaises(sqlite3.IntegrityError):
                connection.execute("""
                    DELETE FROM payment_delivery_events
                    WHERE event_id = ?
                """, (event_id,))

            connection.rollback()

    def test_fencing_token_cannot_decrease(self):
        with closing(self.connect()) as connection:
            run_core003_migration(self.db_path)

            tx_hash = "A" * 64

            connection.execute("""
                UPDATE payment_deliveries
                SET status = 'PROCESSING',
                    lease_owner = 'worker-1',
                    lease_expires_at = 20000,
                    fencing_token = 2,
                    attempt_count = 1,
                    updated_at = 10000
                WHERE tx_hash = ?
            """, (tx_hash,))

            with self.assertRaises(sqlite3.IntegrityError):
                connection.execute("""
                    UPDATE payment_deliveries
                    SET fencing_token = 1
                    WHERE tx_hash = ?
                """, (tx_hash,))

    def test_migrated_schema_rejects_invalid_response_json(self):
        with closing(self.connect()) as connection:
            run_core003_migration(self.db_path)

            with self.assertRaises(sqlite3.IntegrityError):
                connection.execute("""
                    UPDATE payment_deliveries
                    SET response_json = 'not-json'
                    WHERE tx_hash = ?
                """, ("B" * 64,))

    def test_migrated_schema_rejects_blob_timestamps_and_identifiers(self):
        with closing(self.connect()) as connection:
            run_core003_migration(self.db_path)

            with self.assertRaises(sqlite3.IntegrityError):
                connection.execute("""
                    UPDATE payment_deliveries
                    SET created_at = ?
                    WHERE tx_hash = ?
                """, (sqlite3.Binary(b"timestamp"), "A" * 64))
            connection.rollback()

            with self.assertRaises(sqlite3.IntegrityError):
                connection.execute("""
                    UPDATE payment_deliveries
                    SET request_id = ?
                    WHERE tx_hash = ?
                """, (sqlite3.Binary(b"request"), "A" * 64))
            connection.rollback()

            with self.assertRaises(sqlite3.IntegrityError):
                connection.execute("""
                    UPDATE payment_deliveries
                    SET updated_at = ?
                    WHERE tx_hash = ?
                """, (sqlite3.Binary(b"updated"), "A" * 64))

    def test_rejects_pending_with_response_json_before_ddl(self):
        self.update_delivery("A" * 64, response_json='{"unexpected": true}')

        self.assert_rejected_without_ddl("PENDING_RESPONSE_JSON_PRESENT")

    def test_rejects_pending_with_delivered_at_before_ddl(self):
        self.update_delivery("A" * 64, delivered_at="2026-11-16T00:00:00Z")

        self.assert_rejected_without_ddl("PENDING_DELIVERED_AT_PRESENT")

    def test_rejects_delivered_without_response_json_before_ddl(self):
        self.update_delivery("B" * 64, response_json=None)

        self.assert_rejected_without_ddl("DELIVERED_RESPONSE_JSON_MISSING")

    def test_rejects_delivered_without_delivered_at_before_ddl(self):
        self.update_delivery("B" * 64, delivered_at=None)

        self.assert_rejected_without_ddl("DELIVERED_AT_MISSING")

    def test_rejects_invalid_response_json_before_ddl(self):
        self.update_delivery("B" * 64, response_json="not-json")

        self.assert_rejected_without_ddl("INVALID_RESPONSE_JSON")

    def test_rejects_null_created_at_before_ddl(self):
        self.update_delivery("A" * 64, created_at=None)

        self.assert_rejected_without_ddl("CREATED_AT_NULL")

    def test_rejects_orphan_delivery_before_ddl(self):
        with closing(self.connect()) as connection:
            connection.execute("PRAGMA foreign_keys = OFF")
            connection.execute("""
                INSERT INTO payment_deliveries
                    (tx_hash, request_id, resource_id, status)
                VALUES (?, 'orphan-request', 'orphan-resource', 'PENDING')
            """, ("D" * 64,))
            connection.commit()

        self.assert_rejected_without_ddl("ORPHAN_DELIVERY")

    def test_rejects_other_core003_incompatibilities_before_ddl(self):
        with closing(self.connect()) as connection:
            connection.execute("PRAGMA ignore_check_constraints = ON")
            connection.execute("""
                UPDATE payment_deliveries
                SET status = 'UNKNOWN', resource_id = ''
                WHERE tx_hash = ?
            """, ("A" * 64,))
            connection.commit()

        self.assert_rejected_without_ddl(
            "UNSUPPORTED_LEGACY_STATUS",
            "DELIVERY_RESOURCE_ID_INVALID",
        )

    def test_foreign_key_check_before_commit_rolls_back_every_change(self):
        original_execute = core003_runner._execute_registered_migration

        def insert_deferred_orphan(connection, script):
            original_execute(connection, script)
            connection.execute("PRAGMA defer_foreign_keys = ON")
            connection.execute("""
                INSERT INTO payment_deliveries (
                    tx_hash, request_id, resource_id, status
                ) VALUES (?, 'post-validation-orphan', 'resource', 'PENDING')
            """, ("D" * 64,))

        with mock.patch.object(
            core003_runner,
            "_execute_registered_migration",
            side_effect=insert_deferred_orphan,
        ):
            with self.assertRaises(ForeignKeyCheckError):
                run_core003_migration(self.db_path)

        self.assert_legacy_schema_is_intact()

    def test_runner_rolls_back_errors_at_first_middle_and_last_statement(self):
        statements = tuple(core003_runner._iter_sql_statements(self.sql))
        statement_count = len(statements[2:-1])
        original_execute = core003_runner._execute_migration_statement

        for position in (1, statement_count // 2, statement_count):
            with self.subTest(statement=position):
                calls = 0

                def fail_at_position(connection, statement):
                    nonlocal calls
                    calls += 1
                    if calls == position:
                        raise sqlite3.OperationalError("fallo forzado de prueba")
                    original_execute(connection, statement)

                with mock.patch.object(
                    core003_runner,
                    "_execute_migration_statement",
                    side_effect=fail_at_position,
                ):
                    with self.assertRaises(sqlite3.OperationalError):
                        run_core003_migration(self.db_path)

                self.assert_legacy_schema_is_intact()

    def test_direct_sql_execution_is_atomic_when_unsupported(self):
        bad_sql = self.sql.replace(
            "INSERT INTO schema_migrations (version, name)",
            "INSERT INTO table_that_does_not_exist (version, name)",
        )
        with closing(self.connect()) as connection:
            with self.assertRaises(sqlite3.OperationalError):
                connection.executescript(bad_sql)

        self.assert_legacy_schema_is_intact()

    def test_forged_legacy_guard_cannot_bypass_direct_sql_atomicity(self):
        bad_sql = self.sql.replace(
            "INSERT INTO schema_migrations (version, name)",
            "INSERT INTO table_that_does_not_exist (version, name)",
        )
        with closing(self.connect()) as connection:
            connection.create_function(
                "rielx_core003_runner_guard", 0, lambda: 1
            )
            with self.assertRaises(sqlite3.OperationalError):
                connection.executescript(bad_sql)

        self.assert_legacy_schema_is_intact()

    def test_runner_rejects_removed_arbitrary_sql_argument(self):
        with self.assertRaises(TypeError):
            run_core003_migration(
                self.db_path,
                migration_sql="/* COMMIT oculto */ COMMIT;",
            )

        self.assert_legacy_schema_is_intact()

    def test_registered_resource_and_hash_tampering_are_rejected(self):
        altered_path = Path(self.temp_dir.name) / "altered-core003.sql"
        altered_path.write_text(self.sql + "\n-- altered\n", encoding="utf-8")
        altered_resource = core003_runner.RegisteredMigration(
            version=1,
            name="CORE-003",
            path=altered_path,
            sha256=core003_runner._CORE003_MIGRATION.sha256,
        )

        with mock.patch.dict(
            core003_runner._REGISTERED_MIGRATIONS,
            {1: altered_resource},
            clear=True,
        ):
            with self.assertRaisesRegex(RuntimeError, "huella aprobada"):
                core003_runner._read_registered_migration(1)

        wrong_hash_resource = core003_runner.RegisteredMigration(
            version=1,
            name="CORE-003",
            path=MIGRATION_PATH,
            sha256="0" * 64,
        )
        with mock.patch.dict(
            core003_runner._REGISTERED_MIGRATIONS,
            {1: wrong_hash_resource},
            clear=True,
        ):
            with self.assertRaisesRegex(RuntimeError, "huella aprobada"):
                core003_runner._read_registered_migration(1)

    def test_runner_creates_and_certifies_a_new_database(self):
        new_database = Path(self.temp_dir.name) / "new.sqlite3"

        create_core003_database(new_database)

        self.assertTrue(new_database.is_file())
        with closing(sqlite3.connect(new_database)) as connection:
            self.assertEqual(
                connection.execute("PRAGMA user_version").fetchone()[0],
                1,
            )
            self.assertEqual(
                connection.execute(
                    "SELECT version, name FROM schema_migrations"
                ).fetchall(),
                [(1, "CORE-003")],
            )

        reopened = PaymentStore(new_database)
        self.assertIsNone(reopened.get_delivery("A" * 64))

    def test_runner_does_not_overwrite_an_existing_database(self):
        existing_database = Path(self.temp_dir.name) / "existing.sqlite3"
        create_legacy_database(existing_database)

        with self.assertRaises(FileExistsError):
            create_core003_database(existing_database)

        with closing(sqlite3.connect(existing_database)) as connection:
            self.assertEqual(
                connection.execute("PRAGMA user_version").fetchone()[0],
                0,
            )
            self.assertIsNotNone(
                connection.execute(
                    "SELECT 1 FROM sqlite_master WHERE name = 'payment_deliveries'"
                ).fetchone()
            )
            self.assertIsNone(
                connection.execute(
                    "SELECT 1 FROM sqlite_master WHERE name = 'schema_migrations'"
                ).fetchone()
            )

    def test_failed_initial_creation_does_not_leave_database_file(self):
        database = Path(self.temp_dir.name) / "failed.sqlite3"

        with mock.patch.object(
            core003_runner,
            "_execute_migration_statement",
            side_effect=sqlite3.OperationalError("fallo forzado"),
        ):
            with self.assertRaises(sqlite3.OperationalError):
                create_core003_database(database)

        self.assertFalse(database.exists())

    def test_rejected_migration_does_not_change_journal_mode(self):
        self.update_delivery("A" * 64, resource_id="")

        with closing(self.connect()) as connection:
            original_mode = connection.execute(
                "PRAGMA journal_mode"
            ).fetchone()[0]

        with self.assertRaises(LegacyDatabaseCompatibilityError):
            run_core003_migration(self.db_path)

        with closing(self.connect()) as connection:
            resulting_mode = connection.execute(
                "PRAGMA journal_mode"
            ).fetchone()[0]

        self.assertEqual(resulting_mode, original_mode)
        self.assert_legacy_schema_is_intact()

    def test_validation_is_repeated_after_begin_immediate(self):
        original_validate = core003_runner.validate_legacy_database
        first_validation_finished = threading.Event()
        continue_runner = threading.Event()
        observed_errors = []
        calls = 0

        def pause_after_first_validation(connection):
            nonlocal calls
            calls += 1
            issues = original_validate(connection)
            if calls == 1:
                first_validation_finished.set()
                self.assertTrue(continue_runner.wait(timeout=5))
            return issues

        def migrate():
            try:
                run_core003_migration(self.db_path)
            except BaseException as error:
                observed_errors.append(error)

        with mock.patch.object(
            core003_runner,
            "validate_legacy_database",
            side_effect=pause_after_first_validation,
        ):
            thread = threading.Thread(target=migrate)
            thread.start()
            self.assertTrue(first_validation_finished.wait(timeout=5))
            self.update_delivery("A" * 64, response_json="not-json")
            continue_runner.set()
            thread.join(timeout=5)

        self.assertFalse(thread.is_alive())
        self.assertEqual(len(observed_errors), 1)
        self.assertIsInstance(
            observed_errors[0], LegacyDatabaseCompatibilityError
        )
        self.assert_legacy_schema_is_intact()

    def test_validation_is_repeated_after_begin_immediate(self):
        original_validate = core003_runner.validate_legacy_database
        first_validation_finished = threading.Event()
        continue_runner = threading.Event()
        observed_errors = []
        calls = 0

        def pause_after_first_validation(connection):
            nonlocal calls
            calls += 1
            issues = original_validate(connection)
            if calls == 1:
                first_validation_finished.set()
                self.assertTrue(continue_runner.wait(timeout=5))
            return issues

        def migrate():
            try:
                run_core003_migration(self.db_path)
            except BaseException as error:
                observed_errors.append(error)

        with mock.patch.object(
            core003_runner,
            "validate_legacy_database",
            side_effect=pause_after_first_validation,
        ):
            thread = threading.Thread(target=migrate)
            thread.start()
            self.assertTrue(first_validation_finished.wait(timeout=5))
            self.update_delivery("A" * 64, response_json="not-json")
            continue_runner.set()
            thread.join(timeout=5)

        self.assertFalse(thread.is_alive())
        self.assertEqual(len(observed_errors), 1)
        self.assertIsInstance(
            observed_errors[0], LegacyDatabaseCompatibilityError
        )
        self.assert_legacy_schema_is_intact()

    def test_rejects_blob_timestamp_before_ddl(self):
        self.update_delivery("A" * 64, created_at=sqlite3.Binary(b"\x00\x01"))

        self.assert_rejected_without_ddl("CREATED_AT_TYPE_INVALID")

    def test_rejects_blob_identifier_before_ddl(self):
        self.update_delivery("A" * 64, request_id=sqlite3.Binary(b"request"))

        self.assert_rejected_without_ddl("DELIVERY_REQUEST_ID_INVALID")

    def test_rejects_blob_delivered_at_before_ddl(self):
        self.update_delivery("B" * 64, delivered_at=sqlite3.Binary(b"date"))

        self.assert_rejected_without_ddl("DELIVERED_AT_INVALID")

    def test_rejects_blob_response_json_before_ddl(self):
        self.update_delivery("B" * 64, response_json=sqlite3.Binary(b"{}"))

        self.assert_rejected_without_ddl("RESPONSE_JSON_TYPE_INVALID")


if __name__ == "__main__":
    unittest.main(verbosity=2)


