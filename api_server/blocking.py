"""Authenticated user blocking and moderation management routes."""

from __future__ import annotations

import asyncio
import logging

from fastapi import HTTPException, Request, Response
from pydantic import BaseModel, Field, JsonValue

import object_registry
from api_server.canvas import broadcast_baton_update, _unregister_doodle_websocket
from api_server.shared import app, get_current_user_async
from api_server.theater_access_cache import theater_access_cache
from storage.database import BlockedUserRecord

logger = logging.getLogger(__name__)


class BlockUserRequest(BaseModel):
    username: str | None = Field(default=None, min_length=1, max_length=100)
    user_id: int | None = Field(default=None, ge=1)


async def _require_authenticated_user_id(request: Request) -> int:
    user = await get_current_user_async(request)
    if not user:
        raise HTTPException(status_code=401, detail="Authentication required.")
    return int(user["id"])


async def _revoke_blocked_user_from_owned_theaters(
    owner_user_id: int,
    blocked_user_id: int,
) -> None:
    """Remove a blocked participant from theaters owned by the blocker."""
    owned_theater_ids = await asyncio.to_thread(
        object_registry.db.get_user_theater_ids, owner_user_id
    )
    if type(owned_theater_ids) is not list:
        return

    for theater_id in owned_theater_ids:
        theater_access_cache.invalidate_theater(theater_id)
        try:
            updated_state = await object_registry.db.remove_contributor_async(
                theater_id, owner_user_id, blocked_user_id
            )
        except ValueError:
            updated_state = None
        if updated_state is not None:
            try:
                await broadcast_baton_update(theater_id, updated_state)
            except Exception:
                logger.warning(
                    "Failed to broadcast baton update after blocking user %s in theater %s",
                    blocked_user_id,
                    theater_id,
                    exc_info=True,
                )

        canvas_state = object_registry.canvas_states.states.get(theater_id)
        if canvas_state is None:
            continue
        connections = canvas_state.connections
        sockets_to_close = [
            ws
            for ws, connected_user in list(connections.active_user_connections.items())
            if connected_user is not None and connected_user.get("id") == blocked_user_id
        ]
        for ws in sockets_to_close:
            _unregister_doodle_websocket(canvas_state, ws)
            try:
                await ws.close(code=1008)
            except Exception:
                pass


async def _invalidate_owned_theater_caches(owner_user_id: int) -> None:
    owned_theater_ids = await asyncio.to_thread(
        object_registry.db.get_user_theater_ids, owner_user_id
    )
    if type(owned_theater_ids) is not list:
        return
    for theater_id in owned_theater_ids:
        theater_access_cache.invalidate_theater(theater_id)


@app.get("/api/users/me/blocks")
async def list_blocked_users_endpoint(
    request: Request,
    response: Response,
) -> dict[str, list[BlockedUserRecord]]:
    """List all accounts blocked by the authenticated user."""
    response.headers["Cache-Control"] = "no-store"
    user_id = await _require_authenticated_user_id(request)
    blocked = await object_registry.db.list_blocked_users_async(user_id)
    return {"blocked_users": blocked}


@app.post("/api/users/me/blocks")
async def block_user_endpoint(
    payload: BlockUserRequest,
    request: Request,
) -> dict[str, JsonValue]:
    """Persistently block a user by username or user ID (idempotent)."""
    user_id = await _require_authenticated_user_id(request)
    if payload.username is None and payload.user_id is None:
        raise HTTPException(
            status_code=422,
            detail="Provide a username or user_id to block.",
        )

    try:
        if payload.username is not None:
            record = await object_registry.db.block_user_async(user_id, payload.username)
        else:
            assert payload.user_id is not None
            record = await object_registry.db.block_user_by_id_async(user_id, payload.user_id)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    await _revoke_blocked_user_from_owned_theaters(user_id, int(record["user_id"]))
    return {
        "status": "ok",
        "blocked_user": {
            "user_id": record["user_id"],
            "username": record["username"],
            "display_name": record["display_name"],
            "blocked_at": record["blocked_at"],
        },
    }


@app.delete("/api/users/me/blocks/{username}")
async def unblock_user_endpoint(
    username: str,
    request: Request,
) -> dict[str, str]:
    """Idempotently unblock a previously blocked user by username."""
    user_id = await _require_authenticated_user_id(request)
    clean_username = username.strip()
    if not clean_username:
        raise HTTPException(status_code=400, detail="Username is required.")
    await object_registry.db.unblock_user_async(user_id, clean_username)
    await _invalidate_owned_theater_caches(user_id)
    return {"status": "ok"}
