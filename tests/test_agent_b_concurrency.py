from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
import tempfile
import unittest
from pathlib import Path

from agent_b_api import create_agent_b_app, PAYMENT_HEADER, REQUEST_ID_HEADER
from migrations.core003_runner import create_core003_database
from payment_models import Asset, PaymentRequest
from payment_store import PaymentStore
from tests.test_agent_b_api import FakeEngine, ISSUER, DESTINATION, SOURCE, TX_HASH, REQUEST_ID


class AgentBConcurrencyTests(unittest.TestCase):

    def test_twenty_simultaneous_requests_produce_one_delivery(self):
        from threading import Event

        worker_count = 20

        class BlockingPaymentStore(PaymentStore):
            def __init__(self, database):
                super().__init__(database)
                self.completion_started = Event()
                self.release_completion = Event()

            def complete_delivery_with_lease(
                self,
                tx_hash,
                worker_id,
                fencing_token,
                response,
                *,
                now_ms,
            ):
                self.completion_started.set()

                if not self.release_completion.wait(timeout=15):
                    raise TimeoutError("Timeout esperando liberar la entrega")

                return super().complete_delivery_with_lease(
                    tx_hash,
                    worker_id,
                    fencing_token,
                    response,
                    now_ms=now_ms,
                )

        with tempfile.TemporaryDirectory() as temp_dir:
            database = Path(temp_dir) / "concurrency.sqlite3"
            create_core003_database(database)
            store = BlockingPaymentStore(database)
            engine = FakeEngine()

            payment = PaymentRequest(
                amount=__import__("decimal").Decimal("2.5"),
                asset=Asset("RLUSD", issuer=ISSUER),
                destination=DESTINATION,
            )

            app = create_agent_b_app(
                engine,
                payment,
                resource_id="premium-report-001",
                expected_source=SOURCE,
                payment_store=store,
            )

            def send_request():
                with app.test_client() as client:
                    return client.get(
                        "/resource",
                        headers={
                            PAYMENT_HEADER: TX_HASH,
                            REQUEST_ID_HEADER: REQUEST_ID,
                        },
                    )

            with ThreadPoolExecutor(max_workers=worker_count) as executor:
                first_future = executor.submit(send_request)

                self.assertTrue(
                    store.completion_started.wait(timeout=10),
                    "El primer worker no alcanzo la fase de completion",
                )

                try:
                    blocked_futures = [
                        executor.submit(send_request)
                        for _ in range(worker_count - 1)
                    ]

                    blocked_responses = [
                        future.result(timeout=15)
                        for future in blocked_futures
                    ]

                    self.assertEqual(
                        [response.status_code for response in blocked_responses],
                        [503] * (worker_count - 1),
                    )

                    for response in blocked_responses:
                        self.assertEqual(
                            response.get_json()["error"],
                            "delivery_in_progress",
                        )

                finally:
                    store.release_completion.set()

                first_response = first_future.result(timeout=15)

                self.assertEqual(first_response.status_code, 200)

                expected_body = first_response.get_json()

                retry_futures = [
                    executor.submit(send_request)
                    for _ in range(worker_count - 1)
                ]

                retry_responses = [
                    future.result(timeout=15)
                    for future in retry_futures
                ]

                self.assertEqual(
                    [response.status_code for response in retry_responses],
                    [200] * (worker_count - 1),
                )

                for response in retry_responses:
                    self.assertEqual(response.get_json(), expected_body)

            delivery = store.get_delivery(TX_HASH)

            self.assertIsNotNone(delivery)
            self.assertEqual(delivery["status"], "DELIVERED")
            self.assertEqual(delivery["response"], expected_body)
            self.assertEqual(delivery["attempt_count"], 1)

            self.assertEqual(len(engine.requests), 1 + 19 + 19)

            print("\\nSolicitudes totales: 20")
            print("Primer worker: 200")
            print("Solicitudes durante lease activa: 19 x 503")
            print("Reintentos recuperados: 19 x 200")
            print(f"Verificaciones del motor: {len(engine.requests)}")
            print(f"Intentos de entrega: {delivery['attempt_count']}")
            print("CONCURRENCIA Y RECUPERACION DETERMINISTA: OK")


    def test_twenty_request_ids_competing_for_same_payment(self):
        worker_count = 20

        with tempfile.TemporaryDirectory() as temp_dir:
            database = Path(temp_dir) / "competing.sqlite3"
            create_core003_database(database)
            store = PaymentStore(database)
            engine = FakeEngine()

            payment = PaymentRequest(
                amount=__import__("decimal").Decimal("2.5"),
                asset=Asset("RLUSD", issuer=ISSUER),
                destination=DESTINATION,
            )

            app = create_agent_b_app(
                engine,
                payment,
                resource_id="premium-report-001",
                expected_source=SOURCE,
                payment_store=store,
            )

            barrier = Barrier(worker_count)

            def send_request(index):
                request_id = (
                    f"550e8400-e29b-41d4-a716-{index:012x}"
                )

                with app.test_client() as client:
                    barrier.wait(timeout=15)
                    response = client.get(
                        "/resource",
                        headers={
                            PAYMENT_HEADER: TX_HASH,
                            REQUEST_ID_HEADER: request_id,
                        },
                    )
                    return request_id, response

            with ThreadPoolExecutor(max_workers=worker_count) as executor:
                futures = [
                    executor.submit(send_request, index)
                    for index in range(worker_count)
                ]
                results = [
                    future.result(timeout=30)
                    for future in futures
                ]

            winners = [
                (request_id, response)
                for request_id, response in results
                if response.status_code == 200
            ]

            conflicts = [
                response
                for _, response in results
                if response.status_code == 409
            ]

            self.assertEqual(len(winners), 1)
            self.assertEqual(len(conflicts), worker_count - 1)

            for response in conflicts:
                self.assertEqual(
                    response.get_json()["error"],
                    "payment_request_conflict",
                )

            winning_request_id = winners[0][0]
            delivery = store.get_delivery(TX_HASH)

            self.assertEqual(
                delivery["request_id"],
                winning_request_id,
            )
            self.assertEqual(delivery["status"], "DELIVERED")
            self.assertEqual(len(engine.requests), worker_count)

            print(f"Solicitudes competidoras: {worker_count}")
            print(f"Ganadoras: {len(winners)}")
            print(f"Conflictos: {len(conflicts)}")
            print("CONCURRENCIA CON REQUEST ID DIFERENTES: OK")


if __name__ == "__main__":
    unittest.main()

