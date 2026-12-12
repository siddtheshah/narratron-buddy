"""Canvas WebSocket, chat, orator control, and stats API endpoints."""

import asyncio
import logging
import math
from html import escape
from html.parser import HTMLParser
import re
from uuid import uuid4
from typing import Any, Optional, Literal, TypeAlias

from fastapi import Request, WebSocket, WebSocketDisconnect, HTTPException
from pydantic import BaseModel, ConfigDict, Field, field_validator
from google.genai import types

import object_registry
from api_server.shared import (
    app,
    get_current_user,
    get_current_user_async,
    _require_canvas_access,
    _require_canvas_access_async,
    can_control_agent_websocket,
    is_contributor,
)

from components.canvas.canvas_state_manager import CanvasStateManager
from components.canvas.doodle_state import DoodleSnapshot
from components.canvas.ui_state import CanvasGameAction
from game_engine.game_state import GameAction, StaleGameAction, UnauthorizedGameAction
from pydantic import JsonValue, ValidationError
from services.content_filter import DEFAULT_REJECTION_MESSAGE, default_content_filter

logger = logging.getLogger(__name__)

_ROLL_HTML_MAX_CHARS = 16000
_ROLL_CLASS_TOKEN_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_ROLL_VOID_TAGS: frozenset[str] = frozenset({"br", "hr"})
_ROLL_ALLOWED_TAGS: frozenset[str] = frozenset({
    "div", "span", "b", "strong", "i", "em", "u", "s", "small", "sub", "sup",
    "br", "hr", "p", "table", "thead", "tbody", "tfoot", "tr", "th", "td",
    "ul", "ol", "li", "code", "pre", "details", "summary", "h3", "h4", "h5", "h6",
    "blockquote", "dl", "dt", "dd",
})
_ROLL_STRIP_CONTENT_TAGS: frozenset[str] = frozenset({
    "script", "style", "svg", "math", "iframe", "frame", "frameset", "object",
    "embed", "applet", "template", "noscript", "noembed", "textarea", "title",
    "xmp", "head", "audio", "video", "canvas", "form", "button", "select", "option",
})


class _RollHtmlSanitizer(HTMLParser):
    """Strict allowlist HTML sanitizer for Beyond20 / dice roll markup."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._pieces: list[str] = []
        self._open_tags: list[str] = []
        self._strip_stack: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        lower_tag = tag.lower()
        if self._strip_stack:
            if lower_tag in _ROLL_STRIP_CONTENT_TAGS:
                self._strip_stack.append(lower_tag)
            return
        if lower_tag in _ROLL_STRIP_CONTENT_TAGS:
            self._strip_stack.append(lower_tag)
            return
        if lower_tag not in _ROLL_ALLOWED_TAGS:
            return

        attr_str = self._sanitize_attrs(lower_tag, attrs)
        if lower_tag in _ROLL_VOID_TAGS:
            self._pieces.append(f"<{lower_tag}{attr_str}>")
            return
        self._open_tags.append(lower_tag)
        self._pieces.append(f"<{lower_tag}{attr_str}>")

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        lower_tag = tag.lower()
        if self._strip_stack or lower_tag in _ROLL_STRIP_CONTENT_TAGS:
            return
        if lower_tag not in _ROLL_ALLOWED_TAGS:
            return
        attr_str = self._sanitize_attrs(lower_tag, attrs)
        if lower_tag in _ROLL_VOID_TAGS:
            self._pieces.append(f"<{lower_tag}{attr_str}>")
        else:
            self._pieces.append(f"<{lower_tag}{attr_str}></{lower_tag}>")

    def handle_endtag(self, tag: str) -> None:
        lower_tag = tag.lower()
        if self._strip_stack:
            if lower_tag in self._strip_stack:
                while self._strip_stack:
                    popped = self._strip_stack.pop()
                    if popped == lower_tag:
                        break
            return
        if lower_tag in _ROLL_VOID_TAGS or lower_tag not in _ROLL_ALLOWED_TAGS:
            return
        if lower_tag in self._open_tags:
            while self._open_tags:
                popped = self._open_tags.pop()
                self._pieces.append(f"</{popped}>")
                if popped == lower_tag:
                    break

    def handle_data(self, data: str) -> None:
        if self._strip_stack or not data:
            return
        self._pieces.append(escape(data, quote=False))

    def get_html(self) -> str:
        while self._open_tags:
            popped = self._open_tags.pop()
            self._pieces.append(f"</{popped}>")
        return "".join(self._pieces).strip()

    @staticmethod
    def _sanitize_attrs(tag: str, attrs: list[tuple[str, str | None]]) -> str:
        cleaned: list[str] = []
        seen: set[str] = set()
        for raw_name, raw_val in attrs:
            name = raw_name.lower().strip()
            if not name or name in seen or name.startswith("on"):
                continue
            if name == "class" and raw_val:
                tokens = [
                    tok for tok in raw_val.split()
                    if _ROLL_CLASS_TOKEN_RE.match(tok)
                ][:16]
                if tokens:
                    seen.add("class")
                    cleaned.append(f' class="{escape(" ".join(tokens), quote=True)}"')
            elif name == "title" and raw_val:
                title_val = raw_val.strip()[:300]
                if title_val:
                    seen.add("title")
                    cleaned.append(f' title="{escape(title_val, quote=True)}"')
            elif name in ("colspan", "rowspan") and tag in ("th", "td") and raw_val:
                val_str = raw_val.strip()
                if val_str.isdigit():
                    span_num = int(val_str)
                    if 1 <= span_num <= 20:
                        seen.add(name)
                        cleaned.append(f' {name}="{span_num}"')
            elif name == "open" and tag == "details":
                seen.add("open")
                cleaned.append(" open")
        return "".join(cleaned)


def sanitize_roll_html(raw_html: str) -> Optional[str]:
    """Sanitize untrusted roll card HTML using a strict tag/attribute allowlist."""
    if len(raw_html) > _ROLL_HTML_MAX_CHARS:
        raise ValueError(f"Roll HTML exceeds maximum length of {_ROLL_HTML_MAX_CHARS} characters.")
    parser = _RollHtmlSanitizer()
    parser.feed(raw_html)
    parser.close()
    sanitized = parser.get_html()
    return sanitized if sanitized else None


class DieRollGroup(BaseModel):
    model_config = ConfigDict(extra="ignore")

    rolls: list[int | float] = Field(default_factory=list, max_length=50)
    faces: Optional[int] = Field(default=None, ge=1, le=1000)
    formula: Optional[str] = Field(default=None, max_length=200)


class RollEntry(BaseModel):
    model_config = ConfigDict(extra="ignore")

    total: Optional[int | float | str] = Field(default=None)
    result: Optional[int | float | str] = Field(default=None)
    formula: Optional[str] = Field(default=None, max_length=200)
    is_crit: Optional[bool] = None
    is_fail: Optional[bool] = None
    rolls: Optional[list[DieRollGroup]] = Field(default=None, max_length=20)
    type: Optional[str] = Field(default=None, max_length=100)

    @field_validator("total", "result")
    @classmethod
    def _validate_scalar_bound(cls, val: Optional[int | float | str]) -> Optional[int | float | str]:
        if val is not None and len(str(val)) > 100:
            raise ValueError("Roll value exceeds maximum length.")
        return val


DamageRollTuple2: TypeAlias = tuple[Optional[str], Optional[RollEntry]]
DamageRollTuple3: TypeAlias = tuple[Optional[str], Optional[RollEntry], Optional[str]]


class TotalDamageObject(BaseModel):
    model_config = ConfigDict(extra="ignore")

    total: int | float | str

    @field_validator("total")
    @classmethod
    def _validate_total_bound(cls, val: int | float | str) -> int | float | str:
        if len(str(val)) > 100:
            raise ValueError("Total damage value exceeds maximum length.")
        return val


class RollDataPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    title: Optional[str] = Field(default=None, max_length=300)
    character: Optional[str] = Field(default=None, max_length=200)
    attack_rolls: list[RollEntry] = Field(default_factory=list, max_length=25)
    damage_rolls: list[DamageRollTuple2 | DamageRollTuple3] = Field(default_factory=list, max_length=25)
    total_damages: dict[str, int | float | str | TotalDamageObject] = Field(default_factory=dict)
    html: Optional[str] = Field(default=None, max_length=_ROLL_HTML_MAX_CHARS)
    description: Optional[str] = Field(default=None, max_length=2000)
    whisper: Optional[int | str | bool] = None
    forwarded_to_agent: Optional[bool] = None

    @field_validator("damage_rolls")
    @classmethod
    def _validate_damage_labels(
        cls,
        value: list[DamageRollTuple2 | DamageRollTuple3],
    ) -> list[DamageRollTuple2 | DamageRollTuple3]:
        for item in value:
            label = item[0]
            if label is not None and len(label) > 100:
                raise ValueError("Damage type label exceeds maximum length.")
            if len(item) == 3 and item[2] is not None and len(item[2]) > 200:
                raise ValueError("Damage formula exceeds maximum length.")
        return value

    @field_validator("total_damages")
    @classmethod
    def _validate_total_damages(
        cls,
        value: dict[str, int | float | str | TotalDamageObject],
    ) -> dict[str, int | float | str | TotalDamageObject]:
        if len(value) > 25:
            raise ValueError("total_damages cannot contain more than 25 entries.")
        for key, entry in value.items():
            if len(key) > 100:
                raise ValueError("total_damages key exceeds maximum length.")
            if len(str(entry)) > 200:
                raise ValueError("total_damages value exceeds maximum length.")
        return value

    @field_validator("whisper")
    @classmethod
    def _validate_whisper(cls, value: Optional[int | str | bool]) -> Optional[int | str | bool]:
        if value is not None and len(str(value)) > 100:
            raise ValueError("whisper field exceeds maximum length.")
        return value

    @field_validator("html")
    @classmethod
    def _sanitize_html_field(cls, value: Optional[str]) -> Optional[str]:
        if value is None:
            return None
        return sanitize_roll_html(value)


class ChatMessage(BaseModel):
    author: str = Field(max_length=200)
    text: str = Field(max_length=4000)
    roll_data: Optional[RollDataPayload] = None


class OratorCommand(BaseModel):
    text: str = Field(min_length=1, max_length=2000)


class SuggestionVote(BaseModel):
    voter: str
    target_author: str


class SuggestionWithdrawal(BaseModel):
    author: str


class ViewerCollabRequest(BaseModel):
    enabled: bool


class CanvasPinRequest(BaseModel):
    pinned: bool


class OratorAction(BaseModel):
    action: Literal[
        "new_music", "new_image",
        "previous_music", "next_music", "previous_image", "next_image", "bookmark_image",
        "bookmark_page", "show_game_page",
        "toggle_music_pin", "toggle_canvas_pin",
        "update_story", "update_ui",
    ]
    history_index: int | None = Field(default=None, ge=0, strict=True)
    page_id: str | None = Field(default=None, min_length=1, max_length=128)


class OratorActionResponse(BaseModel):
    status: str
    pinned: bool
    music_pinned: bool
    orator_cursor: int | None
    music_orator_cursor: int | None = None


class A2UIActionBody(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    surfaceId: str = Field(min_length=1, max_length=100)
    sourceComponentId: str = Field(min_length=1, max_length=100)
    timestamp: str = Field(min_length=1, max_length=100)
    context: dict = Field(default_factory=dict)
    wantResponse: bool = False


class A2UIActionEnvelope(BaseModel):
    version: str
    action: A2UIActionBody


class A2UISurfacePlacement(BaseModel):
    left_pct: float = Field(ge=2, le=98)
    top_pct: float = Field(ge=2, le=98)


# ========================================
# Canvas & WebSocket Endpoints
# ========================================

def _state(theater_id: str) -> CanvasStateManager:
    """Resolve the theater coordinator before selecting one of its components."""
    if not theater_id or not theater_id.strip():
        raise HTTPException(status_code=400, detail="theater_id is required.")
    return object_registry.canvas_states.get(theater_id.strip())


def _unregister_doodle_websocket(state: CanvasStateManager, websocket: WebSocket) -> None:
    connections = state.connections
    if websocket in connections.active_ws_connections:
        connections.active_ws_connections.remove(websocket)
    connections.active_user_connections.pop(websocket, None)
    connections.doodle_subscriptions.pop(websocket, None)


async def _broadcast_doodle(state: CanvasStateManager, message: dict[str, JsonValue], sender: WebSocket | None = None) -> None:
    connections = state.connections
    page_id = message.get("page_id")
    recipients = [connection for connection in connections.active_ws_connections
                  if connection is not sender
                  and (not page_id or connections.doodle_subscriptions.get(connection) == page_id)]
    results = await asyncio.gather(*(connection.send_json(message) for connection in recipients), return_exceptions=True)
    for connection, result in zip(recipients, results):
        if isinstance(result, BaseException):
            _unregister_doodle_websocket(state, connection)


async def _broadcast_state_message(state: Any, message: dict[str, object]) -> None:
    connections = state.connections
    recipients = list(connections.active_state_ws_connections)
    results = await asyncio.gather(*(connection.send_json(message) for connection in recipients), return_exceptions=True)
    for connection, result in zip(recipients, results):
        if isinstance(result, BaseException) and connection in connections.active_state_ws_connections:
            connections.active_state_ws_connections.remove(connection)


def _enable_state_notifications(state: Any) -> None:
    """Bind component invalidations to this route module's WebSocket transport."""
    connections = state.connections
    if getattr(connections, "_api_state_notification_transport", False):
        return

    def notify(*domains: str) -> None:
        connections.state_revision += 1
        loop = connections.state_ws_loop
        if not connections.active_state_ws_connections or loop is None or loop.is_closed():
            return
        payload = {
            "type": "state_changed",
            "revision": connections.state_revision,
            "domains": sorted(set(domains)),
        }
        try:
            running_loop = asyncio.get_running_loop()
            if running_loop is loop:
                loop.create_task(_broadcast_state_message(state, payload))
            else:
                asyncio.run_coroutine_threadsafe(_broadcast_state_message(state, payload), loop)
        except RuntimeError:
            pass

    connections.notify = notify
    connections._api_state_notification_transport = True


async def broadcast_baton_update(theater_id: str, baton_state: dict[str, object]) -> None:
    """Send the baton state through the theater's doodle transport."""
    state = _state(theater_id)
    users = {
        user["id"]: {"id": user["id"], "username": user.get("username", "")}
        for user in state.connections.active_user_connections.values()
        if user and "id" in user
    }
    await _broadcast_doodle(state, {"type": "baton_state", "baton_state": baton_state, "active_viewers": list(users.values())})


async def _apply_doodle_message(state: CanvasStateManager, data: dict[str, JsonValue], sender: WebSocket) -> None:
    """Validate, persist, and relay the browser doodle protocol."""
    connections = state.connections
    message_id = data.get("client_message_id")
    message_id = message_id if type(message_id) is str and len(message_id) <= 128 else None

    async def acknowledge() -> None:
        if not message_id:
            return
        connections.processed_doodle_message_ids.add(message_id)
        if len(connections.processed_doodle_message_ids) > 2_000:
            connections.processed_doodle_message_ids.clear()
            connections.processed_doodle_message_ids.add(message_id)
        await sender.send_json({"type": "doodle_ack", "client_message_id": message_id})

    if message_id and message_id in connections.processed_doodle_message_ids:
        await sender.send_json({"type": "doodle_ack", "client_message_id": message_id})
        return

    page_id = str(data.get("page_id") or "")
    doodles = state.doodles_for_page(page_id) if page_id else state.doodles
    if doodles is None:
        await acknowledge()
        return

    if data.get("type") == "subscribe_doodles":
        connections.doodle_subscriptions[sender] = page_id
        await sender.send_json(doodles.snapshot())
        return

    async def broadcast(message: dict[str, JsonValue], exclude: WebSocket | None = None) -> None:
        broadcast_page_id = page_id or doodles.page_id
        payload = {**message, "page_id": broadcast_page_id} if broadcast_page_id else message
        await _broadcast_doodle(state, payload, exclude)

    if data.get("type") == "toggle_doodles":
        doodles.enabled = bool(data.get("enabled", True))
        state.persist()
        await broadcast({"type": "doodles_toggle", "enabled": doodles.enabled})
        await acknowledge()
        return

    if data.get("type") == "draw_batch":
        color, size, points = data.get("color"), data.get("size", 3), data.get("points")
        stroke_id = data.get("stroke_id")
        stroke_id_str = str(stroke_id) if type(stroke_id) is str and stroke_id else None
        if not isinstance(points, list) or len(points) < 4 or len(points) % 2 or len(points) > 400:
            return
        try:
            normalized_points = [float(point) for point in points]
            normalized_size = float(size)
        except (TypeError, ValueError):
            return
        if not all(0 <= point <= 1 for point in normalized_points) or not 1 <= normalized_size <= 100:
            return
        doodles.add([
            {"type": "draw", "x0": normalized_points[index], "y0": normalized_points[index + 1],
             "x1": normalized_points[index + 2], "y1": normalized_points[index + 3],
             "color": color, "size": normalized_size,
             **({"stroke_id": stroke_id_str} if stroke_id_str else {})}
            for index in range(0, len(normalized_points) - 2, 2)
        ])
        await broadcast({"type": "draw_batch", "color": color, "size": normalized_size,
                         "points": normalized_points,
                         **({"stroke_id": stroke_id_str} if stroke_id_str else {})}, sender)
        await acknowledge()
        return

    if data.get("type") == "remove_draw":
        stroke_id = str(data.get("stroke_id") or "")
        ids = data.get("ids")
        id_list: list[str] | None = [str(i) for i in ids] if type(ids) is list else None
        doodles.remove_draw(stroke_id=stroke_id if stroke_id else None, ids=id_list)
        await broadcast(data, sender)
        await acknowledge()
        return

    if data.get("type") == "text":
        current_user = state.connections.active_user_connections.get(sender)
        theater_id = sender.state.theater_id
        deployment = object_registry.db.get_deployment(theater_id) if theater_id else None
        is_orator = bool(deployment and can_control_agent_websocket(deployment, current_user=current_user))
        if theater_id and not is_orator and not state.ui.viewer_collab_enabled:
            await sender.send_json({"type": "text_annotation_rejected", "client_message_id": message_id})
            await acknowledge()
            return

        text = data.get("text")
        font = data.get("font", "Outfit")
        color = data.get("color", "#ffffff")
        annotation_id = str(data.get("id") or uuid4().hex)
        if len(annotation_id) > 128:
            return
        allowed_fonts = {"Outfit", "Bangers", "Cinzel", "MedievalSharp", "Creepster", "Lacquer", "Rubik Glitch"}
        try:
            x, y, size = float(data.get("x")), float(data.get("y")), float(data.get("size", 32))
        except (TypeError, ValueError):
            return
        if (
            type(text) is not str or not str(text).strip() or len(str(text)) > 240
            or not 0 <= x <= 1 or not 0 <= y <= 1 or not 12 <= size <= 96
            or font not in allowed_fonts or type(color) is not str or len(str(color)) > 32
        ):
            return
        moderation = default_content_filter.check_text(str(text))
        if not moderation.allowed:
            await sender.send_json(
                {
                    "type": "text_annotation_rejected",
                    "client_message_id": message_id,
                    "detail": moderation.reason or DEFAULT_REJECTION_MESSAGE,
                }
            )
            await acknowledge()
            return
        action: dict[str, str | float] = {
            "type": "text", "id": annotation_id, "x": x, "y": y, "text": str(text).strip(),
            "color": str(color), "size": size, "font": str(font),
        }
        doodles.save_text(action)
        await broadcast(action, sender)
        await acknowledge()
        return

    if data.get("type") == "stamp":
        current_user = state.connections.active_user_connections.get(sender)
        theater_id = sender.state.theater_id
        deployment = object_registry.db.get_deployment(theater_id) if theater_id else None
        user_allowed = True
        if theater_id:
            user_allowed = bool(deployment and is_contributor(deployment, current_user=current_user))
        if not user_allowed:
            await sender.send_json({"type": "stamp_rejected", "client_message_id": message_id})
            await acknowledge()
            return

        stamp_id = data.get("stamp_id")
        user_id = current_user.get("id") if (current_user and current_user.get("id")) else data.get("user_id")
        action_id = str(data.get("id") or uuid4().hex)
        if len(action_id) > 128:
            return
        try:
            x, y = float(data.get("x")), float(data.get("y"))
            size = float(data.get("size", 80))
            rotation = float(data.get("rotation", 0))
        except (TypeError, ValueError):
            return
        if not (0 <= x <= 1 and 0 <= y <= 1 and 10 <= size <= 512 and math.isfinite(rotation)):
            return
        url = str(data.get("url") or f"/api/stamps/{stamp_id}")
        name = str(data.get("name") or "Stamp")[:100]

        stamp_action: dict[str, str | float | int | None] = {
            "type": "stamp",
            "id": action_id,
            "stamp_id": stamp_id,
            "user_id": user_id,
            "url": url,
            "name": name,
            "x": x,
            "y": y,
            "size": size,
            "rotation": rotation % 360,
        }
        if doodles.save_stamp(stamp_action) is False:
            await sender.send_json({"type": "stamp_rejected", "client_message_id": message_id})
            await sender.send_json(doodles.snapshot())
            await acknowledge()
            return
        await broadcast(stamp_action, sender)
        await acknowledge()
        return

    if data.get("type") == "remove_text":
        current_user = state.connections.active_user_connections.get(sender)
        theater_id = sender.state.theater_id
        deployment = object_registry.db.get_deployment(theater_id) if theater_id else None
        is_orator = bool(deployment and can_control_agent_websocket(deployment, current_user=current_user))
        if theater_id and not is_orator and not state.ui.viewer_collab_enabled:
            await sender.send_json(doodles.snapshot())
            await acknowledge()
            return
        action_id = str(data.get("id", ""))
        if action_id:
            doodles.remove_text(action_id)
            await broadcast({"type": "remove_text", "id": action_id}, sender)
        await acknowledge()
        return

    if data.get("type") == "remove_stamp":
        current_user = state.connections.active_user_connections.get(sender)
        theater_id = sender.state.theater_id
        deployment = object_registry.db.get_deployment(theater_id) if theater_id else None
        user_allowed = True
        if theater_id:
            user_allowed = bool(deployment and is_contributor(deployment, current_user=current_user))
        if not user_allowed:
            await acknowledge()
            return
        action_id = str(data.get("id", ""))
        if action_id:
            if doodles.remove_stamp(action_id) is not False:
                await broadcast({"type": "remove_stamp", "id": action_id}, sender)
            else:
                await sender.send_json(doodles.snapshot())
        await acknowledge()
        return

    if data.get("type") == "select_stamp":
        current_user = state.connections.active_user_connections.get(sender)
        theater_id = sender.state.theater_id
        deployment = object_registry.db.get_deployment(theater_id) if theater_id else None
        user_allowed = True
        if theater_id:
            user_allowed = bool(deployment and is_contributor(deployment, current_user=current_user))
        if not user_allowed:
            await acknowledge()
            return
        action_id = str(data.get("id", ""))
        if action_id:
            if doodles.select_stamp(action_id):
                await broadcast({"type": "select_stamp", "id": action_id}, sender)
        await acknowledge()
        return

    if data.get("type") in {"clear", "draw"}:
        doodles.add([data])
        if data.get("type") == "clear" and any(item.get("managed_by") == "game" for item in doodles.doodles):
            await broadcast(doodles.snapshot())
        else:
            await broadcast(data, sender)
        await acknowledge()

@app.websocket("/ws/doodle")
async def websocket_endpoint(
    websocket: WebSocket,
    theater_id: Optional[str] = None,
    join_key: Optional[str] = None,
    page_id: str | None = None,
) -> None:
    if not theater_id or not theater_id.strip():
        await websocket.close(code=1008)
        return
    theater_id = theater_id.strip()
    try:
        await _require_canvas_access_async(websocket, theater_id, join_key=join_key)
    except HTTPException:
        await websocket.close(code=1008)
        return
    await websocket.accept()
    websocket.state.theater_id = theater_id
    current_user = await get_current_user_async(websocket)
    cs = _state(theater_id)
    connections = cs.connections
    if websocket not in connections.active_ws_connections:
        connections.active_ws_connections.append(websocket)
    connections.active_user_connections[websocket] = current_user
    connections.state_ws_loop = asyncio.get_running_loop()
    initial_doodles = cs.doodles_for_page(page_id) if page_id else cs.doodles
    if initial_doodles is None:
        _unregister_doodle_websocket(cs, websocket)
        await websocket.close(code=1008)
        return
    await websocket.send_json({"type": "doodles_toggle", "enabled": initial_doodles.enabled,
                               "page_id": initial_doodles.page_id})
    connections.doodle_subscriptions[websocket] = initial_doodles.page_id
    await websocket.send_json(initial_doodles.snapshot())

    baton_st = await object_registry.db.get_theater_baton_state_async(theater_id)
    if baton_st:
        await broadcast_baton_update(theater_id, baton_st)

    try:
        while True:
            data = await websocket.receive_json()
            await _apply_doodle_message(cs, data, websocket)
    except WebSocketDisconnect:
        _unregister_doodle_websocket(cs, websocket)
        baton_st = await object_registry.db.get_theater_baton_state_async(theater_id)
        if baton_st:
            await broadcast_baton_update(theater_id, baton_st)


@app.websocket("/ws/canvas-state")
async def canvas_state_websocket_endpoint(
    websocket: WebSocket,
    theater_id: Optional[str] = None,
    join_key: Optional[str] = None,
):
    """Notification-only state channel; REST remains the source of truth."""
    if not theater_id or not theater_id.strip():
        await websocket.close(code=1008)
        return
    theater_id = theater_id.strip()
    try:
        await _require_canvas_access_async(websocket, theater_id, join_key=join_key)
    except HTTPException:
        await websocket.close(code=1008)
        return
    await websocket.accept()
    state = _state(theater_id)
    connections = state.connections
    _enable_state_notifications(state)
    if websocket not in connections.active_state_ws_connections:
        connections.active_state_ws_connections.append(websocket)
    connections.state_ws_loop = asyncio.get_running_loop()
    await websocket.send_json({"type": "state_ready", "revision": connections.state_revision})
    try:
        # This endpoint accepts no application commands. Receiving here only
        # lets the server promptly notice a disconnected browser.
        while True:
            await websocket.receive()
    except (WebSocketDisconnect, RuntimeError):
        pass
    finally:
        if websocket in connections.active_state_ws_connections:
            connections.active_state_ws_connections.remove(websocket)


@app.api_route("/api/orator/toggle_mic", methods=["GET", "POST"])
async def trigger_orator_mic_toggle(request: Request, theater_id: str):
    if not theater_id or not theater_id.strip():
        raise HTTPException(status_code=400, detail="theater_id is required.")
    theater_id = theater_id.strip()
    user = await get_current_user_async(request)
    if not user:
        raise HTTPException(status_code=401, detail="Authentication required to control Orator microphone.")

    dep = object_registry.db.get_deployment(theater_id)
    if not dep:
        raise HTTPException(status_code=404, detail="Active theater not found.")
    if dep["user_id"] != user["id"]:
        raise HTTPException(status_code=403, detail="Permission denied. Only the theater owner can control the Orator microphone.")

    state = _state(theater_id)
    count = 0
    for websocket in list(state.connections.active_ws_connections):
        try:
            await websocket.send_json({"type": "toggle_mic"})
            count += 1
        except Exception:
            _unregister_doodle_websocket(state, websocket)
    return {"status": "ok", "broadcasted_to": count}


def _request_username(request: Request) -> str:
    current_user = get_current_user(request)
    if type(current_user) is dict:
        raw_username = current_user.get("username")
        if type(raw_username) is str:
            return raw_username
    return ""


@app.get("/api/latest")
def get_latest_image(
    request: Request,
    theater_id: str,
    join_key: Optional[str] = None,
):
    if not theater_id or not theater_id.strip():
        raise HTTPException(status_code=400, detail="theater_id is required.")
    theater_id = theater_id.strip()
    _require_canvas_access(request, theater_id, join_key=join_key)
    theater_dir = object_registry.theater_manager.theater(theater_id).directory()
    if not theater_dir.exists():
        object_registry.theater_repository.reconstruct_theater(theater_id, theater_dir)
    username = _request_username(request)
    latest = _state(theater_id).get_latest_state(username=username) if username else _state(theater_id).get_latest_state()
    session = object_registry.live_agent_manager.get_session(theater_id)
    return {**latest, "agent_running": bool(session and session.is_alive)}

@app.get("/api/doodles")
def get_page_doodles(request: Request, theater_id: str, page_id: str,
                     join_key: str | None = None) -> DoodleSnapshot:
    """Load only the requested history page; regular canvas polling contains no strokes."""
    _require_canvas_access(request, theater_id, join_key=join_key)
    doodles = _state(theater_id).doodles_for_page(page_id)
    if doodles is None:
        raise HTTPException(status_code=404, detail="Canvas history page not found.")
    return doodles.snapshot()


def _blocked_usernames_for_request(request: Request) -> frozenset[str]:
    """Return lowercased usernames blocked by the authenticated caller, if any."""
    user = get_current_user(request, record_activity=False)
    if type(user) is not dict:
        return frozenset()
    raw_user_id = user.get("id")
    if raw_user_id is None:
        return frozenset()
    blocked = object_registry.db.get_blocked_usernames(int(raw_user_id))
    return blocked if type(blocked) is frozenset else frozenset()


@app.get("/api/chat")
def get_chat(
    request: Request,
    theater_id: str,
    join_key: Optional[str] = None,
) -> list[dict]:
    if not theater_id or not theater_id.strip():
        raise HTTPException(status_code=400, detail="theater_id is required.")
    theater_id = theater_id.strip()
    _require_canvas_access(request, theater_id, join_key=join_key)
    blocked_authors = _blocked_usernames_for_request(request)
    return _state(theater_id).chat.get_messages(blocked_authors=blocked_authors)


@app.post("/api/a2ui/action")
def post_a2ui_action(
    payload: A2UIActionEnvelope,
    request: Request,
    theater_id: str,
    join_key: Optional[str] = None,
) -> dict[str, str]:
    """Resolve a rendered control and submit its game command or story input."""
    _require_canvas_access(request, theater_id, join_key=join_key)
    if payload.version != "v1.0":
        raise HTTPException(status_code=400, detail="Unsupported A2UI protocol version.")
    deployment = object_registry.db.get_deployment(theater_id)
    current_user = get_current_user(request)
    if not can_control_agent_websocket(deployment, current_user=current_user):
        raise HTTPException(status_code=403, detail="Only the active orator can use interactive canvas controls.")
    state = _state(theater_id)
    action = state.ui.get_interactive_action(
        payload.action.surfaceId,
        payload.action.sourceComponentId,
        payload.action.name,
    )
    if not action:
        raise HTTPException(status_code=404, detail="This interactable is no longer active.")
    authoritative_context = action.get("context")
    if type(authoritative_context) is not dict:
        raise HTTPException(status_code=400, detail="Interactive control has no user action.")
    if "gameAction" in authoritative_context:
        serialized = authoritative_context["gameAction"]
        if type(serialized) is not str:
            raise HTTPException(status_code=400, detail="Interactive control has an invalid game action.")
        try:
            game_action = CanvasGameAction.model_validate_json(serialized)
        except ValidationError as exc:
            raise HTTPException(status_code=400, detail="Interactive control has an invalid game action.") from exc
        _apply_game_action(
            state, game_action.command, request, theater_id, actor="player",
            expected_definition_hash=game_action.definition_hash,
        )
        if state.ui.get_interactive_action(
            payload.action.surfaceId, payload.action.sourceComponentId, payload.action.name,
        ) is not None:
            state.ui.delete_surface(payload.action.surfaceId)
        return {"status": "accepted", "surface_id": payload.action.surfaceId}
    user_action = " ".join(str(
        authoritative_context.get("userAction") or authoritative_context.get("playerAction") or ""
    ).split())[:2000]
    if not user_action:
        raise HTTPException(status_code=400, detail="Interactive control has no user action.")
    session = object_registry.live_agent_manager.get_session(theater_id)
    if not session or not session.is_alive:
        raise HTTPException(status_code=409, detail="The live agent is not connected.")
    notification = (
        "[A2UI Canvas Action] The active user selected this immutable user input: "
        f"{user_action!r}. In Adventure Mode, submit in-world actions through process_user_action "
        "without rewriting them. Otherwise handle this selection directly as explicit user input."
    )
    if not session.send_user_content(types.Content(parts=[types.Part(text=notification)])):
        raise HTTPException(status_code=409, detail="The live agent could not receive the action.")
    state.ui.delete_surface(payload.action.surfaceId)
    return {"status": "accepted", "surface_id": payload.action.surfaceId}


@app.post("/api/game/action")
def post_game_action(
    payload: GameAction,
    request: Request,
    theater_id: str,
    join_key: str | None = None,
    page_id: str | None = None,
) -> dict[str, JsonValue] | None:
    """Apply a revision-checked move without requiring a live story agent."""
    _require_canvas_access(request, theater_id, join_key=join_key)
    deployment = object_registry.db.get_deployment(theater_id)
    current_user = get_current_user(request)
    is_orator = can_control_agent_websocket(deployment, current_user=current_user)
    state = _state(theater_id)
    if not is_orator:
        if not (
            state.ui is not None
            and state.ui.viewer_collab_enabled is True
            and bool(deployment)
            and is_contributor(deployment, current_user=current_user) is True
        ):
            raise HTTPException(status_code=403, detail="Only the active orator can control the game.")
    return _apply_game_action(
        state, payload, request, theater_id,
        actor="player" if is_orator else "contributor", expected_page_id=page_id,
    )


def _apply_game_action(
    state: CanvasStateManager,
    payload: GameAction,
    request: Request,
    theater_id: str,
    *,
    actor: Literal["player", "contributor"],
    expected_definition_hash: str | None = None,
    expected_page_id: str | None = None,
) -> dict[str, JsonValue] | None:
    if state.game is None:
        raise HTTPException(status_code=404, detail="This theater has no game.")
    if state.game.program is not None and state.game.program.definition.canvas_api is not None and payload.canvas_revision is None:
        raise HTTPException(status_code=400, detail="Canvas-enabled actions require the displayed canvas revision.")
    try:
        return state.game.act(
            payload, actor=actor, username=_request_username(request),
            expected_definition_hash=expected_definition_hash,
            expected_page_id=expected_page_id,
        )
    except UnauthorizedGameAction as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except StaleGameAction as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        logger.exception("Unexpected game action failure for theater %s", theater_id)
        state.game.report_error("The game encountered an unexpected error. Refresh the game before trying again.")
        raise HTTPException(status_code=500, detail="The game action failed. Refresh the game before trying again.") from exc


@app.post("/api/orator/command")
def post_orator_command(command: OratorCommand, request: Request, theater_id: str):
    """Relay a direct typed instruction from the active orator to Live."""
    _require_canvas_access(request, theater_id)
    deployment = object_registry.db.get_deployment(theater_id)
    current_user = get_current_user(request)
    if not can_control_agent_websocket(deployment, current_user=current_user):
        raise HTTPException(status_code=403, detail="Only the active orator can send commands to Narratron.")

    text = " ".join(command.text.split())
    if not text:
        raise HTTPException(status_code=400, detail="A command cannot be empty.")

    session = object_registry.live_agent_manager.get_session(theater_id)
    if not session or not session.is_alive:
        raise HTTPException(status_code=409, detail="The live agent is not connected.")

    notification = (
        "[Orator Command] The active orator typed this direct instruction: "
        f"{text!r}. Treat it as explicit user input. In Adventure Mode, submit an in-world "
        "action through process_user_action exactly as written; otherwise handle it directly."
    )
    if not session.send_user_content(types.Content(parts=[types.Part(text=notification)])):
        raise HTTPException(status_code=409, detail="The live agent could not receive the command.")
    return {"status": "accepted"}


@app.post("/api/theaters/{theater_id}/canvas-pin")
def set_canvas_pin(theater_id: str, payload: CanvasPinRequest, request: Request) -> dict[str, str | bool]:
    """Pin the current image and music on behalf of the active orator."""
    _require_canvas_access(request, theater_id)
    deployment = object_registry.db.get_deployment(theater_id)
    current_user = get_current_user(request)
    if not can_control_agent_websocket(deployment, current_user=current_user):
        raise HTTPException(status_code=403, detail="Only the active orator can pin the canvas.")

    state = _state(theater_id)
    changed = state.visual.set_pinned(payload.pinned)
    if state.audio.pinned != payload.pinned:
        state.audio.set_pinned(payload.pinned)
        changed = True
    if changed:
        state.persist()
        session = object_registry.live_agent_manager.get_session(theater_id)
        if session and session.is_alive:
            status = "pinned" if payload.pinned else "unpinned"
            guidance = (
                "Image, animation, and music tools are now blocked; keep the current image and music unchanged."
                if payload.pinned
                else "Image, animation, and music tools are available again."
            )
            session.send_notification(types.Content(role="system", parts=[types.Part(text=(
                f"[System Notification] The orator has {status} the canvas image and music. {guidance}"
            ))]))
    return {"theater_id": theater_id, "pinned": state.visual.pinned, "music_pinned": state.audio.pinned}


@app.post("/api/theaters/{theater_id}/orator-action")
def post_orator_action(
    theater_id: str, payload: OratorAction, request: Request
) -> OratorActionResponse:
    """Apply an authorized action wheel selection and relay intent to Narratron."""
    _require_canvas_access(request, theater_id)
    deployment = object_registry.db.get_deployment(theater_id)
    if not can_control_agent_websocket(deployment, current_user=get_current_user(request)):
        raise HTTPException(status_code=403, detail="Only the active orator can use the action wheel.")
    state = _state(theater_id)
    session = object_registry.live_agent_manager.get_session(theater_id)
    if payload.action in ("update_story", "update_ui"):
        if not session or not session.is_alive:
            raise HTTPException(status_code=409, detail="Connect Narratron before requesting an update.")
        suite = None
        adventure_mode = session.config.get("story_planning", {}).get("adventure_mode", False)
        if payload.action == "update_story":
            instruction = (
                "Process this explicit out-of-character story update now in Adventure Mode. Call "
                "process_user_action with user_action='Update the story from the current audience intent "
                "and canvas annotations.' and put the requested changes in the nudge parameter. "
                "Wait for the story result before staging upcoming visuals. Preserve player agency "
                "and established continuity; do not invent a player action to advance the story."
                if adventure_mode
                else "Update the notepad and reference manager from the audience intent and canvas "
                "annotations using update_sticky_note and create_or_update_character as appropriate. "
                "Register relevant scene and character changes for the ongoing story."
            )
            if adventure_mode:
                suite = session.story_planning_tools
                names = {"process_user_action"}
        else:
            instruction = (
                "Update the interactive canvas UI for the current story and audience intent using the "
                "available interactive canvas tools. Refresh relevant controls and information."
            )
            suite = session.interactive_canvas_tools
            names = {"update_interactive_canvas"}
        if (payload.action == "update_ui" or adventure_mode) and suite is None:
            raise HTTPException(status_code=409, detail="The requested update tools are unavailable.")
        if state.ui.viewer_collab_enabled and session.observability_tool_enabled:
            if not session.send_agent_requested_observability(
                force=True, include_capture_reference=payload.action != "update_story"
            ):
                raise HTTPException(status_code=409, detail="Narratron could not receive the canvas capture.")
            instruction += " Use the accompanying canvas capture, including audience drawings, stamps, and text annotations."
        if suite is not None:
            suite.request_orator_bypass(names)
        if not session.send_notification(types.Content(role="system", parts=[types.Part(text=(
            f"[Orator Action] {instruction} This is an explicit orator request. "
            "The requested action may run once without further speech or a new story result. "
            "Use this one-time pass within one minute."
        ))])):
            if suite is not None:
                suite.cancel_orator_bypass()
            raise HTTPException(status_code=409, detail="Narratron could not receive the action.")
    elif payload.action in ("new_image", "new_music"):
        is_image = payload.action == "new_image"
        if not session or not session.is_alive:
            raise HTTPException(status_code=409, detail="Connect Narratron before requesting new media.")
        suite = session.image_tools if is_image else session.music_tools
        if suite is None:
            raise HTTPException(status_code=409, detail="The requested media tools are unavailable.")
        names = {"create_image"} if is_image else {"create_music", "play_music"}
        if is_image:
            instruction = (
                "Generate and display a fresh image for the current "
                "narrated scene now using create_image with display=True. "
                "Do not re-show an image that is already on screen (never use show_image to redisplay the current image)."
            )
            if state.ui.viewer_collab_enabled and session.observability_tool_enabled:
                logger.info("[Orator Action] Triggering forced canvas observability capture.")
                if not session.send_agent_requested_observability(force=True):
                    raise HTTPException(status_code=409, detail="Narratron could not receive the canvas capture.")
                instruction += (
                    " Visually inspect the attached canvas capture and use the audience drawings, "
                    "stamps, and text annotations to build a modified scene."
                )
        else:
            instruction = (
                "Start different music for the current narrated scene now. Use play_music for an available playlist, "
                "or create_music if generated music is enabled."
            )
        if is_image:
            state.visual.request_immediate_image()
        suite.request_orator_bypass(names)
        logger.info(f"[Orator Action] {instruction}")
        if not session.send_notification(types.Content(role="system", parts=[types.Part(text=(
            f"[Orator Action] {instruction} This is an explicit orator request; "
            "the next requested media action has a one-time pass through pin protection, its regular cooldown, "
            "and input/story-result requirements. Do it now without waiting for speech or another story turn. "
            "Pin state stays unchanged; after this request, keep pinned media unchanged. Use the pass within one minute."
        ))])):
            suite.cancel_orator_bypass()
            if is_image:
                state.visual.cancel_immediate_image()
            raise HTTPException(status_code=409, detail="Narratron could not receive the action.")
    elif payload.action == "show_game_page":
        try:
            state.show_game_page()
        except (ValueError, OverflowError) as exc:
            raise HTTPException(status_code=400, detail="The rendered game page is unavailable.") from exc
    elif payload.action in ("bookmark_page", "bookmark_image"):
        if payload.action == "bookmark_page":
            found = payload.page_id is not None and state.visual.select_history_page(payload.page_id)
        else:
            found = payload.history_index is not None and state.visual.select_history_image(payload.history_index)
        if not found:
            raise HTTPException(status_code=400, detail="Bookmarked page is no longer available.")
        if session and session.is_alive:
            session.send_content(types.Content(role="system", parts=[types.Part(text=(
                "[Orator Action] The orator returned to a bookmarked canvas page."
            ))]))
    elif payload.action == "previous_image":
        if not state.visual.previous_image():
            raise HTTPException(status_code=400, detail="No previous canvas page available.")
        if session and session.is_alive:
            session.send_content(types.Content(role="system", parts=[types.Part(text=(
                "[Orator Action] The orator returned to the previous canvas page."
            ))]))
    elif payload.action == "next_image":
        if not state.visual.next_image():
            raise HTTPException(status_code=400, detail="No next canvas page available.")
        if session and session.is_alive:
            session.send_content(types.Content(role="system", parts=[types.Part(text=(
                "[Orator Action] The orator advanced to the next canvas page."
            ))]))
    elif payload.action == "previous_music":
        if not state.audio.previous_music():
            raise HTTPException(status_code=400, detail="No previous music available.")
        if session and session.is_alive:
            session.send_content(types.Content(role="system", parts=[types.Part(text=(
                "[Orator Action] The orator reverted to the previous music track."
            ))]))
    elif payload.action == "next_music":
        if not state.audio.next_music():
            raise HTTPException(status_code=400, detail="No next music available.")
        if session and session.is_alive:
            session.send_content(types.Content(role="system", parts=[types.Part(text=(
                "[Orator Action] The orator advanced to the next music track."
            ))]))
    elif payload.action == "toggle_canvas_pin":
        state.visual.set_pinned(not state.visual.pinned)
        if session and session.is_alive:
            session.send_notification(types.Content(role="system", parts=[types.Part(text=(
                f"[Orator Action] Canvas pinned: {state.visual.pinned}. Music pinned: {state.audio.pinned}. "
                "Keep pinned media unchanged until the orator unpins it."
            ))]))
    elif payload.action == "toggle_music_pin":
        state.audio.set_pinned(not state.audio.pinned)
        if session and session.is_alive:
            session.send_notification(types.Content(role="system", parts=[types.Part(text=(
                f"[Orator Action] Canvas pinned: {state.visual.pinned}. Music pinned: {state.audio.pinned}. "
                "Keep pinned media unchanged until the orator unpins it."
            ))]))
    if payload.action != "show_game_page":
        state.persist()
    return {
        "status": "accepted",
        "pinned": state.visual.pinned,
        "music_pinned": state.audio.pinned,
        "orator_cursor": state.visual.orator_cursor,
        "music_orator_cursor": state.audio.orator_cursor,
    }


@app.patch("/api/a2ui/surfaces/{surface_id}")
def move_a2ui_surface(
    surface_id: str, payload: A2UISurfacePlacement, request: Request, theater_id: str
):
    """Move a generated surface for all connected canvas viewers."""
    _require_canvas_access(request, theater_id)
    deployment = object_registry.db.get_deployment(theater_id)
    current_user = get_current_user(request)
    if not can_control_agent_websocket(deployment, current_user=current_user):
        raise HTTPException(status_code=403, detail="Only the active orator can move interactables.")
    placement = _state(theater_id).ui.move_surface(surface_id, payload.left_pct, payload.top_pct)
    if placement is None:
        raise HTTPException(status_code=404, detail="This interactable is no longer active.")
    return {"status": "moved", "surface_id": surface_id, "placement": placement}


@app.delete("/api/a2ui/surfaces/{surface_id}")
def delete_a2ui_surface(surface_id: str, request: Request, theater_id: str):
    """Let the active orator remove an unwanted generated surface."""
    _require_canvas_access(request, theater_id)
    deployment = object_registry.db.get_deployment(theater_id)
    current_user = get_current_user(request)
    if not can_control_agent_websocket(deployment, current_user=current_user):
        raise HTTPException(status_code=403, detail="Only the active orator can delete interactables.")
    if not _state(theater_id).ui.delete_surface(surface_id):
        raise HTTPException(status_code=404, detail="This interactable is no longer active.")
    return {"status": "deleted", "surface_id": surface_id}

@app.post("/api/chat")
def post_chat(msg: ChatMessage, request: Request, theater_id: str) -> dict[str, JsonValue]:
    if not theater_id or not theater_id.strip():
        raise HTTPException(status_code=400, detail="theater_id is required.")
    theater_id = theater_id.strip()
    _require_canvas_access(request, theater_id)

    user = get_current_user(request, record_activity=False)
    author = (user.get("display_name") or user["username"]) if user else msg.author.strip()
    profile_username = user["username"] if user else None
    profile_color = user.get("profile_color") if user else None
    command_parts = msg.text.strip().split(maxsplit=1)
    if command_parts and command_parts[0].lower() == "/suggest":
        suggestion_text = command_parts[1] if len(command_parts) > 1 else ""
        if not suggestion_text:
            raise HTTPException(status_code=400, detail="A suggestion must include text after /suggest.")
        moderation = default_content_filter.check_text(suggestion_text)
        if not moderation.allowed:
            raise HTTPException(
                status_code=400,
                detail=moderation.reason or DEFAULT_REJECTION_MESSAGE,
            )
        try:
            suggestion_kwargs: dict[str, str] = {}
            if profile_username:
                suggestion_kwargs["profile_username"] = profile_username
                if profile_color:
                    suggestion_kwargs["profile_color"] = profile_color
            state = _state(theater_id)
            suggestion = state.chat.add_suggestion(author, suggestion_text, **suggestion_kwargs)
            state.notify_changed("chat", "suggestions")
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {"status": "ok", "type": "suggestion", "suggestion": suggestion}

    moderation = default_content_filter.check_text(msg.text)
    if not moderation.allowed:
        raise HTTPException(
            status_code=400,
            detail=moderation.reason or DEFAULT_REJECTION_MESSAGE,
        )

    chat_kwargs: dict[str, JsonValue] = {"author": author}
    if profile_username:
        chat_kwargs["profile_username"] = profile_username
        if profile_color:
            chat_kwargs["profile_color"] = profile_color
    if msg.roll_data is not None:
        deployment = object_registry.db.get_deployment(theater_id)
        if deployment and not is_contributor(deployment, current_user=user):
            raise HTTPException(
                status_code=403,
                detail="Only users with contributors permission can submit dice rolls.",
            )
        chat_kwargs["roll_data"] = msg.roll_data.model_dump(exclude_unset=True)
    state = _state(theater_id)
    state.chat.add_message({"text": msg.text, **chat_kwargs})
    state.notify_changed("chat")

    if msg.roll_data is not None and state.ui.viewer_collab_enabled:
        if not msg.roll_data.forwarded_to_agent:
            session = object_registry.live_agent_manager.get_session(theater_id)
            if session and session.is_alive:
                session.send_user_content(
                    types.Content(parts=[types.Part(text=f"[D&D Dice Roll] {msg.text}")])
                )
    return {"status": "ok", "type": "chat"}


@app.get("/api/suggestions")
def get_suggestions(request: Request, theater_id: str) -> list[dict]:
    if not theater_id or not theater_id.strip():
        raise HTTPException(status_code=400, detail="theater_id is required.")
    theater_id = theater_id.strip()
    _require_canvas_access(request, theater_id)
    blocked_authors = _blocked_usernames_for_request(request)
    return _state(theater_id).chat.get_suggestions(blocked_authors=blocked_authors)


@app.get("/api/sticky-notes")
def get_sticky_notes(request: Request, theater_id: str) -> dict[str, JsonValue]:
    if not theater_id or not theater_id.strip():
        raise HTTPException(status_code=400, detail="theater_id is required.")
    theater_id = theater_id.strip()
    _require_canvas_access(request, theater_id)

    session = object_registry.live_agent_manager.get_session(theater_id)
    notepad = session.notepad if session is not None else _state(theater_id).notepad
    notes = notepad.get_present_sticky_notes()
    hidden_stickies = notepad.get_hidden_sticky_notes()
    return {"sticky_notes": notes, "hidden_stickies": hidden_stickies, "count": len(notes)}



@app.post("/api/suggestions/upvote")
def upvote_suggestion(vote: SuggestionVote, request: Request, theater_id: str):
    if not theater_id or not theater_id.strip():
        raise HTTPException(status_code=400, detail="theater_id is required.")
    theater_id = theater_id.strip()
    _require_canvas_access(request, theater_id)
    state = _state(theater_id)
    if not state.chat.upvote_suggestion(vote.voter, vote.target_author):
        raise HTTPException(status_code=404, detail="Suggestion not found or cannot be upvoted.")
    state.notify_changed("suggestions")
    return {"status": "ok", "type": "suggestion"}


@app.post("/api/suggestions/withdraw")
def withdraw_suggestion(withdrawal: SuggestionWithdrawal, request: Request, theater_id: str):
    if not theater_id or not theater_id.strip():
        raise HTTPException(status_code=400, detail="theater_id is required.")
    theater_id = theater_id.strip()
    _require_canvas_access(request, theater_id)
    state = _state(theater_id)
    if not state.chat.withdraw_suggestion(withdrawal.author):
        raise HTTPException(status_code=404, detail="Suggestion not found.")
    state.notify_changed("chat", "suggestions")
    return {"status": "ok", "type": "suggestion"}


@app.post("/api/theaters/{theater_id}/collab")
def set_viewer_collab_mode(
    theater_id: str,
    payload: ViewerCollabRequest,
    request: Request,
) -> dict[str, str | bool]:
    """Enable or disable audience collaboration for the active orator."""
    user = get_current_user(request)
    if not user:
        raise HTTPException(status_code=401, detail="Authentication required.")

    deployment = object_registry.db.get_deployment(theater_id)
    if not deployment:
        raise HTTPException(status_code=404, detail="Active theater not found.")
    if not can_control_agent_websocket(deployment, current_user=user):
        raise HTTPException(status_code=403, detail="Only the active orator can change collaboration mode.")

    _state(theater_id).ui.set_viewer_collab_enabled(payload.enabled)
    session = object_registry.live_agent_manager.get_session(theater_id)
    if session:
        session.send_collaboration_toggle_observability()
    return {
        "theater_id": theater_id,
        "viewer_collab_enabled": payload.enabled,
    }

@app.get("/api/stats")
def get_stats_api():
    """Retrieve system stats summary (accounts, 7-day active users, theater views)."""
    return object_registry.db.get_stats_summary()
