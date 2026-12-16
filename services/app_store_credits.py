"""Verify App Store purchases and apply them to the Narratron credit balance."""

from collections.abc import Mapping
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Protocol, TypedDict
from uuid import UUID

from appstoreserverlibrary.models.Environment import Environment
from appstoreserverlibrary.models.JWSTransactionDecodedPayload import JWSTransactionDecodedPayload
from appstoreserverlibrary.models.NotificationTypeV2 import NotificationTypeV2
from appstoreserverlibrary.models.ResponseBodyV2DecodedPayload import ResponseBodyV2DecodedPayload
from appstoreserverlibrary.models.Type import Type
from appstoreserverlibrary.signed_data_verifier import SignedDataVerifier

from storage.database import AppStoreCreditEvent, AppStoreCreditResult, DatabaseManager


class AppStoreVerification(Protocol):
    def verify_and_decode_signed_transaction(self, signed_transaction: str) -> JWSTransactionDecodedPayload: ...

    def verify_and_decode_notification(self, signed_payload: str) -> ResponseBodyV2DecodedPayload: ...


class InvalidAppStorePurchase(ValueError):
    pass


class AppStoreAccountMismatch(ValueError):
    pass


class UnsupportedAppStoreEnvironment(ValueError):
    pass


class AppStoreOffer(TypedDict):
    product_id: str
    credits: float


class AppStoreCatalog(TypedDict):
    app_account_token: UUID | None
    products: list[AppStoreOffer]


@dataclass(frozen=True)
class AppStoreCredits:
    database: DatabaseManager
    offers: dict[str, float]
    verifiers: dict[Environment, AppStoreVerification]
    sandbox_users: frozenset[int]

    @classmethod
    def from_env(
        cls, database: DatabaseManager, packs: Mapping[str, float], env: Mapping[str, str],
    ) -> "AppStoreCredits | None":
        configured_environment = env.get("APP_STORE_IAP_ENVIRONMENT", "").strip()
        if not configured_environment:
            return None

        if configured_environment not in {Environment.PRODUCTION.value, Environment.SANDBOX.value}:
            raise ValueError("APP_STORE_IAP_ENVIRONMENT must be Production or Sandbox.")
        environment = Environment(configured_environment)
        bundle_id = env.get("APP_STORE_IAP_BUNDLE_ID", "").strip()
        app_id = int(env.get("APP_STORE_IAP_APP_ID") or "0")
        root_paths = [
            Path(path.strip()) for path in env.get("APP_STORE_IAP_ROOT_CERTIFICATES", "").split(",") if path.strip()
        ]
        if not root_paths:
            root_paths = [Path(__file__).with_name("certificates") / "AppleRootCA-G3.cer"]
        roots = [path.read_bytes() for path in root_paths]
        if not bundle_id or (environment == Environment.PRODUCTION and app_id <= 0):
            raise ValueError("App Store IAP requires a bundle ID and a numeric production app ID.")

        offers: dict[str, float] = {}
        for pack, credits in packs.items():
            variable = f"APP_STORE_IAP_{pack.upper()}_PRODUCT_ID"
            product_id = env.get(variable, "").strip()
            if not product_id or product_id in offers:
                raise ValueError(f"{variable} must be a unique App Store product ID.")
            offers[product_id] = credits

        sandbox_users = frozenset(
            int(user_id.strip()) for user_id in env.get("APP_STORE_IAP_SANDBOX_USER_IDS", "").split(",") if user_id.strip()
        )
        if any(user_id <= 0 for user_id in sandbox_users):
            raise ValueError("APP_STORE_IAP_SANDBOX_USER_IDS must contain positive Narratron account IDs.")
        verifiers: dict[Environment, AppStoreVerification] = {
            environment: SignedDataVerifier(roots, True, environment, bundle_id, app_id or None),
        }
        if environment == Environment.PRODUCTION and sandbox_users:
            verifiers[Environment.SANDBOX] = SignedDataVerifier(roots, True, Environment.SANDBOX, bundle_id)
        return cls(database, offers, verifiers, sandbox_users)

    def catalog(self, user_id: int) -> AppStoreCatalog:
        token = self.database.get_or_create_app_store_account_token(user_id)
        return {
            "app_account_token": token,
            "products": [
                {"product_id": product_id, "credits": credits} for product_id, credits in self.offers.items()
            ] if token else [],
        }

    def redeem(self, user_id: int, environment: Environment, signed_transaction: str) -> AppStoreCreditResult:
        transaction = self._verifier(environment).verify_and_decode_signed_transaction(signed_transaction)
        if self._purchase_owner(transaction, environment) != user_id:
            raise AppStoreAccountMismatch("This purchase belongs to a different Narratron account.")
        result = self.database.apply_app_store_credit_event(
            user_id, self._credit_event(transaction, environment),
        )
        if result is None:
            raise AppStoreAccountMismatch("This purchase belongs to a different Narratron account.")
        return result

    def process_notification(self, environment: Environment, signed_payload: str) -> int | None:
        verifier = self._verifier(environment)
        notification = verifier.verify_and_decode_notification(signed_payload)
        if notification.notificationType not in {
            NotificationTypeV2.ONE_TIME_CHARGE, NotificationTypeV2.REFUND, NotificationTypeV2.REFUND_REVERSED,
        }:
            return None
        if notification.data is None or not notification.data.signedTransactionInfo:
            raise InvalidAppStorePurchase("The App Store notification has no signed transaction.")
        transaction = verifier.verify_and_decode_signed_transaction(notification.data.signedTransactionInfo)
        if transaction.productId not in self.offers:
            return None
        user_id = self._purchase_owner(transaction, environment)
        if user_id is None:
            return None

        event = self._credit_event(transaction, environment)
        if notification.notificationType == NotificationTypeV2.REFUND:
            percentage = transaction.revocationPercentage if transaction.revocationPercentage is not None else 100_000
            event = self._refund_event(event, notification.signedDate, percentage)
        elif notification.notificationType == NotificationTypeV2.REFUND_REVERSED:
            event = self._refund_event(event, notification.signedDate, 0)

        result = self.database.apply_app_store_credit_event(user_id, event)
        return user_id if result is not None else None

    def _verifier(self, environment: Environment) -> AppStoreVerification:
        verifier = self.verifiers.get(environment)
        if verifier is None:
            raise UnsupportedAppStoreEnvironment("This App Store environment is unavailable.")
        return verifier

    def _purchase_owner(self, transaction: JWSTransactionDecodedPayload, environment: Environment) -> int | None:
        if transaction.appAccountToken is None:
            return None
        try:
            token = UUID(transaction.appAccountToken)
        except ValueError as exc:
            raise InvalidAppStorePurchase("The App Store account token is invalid.") from exc
        user_id = self.database.get_app_store_purchase_owner(token)
        sandbox_on_production = environment == Environment.SANDBOX and Environment.PRODUCTION in self.verifiers
        if sandbox_on_production and user_id not in self.sandbox_users:
            return None
        return user_id

    def _credit_event(self, transaction: JWSTransactionDecodedPayload, environment: Environment) -> AppStoreCreditEvent:
        product_id = transaction.productId
        transaction_id = transaction.transactionId
        quantity = transaction.quantity
        if (
            not product_id or product_id not in self.offers or not transaction_id
            or transaction.type != Type.CONSUMABLE or quantity is None or quantity <= 0
        ):
            raise InvalidAppStorePurchase("The transaction is not for a supported credit pack.")

        event = AppStoreCreditEvent(
            environment=environment.value,
            transaction_id=transaction_id,
            product_id=product_id,
            credits=quantity * self.offers[product_id],
            purchased_at=transaction.purchaseDate,
            price_milliunits=transaction.price,
            currency=transaction.currency,
        )
        if transaction.revocationDate is not None:
            percentage = transaction.revocationPercentage if transaction.revocationPercentage is not None else 100_000
            # An old transaction snapshot can follow a newer refund reversal.
            return self._refund_event(event, transaction.revocationDate, percentage)
        return event

    @staticmethod
    def _refund_event(event: AppStoreCreditEvent, signed_at: int | None, percentage: int) -> AppStoreCreditEvent:
        if signed_at is None or not 0 <= percentage <= 100_000:
            raise InvalidAppStorePurchase("The App Store refund event is invalid.")
        return replace(event, refund_milli_percent=percentage, refund_event_at=signed_at)
