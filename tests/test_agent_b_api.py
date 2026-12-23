from decimal import Decimal
from pathlib import Path
import tempfile
import unittest

from agent_b_api import (
    PAYMENT_HEADER,
    REQUEST_ID_HEADER,
    create_agent_b_app,
)

from payment_models import (
    Asset,
    PaymentRequest,
    PaymentVerificationResult,
)
from migrations.core003_runner import create_core003_database
from payment_store import PaymentStore


ISSUER = "rG1QQv2nh2gr7RCZ1P8YYcBUKCCN633jCn"
DESTINATION = "rG1QQv2nh2gr7RCZ1P8YYcBUKCCN633jCn"
SOURCE = "rG1QQv2nh2gr7RCZ1P8YYcBUKCCN633jCn"
TX_HASH = "A" * 64
REQUEST_ID = "550e8400-e29b-41d4-a716-446655440000"


class FakeEngine:
    def __init__(self, verified=True):
        self.verified = verified
        self.requests = []

    def verify_payment(self, request):
        self.requests.append(request)
        return PaymentVerificationResult(
            verified=self.verified,
            tx_hash=request.tx_hash,
            transaction_result="tesSUCCESS" if self.verified else "tecPATH_DRY",
            ledger_index=123 if self.verified else None,
            delivered_amount=request.amount if self.verified else None,
            reason=None if self.verified else "El pago no fue aceptado",
        )


class AgentBApiTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.database_path = Path(self.temp_dir.name) / "agent_b.sqlite3"
        create_core003_database(self.database_path)
        self.store = PaymentStore(self.database_path)

        self.engine = FakeEngine()
        self.payment = PaymentRequest(
            amount=Decimal("2.5"),
            asset=Asset("RLUSD", issuer=ISSUER),
            destination=DESTINATION,
        )

        self.client = create_agent_b_app(
            self.engine,
            self.payment,
            resource_id="premium-report-001",
            expected_source=SOURCE,
            payment_store=self.store,
        ).test_client()

    def tearDown(self):
        self.temp_dir.cleanup()

    def test_missing_payment_returns_machine_readable_402_terms(self):
        response = self.client.get(
            "/resource",
            headers={
                REQUEST_ID_HEADER: REQUEST_ID,
            },
        )

        self.assertEqual(response.status_code, 402)
        body = response.get_json()
        self.assertEqual(body["error"], "payment_required")
        self.assertEqual(body["payment"]["asset"]["currency"], "RLUSD")
        self.assertEqual(body["payment"]["network"], "XRPL Testnet")


    def test_verified_payment_grants_resource_once(self):
        response = self.client.get(
            "/resource",
            headers={
                PAYMENT_HEADER: TX_HASH,
                REQUEST_ID_HEADER: REQUEST_ID,
            },
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()["status"], "payment_verified")
        self.assertEqual(self.engine.requests[0].source, SOURCE)

        replay = self.client.get(
            "/resource",
            headers={
                PAYMENT_HEADER: TX_HASH,
                REQUEST_ID_HEADER: REQUEST_ID,
            },
        )

        self.assertEqual(replay.status_code, 200)
        self.assertEqual(
            replay.get_json(),
            response.get_json(),
        )

    def test_same_payment_with_different_request_id_returns_conflict(self):
        first_response = self.client.get(
            "/resource",
            headers={
                PAYMENT_HEADER: TX_HASH,
                REQUEST_ID_HEADER: REQUEST_ID,
            },
        )

        self.assertEqual(first_response.status_code, 200)

        different_request_id = "550e8400-e29b-41d4-a716-446655440001"

        second_response = self.client.get(
            "/resource",
            headers={
                PAYMENT_HEADER: TX_HASH,
                REQUEST_ID_HEADER: different_request_id,
            },
        )

        self.assertEqual(second_response.status_code, 409)
        self.assertEqual(
            second_response.get_json()["error"],
            "payment_request_conflict",
        )

    def test_unverified_payment_is_not_consumed(self):
        client = create_agent_b_app(
            FakeEngine(verified=False),
            self.payment,
            resource_id="premium-report-001",
            payment_store=self.store,
        ).test_client()

        response = client.get(
            "/resource",
            headers={
                PAYMENT_HEADER: TX_HASH,
                REQUEST_ID_HEADER: REQUEST_ID,
            },
        )

        self.assertEqual(response.status_code, 402)
        self.assertFalse(self.store.is_transaction_used(TX_HASH))

    def test_same_request_id_with_different_payment_returns_conflict(self):
        first_response = self.client.get(
            "/resource",
            headers={
                PAYMENT_HEADER: TX_HASH,
                REQUEST_ID_HEADER: REQUEST_ID,
            },
        )
        self.assertEqual(first_response.status_code, 200)

        different_tx_hash = "B" * 64

        second_response = self.client.get(
            "/resource",
            headers={
                PAYMENT_HEADER: different_tx_hash,
                REQUEST_ID_HEADER: REQUEST_ID,
            },
        )

        self.assertEqual(second_response.status_code, 409)
        self.assertEqual(
            second_response.get_json()["error"],
            "payment_request_conflict",
        )

    def test_pending_delivery_is_recovered_by_retry(self):
        pending_hash = "C" * 64
        pending_request_id = "550e8400-e29b-41d4-a716-446655440002"

        created = self.store.create_delivery(
            pending_hash,
            pending_request_id,
            "premium-report-001",
        )

        self.assertEqual(created["result"], "created")
        self.assertEqual(created["status"], "PENDING")

        pending = self.store.get_delivery(pending_hash)
        self.assertEqual(pending["status"], "PENDING")

        response = self.client.get(
            "/resource",
            headers={
                PAYMENT_HEADER: pending_hash,
                REQUEST_ID_HEADER: pending_request_id,
            },
        )

        self.assertEqual(response.status_code, 200)

        recovered = self.store.get_delivery(pending_hash)
        self.assertEqual(recovered["status"], "DELIVERED")
        self.assertEqual(recovered["response"], response.get_json())

        replay = self.client.get(
            "/resource",
            headers={
                PAYMENT_HEADER: pending_hash,
                REQUEST_ID_HEADER: pending_request_id,
            },
        )

        self.assertEqual(replay.status_code, 200)
        self.assertEqual(replay.get_json(), response.get_json())

    def test_used_payment_stays_blocked_after_app_recreation(self):
        first_response = self.client.get(
            "/resource",
            headers={
                PAYMENT_HEADER: TX_HASH,
                REQUEST_ID_HEADER: REQUEST_ID,
            },
        )


        self.assertEqual(first_response.status_code, 200)

        reopened_store = PaymentStore(self.database_path)
        second_client = create_agent_b_app(
            FakeEngine(),
            self.payment,
            resource_id="premium-report-001",
            payment_store=reopened_store,
        ).test_client()

        replay = second_client.get(
            "/resource",
            headers={
                PAYMENT_HEADER: TX_HASH,
                REQUEST_ID_HEADER: REQUEST_ID,
            },
        )

        self.assertEqual(replay.status_code, 200)
        self.assertEqual(
            replay.get_json(),
            first_response.get_json(),
        )

    def test_invalid_hash_is_rejected(self):
        response = self.client.get(
            "/resource",
            headers={
                PAYMENT_HEADER: "INVALID",
                REQUEST_ID_HEADER: REQUEST_ID,
            },
        )

        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.get_json()["error"], "invalid_payment_hash")


    def test_active_lease_returns_503_without_delivering_resource(self):
        clock = {"now": 1000}

        created = self.store.create_delivery(
            TX_HASH,
            REQUEST_ID,
            "premium-report-001",
        )
        self.assertEqual(created["result"], "created")

        claim = self.store.claim_delivery(
            TX_HASH,
            "worker-already-processing",
            now_ms=clock["now"],
            lease_duration_ms=10000,
        )
        self.assertIsNotNone(claim)

        app = create_agent_b_app(
            self.engine,
            self.payment,
            resource_id="premium-report-001",
            expected_source=SOURCE,
            payment_store=self.store,
            clock_ms=lambda: clock["now"],
            lease_duration_ms=10000,
        )

        response = app.test_client().get(
            "/resource",
            headers={
                PAYMENT_HEADER: TX_HASH,
                REQUEST_ID_HEADER: REQUEST_ID,
            },
        )

        self.assertEqual(response.status_code, 503)
        self.assertEqual(
            response.get_json()["error"],
            "delivery_in_progress",
        )
        self.assertEqual(response.headers["Retry-After"], "1")

        delivery = self.store.get_delivery(TX_HASH)

        self.assertEqual(delivery["status"], "PROCESSING")
        self.assertEqual(
            delivery["lease_owner"],
            "worker-already-processing",
        )
        self.assertIsNone(delivery["response"])


    def test_retry_recovers_delivery_after_lease_expires(self):
        clock = {"now": 1000}

        self.store.create_delivery(
            TX_HASH,
            REQUEST_ID,
            "premium-report-001",
        )

        first_claim = self.store.claim_delivery(
            TX_HASH,
            "worker-first",
            now_ms=clock["now"],
            lease_duration_ms=10000,
        )
        self.assertIsNotNone(first_claim)

        app = create_agent_b_app(
            self.engine,
            self.payment,
            resource_id="premium-report-001",
            expected_source=SOURCE,
            payment_store=self.store,
            clock_ms=lambda: clock["now"],
            lease_duration_ms=10000,
        )

        client = app.test_client()

        first_response = client.get(
            "/resource",
            headers={
                PAYMENT_HEADER: TX_HASH,
                REQUEST_ID_HEADER: REQUEST_ID,
            },
        )

        self.assertEqual(first_response.status_code, 503)

        # El lease vence exactamente en el instante 11000.
        clock["now"] = 11000

        retry = client.get(
            "/resource",
            headers={
                PAYMENT_HEADER: TX_HASH,
                REQUEST_ID_HEADER: REQUEST_ID,
            },
        )

        self.assertEqual(retry.status_code, 200)
        self.assertEqual(
            retry.get_json()["status"],
            "payment_verified",
        )

        delivery = self.store.get_delivery(TX_HASH)

        self.assertEqual(delivery["status"], "DELIVERED")
        self.assertEqual(delivery["attempt_count"], 2)
        self.assertEqual(delivery["response"], retry.get_json())


    def test_stale_worker_cannot_complete_after_lease_recovery(self):
        clock = {"now": 1000}

        self.store.create_delivery(
            TX_HASH,
            REQUEST_ID,
            "premium-report-001",
        )

        first_claim = self.store.claim_delivery(
            TX_HASH,
            "worker-old",
            now_ms=clock["now"],
            lease_duration_ms=10000,
        )
        self.assertIsNotNone(first_claim)

        clock["now"] = 11000

        second_claim = self.store.claim_delivery(
            TX_HASH,
            "worker-new",
            now_ms=clock["now"],
            lease_duration_ms=10000,
        )
        self.assertIsNotNone(second_claim)

        self.assertGreater(
            second_claim["fencing_token"],
            first_claim["fencing_token"],
        )

        stale_result = self.store.complete_delivery_with_lease(
            TX_HASH,
            "worker-old",
            first_claim["fencing_token"],
            {"status": "stale"},
            now_ms=11001,
        )

        self.assertFalse(stale_result)

        delivery = self.store.get_delivery(TX_HASH)

        self.assertEqual(delivery["status"], "PROCESSING")
        self.assertEqual(delivery["lease_owner"], "worker-new")
        self.assertIsNone(delivery["response"])

        valid_result = self.store.complete_delivery_with_lease(
            TX_HASH,
            "worker-new",
            second_claim["fencing_token"],
            {"status": "success"},
            now_ms=11002,
        )

        self.assertTrue(valid_result)

        delivery = self.store.get_delivery(TX_HASH)

        self.assertEqual(delivery["status"], "DELIVERED")
        self.assertEqual(delivery["response"], {"status": "success"})


    def test_delivered_resource_is_replayed_without_new_attempt(self):
        first_response = self.client.get(
            "/resource",
            headers={
                PAYMENT_HEADER: TX_HASH,
                REQUEST_ID_HEADER: REQUEST_ID,
            },
        )

        self.assertEqual(first_response.status_code, 200)

        before = self.store.get_delivery(TX_HASH)
        self.assertEqual(before["status"], "DELIVERED")
        self.assertEqual(before["attempt_count"], 1)

        replay = self.client.get(
            "/resource",
            headers={
                PAYMENT_HEADER: TX_HASH,
                REQUEST_ID_HEADER: REQUEST_ID,
            },
        )

        self.assertEqual(replay.status_code, 200)
        self.assertEqual(replay.get_json(), first_response.get_json())

        after = self.store.get_delivery(TX_HASH)

        self.assertEqual(after["status"], "DELIVERED")
        self.assertEqual(after["attempt_count"], 1)
        self.assertEqual(after["fencing_token"], before["fencing_token"])
        self.assertEqual(after["response"], before["response"])


if __name__ == "__main__":
    unittest.main()




