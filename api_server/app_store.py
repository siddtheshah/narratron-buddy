"""StoreKit catalog, authenticated redemption, and Apple notification endpoints."""

from typing import Literal

from appstoreserverlibrary.models.Environment import Environment
from appstoreserverlibrary.signed_data_verifier import VerificationException, VerificationStatus
from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, Field

from api_server.shared import get_current_user
from services.app_store_credits import (
    AppStoreAccountMismatch,
    AppStoreCatalog,
    AppStoreCredits,
    InvalidAppStorePurchase,
    UnsupportedAppStoreEnvironment,
)
from storage.database import AppStoreCreditResult
from utils.auth_cache import auth_session_cache


class RedeemAppStorePurchase(BaseModel):
    model_config = ConfigDict(extra="forbid")

    environment: Literal["Production", "Sandbox"]
    signed_transaction: str = Field(min_length=1, max_length=32_768)


class AppStoreNotification(BaseModel):
    signedPayload: str = Field(min_length=1, max_length=65_536)


def create_app_store_router(service: AppStoreCredits | None) -> APIRouter:
    router = APIRouter(prefix="/api/payments/app-store")

    @router.get("/catalog")
    def catalog(request: Request, response: Response) -> AppStoreCatalog:
        user = get_current_user(request)
        if user is None:
            raise HTTPException(status_code=401, detail="Sign in to view App Store credit packs.")
        response.headers["Cache-Control"] = "no-store"
        if service is None:
            return {"app_account_token": None, "products": []}
        return service.catalog(user["id"])

    @router.post("/redeem")
    def redeem(body: RedeemAppStorePurchase, request: Request) -> AppStoreCreditResult:
        user = get_current_user(request)
        if user is None:
            raise HTTPException(status_code=401, detail="Sign in to receive your App Store credits.")
        if service is None:
            raise HTTPException(status_code=503, detail="App Store purchases are unavailable.")
        try:
            result = service.redeem(user["id"], Environment(body.environment), body.signed_transaction)
        except VerificationException as exc:
            raise _verification_error(exc) from exc
        except AppStoreAccountMismatch as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        except UnsupportedAppStoreEnvironment as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        except InvalidAppStorePurchase as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        auth_session_cache.invalidate_user(user["id"])
        return result

    def notify(environment: Environment, payload: str) -> Response:
        if service is None:
            raise HTTPException(status_code=503, detail="App Store purchases are unavailable.")
        try:
            user_id = service.process_notification(environment, payload)
        except VerificationException as exc:
            raise _verification_error(exc) from exc
        except UnsupportedAppStoreEnvironment as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        except InvalidAppStorePurchase as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        if user_id is not None:
            auth_session_cache.invalidate_user(user_id)
        return Response(status_code=204)

    @router.post("/notifications", status_code=204)
    def production_notification(body: AppStoreNotification) -> Response:
        return notify(Environment.PRODUCTION, body.signedPayload)

    @router.post("/sandbox-notifications", status_code=204)
    def sandbox_notification(body: AppStoreNotification) -> Response:
        return notify(Environment.SANDBOX, body.signedPayload)

    return router


def _verification_error(exc: VerificationException) -> HTTPException:
    if exc.status == VerificationStatus.RETRYABLE_VERIFICATION_FAILURE:
        return HTTPException(status_code=503, detail="App Store verification is temporarily unavailable.")
    return HTTPException(status_code=400, detail="The App Store signature could not be verified.")
