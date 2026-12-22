"""Lightweight remote for controlling an existing theater from another device."""

from fastapi import HTTPException, Query, Request, Response
from fastapi.responses import HTMLResponse
import jinja2
from pydantic import BaseModel, Field, JsonValue


import object_registry
from api_server.shared import (
    PROJECT_ROOT,
    app,
    get_current_user,
    is_contributor,
    _extract_candidate_join_key,
    _grant_canvas_access,
    _require_canvas_access,
    _valid_join_key,
)

_REMOTE_BODY_TEMPLATE = jinja2.Environment(autoescape=True).from_string(
    "<body"
    '{% if is_owner %} data-is-owner="true"{% endif %}'
    '{% if pure_viewer %} data-pure-viewer="true"{% elif owner_idle %} data-owner-idle="true"{% endif %}'
    '{% if join_key %} data-join-key="{{ join_key }}"{% endif %}'
    ">"
)


class RemoteMusicStatus(BaseModel):
    music_id: str | None
    tracks: list[str]
    paused: bool


class RemoteAgentThought(BaseModel):
    text: str = ""
    time: float = 0.0
    highlighted: bool = False


class RemoteAvatarStatus(BaseModel):
    enabled: bool = False
    package: str = ""
    action: str | None = None
    sequence: int = 0
    time: float = 0.0


class RemoteDiceResult(BaseModel):
    tier: str | None = None
    notation: str | None = None
    total: int | float | str | None = None


class RemoteToolActivity(BaseModel):
    image_generating: bool = False
    animation_generating: bool = False
    user_action_processing: bool = False
    music_generating: bool = False
    sound_effect_generating: bool = False
    dice_rolling: bool = False
    reference_generating: bool = False
    live_ready: bool = False
    dice_result: RemoteDiceResult | None = None


class RemoteStatus(BaseModel):
    theater_id: str
    agent_running: bool
    pinned: bool
    music_pinned: bool
    viewer_collab_enabled: bool
    is_adventure_mode: bool = False
    preview_url: str | None = None
    game_state: dict[str, JsonValue] | None = None
    music: RemoteMusicStatus
    sound_effects: dict[str, JsonValue]
    committed_scene_speech_generation: int
    agent_thought: RemoteAgentThought = Field(default_factory=RemoteAgentThought)
    avatar: RemoteAvatarStatus = Field(default_factory=RemoteAvatarStatus)
    tool_activity: RemoteToolActivity = Field(default_factory=RemoteToolActivity)
    is_contributor: bool = False
    is_owner: bool = False
    is_orator: bool = False


@app.get("/remote", response_class=HTMLResponse)
def read_remote(
    request: Request,
    theater_id: str = Query(..., min_length=1, pattern=r"^[a-zA-Z0-9_-]+$"),
    join_key: str | None = None,
) -> HTMLResponse:
    """Require a theater and login before serving the remote controls."""
    headers = {"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"}
    user = get_current_user(request)
    if not user:
        return HTMLResponse(
            (PROJECT_ROOT / "frontend" / "templates" / "remote_login.html").read_text(encoding="utf-8"),
            status_code=401, headers=headers,
        )
    deployment = _require_canvas_access(request, theater_id, join_key=join_key)
    content = (PROJECT_ROOT / "frontend" / "templates" / "remote.html").read_text(encoding="utf-8")
    user_id = user.get("id")
    is_owner = bool(deployment and user_id and user_id == deployment.get("user_id"))
    active_orator_id = deployment.get("active_orator_id") if deployment else None
    if active_orator_id is None and deployment:
        active_orator_id = deployment.get("user_id")
    is_orator = bool(user_id and user_id == active_orator_id)

    raw_authoritative_key = deployment.get("join_key") if deployment else None
    authoritative_key = raw_authoritative_key.strip() if raw_authoritative_key else ""
    candidate_key = _extract_candidate_join_key(request, theater_id, join_key=join_key)
    has_valid_join_key = bool(
        authoritative_key and candidate_key and _valid_join_key(authoritative_key, candidate_key)
    )
    resolved_key = (
        authoritative_key
        if authoritative_key and (is_owner or is_orator or has_valid_join_key)
        else ""
    )

    body_tag = _REMOTE_BODY_TEMPLATE.render(
        is_owner=is_owner,
        pure_viewer=(not is_owner and not is_orator),
        owner_idle=(is_owner and not is_orator),
        join_key=resolved_key,
    )
    content = content.replace("<body>", body_tag, 1)

    response = HTMLResponse(content, headers=headers)
    if has_valid_join_key:
        _grant_canvas_access(response, request, theater_id, authoritative_key)
    return response


@app.get("/remote/game", response_class=HTMLResponse)
def read_remote_game(
    request: Request,
    theater_id: str = Query(..., min_length=1, pattern=r"^[a-zA-Z0-9_-]+$"),
    join_key: str | None = None,
) -> HTMLResponse:
    """Serve the standalone Watch game panel to an authenticated participant."""
    return _read_remote_panel(request, theater_id, join_key, "game")


@app.get("/remote/avatar", response_class=HTMLResponse)
def read_remote_avatar(
    request: Request,
    theater_id: str = Query(..., min_length=1, pattern=r"^[a-zA-Z0-9_-]+$"),
    join_key: str | None = None,
) -> HTMLResponse:
    """Serve the standalone Watch avatar to an authenticated participant."""
    return _read_remote_panel(request, theater_id, join_key, "avatar")


def _read_remote_panel(request: Request, theater_id: str, join_key: str | None, panel: str) -> HTMLResponse:
    headers = {"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"}
    if not get_current_user(request):
        return HTMLResponse(f"Sign in to view the {panel}.", status_code=401, headers=headers)

    deployment = _require_canvas_access(request, theater_id, join_key=join_key)
    content = (PROJECT_ROOT / "frontend" / "templates" / f"remote_{panel}.html").read_text(encoding="utf-8")
    response = HTMLResponse(content, headers=headers)
    authoritative_key = deployment.get("join_key")
    if authoritative_key and _valid_join_key(authoritative_key, join_key):
        _grant_canvas_access(response, request, theater_id, authoritative_key)
    return response


@app.get("/api/theaters/{theater_id}/remote", response_model=RemoteStatus)
def get_remote_status(theater_id: str, request: Request, response: Response) -> RemoteStatus:
    """Check participant permissions on every poll."""
    response.headers["Cache-Control"] = "no-store"
    user = get_current_user(request)
    if not user:
        raise HTTPException(status_code=401, detail="Sign in on this device to use the remote.")
    granted_deployment = _require_canvas_access(request, theater_id)
    candidate_key = request.query_params.get("join_key")
    if granted_deployment and candidate_key and _valid_join_key(granted_deployment.get("join_key"), candidate_key):
        _grant_canvas_access(response, request, theater_id, granted_deployment["join_key"])
    # Mobile clients open the remote directly, bypassing the desktop canvas's
    # restoration step. Restore before creating canvas state or reading metadata.
    theater_dir = object_registry.theater_manager.theater(theater_id).directory()
    if not (theater_dir / "theater.json").is_file():
        object_registry.theater_repository.reconstruct_theater(theater_id, theater_dir)
    deployment = object_registry.db.get_deployment(theater_id)
    state = object_registry.canvas_states.get(theater_id)
    session = object_registry.live_agent_manager.get_session(theater_id)
    user_id = user.get("id")
    is_owner = bool(deployment and user_id and user_id == deployment.get("user_id"))
    active_orator_id = deployment.get("active_orator_id") if deployment else None
    if active_orator_id is None and deployment:
        active_orator_id = deployment.get("user_id")
    is_orator = bool(user_id and user_id == active_orator_id)

    return RemoteStatus(
        theater_id=theater_id,
        agent_running=bool(session and session.is_alive),
        pinned=state.visual.pinned,
        music_pinned=state.audio.pinned,
        viewer_collab_enabled=state.ui.viewer_collab_enabled,
        is_adventure_mode=state.story.adventure_mode,
        preview_url=state.visual.preview_image_url(),
        game_state=state.game.payload(),
        music=RemoteMusicStatus(
            music_id=state.audio.current_music_id or state.audio.current_playlist,
            tracks=state.audio.current_playlist_tracks,
            paused=state.audio.music_paused,
        ),
        committed_scene_speech_generation=state.story.committed_scene_speech_generation,
        sound_effects=state.audio.sound_effects_payload(),
        agent_thought=RemoteAgentThought(
            text=state.tool_response.current_agent_thought,
            time=state.tool_response.current_agent_thought_time,
            highlighted=state.tool_response.agent_thought_highlighted,
        ),
        avatar=RemoteAvatarStatus.model_validate(state.avatar.payload()),
        tool_activity=RemoteToolActivity.model_validate(state.tool_response.activity_payload()),
        is_contributor=is_contributor(deployment, current_user=user),
        is_owner=is_owner,
        is_orator=is_orator,
    )
