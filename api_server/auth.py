"""Authentication API endpoints."""

import logging
import time

from fastapi import Request, Response, HTTPException
from pydantic import BaseModel, JsonValue, StrictBool

from utils.auth_cache import auth_session_cache
import object_registry
from api_server.shared import (
    app,
    get_current_user,
    bearer_token_from_request,
    _is_https_request,
    _public_base_url,
)
from services.content_filter import DEFAULT_REJECTION_MESSAGE, default_content_filter
from storage.database import (
    DatabaseConnectionTimeout,
    MIN_PASSWORD_LENGTH,
    MIN_USERNAME_LENGTH,
    MAX_PASSWORD_LENGTH,
    MAX_USERNAME_LENGTH,
    normalize_display_name,
)
from utils.config_loader import get_app_config
from utils.email_service import send_password_reset_email


logger = logging.getLogger(__name__)
_PASSWORD_RESET_MESSAGE = (
    "If an account matches, a password reset link has been sent. "
    "Use your username if multiple accounts share your email address."
)


class RegisterRequest(BaseModel):
    username: str
    email: str
    password: str
    age_attested: StrictBool = False
    display_name: str = ""

class LoginRequest(BaseModel):
    username_or_email: str
    password: str

class ForgotPasswordRequest(BaseModel):
    username_or_email: str

class ResetPasswordRequest(BaseModel):
    token: str
    new_password: str

class MicSensitivityRequest(BaseModel):
    mic_sensitivity: float


def _is_native_client(request: Request) -> bool:
    """Return True when the caller identifies as a native mobile client."""
    return request.headers.get("x-narratron-client", "").strip().lower() == "native"


def _auth_session_payload(
    request: Request, response: Response, user: dict[str, JsonValue], token: str,
) -> dict[str, JsonValue]:
    payload: dict[str, JsonValue] = {"status": "ok", "user": user}
    if _is_native_client(request):
        payload["auth_token"] = token
    else:
        response.set_cookie(
            key="auth_token",
            value=token,
            httponly=True,
            samesite="lax",
            secure=_is_https_request(request),
            max_age=604800,
        )
    return payload


# ========================================
# Authentication API Endpoints
# ========================================

@app.post("/api/auth/register")
def register_user(req: RegisterRequest, response: Response, request: Request) -> dict[str, JsonValue]:
    if not req.age_attested:
        raise HTTPException(status_code=400, detail="You must confirm that you are at least 13 years old to create an account.")
    username_clean = req.username.strip()
    if len(username_clean) < MIN_USERNAME_LENGTH or len(username_clean) > MAX_USERNAME_LENGTH:
        raise HTTPException(
            status_code=400,
            detail=f"Username must be between {MIN_USERNAME_LENGTH} and {MAX_USERNAME_LENGTH} characters.",
        )
    if len(req.password) < MIN_PASSWORD_LENGTH or len(req.password) > MAX_PASSWORD_LENGTH:
        raise HTTPException(
            status_code=400,
            detail=f"Password must be between {MIN_PASSWORD_LENGTH} and {MAX_PASSWORD_LENGTH} characters.",
        )
    try:
        display_name_clean = normalize_display_name(req.display_name)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    if display_name_clean:
        moderation = default_content_filter.check_text(display_name_clean)
        if not moderation.allowed:
            raise HTTPException(
                status_code=400,
                detail=moderation.reason or DEFAULT_REJECTION_MESSAGE,
            )
    started_at = time.monotonic()
    logger.info("Registration request started (username_length=%d).", len(username_clean))
    try:
        user = object_registry.db.register_user(
            req.username,
            req.email,
            req.password,
            age_attested=True,
            display_name=display_name_clean,
        )
        token = object_registry.db.create_auth_session(user["id"])
        logger.info("Registration request completed in %.2fs.", time.monotonic() - started_at)
        return _auth_session_payload(request, response, user, token)
    except ValueError as e:
        logger.info("Registration request rejected after %.2fs: %s", time.monotonic() - started_at, e)
        raise HTTPException(status_code=400, detail=str(e))
    except Exception:
        logger.exception("Registration request failed after %.2fs.", time.monotonic() - started_at)
        raise

@app.post("/api/auth/login")
def login_user(req: LoginRequest, response: Response, request: Request) -> dict[str, JsonValue]:
    user = object_registry.db.authenticate_user(req.username_or_email, req.password)
    if not user:
        raise HTTPException(
            status_code=401,
            detail="Invalid username/email or password. Use your username if multiple accounts share your email address.",
        )
    token = object_registry.db.create_auth_session(user["id"])
    return _auth_session_payload(request, response, user, token)

@app.post("/api/auth/logout")
def logout_user(request: Request, response: Response) -> dict[str, str]:
    token = bearer_token_from_request(request) or request.cookies.get("auth_token")
    if token:
        object_registry.db.invalidate_session_token(token)
        auth_session_cache.invalidate_token(token)
    response.delete_cookie("auth_token")
    return {"status": "ok"}

@app.post("/api/auth/auto-login")
def auto_login_user(response: Response, request: Request) -> dict[str, JsonValue]:
    if not object_registry.FLAGS.testing_use_local:
        raise HTTPException(status_code=403, detail="Auto-login is only permitted with --testing_use_local.")
    return login_user(
        LoginRequest(username_or_email="localtest", password="narratron"),
        response,
        request,
    )

@app.get("/api/auth/me")
def get_auth_me(request: Request, response: Response = None):
    app_cfg = get_app_config()
    use_ricky = app_cfg.get("audio", {}).get("use_ricky0123_vad", True)
    try:
        user = get_current_user(request)
    except (DatabaseConnectionTimeout, TimeoutError):
        logger.warning("Authentication lookup timed out.")
        raise HTTPException(status_code=503, detail="Authentication service is temporarily unavailable.")
    return {
        "authenticated": bool(user),
        "user": user,
        "use_ricky0123_vad": use_ricky,
        "testing_use_local": bool(object_registry.FLAGS.testing_use_local),
        "server_run_id": str(object_registry.SERVER_RUN_ID),
    }

@app.post("/api/auth/mic-sensitivity")
def update_mic_sensitivity_endpoint(req: MicSensitivityRequest, request: Request):
    if req.mic_sensitivity < 0.0 or req.mic_sensitivity > 1.0:
        raise HTTPException(status_code=400, detail="mic_sensitivity must be between 0.0 and 1.0.")
    user = get_current_user(request)
    if user:
        object_registry.db.update_user_mic_sensitivity(user["id"], req.mic_sensitivity)
        auth_session_cache.invalidate_user(user["id"])
        return {"status": "ok", "authenticated": True, "mic_sensitivity": req.mic_sensitivity}
    return {"status": "ok", "authenticated": False, "mic_sensitivity": req.mic_sensitivity}

@app.post("/api/auth/forgot-password")
def forgot_password(req: ForgotPasswordRequest, request: Request) -> dict[str, str]:
    base_url = _public_base_url()
    token_user = object_registry.db.create_password_reset_token(req.username_or_email)
    if not token_user:
        return {"status": "ok", "message": _PASSWORD_RESET_MESSAGE}

    token, user = token_user
    reset_link = f"{base_url}/deploy?reset_token={token}"

    delivery = send_password_reset_email(user["email"], user["username"], reset_link)
    simulated_locally = delivery["method"] == "simulated" and object_registry.FLAGS.testing_use_local
    if not delivery["sent"] and not simulated_locally:
        logger.error("Password reset request failed: email was not sent (method=%s).", delivery["method"])
        raise HTTPException(
            status_code=503,
            detail="Password reset email could not be sent. Please try again later.",
        )

    return {"status": "ok", "message": _PASSWORD_RESET_MESSAGE}

@app.get("/api/auth/reset-password/validate")
def validate_reset_token(token: str):
    user = object_registry.db.validate_password_reset_token(token)
    if not user:
        return {"valid": False, "detail": "Invalid or expired password reset link."}
    return {"valid": True, "username": user["username"]}

@app.post("/api/auth/reset-password")
def reset_password(req: ResetPasswordRequest):
    if not req.new_password or not req.new_password.strip():
        raise HTTPException(status_code=400, detail="New password cannot be empty.")
    if len(req.new_password) < MIN_PASSWORD_LENGTH or len(req.new_password) > MAX_PASSWORD_LENGTH:
        raise HTTPException(
            status_code=400,
            detail=f"Password must be between {MIN_PASSWORD_LENGTH} and {MAX_PASSWORD_LENGTH} characters.",
        )
    reset_user = object_registry.db.validate_password_reset_token(req.token)
    success = object_registry.db.reset_password_with_token(req.token, req.new_password)
    if not success:
        raise HTTPException(status_code=400, detail="Invalid or expired reset token.")
    if reset_user:
        auth_session_cache.invalidate_user(reset_user["id"])
    return {"status": "ok", "message": "Password updated successfully! You can now log in with your new password."}
