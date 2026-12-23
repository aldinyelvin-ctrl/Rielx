import tempfile
import unittest
from pathlib import Path

from migrations.core003_runner import create_core003_database
from payment_store import PaymentStore
from tests.test_agent_b_api import TX_HASH, REQUEST_ID


class FakeExternalService:
    """Simula un proveedor externo que respeta claves de idempotencia."""

    def __init__(self):
        self.operations = {}
        self.invocations = 0
        self.actual_effects = 0

    def deliver(self, idempotency_key):
        self.invocations += 1

        if idempotency_key in self.operations:
            return self.operations[idempotency_key]

        self.actual_effects += 1

        result = {
            "status": "resource_delivered",
            "resource_id": "premium-report-001",
        }

        self.operations[idempotency_key] = result
        return result


class ExternalIdempotencyTests(unittest.TestCase):

    def test_retry_after_external_effect_does_not_duplicate_delivery(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            database = Path(temp_dir) / "external_idempotency.sqlite3"
            create_core003_database(database)
            store = PaymentStore(database)
            external = FakeExternalService()

            created = store.create_delivery(
                tx_hash=TX_HASH,
                request_id=REQUEST_ID,
                resource_id="premium-report-001",
            )

            self.assertEqual(created["result"], "created")

            # Primer trabajador adquiere el lease.
            first_claim = store.claim_delivery(
                TX_HASH,
                "worker-1",
                now_ms=1_000,
                lease_duration_ms=100,
            )

            self.assertIsNotNone(first_claim)

            # Clave estable: no depende del trabajador ni del intento.
            idempotency_key = (
                f"rielx:delivery:{TX_HASH}:premium-report-001"
            )

            # El servicio externo realiza la entrega.
            first_result = external.deliver(idempotency_key)

            self.assertEqual(external.actual_effects, 1)

            # SIMULACIÓN DE CAÍDA:
            # El primer trabajador desaparece antes de guardar DELIVERED.
            # No llamamos a complete_delivery_with_lease.

            pending = store.get_delivery(TX_HASH)

            self.assertEqual(pending["status"], "PROCESSING")

            # El lease expira. Un segundo trabajador recupera la operación.
            second_claim = store.claim_delivery(
                TX_HASH,
                "worker-2",
                now_ms=1_100,
                lease_duration_ms=100,
            )

            self.assertIsNotNone(second_claim)
            self.assertEqual(
                second_claim["fencing_token"],
                first_claim["fencing_token"] + 1,
            )

            # El proveedor recibe la misma clave y devuelve el resultado
            # anterior sin ejecutar una segunda entrega.
            second_result = external.deliver(idempotency_key)

            self.assertEqual(first_result, second_result)
            self.assertEqual(external.invocations, 2)
            self.assertEqual(external.actual_effects, 1)

            # El segundo trabajador registra el resultado recuperado.
            completed = store.complete_delivery_with_lease(
                TX_HASH,
                "worker-2",
                second_claim["fencing_token"],
                second_result,
                now_ms=1_101,
            )

            self.assertTrue(completed)

            final_delivery = store.get_delivery(TX_HASH)

            self.assertEqual(final_delivery["status"], "DELIVERED")
            self.assertEqual(final_delivery["attempt_count"], 2)
            self.assertEqual(final_delivery["response"], first_result)

            print("\nSIMULACION DE CAIDA: OK")
            print("Invocaciones al servicio externo:", external.invocations)
            print("Entregas externas reales:", external.actual_effects)
            print("Intentos registrados:", final_delivery["attempt_count"])
            print("Fencing token final:", final_delivery["fencing_token"])
            print("Estado final:", final_delivery["status"])
            print("ENTREGA IDEMPOTENTE: OK")


if __name__ == "__main__":
    unittest.main()
