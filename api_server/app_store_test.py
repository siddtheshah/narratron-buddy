"""Exercise signed purchase delivery and refunds against the real credit database."""

from concurrent.futures import ThreadPoolExecutor
from unittest.mock import create_autospec

from appstoreserverlibrary.models.Data import Data
from appstoreserverlibrary.models.Environment import Environment
from appstoreserverlibrary.models.JWSTransactionDecodedPayload import JWSTransactionDecodedPayload
from appstoreserverlibrary.models.NotificationTypeV2 import NotificationTypeV2
from appstoreserverlibrary.models.ResponseBodyV2DecodedPayload import ResponseBodyV2DecodedPayload
from appstoreserverlibrary.models.Type import Type
from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

from api_server.app_store import create_app_store_router
import object_registry
from services.app_store_credits import AppStoreCredits, AppStoreVerification

BASE = "/api/payments/app-store"
PRODUCTION = Environment.PRODUCTION
SANDBOX = Environment.SANDBOX


@pytest.fixture
def accounts() -> tuple[int, int]:
    database = object_registry.db
    owner = database.register_user("storekit_owner", "owner@example.test", "secret123")
    other = database.register_user("storekit_other", "other@example.test", "secret456")
    assert owner["id"] is not None and other["id"] is not None
    return int(owner["id"]), int(other["id"])


def client_for(service: AppStoreCredits | None) -> TestClient:
    app = FastAPI()
    app.include_router(create_app_store_router(service))
    return TestClient(app)


def authorization(user_id: int) -> dict[str, str]:
    token = object_registry.db.create_auth_session(user_id)
    return {"Authorization": f"Bearer {token}"}


def purchase(user_id: int, environment: Environment = PRODUCTION) -> JWSTransactionDecodedPayload:
    token = object_registry.db.get_or_create_app_store_account_token(user_id)
    assert token is not None
    return JWSTransactionDecodedPayload(
        appAccountToken=str(token).upper(), environment=environment, transactionId="10042",
        productId="starter.sku", quantity=1, type=Type.CONSUMABLE,
        purchaseDate=1000, price=4990, currency="USD",
    )


def test_switch_off_and_actual_verifier_rejects_unsigned_purchase(accounts: tuple[int, int]) -> None:
    owner, _ = accounts
    headers = authorization(owner)
    assert AppStoreCredits.from_env(object_registry.db, {"starter": 100}, {}) is None
    disabled = client_for(None)
    assert disabled.get(f"{BASE}/catalog").status_code == 401
    assert disabled.get(f"{BASE}/catalog", headers=headers).json() == {"app_account_token": None, "products": []}
    body = {"environment": "Production", "signed_transaction": "unsigned"}
    assert disabled.post(f"{BASE}/redeem", headers=headers, json=body).status_code == 503

    service = AppStoreCredits.from_env(object_registry.db, {"starter": 100}, {
        "APP_STORE_IAP_ENVIRONMENT": "Production",
        "APP_STORE_IAP_BUNDLE_ID": "app.example.test",
        "APP_STORE_IAP_APP_ID": "100",
        "APP_STORE_IAP_STARTER_PRODUCT_ID": "starter.sku",
    })
    assert service is not None
    enabled = client_for(service)
    assert enabled.post(f"{BASE}/redeem", json=body).status_code == 401
    assert enabled.post(f"{BASE}/redeem", headers=headers, json=body).status_code == 400
    assert enabled.post(f"{BASE}/notifications", json={"signedPayload": "unsigned"}).status_code == 400
    assert object_registry.db.get_user_by_id(owner)["credits"] == 0


def test_redeem_binds_the_account_and_delivers_once(accounts: tuple[int, int]) -> None:
    owner, other = accounts
    verifier = create_autospec(AppStoreVerification, instance=True)
    service = AppStoreCredits(object_registry.db, {"starter.sku": 100}, {PRODUCTION: verifier}, frozenset())
    client = client_for(service)
    owner_headers = authorization(owner)
    first = client.get(f"{BASE}/catalog", headers=owner_headers)
    assert first.headers["Cache-Control"] == "no-store"
    assert first.json() == client.get(f"{BASE}/catalog", headers=owner_headers).json()

    verifier.verify_and_decode_signed_transaction.return_value = purchase(owner)
    body = {"environment": "Production", "signed_transaction": "apple-transaction"}
    assert client.post(f"{BASE}/redeem", headers=authorization(other), json=body).status_code == 403

    notification = ResponseBodyV2DecodedPayload(
        notificationType=NotificationTypeV2.ONE_TIME_CHARGE,
        data=Data(signedTransactionInfo="apple-transaction"),
    )
    verifier.verify_and_decode_notification.return_value = notification
    with ThreadPoolExecutor(max_workers=2) as pool:
        from_app = pool.submit(client.post, f"{BASE}/redeem", headers=owner_headers, json=body)
        from_apple = pool.submit(client.post, f"{BASE}/notifications", json={"signedPayload": "apple-event"})
        assert from_app.result().json() == {"status": "credited", "balance": 100.0}
        assert from_apple.result().status_code == 204

    assert client.post(f"{BASE}/redeem", headers=owner_headers, json=body).json()["balance"] == 100
    assert object_registry.db.get_user_by_id(other)["credits"] == 0


def test_refund_before_delivery_and_reversal_are_ordered(accounts: tuple[int, int]) -> None:
    owner, _ = accounts
    verifier = create_autospec(AppStoreVerification, instance=True)
    service = AppStoreCredits(object_registry.db, {"starter.sku": 100}, {PRODUCTION: verifier}, frozenset())
    transaction = purchase(owner)
    verifier.verify_and_decode_signed_transaction.return_value = transaction

    def notify(kind: NotificationTypeV2, signed_at: int) -> None:
        verifier.verify_and_decode_notification.return_value = ResponseBodyV2DecodedPayload(
            notificationType=kind, signedDate=signed_at,
            data=Data(signedTransactionInfo="apple-transaction"),
        )
        assert service.process_notification(PRODUCTION, "apple-event") == owner

    notify(NotificationTypeV2.REFUND, 3000)
    assert service.redeem(owner, PRODUCTION, "apple-transaction") == {"status": "refunded", "balance": 0}
    notify(NotificationTypeV2.REFUND_REVERSED, 4000)
    notify(NotificationTypeV2.REFUND, 3000)
    assert service.redeem(owner, PRODUCTION, "apple-transaction")["balance"] == 100

    transaction.revocationPercentage = 25_000
    notify(NotificationTypeV2.REFUND, 5000)
    notify(NotificationTypeV2.REFUND, 5000)
    assert object_registry.db.get_user_by_id(owner)["credits"] == 75
    notify(NotificationTypeV2.REFUND_REVERSED, 6000)
    assert object_registry.db.get_user_by_id(owner)["credits"] == 100


def test_sandbox_review_credits_cannot_leave_the_test_account(accounts: tuple[int, int]) -> None:
    owner, other = accounts
    verifier = create_autospec(AppStoreVerification, instance=True)
    service = AppStoreCredits(object_registry.db, {"starter.sku": 100}, {
        PRODUCTION: verifier, SANDBOX: verifier,
    }, frozenset({owner}))
    client = client_for(service)
    database = object_registry.db
    gift = database.create_credit_gift(owner, 10)

    verifier.verify_and_decode_signed_transaction.return_value = purchase(other, SANDBOX)
    body = {"environment": "Sandbox", "signed_transaction": "apple-transaction"}
    assert client.post(f"{BASE}/redeem", headers=authorization(other), json=body).status_code == 403

    verifier.verify_and_decode_signed_transaction.return_value = purchase(owner, SANDBOX)
    assert client.post(f"{BASE}/redeem", headers=authorization(owner), json=body).json()["balance"] == 100
    with pytest.raises(ValueError, match="cannot send credit gifts"):
        database.create_credit_gift(owner, 10)
    with pytest.raises(ValueError, match="cannot send credit gifts"):
        database.claim_credit_gift(gift["token"], other)

    assert database.get_user_by_id(owner)["credits"] == 100
    assert database.get_user_by_id(other)["credits"] == 0


def test_deleted_account_transaction_cannot_be_reassigned(accounts: tuple[int, int]) -> None:
    owner, other = accounts
    verifier = create_autospec(AppStoreVerification, instance=True)
    service = AppStoreCredits(object_registry.db, {"starter.sku": 100}, {PRODUCTION: verifier}, frozenset())
    client = client_for(service)
    body = {"environment": "Production", "signed_transaction": "apple-transaction"}

    verifier.verify_and_decode_signed_transaction.return_value = purchase(owner)
    assert service.redeem(owner, PRODUCTION, "apple-transaction")["balance"] == 100
    assert object_registry.db.delete_user(owner)
    verifier.verify_and_decode_signed_transaction.return_value = purchase(other)
    assert client.post(f"{BASE}/redeem", headers=authorization(other), json=body).status_code == 403
    assert object_registry.db.get_user_by_id(other)["credits"] == 0
