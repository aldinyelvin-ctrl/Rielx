
import tempfile
import threading
import unittest
from pathlib import Path

from migrations.core003_runner import create_core003_database
from payment_store import PaymentStore


TX_HASH = "A" * 64


class PaymentStoreTests(unittest.TestCase):

    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.database = Path(self.temp_dir.name) / "payments.sqlite3"
        create_core003_database(self.database)
        self.store = PaymentStore(self.database)

    def tearDown(self):
        self.temp_dir.cleanup()

    # --------------------------------------------------
    # CONSUMO DE TRANSACCIONES
    # --------------------------------------------------

    def test_first_consumption_is_accepted(self):
        self.assertTrue(
            self.store.consume_transaction(TX_HASH)
        )

    def test_second_consumption_is_rejected(self):
        self.assertTrue(
            self.store.consume_transaction(TX_HASH)
        )

        self.assertFalse(
            self.store.consume_transaction(TX_HASH)
        )

    def test_consumption_survives_reopening_database(self):
        self.store.consume_transaction(TX_HASH)

        reopened_store = PaymentStore(self.database)

        self.assertTrue(
            reopened_store.is_transaction_used(TX_HASH)
        )

    def test_invalid_hash_is_rejected(self):
        with self.assertRaises(ValueError):
            self.store.consume_transaction("INVALID_HASH")

    def test_concurrent_consumption_accepts_only_one_request(self):
        barrier = threading.Barrier(2)
        results = []
        errors = []

        def consume():
            try:
                barrier.wait()
                results.append(
                    self.store.consume_transaction(TX_HASH)
                )
            except Exception as exc:
                errors.append(exc)

        threads = [
            threading.Thread(target=consume),
            threading.Thread(target=consume),
        ]

        for thread in threads:
            thread.start()

        for thread in threads:
            thread.join()

        self.assertEqual(errors, [])
        self.assertEqual(results.count(True), 1)
        self.assertEqual(results.count(False), 1)

    def test_concurrent_delivery_creation_accepts_only_one_request(self):
        worker_count = 20
        barrier = threading.Barrier(worker_count)

        results = []
        errors = []
        lock = threading.Lock()

        def create_delivery():
            try:
                barrier.wait()

                result = self.store.create_delivery(
                    TX_HASH,
                    "request-concurrent-001",
                    "resource-concurrent-001",
                )

                with lock:
                    results.append(result)

            except Exception as exc:
                with lock:
                    errors.append(exc)

        threads = [
            threading.Thread(target=create_delivery)
            for _ in range(worker_count)
        ]

        for thread in threads:
            thread.start()

        for thread in threads:
            thread.join()

        self.assertEqual(errors, [])

        self.assertEqual(
            sum(result["result"] == "created" for result in results),
            1,
        )

        self.assertEqual(
            sum(result["result"] == "existing" for result in results),
            worker_count - 1,
        )

        self.assertEqual(
            self.store.get_delivery(TX_HASH)["status"],
            "PENDING",
        )

    def test_concurrent_same_payment_cannot_unlock_different_resources(self):
        worker_count = 20
        barrier = threading.Barrier(worker_count)

        results = []
        errors = []
        lock = threading.Lock()

        def create_delivery(index):
            try:
                barrier.wait()

                result = self.store.create_delivery(
                    TX_HASH,
                    f"request-{index:03d}",
                    f"resource-{index:03d}",
                )

                with lock:
                    results.append(result)

            except Exception as exc:
                with lock:
                    errors.append(exc)

        threads = [
            threading.Thread(target=create_delivery, args=(index,))
            for index in range(worker_count)
        ]

        for thread in threads:
            thread.start()

        for thread in threads:
            thread.join()

        self.assertEqual(errors, [])

        self.assertEqual(
            sum(result["result"] == "created" for result in results),
            1,
        )

        self.assertEqual(
            sum(result["result"] == "conflict" for result in results),
            worker_count - 1,
        )

    def test_concurrent_completion_accepts_only_one_response(self):
        self.store.create_delivery(
            TX_HASH,
            "request-completion-001",
            "resource-completion-001",
        )

        worker_count = 20
        barrier = threading.Barrier(worker_count)

        results = []
        errors = []
        lock = threading.Lock()

        def complete_delivery(index):
            try:
                barrier.wait()

                worker_id = f"worker-{index}"

                claim = self.store.claim_delivery(
                    TX_HASH,
                    worker_id,
                    now_ms=1000,
                    lease_duration_ms=60000,
                )

                if claim is None:
                    result = False
                else:
                    result = self.store.complete_delivery_with_lease(
                        TX_HASH,
                        worker_id,
                        claim["fencing_token"],
                        {
                            "status": "success",
                            "worker": index,
                        },
                        now_ms=1001,
                    )

                with lock:
                    results.append(result)

            except Exception as exc:
                with lock:
                    errors.append(exc)

        threads = [
            threading.Thread(
                target=complete_delivery,
                args=(index,),
            )
            for index in range(worker_count)
        ]

        for thread in threads:
            thread.start()

        for thread in threads:
            thread.join()

        self.assertEqual(errors, [])
        self.assertEqual(results.count(True), 1)
        self.assertEqual(results.count(False), worker_count - 1)

        saved_delivery = self.store.get_delivery(TX_HASH)

        self.assertEqual(saved_delivery["status"], "DELIVERED")
        self.assertIn("worker", saved_delivery["response"])

    # --------------------------------------------------
    # CREACION DE ENTREGAS
    # --------------------------------------------------

    def test_create_delivery_starts_pending(self):
        result = self.store.create_delivery(
            TX_HASH,
            "request-001",
            "resource-001",
        )

        self.assertEqual(result["result"], "created")
        self.assertEqual(result["status"], "PENDING")

    def test_same_payment_cannot_unlock_another_resource(self):
        self.store.create_delivery(
            TX_HASH,
            "request-001",
            "resource-001",
        )

        result = self.store.create_delivery(
            TX_HASH,
            "request-002",
            "resource-002",
        )

        self.assertEqual(result["result"], "conflict")

    def test_same_delivery_can_be_retrieved(self):
        self.store.create_delivery(
            TX_HASH,
            "request-001",
            "resource-001",
        )

        result = self.store.create_delivery(
            TX_HASH,
            "request-001",
            "resource-001",
        )

        self.assertEqual(result["result"], "existing")
        self.assertEqual(result["status"], "PENDING")
        self.assertEqual(result["resource_id"], "resource-001")

    # --------------------------------------------------
    # COMPLETADO Y RECUPERACION DE ENTREGAS
    # --------------------------------------------------

    def test_complete_delivery_persists_response(self):
        self.store.create_delivery(
            TX_HASH,
            "request-001",
            "resource-001",
        )

        response = {
            "status": "success",
            "content": "recurso autorizado",
        }

        claim = self.store.claim_delivery(
            TX_HASH,
            "worker-persist",
            now_ms=1000,
            lease_duration_ms=60000,
        )

        self.assertIsNotNone(claim)

        completed = self.store.complete_delivery_with_lease(
            TX_HASH,
            "worker-persist",
            claim["fencing_token"],
            response,
            now_ms=1001,
        )

        result = self.store.get_delivery(TX_HASH)

        self.assertTrue(completed)
        self.assertEqual(result["status"], "DELIVERED")
        self.assertEqual(result["response"], response)

    def test_completed_delivery_cannot_be_completed_again(self):
        self.store.create_delivery(
            TX_HASH,
            "request-001",
            "resource-001",
        )

        claim = self.store.claim_delivery(
            TX_HASH,
            "worker-first",
            now_ms=1000,
            lease_duration_ms=60000,
        )

        self.assertIsNotNone(claim)

        first_result = self.store.complete_delivery_with_lease(
            TX_HASH,
            "worker-first",
            claim["fencing_token"],
            {"status": "success"},
            now_ms=1001,
        )

        second_result = self.store.complete_delivery_with_lease(
            TX_HASH,
            "worker-first",
            claim["fencing_token"],
            {"status": "changed"},
            now_ms=1002,
        )

        self.assertTrue(first_result)
        self.assertFalse(second_result)

        result = self.store.get_delivery(TX_HASH)

        self.assertEqual(
            result["response"],
            {"status": "success"},
        )

    # --------------------------------------------------
    # SEGURIDAD: PAGOS YA CONSUMIDOS
    # --------------------------------------------------

    def test_previously_consumed_payment_cannot_create_delivery(self):
        self.assertTrue(
            self.store.consume_transaction(TX_HASH)
        )

        result = self.store.create_delivery(
            TX_HASH,
            "request-002",
            "resource-002",
        )

        self.assertEqual(result["result"], "conflict")
        self.assertIsNone(
            self.store.get_delivery(TX_HASH)
        )


    def test_request_id_cannot_be_reused_with_another_payment(self):
        first_hash = "A" * 64
        second_hash = "B" * 64

        first = self.store.create_delivery(
            first_hash,
            "request-unique-001",
            "resource-001",
        )

        second = self.store.create_delivery(
            second_hash,
            "request-unique-001",
            "resource-001",
        )

        self.assertEqual(first["result"], "created")
        self.assertEqual(second["result"], "conflict")
        self.assertIsNone(self.store.get_delivery(second_hash))


if __name__ == "__main__":
    unittest.main()


