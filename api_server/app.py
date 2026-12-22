"""FastAPI application combining Narratron Web Viewer and Bidi Agent WebSocket."""

import asyncio
import logging
from pathlib import Path
import sys
import warnings

from dotenv import load_dotenv
from fastapi import HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
import uvicorn

import object_registry
from services.live_stream_service import handle_live_websocket_connection
from services.theater_checkout import checkout_locks
from api_server import (
    app,
    get_current_user_async,
    can_control_agent_websocket,
    is_contributor as is_contributor,
)

from api_server import can_access_agent_websocket as can_access_agent_websocket
from api_server.shared import _require_canvas_access_async

load_dotenv()

# Configure logging filter
class LogFilter(logging.Filter):
    def __init__(
        self,
        prefixes: str = "",
        filter_polling: bool = True,
        max_payload_len: int = 150,
    ):
        super().__init__()
        self.prefixes = tuple(prefix.strip() for prefix in prefixes.split(",") if prefix.strip())
        self.filter_polling = filter_polling
        self.max_payload_len = max_payload_len

    def _truncate_payload(self, record: logging.LogRecord) -> None:
        if record.levelno <= logging.DEBUG and (
            record.name.startswith(("google_adk", "google.adk", "google_genai"))
            or "Sending live request" in str(record.msg)
            or "Sending LLM new content" in str(record.msg)
        ):
            if record.args:
                if isinstance(record.args, tuple):
                    record.args = tuple(
                        (str(arg)[: self.max_payload_len] + "... [truncated]")
                        if len(str(arg)) > self.max_payload_len
                        else arg
                        for arg in record.args
                    )
                elif isinstance(record.args, dict):
                    record.args = {
                        k: (str(v)[: self.max_payload_len] + "... [truncated]")
                        if len(str(v)) > self.max_payload_len
                        else v
                        for k, v in record.args.items()
                    }
            elif isinstance(record.msg, str) and len(record.msg) > self.max_payload_len:
                record.msg = record.msg[: self.max_payload_len] + "... [truncated]"

    def filter(self, record: logging.LogRecord) -> bool:
        self._truncate_payload(record)
        msg = record.getMessage()
        if self.filter_polling and ("/api/latest" in msg or "/agent/status" in msg):
            return False
        if self.prefixes and not any(prefix in msg or prefix in record.name for prefix in self.prefixes):
            return False
        return True

logging.basicConfig(
    level=logging.DEBUG if object_registry.FLAGS.log_prefixes else logging.INFO,
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
)
logging.getLogger().setLevel(logging.DEBUG if object_registry.FLAGS.log_prefixes else logging.INFO)
logger = logging.getLogger(__name__)
logger.setLevel(logging.DEBUG)

# Apply filter to root logger and uvicorn access logger
log_filter = LogFilter(prefixes=object_registry.FLAGS.log_prefixes, filter_polling=object_registry.FLAGS.suppress_polling)
for handler in logging.getLogger().handlers:
    handler.addFilter(log_filter)

uvicorn_access = logging.getLogger("uvicorn.access")
uvicorn_access.addFilter(log_filter)

NOISY_DEBUG_LOGGERS = (
    # Per-node CEL traces can exhaust the game's deadline even when LogFilter
    # discards them, because filtering still formats their large payloads.
    "celpy",
    "PIL",
    "httpcore",
    "httpx",
    "websockets",
    "urllib3",
)



def suppress_noisy_loggers(log_prefixes: str = "") -> None:
    """Suppress overly verbose third-party loggers unless explicitly requested."""
    prefixes = tuple(p.strip() for p in (log_prefixes or "").split(",") if p.strip())
    for noisy_logger in NOISY_DEBUG_LOGGERS:
        if not any(prefix in noisy_logger or noisy_logger in prefix for prefix in prefixes):
            logging.getLogger(noisy_logger).setLevel(logging.INFO)


# Suppress noisy third-party debug clutter (e.g. google_adk live request dumps)
suppress_noisy_loggers(object_registry.FLAGS.log_prefixes)

# Suppress Pydantic serialization warnings
warnings.filterwarnings("ignore", category=UserWarning, module="pydantic")

APP_NAME = "narratron-combined"


# Static assets shared by the canvas templates.
static_dir = Path(__file__).resolve().parent.parent / "frontend" / "static"
app.mount("/static", StaticFiles(directory=static_dir), name="static")

use_in_memory_artifacts = object_registry.FLAGS.use_in_memory_artifacts


def get_theater_owner_credits(theater_id: str):
    """Return (has_credits, credit_balance, owner_user_id) for the theater owner."""
    deployment = object_registry.db.get_deployment(theater_id)
    if not deployment:
        return False, 0.0, None
    owner_id = deployment.get("user_id")
    if owner_id is None:
        return False, 0.0, None
    owner = object_registry.db.get_user_by_id(owner_id)
    if not owner:
        return False, 0.0, owner_id
    credits = owner.get("credits", 0.0)
    return (credits > 0.0), credits, owner_id


# ========================================
# Agent Lifecycle REST API Endpoints
# ========================================

@app.post("/api/theaters/{theater_id}/agent/start", response_model=None)
async def start_agent_endpoint(
    theater_id: str,
    request: Request,
) -> JSONResponse | dict[str, str | bool | float]:
    """API endpoint to instantiate/start the agent session in memory if owner has sufficient credits."""
    current_user = await get_current_user_async(request)
    if not current_user:
        raise HTTPException(status_code=401, detail="Authentication required.")

    deployment = object_registry.db.get_deployment(theater_id)
    if not deployment:
        raise HTTPException(status_code=404, detail="Active theater not found.")

    if not can_control_agent_websocket(deployment, current_user=current_user):
        raise HTTPException(status_code=403, detail="Only the active orator can start the agent.")

    has_credits, credits_bal, owner_id = get_theater_owner_credits(theater_id)
    if not has_credits:
        object_registry.live_agent_manager.stop_session(theater_id=theater_id)
        return JSONResponse(
            status_code=402,
            content={
                "status": "error",
                "detail": "The theater owner's credit balance is 0 or less. The owner must top up credits on the deploy page.",
                "insufficient_credits": True,
                "credits": credits_bal,
                "theater_id": theater_id,
                "agent_running": False,
            },
        )
    async with checkout_locks.setdefault(theater_id, asyncio.Lock()):
        agent_session = object_registry.live_agent_manager.get_or_create_session(
            theater_id=theater_id,
            use_in_memory_artifacts=use_in_memory_artifacts,
        )
        agent_session.summon()
    return {
        "status": agent_session.status,
        "theater_id": theater_id,
        "agent_running": True,
        "credits": credits_bal,
        "insufficient_credits": False,
    }


@app.post("/api/theaters/{theater_id}/agent/stop")
async def stop_agent_endpoint(
    theater_id: str,
    request: Request,
) -> dict[str, str | bool]:
    """API endpoint to explicitly stop and remove the agent session from memory."""
    current_user = await get_current_user_async(request)
    if not current_user:
        raise HTTPException(status_code=401, detail="Authentication required.")

    deployment = object_registry.db.get_deployment(theater_id)
    if not deployment:
        raise HTTPException(status_code=404, detail="Active theater not found.")

    if not can_control_agent_websocket(deployment, current_user=current_user):
        raise HTTPException(status_code=403, detail="Only the active orator can stop the agent.")

    stopped = object_registry.live_agent_manager.stop_session(theater_id=theater_id)
    return {
        "status": "stopped" if stopped else "not_found",
        "theater_id": theater_id,
        "agent_running": False,
    }


@app.get("/api/theaters/{theater_id}/agent/status")
async def get_agent_status_endpoint(
    theater_id: str,
    request: Request,
) -> dict[str, str | bool | float | None]:
    """API endpoint to check if an agent session is active in memory."""
    deployment = await _require_canvas_access_async(request, theater_id)
    current_user = await get_current_user_async(request)
    is_owner = bool(
        current_user
        and deployment.get("user_id") is not None
        and current_user.get("id") == deployment.get("user_id")
    )
    can_control = can_control_agent_websocket(deployment, current_user=current_user)

    has_credits, credits_bal, _owner_id = get_theater_owner_credits(theater_id)
    if not has_credits:
        session = object_registry.live_agent_manager.get_session(theater_id=theater_id)
        if can_control and session and session.status != "stopped":
            object_registry.live_agent_manager.stop_session(theater_id=theater_id)
        payload: dict[str, str | bool | float | None] = {
            "theater_id": theater_id,
            "agent_running": False,
            "websocket_connected": False,
            "status": "stopped",
            "insufficient_credits": True,
        }
        if is_owner:
            payload["credits"] = credits_bal
        return payload

    session = object_registry.live_agent_manager.get_session(theater_id=theater_id)
    if not session or session.status == "stopped":
        payload = {
            "theater_id": theater_id,
            "agent_running": False,
            "websocket_connected": False,
            "status": "stopped",
            "insufficient_credits": False,
        }
        if is_owner:
            payload["credits"] = credits_bal
        return payload

    payload = {
        "theater_id": theater_id,
        "agent_running": True,
        "websocket_connected": session.websocket_connected,
        "status": session.status,
        "created_at": session.created_at,
        "last_active_at": session.last_active_at,
        "insufficient_credits": False,
    }
    if is_owner:
        payload["credits"] = credits_bal
    return payload
# ========================================
# Live Agent WebSocket Endpoint
# ========================================

@app.websocket("/ws")
async def generic_websocket_fallback(websocket: WebSocket) -> None:
    """Fallback handler for generic dev-tool WebSocket connections (e.g., Live Server / HMR extensions)."""
    await websocket.accept()
    try:
        while True:
            await websocket.receive_text()
    except WebSocketDisconnect:
        pass


@app.websocket("/ws/{theater_id}/agent")
async def agent_websocket_endpoint(
    websocket: WebSocket,
    theater_id: str,
) -> None:
    """WebSocket endpoint for bidirectional streaming with ADK.
    Retrieves or creates the in-memory LiveAgentSession instance for stream handling.
    """
    current_user = await get_current_user_async(websocket)

    deployment = object_registry.db.get_deployment(theater_id)
    if not can_control_agent_websocket(deployment, current_user=current_user):
        await websocket.close(code=1008)
        return

    has_credits, credits_bal, owner_id = get_theater_owner_credits(theater_id)
    if not has_credits:
        object_registry.live_agent_manager.stop_session(theater_id=theater_id)
        await websocket.accept()
        await websocket.send_json({
            "type": "insufficient_credits",
            "detail": "Theater owner has <= 0 credits. Agent stopped.",
            "credits": credits_bal,
        })
        await websocket.close(code=1008)
        return

    await handle_live_websocket_connection(
        websocket=websocket,
        theater_id=theater_id,
        live_agent_manager=object_registry.live_agent_manager,
        user_id=current_user["id"],
    )
    # Perform periodic cleanup of old idle sessions
    object_registry.live_agent_manager.cleanup_idle_sessions(ttl_seconds=300.0)

if __name__ == "__main__":
    sys.argv = object_registry.FLAGS(sys.argv, known_only=True)
    logger.info("====================================================")
    logger.info("HOST: %s", object_registry.FLAGS.host)
    logger.info("PORT: %s", object_registry.FLAGS.port)
    logger.info("====================================================")
    uvicorn.run(app, host=object_registry.FLAGS.host, port=object_registry.FLAGS.port)
