"""Unit tests for payment endpoints (mock flow and real flow routing)."""

import hashlib
import hmac
import json
import os
import shutil
import tempfile
import time
from pathlib import Path
import unittest
from unittest.mock import MagicMock, patch
from absl.testing import flagsaver
from fastapi.testclient import TestClient
import stripe

from testing.base import BaseTestCase
from api_server import app
from api_server.payments import _is_mock_payment_mode
import api_server.payments as payments
import object_registry


type _JsonScalar = str | int | float | bool | None
type _JsonValue = _JsonScalar | dict[str, "_JsonValue"] | list["_JsonValue"]


def _stripe_session(values: dict[str, _JsonValue]) -> stripe.checkout.Session:
    return stripe.checkout.Session.construct_from(values, key="sk_test_example")


def _stripe_event(values: dict[str, _JsonValue]) -> stripe.Event:
    return stripe.Event.construct_from(values, key="sk_test_example")


def _signed_webhook_headers(payload: bytes, secret: str) -> dict[str, str]:
    timestamp = int(time.time())
    signed_payload = f"{timestamp}.".encode("utf-8") + payload
    signature = hmac.new(secret.encode("utf-8"), signed_payload, hashlib.sha256).hexdigest()
    return {"stripe-signature": f"t={timestamp},v1={signature}"}


class TestPaymentsFlow(BaseTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.enterContext(flagsaver.flagsaver(allow_mock_payments=True, testing_use_local=True))
        self.test_dir = tempfile.mkdtemp()
        object_registry.theater_manager.base_dir = Path(self.test_dir).resolve()
        object_registry.theater_manager.base_dir.mkdir(parents=True, exist_ok=True)
        object_registry.db.is_live = False
        object_registry.db.db_path = Path(self.test_dir) / "test_payments.db"
        object_registry.db._init_db()

        self.client = TestClient(app)

        # Register a test user
        self.username = f"payuser_{os.urandom(4).hex()}"
        self.email = f"{self.username}@example.com"
        reg_res = self.client.post("/api/auth/register", json={
            "age_attested": True,
            "username": self.username,
            "email": self.email,
            "password": "Password123!"
        })
        self.assertEqual(reg_res.status_code, 200)

    def tearDown(self) -> None:
        super().tearDown()
        shutil.rmtree(self.test_dir, ignore_errors=True)

    def test_mock_mode_detection(self):
        """Verify _is_mock_payment_mode returns True under testing flag or mock payment method."""
        self.assertTrue(_is_mock_payment_mode("card_mock"))
        orig_test_flag = object_registry.FLAGS.testing_use_local
        try:
            object_registry.FLAGS.testing_use_local = True
            self.assertTrue(_is_mock_payment_mode("anything"))
        finally:
            object_registry.FLAGS.testing_use_local = orig_test_flag

    def test_buy_credits_mock_success(self):
        """Verify buy_credits completes mock purchase and adds user credits."""
        res = self.client.post("/api/payments/buy-credits", json={
            "package_id": "starter",
            "card_number": "4242424242424242",
            "card_exp": "12/28",
            "card_cvc": "123",
            "card_name": "Test User",
            "payment_method": "card_mock"
        })
        self.assertEqual(res.status_code, 200)
        data = res.json()
        self.assertEqual(data["status"], "ok")
        self.assertEqual(data["credits_added"], 100.0)

    def test_package_checkout_uses_configured_stripe_price_id(self):
        """Predefined packs must use Stripe Price objects, never ad-hoc prices."""
        checkout_session = MagicMock(id="cs_pro", url="https://checkout.example/pro")
        with patch.dict(os.environ, {"STRIPE_SECRET_KEY": "sk_test_example", "PUBLIC_BASE_URL": "https://narratron.example"}), \
             patch("api_server.payments.stripe.checkout.Session.create", return_value=checkout_session) as create:
            object_registry.FLAGS.allow_mock_payments = False
            object_registry.FLAGS.testing_use_local = False
            response = self.client.post(
                "/api/payments/buy-credits",
                json={"package_id": "pro", "payment_method": "stripe_checkout"},
                headers={"Host": "evil.example"},
            )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            create.call_args.kwargs["success_url"],
            "https://narratron.example/deploy?payment=success&session_id={CHECKOUT_SESSION_ID}",
        )
        self.assertEqual(
            create.call_args.kwargs["cancel_url"],
            "https://narratron.example/deploy?payment=cancelled",
        )
        self.assertEqual(create.call_args.kwargs["line_items"], [{
            "price": "price_1TzbisRjBSgVFVM6Jmyk0IcL", "quantity": 1,
        }])
        self.assertNotIn("payment_method_types", create.call_args.kwargs)

    def test_native_checkout_uses_the_catalog_and_credits_only_after_settlement(self) -> None:
        native = TestClient(app)
        self.assertEqual(native.get("/api/payments/packages").status_code, 401)
        login = native.post(
            "/api/auth/login",
            json={"username_or_email": self.username, "password": "Password123!"},
            headers={"X-Narratron-Client": "native"},
        )
        headers = {"Authorization": f"Bearer {login.json()['auth_token']}", "X-Narratron-Client": "native"}
        user = login.json()["user"]
        object_registry.FLAGS.allow_mock_payments = False
        object_registry.FLAGS.testing_use_local = False
        session = _stripe_session({
            "id": "cs_test_native",
            "object": "checkout.session",
            "url": "https://checkout.stripe.com/c/pay/cs_test_native",
            "amount_total": 1800,
            "currency": "usd",
        })
        with (
            patch.dict(os.environ, {
                "STRIPE_SECRET_KEY": "sk_test_example",
                "STRIPE_PRO_PRICE_ID": "price_test_pro",
                "PUBLIC_BASE_URL": "https://narratron.example",
            }),
            patch("api_server.payments.stripe.checkout.Session.create", return_value=session) as create,
            patch("api_server.payments.stripe.checkout.Session.retrieve", side_effect=lambda _sid: session),
        ):
            catalog = native.get("/api/payments/packages", headers=headers)
            self.assertEqual(catalog.json(), [
                {"id": "starter", "name": "Starter Pack", "credits": 100.0, "amount_usd": 5.0},
                {"id": "pro", "name": "Pro Pack", "credits": 400.0, "amount_usd": 18.0},
                {"id": "ultra", "name": "Ultra Pack", "credits": 1000.0, "amount_usd": 40.0},
            ])
            purchase = native.post(
                "/api/payments/buy-credits",
                json={"package_id": "pro", "checkout_source": "ios"},
                headers={**headers, "Host": "evil.example"},
            )
            self.assertEqual(purchase.status_code, 200)
            self.assertEqual(purchase.json()["checkout_url"], session.url)
            params = create.call_args.kwargs
            self.assertEqual(params["line_items"], [{"price": "price_test_pro", "quantity": 1}])
            self.assertEqual(params["origin_context"], "mobile_app")
            self.assertEqual(params["adaptive_pricing"], {"enabled": False})
            self.assertNotIn("payment_method_types", params)
            self.assertEqual(params["success_url"], "https://narratron.example/mobile/checkout-return")
            self.assertEqual(params["cancel_url"], f"{params['success_url']}?cancelled=true")
            for url in (params["success_url"], params["cancel_url"]):
                returned = TestClient(app).get(url)
                self.assertEqual(returned.status_code, 200)
                self.assertIn('href="narratron://checkout"', returned.text)
            self.assertEqual(object_registry.db.get_user_by_id(user["id"])["credits"], user["credits"])

            session = _stripe_session({
                "id": "cs_test_native",
                "object": "checkout.session",
                "url": "https://checkout.stripe.com/c/pay/cs_test_native",
                "amount_total": 1800,
                "currency": "usd",
                "metadata": params["metadata"],
                "mode": "payment",
                "status": "open",
                "payment_status": "unpaid",
            })
            verify_url = f"/api/payments/verify-session?session_id={session.id}"
            self.assertEqual(native.get(verify_url, headers=headers).json()["status"], "pending")
            session = _stripe_session({
                "id": "cs_test_native",
                "object": "checkout.session",
                "url": "https://checkout.stripe.com/c/pay/cs_test_native",
                "amount_total": 1800,
                "currency": "usd",
                "metadata": params["metadata"],
                "mode": "payment",
                "status": "complete",
                "payment_status": "paid",
            })
            settled = native.get(verify_url, headers=headers).json()
            self.assertTrue(settled["verified"])
            self.assertEqual(settled["user"]["credits"], user["credits"] + 400)
            self.assertEqual(native.get(verify_url, headers=headers).json()["credits_added"], 0)

            create.return_value = _stripe_session({
                "id": "cs_test_native",
                "object": "checkout.session",
                "url": "https://checkout.stripe.com/c/pay/cs_test_native",
                "amount_total": 1900,
                "currency": "usd",
            })
            mispriced = native.post(
                "/api/payments/buy-credits",
                json={"package_id": "pro", "checkout_source": "ios"},
                headers=headers,
            )
            self.assertEqual(mispriced.status_code, 502)
            self.assertNotIn("checkout_url", mispriced.json())

    def test_verify_session_endpoint(self):
        """Verify verify-session endpoint handles mock and unauthenticated calls."""
        anon_client = TestClient(app)
        res = anon_client.get("/api/payments/verify-session?session_id=cs_test_123")
        self.assertEqual(res.status_code, 401)

        res2 = self.client.get("/api/payments/verify-session?session_id=cs_test_123")
        self.assertEqual(res2.status_code, 200)
        self.assertTrue(res2.json()["verified"])

    def test_stripe_webhook_handler(self):
        """Verify stripe webhook endpoint receives checkout.session.completed event."""
        user = self.client.get("/api/auth/me").json()["user"]
        starting_credits = user["credits"]
        payload = {
            "type": "checkout.session.completed",
            "data": {
                "object": {
                    "id": "cs_webhook_test_123",
                    "payment_status": "paid",
                    "mode": "payment",
                    "currency": "usd",
                    "amount_total": 500,
                    "metadata": {
                        "user_id": str(user["id"]),
                        "package_id": "starter",
                        "credits_to_add": "100.0",
                        "usd_amount": "5.00"
                    }
                }
            }
        }
        res = self.client.post("/api/payments/webhook", json=payload)
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.json()["status"], "ok")

        duplicate = self.client.post("/api/payments/webhook", json=payload)
        self.assertEqual(duplicate.status_code, 200)
        self.assertEqual(object_registry.db.get_user_by_id(user["id"])["credits"], starting_credits + 100.0)

    def test_verify_session_credits_a_checkout_session_once(self):
        """A browser retry cannot credit an already-settled Checkout session."""
        object_registry.FLAGS.allow_mock_payments = False
        object_registry.FLAGS.testing_use_local = False
        user = self.client.get("/api/auth/me").json()["user"]
        starting_credits = user["credits"]
        checkout_session = _stripe_session({
            "id": "cs_verify_test_123",
            "object": "checkout.session",
            "payment_status": "paid",
            "mode": "payment",
            "currency": "usd",
            "amount_total": 500,
            "metadata": {"user_id": str(user["id"]), "package_id": "starter", "credits_to_add": "100", "usd_amount": "5"},
        })
        with patch.dict(os.environ, {"STRIPE_SECRET_KEY": "sk_test_example"}), \
             patch("api_server.payments.stripe.checkout.Session.retrieve", return_value=checkout_session):
            first = self.client.get("/api/payments/verify-session?session_id=cs_verify_test_123")
            second = self.client.get("/api/payments/verify-session?session_id=cs_verify_test_123")

        self.assertEqual(first.status_code, 200)
        self.assertEqual(second.status_code, 200)
        self.assertEqual(first.json()["credits_added"], 100.0)
        self.assertEqual(second.json()["credits_added"], 0.0)
        self.assertEqual(object_registry.db.get_user_by_id(user["id"])["credits"], starting_credits + 100.0)

    def test_signed_stripe_webhook_credits_user_with_real_sdk_event(self) -> None:
        """Signed webhooks constructed by stripe-python (StripeObject/Session) settle credits."""
        object_registry.FLAGS.allow_mock_payments = False
        object_registry.FLAGS.testing_use_local = False
        user = self.client.get("/api/auth/me").json()["user"]
        starting_credits = user["credits"]
        webhook_secret = "whsec_test_real_sdk_event"
        event_payload = json.dumps({
            "id": "evt_live_sdk_123",
            "object": "event",
            "type": "checkout.session.completed",
            "data": {
                "object": {
                    "id": "cs_live_webhook_sdk_123",
                    "object": "checkout.session",
                    "payment_status": "paid",
                    "mode": "payment",
                    "currency": "usd",
                    "amount_total": 1800,
                    "metadata": {
                        "user_id": str(user["id"]),
                        "package_id": "pro",
                        "credits_to_add": "400.0",
                        "usd_amount": "18.0",
                    },
                }
            },
        }).encode("utf-8")
        headers = _signed_webhook_headers(event_payload, webhook_secret)
        with patch.dict(os.environ, {"STRIPE_WEBHOOK_SECRET": webhook_secret}):
            first = self.client.post("/api/payments/webhook", content=event_payload, headers=headers)
            duplicate = self.client.post("/api/payments/webhook", content=event_payload, headers=headers)

        self.assertEqual(first.status_code, 200)
        self.assertEqual(duplicate.status_code, 200)
        self.assertEqual(object_registry.db.get_user_by_id(user["id"])["credits"], starting_credits + 400.0)

    def test_settlement_allows_tax_above_matching_subtotal(self) -> None:
        """Checkout sessions with Stripe Tax (amount_total > amount_subtotal == package price) settle."""
        object_registry.FLAGS.allow_mock_payments = False
        object_registry.FLAGS.testing_use_local = False
        user = self.client.get("/api/auth/me").json()["user"]
        starting_credits = user["credits"]
        webhook_secret = "whsec_test_tax_settlement"

        taxed_verify_session = _stripe_session({
            "id": "cs_live_tax_verify_1",
            "object": "checkout.session",
            "payment_status": "paid",
            "mode": "payment",
            "currency": "usd",
            "amount_subtotal": 500,
            "amount_total": 545,
            "metadata": {
                "user_id": str(user["id"]),
                "package_id": "starter",
                "credits_to_add": "100.0",
                "usd_amount": "5.0",
            },
        })
        with patch.dict(os.environ, {"STRIPE_SECRET_KEY": "sk_test_example"}), \
             patch("api_server.payments.stripe.checkout.Session.retrieve", return_value=taxed_verify_session):
            verify_res = self.client.get("/api/payments/verify-session?session_id=cs_live_tax_verify_1")
        self.assertEqual(verify_res.status_code, 200)
        self.assertEqual(verify_res.json()["credits_added"], 100.0)

        taxed_webhook_payload = json.dumps({
            "id": "evt_live_tax_2",
            "object": "event",
            "type": "checkout.session.completed",
            "data": {
                "object": {
                    "id": "cs_live_tax_webhook_2",
                    "object": "checkout.session",
                    "payment_status": "paid",
                    "mode": "payment",
                    "currency": "usd",
                    "amount_subtotal": 1800,
                    "amount_total": 1959,
                    "metadata": {
                        "user_id": str(user["id"]),
                        "package_id": "pro",
                        "credits_to_add": "400.0",
                        "usd_amount": "18.0",
                    },
                }
            },
        }).encode("utf-8")
        headers = _signed_webhook_headers(taxed_webhook_payload, webhook_secret)
        with patch.dict(os.environ, {"STRIPE_WEBHOOK_SECRET": webhook_secret}):
            webhook_res = self.client.post("/api/payments/webhook", content=taxed_webhook_payload, headers=headers)
        self.assertEqual(webhook_res.status_code, 200)
        self.assertEqual(object_registry.db.get_user_by_id(user["id"])["credits"], starting_credits + 500.0)

    def test_fixed_packages_and_default_use_configured_prices(self) -> None:
        object_registry.FLAGS.allow_mock_payments = False
        object_registry.FLAGS.testing_use_local = False
        with patch.dict(os.environ, {"STRIPE_SECRET_KEY": "sk_test_example", "PUBLIC_BASE_URL": "https://narratron.example"}), \
             patch("api_server.payments.stripe.checkout.Session.create", return_value=MagicMock(id="cs_fixed", url="https://checkout.example/fixed")) as create:
            for package_id in (None, "starter", "pro", "ultra"):
                with self.subTest(package_id=package_id):
                    purchase = {} if package_id is None else {"package_id": package_id}
                    response = self.client.post("/api/payments/buy-credits", json=purchase)
                    self.assertEqual(response.status_code, 200)
                    selected = package_id or "starter"
                    package = payments.CREDIT_PACKAGES[selected]
                    self.assertEqual(create.call_args.kwargs["line_items"], [{"price": package["price_id"], "quantity": 1}])
                    self.assertEqual(create.call_args.kwargs["metadata"]["package_id"], selected)
                    self.assertEqual(create.call_args.kwargs["metadata"]["credits_to_add"], str(package["credits"]))

    def test_custom_purchases_never_reach_stripe(self) -> None:
        object_registry.FLAGS.allow_mock_payments = False
        object_registry.FLAGS.testing_use_local = False
        with patch("api_server.payments.stripe.checkout.Session.create") as create:
            for purchase in (
                {"custom_credits": 100, "custom_usd": 5},
                {"custom_usd": 5}, {"custom_credits": 100},
                {"package_id": "custom"},
                {"package_id": "starter", "custom_credits": 100, "custom_usd": 5},
                {"custom_credits": 1000000, "custom_usd": 0.001},
                {"custom_credits": 1000000, "custom_usd": 0.50},
                {"custom_usd": 0.49}, {"custom_usd": 1.001},
                {"custom_usd": -5}, {"custom_usd": 1000000},
                {"custom_usd": "Infinity"}, {"custom_usd": "NaN"},
                {"custom_credits": "NaN", "custom_usd": 1},
                {"package_id": "unknown", "custom_usd": 5},
            ):
                with self.subTest(purchase=purchase):
                    response = self.client.post("/api/payments/buy-credits", json=purchase)
                    self.assertIn(response.status_code, (400, 422))
            create.assert_not_called()

    def test_settlement_rejects_underpayment_tampered_credits_and_wrong_currency(self) -> None:
        object_registry.FLAGS.allow_mock_payments = False
        object_registry.FLAGS.testing_use_local = False
        user = self.client.get("/api/auth/me").json()["user"]
        for changes in (
            {"amount_total": 50},
            {"amount_subtotal": 500, "amount_total": 450},
            {"amount_subtotal": 400, "amount_total": 545},
            {"currency": "eur"}, {"mode": "subscription"},
            {"metadata": {"user_id": str(user["id"]), "package_id": "starter", "credits_to_add": "1000000", "usd_amount": "5"}},
            {"metadata": {"user_id": str(user["id"]), "package_id": "ultra", "credits_to_add": "1000", "usd_amount": "1.25"}},
            {"metadata": {"user_id": str(user["id"]), "package_id": "custom", "credits_to_add": "100", "usd_amount": "5"}},
            {"metadata": {"user_id": str(user["id"]), "credits_to_add": "100", "usd_amount": "5"}},
        ):
            session_data: dict[str, _JsonValue] = {
                "id": "cs_invalid", "object": "checkout.session", "payment_status": "paid", "mode": "payment",
                "currency": "usd", "amount_total": 500,
                "metadata": {"user_id": str(user["id"]), "package_id": "starter", "credits_to_add": "100", "usd_amount": "5"},
            }
            session_data.update(changes)
            with self.subTest(changes=changes), \
                 patch.dict(os.environ, {"STRIPE_SECRET_KEY": "sk_test_example"}), \
                 patch("api_server.payments.stripe.checkout.Session.retrieve", return_value=_stripe_session(session_data)), \
                 patch("api_server.payments.stripe.Webhook.construct_event", return_value=_stripe_event({"id": "evt_invalid", "object": "event", "type": "checkout.session.completed", "data": {"object": session_data}})), \
                 patch("object_registry.db.add_stripe_session_credits") as add:
                response = self.client.get("/api/payments/verify-session?session_id=cs_invalid")
                self.assertEqual(response.status_code, 400)
                with patch.dict(os.environ, {"STRIPE_WEBHOOK_SECRET": "whsec_example"}):
                    webhook = self.client.post("/api/payments/webhook", content=b"event", headers={"stripe-signature": "signature"})
                self.assertEqual(webhook.status_code, 400)
                add.assert_not_called()

    def test_unpaid_webhook_is_ignored_and_delayed_payment_can_settle(self) -> None:
        user = self.client.get("/api/auth/me").json()["user"]
        session_data = {
            "id": "cs_delayed", "payment_status": "unpaid", "mode": "payment",
            "currency": "usd", "amount_total": 500,
            "metadata": {"user_id": str(user["id"]), "package_id": "starter", "credits_to_add": "100", "usd_amount": "5"},
        }
        payload = {"type": "checkout.session.completed", "data": {"object": session_data}}
        with patch("object_registry.db.add_stripe_session_credits") as add:
            response = self.client.post("/api/payments/webhook", json=payload)
            self.assertEqual(response.status_code, 200)
            add.assert_not_called()
            session_data["payment_status"] = "paid"
            payload["type"] = "checkout.session.async_payment_succeeded"
            response = self.client.post("/api/payments/webhook", json=payload)
            self.assertEqual(response.status_code, 200)
            add.assert_called_once_with(user["id"], 100.0, 5.0, "cs_delayed", "stripe_webhook")

    def test_direct_payment_checks_actual_received_amount(self) -> None:
        object_registry.FLAGS.allow_mock_payments = False
        object_registry.FLAGS.testing_use_local = False
        with patch.dict(os.environ, {"STRIPE_SECRET_KEY": "sk_test_example"}), \
             patch("api_server.payments.stripe.PaymentMethod.create", return_value=MagicMock(id="pm_example")), \
             patch("api_server.payments.stripe.PaymentIntent.create", return_value=MagicMock(status="succeeded", currency="usd", amount_received=1)), \
             patch("object_registry.db.add_user_credits") as add:
            response = self.client.post("/api/payments/buy-credits", json={
                "package_id": "starter", "payment_method": "card", "card_number": "4242424242424242",
            })
            self.assertEqual(response.status_code, 400)
            add.assert_not_called()

    def test_webhook_requires_signature_outside_test_mode(self):
        object_registry.FLAGS.allow_mock_payments = False
        object_registry.FLAGS.testing_use_local = False
        response = self.client.post("/api/payments/webhook", json={"type": "checkout.session.completed"})
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["detail"], "Stripe webhook signature is required.")

    def test_pricing_endpoint_adventure_mode_calculation(self):
        """Verify /api/pricing endpoint returns adventure rates and performs adventure mode cost/token calculations."""
        res = self.client.get("/api/pricing?adventure_actions=10&adventure_minutes=5")
        self.assertEqual(res.status_code, 200)
        data = res.json()
        self.assertIn("adventure_mode_tokens_per_call", data)
        self.assertEqual(data["adventure_mode_tokens_per_call"], 4000.0)
        self.assertEqual(data["adventure_mode_calls_per_minute"], 5.0)

        calc = data.get("calculation", {})
        # 10 actions + (5 mins * 5 calls/min = 25 actions) = 35 total actions
        # 35 * 0.5 = 17.5 credits
        self.assertAlmostEqual(calc["adventure_mode_credits"], 17.5)
        # 35 * 4000 = 140,000 tokens
        self.assertEqual(calc["adventure_mode_estimated_tokens"], 140000)
        self.assertAlmostEqual(calc["usage_credits"], 5.0)

    def test_pricing_endpoint_includes_story_and_voiced_turns(self):
        res = self.client.get("/api/pricing?story_plans=4&character_voiced_turns=3")
        self.assertEqual(res.status_code, 200)
        # 4 planner turns * 0.5 credits + 3 voiced turns * 0.25 credits.
        self.assertAlmostEqual(res.json()["calculation"]["usage_credits"], 2.75)

    def test_pricing_endpoint_includes_interactive_canvas(self):
        res = self.client.get("/api/pricing?interactive_canvas_used=4")
        self.assertEqual(res.status_code, 200)
        # 4 interactive canvas uses * 0.25 credits = 1.0 credit.
        self.assertAlmostEqual(res.json()["calculation"]["usage_credits"], 1.0)
        self.assertEqual(res.json()["interactive_canvas_credit_rate"], 0.25)

    def test_pricing_endpoint_includes_sound_effects(self) -> None:
        res = self.client.get("/api/pricing?sound_effects_used=5")
        self.assertEqual(res.status_code, 200)
        self.assertAlmostEqual(res.json()["calculation"]["usage_credits"], 1.0)
        self.assertAlmostEqual(res.json()["sound_effect_credit_rate"], 0.2)

        bad_res = self.client.get("/api/pricing?sound_effects_used=-1")
        self.assertEqual(bad_res.status_code, 400)



if __name__ == "__main__":
    unittest.main()


def test_payment_history_reads_transactions_from_registry_database():
    registry_db = MagicMock()
    registry_db.get_user_transactions.return_value = [{"credits_added": 100.0}]
    request = MagicMock()
    with patch.object(object_registry, "db", registry_db), patch.object(payments, "get_current_user", return_value={"id": 7}):
        result = payments.get_payment_history(request)
    assert result == {"status": "ok", "transactions": [{"credits_added": 100.0}]}
    registry_db.get_user_transactions.assert_called_once_with(7)
