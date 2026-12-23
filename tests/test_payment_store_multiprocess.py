import multiprocessing
import queue
import tempfile
import unittest
from pathlib import Path
from contextlib import closing

from migrations.core003_runner import create_core003_database
from payment_store import PaymentStore
from tests.test_agent_b_api import TX_HASH, REQUEST_ID


def claim_from_process(database_path, barrier, results, worker_number):
    """Cada proceso abre su propia conexión y compite por el mismo lease."""
    try:
        store = PaymentStore(database_path)

        barrier.wait(timeout=40)

        claim = store.claim_delivery(
            TX_HASH,
            f"process-worker-{worker_number}",
            now_ms=1_000_000,
            lease_duration_ms=30_000,
        )

        results.put({
            "worker": worker_number,
            "claimed": claim is not None,
        })

    except Exception as exc:
        results.put({
            "worker": worker_number,
            "error": repr(exc),
        })


class PaymentStoreMultiprocessTests(unittest.TestCase):

    def test_twenty_processes_compete_for_one_delivery(self):
        worker_count = 20
        context = multiprocessing.get_context("spawn")

        with tempfile.TemporaryDirectory() as temp_dir:
            database = Path(temp_dir) / "multiprocess.sqlite3"

            # Preparar la base temporal antes de iniciar los procesos.
            create_core003_database(database)
            store = PaymentStore(database)

            created = store.create_delivery(
                tx_hash=TX_HASH,
                request_id=REQUEST_ID,
                resource_id="multiprocess-test-resource",
            )

            self.assertEqual(created["result"], "created")
            self.assertEqual(created["status"], "PENDING")

            barrier = context.Barrier(worker_count)
            results = context.Queue()

            processes = [
                context.Process(
                    target=claim_from_process,
                    args=(str(database), barrier, results, index),
                )
                for index in range(worker_count)
            ]

            try:
                for process in processes:
                    process.start()

                for process in processes:
                    process.join(timeout=60)

                for process in processes:
                    if process.is_alive():
                        process.terminate()
                        process.join(timeout=5)

                self.assertTrue(
                    all(not process.is_alive() for process in processes),
                    "Hay procesos que no terminaron.",
                )

                self.assertEqual(
                    [process.exitcode for process in processes],
                    [0] * worker_count,
                    "Uno o más procesos terminaron con error.",
                )

                outcomes = []

                for _ in range(worker_count):
                    try:
                        outcomes.append(results.get(timeout=10))
                    except queue.Empty:
                        self.fail("Faltan resultados de procesos.")

                errors = [
                    result for result in outcomes
                    if "error" in result
                ]

                self.assertEqual(
                    errors,
                    [],
                    f"Errores durante la competencia: {errors}",
                )

                winners = [
                    result for result in outcomes
                    if result["claimed"]
                ]

                self.assertEqual(
                    len(winners),
                    1,
                    "Más de un proceso obtuvo el lease.",
                )

                final_delivery = store.get_delivery(TX_HASH)

                self.assertIsNotNone(final_delivery)
                self.assertEqual(final_delivery["status"], "PROCESSING")
                self.assertEqual(final_delivery["fencing_token"], 1)
                self.assertEqual(final_delivery["attempt_count"], 1)

                with closing(store._connect()) as connection:
                    integrity = connection.execute(
                        "PRAGMA integrity_check"
                    ).fetchone()[0]

                    foreign_keys = connection.execute(
                        "PRAGMA foreign_key_check"
                    ).fetchall()

                self.assertEqual(integrity, "ok")
                self.assertEqual(foreign_keys, [])

                print("\nPROCESOS INDEPENDIENTES:", worker_count)
                print("PROCESOS GANADORES:", len(winners))
                print("FENCING TOKEN:", final_delivery["fencing_token"])
                print("INTENTOS:", final_delivery["attempt_count"])
                print("INTEGRIDAD SQLITE:", integrity)
                print("FOREIGN KEYS:", len(foreign_keys))
                print("CONCURRENCIA MULTIPROCESO: OK")

            finally:
                for process in processes:
                    if process.is_alive():
                        process.terminate()
                        process.join(timeout=5)

                results.close()
                results.join_thread()


if __name__ == "__main__":
    unittest.main()
