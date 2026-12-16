"""api_server package — FastAPI app with all REST/WebSocket routes."""

import os

import object_registry
from api_server.app_store import create_app_store_router
from services.app_store_credits import AppStoreCredits

from api_server.shared import (  # noqa: F401
    app,
    theaters_folder,
    get_current_user,
    get_current_user_async,
    can_access_agent_websocket,
    can_control_agent_websocket,
    is_contributor,
    _require_canvas_access,
    _require_canvas_access_async,
    _safe_path_param,
    _valid_join_key,
    _grant_canvas_access,
    _canvas_access_grants,
    PROJECT_ROOT,
)

# Register route modules (side-effect imports that attach endpoints to `app`)
import api_server.auth  # noqa: F401
from api_server.payments import _is_mock_payment_mode, CREDIT_PACKAGES  # noqa: F401
import api_server.theaters  # noqa: F401
import api_server.reporting  # noqa: F401
import api_server.blocking  # noqa: F401
import api_server.canvas  # noqa: F401
import api_server.profiles  # noqa: F401
import api_server.friends  # noqa: F401
import api_server.pages  # noqa: F401
import api_server.theater_editor  # noqa: F401
import api_server.tiktok  # noqa: F401
import api_server.clip_recording  # noqa: F401
import api_server.user_help  # noqa: F401
import api_server.remote  # noqa: F401

# Re-export symbols that external code imports by name
from api_server.pages import render_about_markdown  # noqa: F401

# Agent lifecycle and audio websocket routes depend on the shared route surface,
# so load them after the HTTP route modules above.
import api_server.app  # noqa: F401, E402

# Importing the ``api_server.app`` submodule temporarily assigns that module to
# this package's ``app`` attribute.  Re-export the ASGI application instead.
from api_server.shared import app as app  # noqa: F401, E402, F811

app.include_router(create_app_store_router(AppStoreCredits.from_env(
    object_registry.db, {pack: data["credits"] for pack, data in CREDIT_PACKAGES.items()}, os.environ,
)))
