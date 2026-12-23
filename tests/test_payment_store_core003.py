import sqlite3
from contextlib import closing
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from migrations.core003_runner import create_core003_database
from payment_store import PaymentStore


TX_HASH = "A" * 64


class PaymentStoreCore003Tests(unittest.TestCase):

    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.database = Path(self.temp_dir.name) / "core003.sqlite3"
        create_core003_database(self.database)
        self.store = PaymentStore(self.database)

        result = self.store.create_delivery(
            TX_HASH,
            "request-core003-001",
            "resource-core003-001",
        )
        self.assertEqual(result["result"], "created")

    def tearDown(self):
        self.temp_dir.cleanup()

    def claim(self, worker_id, now_ms=1000, duration_ms=1000):
        return self.store.claim_delivery(
            TX_HASH,
            worker_id,
            now_ms=now_ms,
            lease_duration_ms=duration_ms,
        )

    def complete(self, claim, worker_id, response, now_ms):
        return self.store.complete_delivery_with_lease(
            TX_HASH,
            worker_id,
            claim["fencing_token"],
            response,
            now_ms=now_ms,
        )

    def test_only_one_worker_can_claim_simultaneously(self):
        worker_count = 20
        barrier = threading.Barrier(worker_count)
        results = []
        errors = []
        lock = threading.Lock()

        def attempt(index):
            try:
                barrier.wait(timeout=15)
                result = self.claim(
                    f"worker-{index}",
                    now_ms=1000,
                    duration_ms=5000,
                )
                with lock:
                    results.append(result)
            except Exception as exc:
                with lock:
                    errors.append(exc)

        with ThreadPoolExecutor(max_workers=worker_count) as executor:
            futures = [
                executor.submit(attempt, index)
                for index in range(worker_count)
            ]
            for future in futures:
                future.result(timeout=30)

        self.assertEqual(errors, [])
        winners = [result for result in results if result is not None]
        self.assertEqual(len(winners), 1)
        self.assertEqual(winners[0]["fencing_token"], 1)
        self.assertEqual(winners[0]["attempt_count"], 1)

    def test_expired_lease_can_be_reclaimed(self):
        first = self.claim("worker-A", 1000, 100)
        self.assertIsNotNone(first)

        second = self.claim("worker-B", 1100, 100)
        self.assertIsNotNone(second)

        self.assertEqual(first["fencing_token"], 1)
        self.assertEqual(second["fencing_token"], 2)
        self.assertEqual(second["attempt_count"], 2)
        self.assertEqual(second["lease_owner"], "worker-B")

    def test_stale_fencing_token_cannot_complete(self):
        first = self.claim("worker-A", 1000, 100)
        second = self.claim("worker-B", 1100, 100)

        self.assertFalse(
            self.complete(
                first,
                "worker-A",
                {"status": "stale"},
                now_ms=1101,
            )
        )

        self.assertTrue(
            self.complete(
                second,
                "worker-B",
                {"status": "success"},
                now_ms=1101,
            )
        )

        saved = self.store.get_delivery(TX_HASH)
        self.assertEqual(saved["status"], "DELIVERED")
        self.assertEqual(saved["response"], {"status": "success"})

    def test_expired_lease_cannot_complete(self):
        claim = self.claim("worker-A", 1000, 100)

        completed = self.complete(
            claim,
            "worker-A",
            {"status": "too_late"},
            now_ms=1100,
        )

        self.assertFalse(completed)
        self.assertEqual(
            self.store.get_delivery(TX_HASH)["status"],
            "PROCESSING",
        )

    def test_different_worker_cannot_complete_current_lease(self):
        claim = self.claim("worker-A", 1000, 1000)

        completed = self.complete(
            claim,
            "worker-B",
            {"status": "unauthorized"},
            now_ms=1101,
        )

        self.assertFalse(completed)
        self.assertEqual(
            self.store.get_delivery(TX_HASH)["status"],
            "PROCESSING",
        )

    def test_audit_records_previous_and_new_attempt_counts(self):
        self.claim("worker-A", 1000, 100)
        self.claim("worker-B", 1100, 100)

        events = self.store.get_delivery_events(TX_HASH)

        attempt_events = [
            event for event in events
            if event["new_attempt_count"] != event["previous_attempt_count"]
        ]

        self.assertGreaterEqual(len(attempt_events), 2)

        self.assertEqual(
            attempt_events[-2]["previous_attempt_count"], 0
        )
        self.assertEqual(
            attempt_events[-2]["new_attempt_count"], 1
        )
        self.assertEqual(
            attempt_events[-1]["previous_attempt_count"], 1
        )
        self.assertEqual(
            attempt_events[-1]["new_attempt_count"], 2
        )

    def test_audit_events_cannot_be_updated_or_deleted(self):
        self.claim("worker-A", 1000, 1000)

        with closing(sqlite3.connect(self.database)) as connection:
            event = connection.execute(
                "SELECT event_id FROM payment_delivery_events LIMIT 1"
            ).fetchone()

            self.assertIsNotNone(event)

            with self.assertRaises(sqlite3.IntegrityError):
                connection.execute(
                    """
                    UPDATE payment_delivery_events
                    SET event_type = 'ALTERED'
                    WHERE event_id = ?
                    """,
                    (event[0],),
                )

            connection.rollback()

            with self.assertRaises(sqlite3.IntegrityError):
                connection.execute(
                    """
                    DELETE FROM payment_delivery_events
                    WHERE event_id = ?
                    """,
                    (event[0],),
                )

    def test_completed_delivery_cannot_be_claimed_again(self):
        claim = self.claim("worker-A", 1000, 1000)

        self.assertTrue(
            self.complete(
                claim,
                "worker-A",
                {"status": "success"},
                now_ms=1100,
            )
        )

        self.assertIsNone(
            self.claim("worker-B", 1200, 1000)
        )

    def test_reopens_a_verified_core003_database(self):
        reopened = PaymentStore(self.database)

        self.assertEqual(
            reopened.get_delivery(TX_HASH)["status"],
            "PENDING",
        )

    def test_rejects_a_missing_unprepared_database(self):
        unprepared_database = Path(self.temp_dir.name) / "unprepared.sqlite3"

        with self.assertRaisesRegex(RuntimeError, "no existe"):
            PaymentStore(unprepared_database)

        self.assertFalse(unprepared_database.exists())

    def test_rejects_delivery_table_without_core003_history(self):
        weak_database = Path(self.temp_dir.name) / "weak-core003.sqlite3"
        with closing(sqlite3.connect(weak_database)) as connection:
            connection.executescript("""
                CREATE TABLE consumed_payments (
                    tx_hash TEXT PRIMARY KEY,
                    consumed_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                );
                CREATE TABLE payment_deliveries (
                    tx_hash TEXT PRIMARY KEY,
                    request_id TEXT NOT NULL UNIQUE,
                    resource_id TEXT NOT NULL,
                    status TEXT NOT NULL,
                    response_json TEXT,
                    created_at TEXT NOT NULL,
                    delivered_at TEXT,
                    lease_owner TEXT,
                    lease_expires_at INTEGER,
                    fencing_token INTEGER NOT NULL DEFAULT 0,
                    attempt_count INTEGER NOT NULL DEFAULT 0,
                    updated_at INTEGER NOT NULL DEFAULT 0
                );
            """)
            connection.execute(
                "INSERT INTO consumed_payments (tx_hash) VALUES (?)",
                ("B" * 64,),
            )
            connection.execute("""
                INSERT INTO payment_deliveries (
                    tx_hash, request_id, resource_id, status,
                    response_json, created_at
                ) VALUES (?, 'weak-request', 'weak-resource', 'PENDING',
                          'not-json', '2026-01-01')
            """, ("B" * 64,))
            connection.commit()

        with self.assertRaisesRegex(RuntimeError, "sin registro CORE-003"):
            PaymentStore(weak_database)

        with closing(sqlite3.connect(weak_database)) as connection:
            self.assertEqual(
                connection.execute("PRAGMA user_version").fetchone()[0],
                0,
            )
            self.assertEqual(
                connection.execute(
                    "SELECT response_json FROM payment_deliveries"
                ).fetchone()[0],
                "not-json",
            )
            self.assertIsNone(connection.execute("""
                SELECT 1 FROM sqlite_master
                WHERE type = 'table' AND name = 'schema_migrations'
            """).fetchone())

    def test_rejects_altered_core003_trigger(self):
        with closing(sqlite3.connect(self.database)) as connection:
            connection.execute(
                "DROP TRIGGER payment_deliveries_fencing_monotonic"
            )
            connection.commit()

        with self.assertRaisesRegex(RuntimeError, "trigger"):
            PaymentStore(self.database)

    def test_rejects_altered_core003_index(self):
        with closing(sqlite3.connect(self.database)) as connection:
            connection.execute("DROP INDEX idx_delivery_events_tx_hash")
            connection.commit()

        with self.assertRaisesRegex(RuntimeError, "idx_delivery_events_tx_hash"):
            PaymentStore(self.database)

    def test_rejects_inconsistent_version_and_migration_history(self):
        with closing(sqlite3.connect(self.database)) as connection:
            connection.execute("PRAGMA user_version = 0")
            connection.commit()

        with self.assertRaisesRegex(RuntimeError, "versión o schema_migrations"):
            PaymentStore(self.database)

    def test_rejects_check_replaced_by_comment_signature(self):
        with closing(sqlite3.connect(self.database)) as connection:
            table_sql = connection.execute("""
                SELECT sql FROM sqlite_master
                WHERE type = 'table' AND name = 'payment_deliveries'
            """).fetchone()[0]
            original_check = """CHECK (
        response_json IS NULL OR (
            typeof(response_json) = 'text'
            AND json_valid(response_json)
        )
    ),"""
            self.assertIn(original_check, table_sql)
            forged_sql = table_sql.replace(
                original_check,
                """CHECK (1) /* typeof(response_json) = 'text'
                    AND json_valid(response_json) */,""",
            )
            connection.execute("PRAGMA writable_schema = ON")
            connection.execute("""
                UPDATE sqlite_master SET sql = ?
                WHERE type = 'table' AND name = 'payment_deliveries'
            """, (forged_sql,))
            connection.execute("PRAGMA schema_version = 99")
            connection.execute("PRAGMA writable_schema = OFF")
            connection.commit()

        with self.assertRaisesRegex(RuntimeError, "JSON inválido"):
            PaymentStore(self.database)

    def test_rejects_trigger_replaced_by_comment_signature(self):
        with closing(sqlite3.connect(self.database)) as connection:
            trigger_sql = connection.execute("""
                SELECT sql FROM sqlite_master
                WHERE type = 'trigger'
                  AND name = 'payment_deliveries_fencing_monotonic'
            """).fetchone()[0]
            original_body = "SELECT RAISE(ABORT, 'fencing_token cannot decrease');"
            self.assertIn(original_body, trigger_sql)
            forged_trigger = trigger_sql.replace(
                original_body,
                "SELECT 1; /* fencing_token cannot decrease */",
            )
            connection.execute("PRAGMA writable_schema = ON")
            connection.execute("""
                UPDATE sqlite_master SET sql = ?
                WHERE type = 'trigger'
                  AND name = 'payment_deliveries_fencing_monotonic'
            """, (forged_trigger,))
            connection.execute("PRAGMA schema_version = 100")
            connection.execute("PRAGMA writable_schema = OFF")
            connection.commit()

        with self.assertRaisesRegex(RuntimeError, "reducción de fencing_token"):
            PaymentStore(self.database)

    def test_rejects_invalid_existing_data_despite_valid_history(self):
        with closing(sqlite3.connect(self.database)) as connection:
            connection.execute("PRAGMA foreign_keys = ON")
            connection.execute("PRAGMA ignore_check_constraints = ON")
            connection.execute(
                "INSERT INTO consumed_payments (tx_hash) VALUES (?)",
                ("B" * 64,),
            )
            connection.execute("""
                INSERT INTO payment_deliveries (
                    tx_hash, request_id, resource_id, status,
                    response_json, created_at
                ) VALUES (?, 'corrupt-request', 'resource', 'PENDING',
                          'not-json', '2026-01-01')
            """, ("B" * 64,))
            connection.commit()

        with self.assertRaisesRegex(RuntimeError, "response_json inválido"):
            PaymentStore(self.database)

    def test_rejects_foreign_key_violation_when_reopening(self):
        with closing(sqlite3.connect(self.database)) as connection:
            connection.execute("PRAGMA foreign_keys = OFF")
            connection.execute("""
                INSERT INTO payment_deliveries (
                    tx_hash, request_id, resource_id, status
                ) VALUES (?, 'orphan-request', 'resource', 'PENDING')
            """, ("C" * 64,))
            connection.commit()

        with self.assertRaisesRegex(RuntimeError, "foreign_key_check"):
            PaymentStore(self.database)


if __name__ == "__main__":
    unittest.main()

