"""Authorization and state contract for the phone remote."""

from collections.abc import Iterator
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from fastapi.testclient import TestClient

import object_registry
from api_server import remote
from components.canvas.canvas_state_manager import CanvasStateManager
from components.canvas.canvas_state_service import CanvasStateService
from components.theater_manager import TheaterManager
from storage.local_theater_repository import LocalTheaterRepository


@pytest.fixture
def remote_services(tmp_path: Path) -> Iterator[tuple[TestClient, MagicMock, MagicMock]]:
    (tmp_path / "theater.json").write_text("{}", encoding="utf-8")
    deployment = {"user_id": 1, "active_orator_id": 2}
    state = MagicMock()
    state.visual.pinned = True
    state.audio.pinned = False
    state.audio.current_music_id = "rain"
    state.audio.current_playlist_tracks = ["/audio/rain.mp3"]
    state.audio.music_paused = False
    state.audio.sound_effects_payload.return_value = {"epoch": "session", "revision": 0, "events": [], "loop": None}
    state.story.committed_scene_speech_generation = 3
    state.story.adventure_mode = False
    state.ui.viewer_collab_enabled = True
    state.game.payload.return_value = None
    state.visual.preview_image_url.return_value = "/theaters/stage/output/scene.webp"
    state.tool_response.current_agent_thought = ""
    state.tool_response.current_agent_thought_time = 0.0
    state.tool_response.agent_thought_highlighted = False
    state.tool_response.activity_payload.return_value = {
        "image_generating": False,
        "animation_generating": False,
        "user_action_processing": False,
        "music_generating": False,
        "sound_effect_generating": False,
        "dice_rolling": False,
        "reference_generating": False,
        "live_ready": False,
        "dice_result": None,
    }
    state.avatar.payload.return_value = {
        "enabled": False,
        "package": "",
        "action": None,
        "sequence": 0,
        "time": 0.0,
    }
    manager = MagicMock()
    manager.get_session.return_value = None
    with patch.object(remote, "_require_canvas_access", return_value=deployment), \
            patch.object(remote, "get_current_user", return_value={"id": 2}) as current_user, \
            patch.object(object_registry.db, "get_deployment", return_value=deployment), \
            patch.object(object_registry.canvas_states, "get", return_value=state), \
            patch.object(object_registry.theater_manager, "theater", return_value=MagicMock(directory=MagicMock(return_value=tmp_path))), \
            patch.object(object_registry, "live_agent_manager", manager):
        yield TestClient(remote.app), current_user, manager


def test_remote_shell_requires_authorized_theater(
    remote_services: tuple[TestClient, MagicMock, MagicMock],
) -> None:
    client, _, _ = remote_services
    response = client.get("/remote?theater_id=stage")
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    assert 'id="controls" disabled' in response.text
    assert 'name="robots" content="noindex, nofollow"' in response.text
    assert 'id="theater"' not in response.text


@pytest.mark.parametrize(
    ("panel", "panel_id"), [("game", "remote-game-content"), ("avatar", "avatar")],
)
def test_remote_panel_requires_login_and_grants_viewer_access(panel: str, panel_id: str) -> None:
    theater_id = "watch_stage"
    join_key = "STAGE-SECRET"
    owner = object_registry.db.register_user("game-owner", "game-owner@example.com", "Password123")
    viewer = object_registry.db.register_user("game-viewer", "game-viewer@example.com", "Password123")
    object_registry.theater_manager.create_theater("Game Stage", theater_id)
    object_registry.db.record_deployment(theater_id, owner["id"], join_key, cost=0.0)
    client = TestClient(remote.app)
    url = f"/remote/{panel}"
    params = {"theater_id": theater_id, "join_key": join_key}

    assert client.get(url, params=params).status_code == 401
    token = object_registry.db.create_auth_session(viewer["id"])
    headers = {"Authorization": f"Bearer {token}"}
    assert client.get(url, params={"theater_id": theater_id}, headers=headers).status_code == 403

    response = client.get(url, params=params, headers=headers)
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    assert response.headers["referrer-policy"] == "no-referrer"
    assert f'id="{panel_id}"' in response.text
    assert 'aria-label="Remote screens"' not in response.text
    assert join_key not in response.text
    assert "HttpOnly" in response.headers["set-cookie"]
    client.cookies.set("auth_token", token)
    assert client.get(f"/api/theaters/{theater_id}/remote").status_code == 200


@pytest.mark.parametrize("query", ["", "?theater_id=", "?theater_id=bad/path"])
def test_remote_page_requires_theater_parameter(query: str) -> None:
    assert TestClient(remote.app).get(f"/remote{query}").status_code == 422


def test_remote_page_requires_login_before_serving_controls(
    remote_services: tuple[TestClient, MagicMock, MagicMock],
) -> None:
    client, current_user, _ = remote_services
    current_user.return_value = None
    response = client.get("/remote?theater_id=stage")
    assert response.status_code == 401
    assert "Sign in to use the remote" in response.text
    assert 'id="controls"' not in response.text
    assert 'id="theater"' not in response.text
    assert response.headers["cache-control"] == "no-store"


def test_remote_page_allows_viewer_without_contributor_permission(
    remote_services: tuple[TestClient, MagicMock, MagicMock],
) -> None:
    client, current_user, _ = remote_services
    current_user.return_value = {"id": 3}
    response = client.get("/remote?theater_id=stage")
    assert response.status_code == 200
    assert 'data-pure-viewer="true"' in response.text


def test_remote_returns_state_for_active_orator(
    remote_services: tuple[TestClient, MagicMock, MagicMock],
) -> None:
    client, _, manager = remote_services
    response = client.get("/api/theaters/stage/remote")
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    assert response.json() == {
        "theater_id": "stage", "agent_running": False, "pinned": True,
        "music_pinned": False, "viewer_collab_enabled": True,
        "is_adventure_mode": False,
        "preview_url": "/theaters/stage/output/scene.webp",
        "game_state": None,
        "music": {"music_id": "rain", "tracks": ["/audio/rain.mp3"], "paused": False},
        "committed_scene_speech_generation": 3,
        "sound_effects": {"epoch": "session", "revision": 0, "events": [], "loop": None},
        "agent_thought": {"text": "", "time": 0.0, "highlighted": False},
        "avatar": {
            "enabled": False,
            "package": "",
            "action": None,
            "sequence": 0,
            "time": 0.0,
        },
        "tool_activity": {
            "image_generating": False,
            "animation_generating": False,
            "user_action_processing": False,
            "music_generating": False,
            "sound_effect_generating": False,
            "dice_rolling": False,
            "reference_generating": False,
            "live_ready": False,
            "dice_result": None,
        },
        "is_contributor": True,
        "is_owner": False,
        "is_orator": True,
    }
    manager.get_session.return_value = MagicMock(is_alive=True)
    assert client.get("/api/theaters/stage/remote").json()["agent_running"] is True


def test_remote_status_grants_followup_access_for_a_valid_join_key(
    remote_services: tuple[TestClient, MagicMock, MagicMock],
) -> None:
    client, _, _ = remote_services
    url = "/api/theaters/stage/remote"
    with patch.object(remote, "_require_canvas_access", return_value={"join_key": "KEY-123456"}):
        wrong_key = client.get(url, params={"join_key": "wrong"})
        valid_key = client.get(url, params={"join_key": "KEY-123456"})
    assert "canvas_access" not in wrong_key.cookies
    assert valid_key.status_code == 200
    assert "canvas_access" in valid_key.cookies


@pytest.mark.parametrize("partial_workspace", [False, True])
def test_remote_restores_inactive_adventure_before_loading_state(
    remote_services: tuple[TestClient, MagicMock, MagicMock],
    tmp_path: Path,
    partial_workspace: bool,
) -> None:
    client, _, _ = remote_services
    saved_manager = TheaterManager(tmp_path / "saved")
    saved_manager.create_theater(
        "Adventure", "stage", theater_config={"story_planning": {"adventure_mode": True}},
    )
    log_text = '{"type":"user_action","action":"Explore the ruins"}\n'
    saved_manager.theater("stage").append_output_file("story_log.jsonl", log_text)
    repository = LocalTheaterRepository(tmp_path / "repository")
    assert repository.export_theater("stage", saved_manager.theater("stage").directory())
    manager = TheaterManager(tmp_path / "runtime")
    theater_dir = manager.theater("stage").directory()
    if partial_workspace:
        (theater_dir / "output").mkdir(parents=True)
    canvas_states = CanvasStateService(manager)

    def load_state(theater_id: str) -> CanvasStateManager:
        assert theater_id == "stage"
        assert (theater_dir / "theater.json").is_file()
        assert (theater_dir / "output" / "story_log.jsonl").read_text(encoding="utf-8") == log_text
        return canvas_states.get(theater_id)

    with patch.object(object_registry, "theater_manager", manager), \
            patch.object(object_registry, "theater_repository", repository), \
            patch.object(object_registry.canvas_states, "get", side_effect=load_state), \
            patch.object(repository, "reconstruct_theater", wraps=repository.reconstruct_theater) as reconstruct:
        for _ in range(2):
            response = client.get("/api/theaters/stage/remote")
            assert response.status_code == 200
            assert response.json()["is_adventure_mode"] is True
            assert response.json()["agent_running"] is False
        reconstruct.assert_called_once_with("stage", theater_dir)


def test_remote_includes_current_game_payload(
    remote_services: tuple[TestClient, MagicMock, MagicMock],
) -> None:
    client, _, _ = remote_services
    game = {"definition_hash": "counter", "revision": 3, "view": [], "panel_html": "<p>Game</p>"}
    with patch.object(object_registry.canvas_states.get("stage").game, "payload", return_value=game):
        assert client.get("/api/theaters/stage/remote").json()["game_state"] == game


def test_remote_allows_owner_after_handoff_and_pure_viewers(
    remote_services: tuple[TestClient, MagicMock, MagicMock],
) -> None:
    client, current_user, _ = remote_services
    # Owner after handoff can access remote to view Collab and take back baton
    current_user.return_value = {"id": 1}
    res_owner = client.get("/api/theaters/stage/remote")
    assert res_owner.status_code == 200
    assert res_owner.json()["is_contributor"] is True
    assert res_owner.json()["is_owner"] is True
    assert res_owner.json()["is_orator"] is False

    # Viewer without contributor permissions is allowed and flagged as non-contributor
    current_user.return_value = {"id": 3}
    res_viewer = client.get("/api/theaters/stage/remote")
    assert res_viewer.status_code == 200
    assert res_viewer.json()["is_contributor"] is False
    assert res_viewer.json()["is_owner"] is False
    assert res_viewer.json()["is_orator"] is False


def test_remote_rejects_requests_without_canvas_access(
    remote_services: tuple[TestClient, MagicMock, MagicMock],
) -> None:
    client, _, _ = remote_services
    from fastapi import HTTPException
    with patch.object(
        remote,
        "_require_canvas_access",
        side_effect=HTTPException(status_code=403, detail="A valid join key is required to access this theater."),
    ):
        assert client.get("/remote?theater_id=stage").status_code == 403
        assert client.get("/api/theaters/stage/remote").status_code == 403


def test_remote_requires_login(
    remote_services: tuple[TestClient, MagicMock, MagicMock],
) -> None:
    client, current_user, manager = remote_services
    current_user.return_value = None
    assert client.get("/api/theaters/stage/remote").status_code == 401
    manager.get_session.assert_not_called()


def test_remote_returns_empty_preview_when_canvas_has_no_scene(
    remote_services: tuple[TestClient, MagicMock, MagicMock],
) -> None:
    client, _, _ = remote_services
    with patch.object(object_registry.canvas_states.get("stage").visual, "preview_image_url", return_value=None):
        response = client.get("/api/theaters/stage/remote")
    assert response.status_code == 200
    assert response.json()["preview_url"] is None


@pytest.mark.parametrize(
    "malicious_join_key",
    [
        '" onload="window.auditRemote=1" data-unused="',
        "<script>window.auditRemote=1</script>",
        "' onmouseover='window.auditRemote=1'",
    ],
)
@pytest.mark.parametrize("user_id", [1, 2])
def test_remote_never_reflects_unvalidated_join_key_for_owner_or_orator(
    remote_services: tuple[TestClient, MagicMock, MagicMock],
    malicious_join_key: str,
    user_id: int,
) -> None:
    client, current_user, _ = remote_services
    current_user.return_value = {"id": user_id}
    deployment_with_key = {"user_id": 1, "active_orator_id": 2, "join_key": "STAGE-SECRET"}
    with patch.object(remote, "_require_canvas_access", return_value=deployment_with_key):
        response = client.get(
            "/remote",
            params={"theater_id": "stage", "join_key": malicious_join_key},
        )
    assert response.status_code == 200
    assert "window.auditRemote" not in response.text
    assert 'onload="' not in response.text
    assert "data-unused=" not in response.text
    assert "<script>window.auditRemote" not in response.text
    assert 'data-join-key="STAGE-SECRET"' in response.text
    assert "canvas_access" not in response.cookies


def test_remote_omits_join_key_attribute_when_deployment_has_no_authoritative_key(
    remote_services: tuple[TestClient, MagicMock, MagicMock],
) -> None:
    client, current_user, _ = remote_services
    current_user.return_value = {"id": 1}
    response = client.get(
        "/remote",
        params={"theater_id": "stage", "join_key": '" onload="window.auditRemote=1" data-unused="'},
    )
    assert response.status_code == 200
    assert "window.auditRemote" not in response.text
    assert "data-join-key=" not in response.text
    assert 'data-is-owner="true"' in response.text
    assert 'data-owner-idle="true"' in response.text


def test_remote_renders_authoritative_join_key_and_grants_cookie_when_valid(
    remote_services: tuple[TestClient, MagicMock, MagicMock],
) -> None:
    client, current_user, _ = remote_services
    current_user.return_value = {"id": 3}
    deployment_with_key = {"user_id": 1, "active_orator_id": 2, "join_key": "STAGE-SECRET"}
    with patch.object(remote, "_require_canvas_access", return_value=deployment_with_key):
        response = client.get(
            "/remote",
            params={"theater_id": "stage", "join_key": "stage-secret"},
        )
    assert response.status_code == 200
    assert 'data-pure-viewer="true"' in response.text
    assert 'data-join-key="STAGE-SECRET"' in response.text
    assert 'data-join-key="stage-secret"' not in response.text
    assert "canvas_access" in response.cookies


def test_remote_escapes_html_characters_in_authoritative_join_key(
    remote_services: tuple[TestClient, MagicMock, MagicMock],
) -> None:
    client, current_user, _ = remote_services
    current_user.return_value = {"id": 1}
    deployment_with_quotes = {
        "user_id": 1,
        "active_orator_id": 1,
        "join_key": 'KEY" onload="window.auditRemote=1',
    }
    with patch.object(remote, "_require_canvas_access", return_value=deployment_with_quotes):
        response = client.get("/remote", params={"theater_id": "stage"})
    assert response.status_code == 200
    assert 'onload="window.auditRemote=1"' not in response.text
    assert 'data-join-key="KEY&#34; onload=&#34;window.auditRemote=1"' in response.text


def test_remote_returns_agent_thought(
    remote_services: tuple[TestClient, MagicMock, MagicMock],
) -> None:
    client, _, _ = remote_services
    state = object_registry.canvas_states.get("stage")
    state.tool_response.current_agent_thought = "Pondering the cosmos..."
    state.tool_response.current_agent_thought_time = 12345.67
    state.tool_response.agent_thought_highlighted = True
    response = client.get("/api/theaters/stage/remote")
    assert response.status_code == 200
    assert response.json()["agent_thought"] == {
        "text": "Pondering the cosmos...",
        "time": 12345.67,
        "highlighted": True,
    }


def test_remote_returns_avatar_state(
    remote_services: tuple[TestClient, MagicMock, MagicMock],
) -> None:
    client, _, _ = remote_services
    state = object_registry.canvas_states.get("stage")
    state.avatar.payload.return_value = {
        "enabled": True,
        "package": "narratron",
        "action": "surprised",
        "sequence": 4,
        "time": 9876.5,
    }
    response = client.get("/api/theaters/stage/remote")
    assert response.status_code == 200
    assert response.json()["avatar"] == {
        "enabled": True,
        "package": "narratron",
        "action": "surprised",
        "sequence": 4,
        "time": 9876.5,
    }


def test_remote_returns_tool_activity(
    remote_services: tuple[TestClient, MagicMock, MagicMock],
) -> None:
    client, _, _ = remote_services
    state = object_registry.canvas_states.get("stage")
    state.tool_response.activity_payload.return_value = {
        "image_generating": True,
        "animation_generating": False,
        "user_action_processing": True,
        "music_generating": False,
        "sound_effect_generating": True,
        "dice_rolling": True,
        "reference_generating": False,
        "live_ready": True,
        "dice_result": {"tier": "high", "notation": "1d20+3", "total": 21},
    }
    response = client.get("/api/theaters/stage/remote")
    assert response.status_code == 200
    assert response.json()["tool_activity"] == {
        "image_generating": True,
        "animation_generating": False,
        "user_action_processing": True,
        "music_generating": False,
        "sound_effect_generating": True,
        "dice_rolling": True,
        "reference_generating": False,
        "live_ready": True,
        "dice_result": {"tier": "high", "notation": "1d20+3", "total": 21},
    }


