import json
from collections.abc import Iterator
from pathlib import Path
from shutil import copytree
from unittest.mock import AsyncMock, Mock, patch

import pytest
from fastapi import HTTPException, Request
from fastapi.testclient import TestClient

import object_registry
from api_server import canvas, theaters
from components.canvas.canvas_state_manager import CanvasStateManager
from components.theater_manager import TheaterManager
from game_engine.game_state import GameAction, GameState
from providers import TextResponseRequest, TextResponseResult
from testing.game_fixtures import make_example_canvas, make_preview_checkers_game
from tools.interactive_canvas_tool import InteractiveCanvasTools


@pytest.fixture
def game_route(tmp_path: Path) -> Iterator[GameState]:
    game = make_preview_checkers_game(tmp_path)
    ui = Mock(viewer_collab_enabled=False)
    state = Mock(game=game, ui=ui)
    with patch.object(canvas, "_require_canvas_access"), patch.object(object_registry, "db") as mock_db, \
            patch.object(canvas, "get_current_user"), \
            patch.object(canvas, "can_control_agent_websocket", return_value=True), \
            patch.object(canvas, "is_contributor", return_value=False), \
            patch.object(canvas, "_state", return_value=state):
        mock_db.get_deployment.return_value = {"id": "checkers"}
        yield game


def test_game_action_without_agent_and_stale_conflict(game_route: GameState) -> None:
    request = Request({"type": "http"})
    action = GameAction(name="move", arguments={"source": 40, "target": 33}, revision=0)
    result = canvas.post_game_action(action, request, "checkers")
    assert result is not None
    assert result["revision"] == 1
    with pytest.raises(HTTPException) as error:
        canvas.post_game_action(action, request, "checkers")
    assert error.value.status_code == 409


def test_generated_canvas_button_uses_game_dispatch_and_rejects_stale_moves(tmp_path: Path) -> None:
    theater = TheaterManager(tmp_path).theater("board")
    copytree(Path("games/example_game"), theater.directory(), dirs_exist_ok=True)
    game_json_path = theater.directory() / "game" / "game.json"
    game_data = json.loads(game_json_path.read_text(encoding="utf-8"))
    game_data["panel"]["actions"]["play_center"] = {
        "name": '"move"',
        "arguments": '{"index": 4}',
        "permission": "contributor",
    }
    game_json_path.write_text(json.dumps(game_data), encoding="utf-8")
    state = CanvasStateManager(theater)
    on_player_action = Mock()
    state.game.on_player_action = on_player_action

    def generate(request: TextResponseRequest) -> TextResponseResult:
        control_line = request.prompt.split("Game context: ", 1)[1].splitlines()[0]
        controls = json.loads(control_line)["player_controls"]
        center = next(item for item in controls if item["name"] == "move" and item["arguments"] == {"index": 4})
        components = [
            {"id": "root", "component": "Button", "child": "label", "action": {"event": {
                "name": "play_center", "context": {"gameActionRef": center["ref"]},
            }}},
            {"id": "label", "component": "Text", "text": "Play center"},
        ]
        return TextResponseResult(text="", provider="test", model="test-model", parsed={"surfaces": [
            {"left_pct": 25, "top_pct": 70, "width_pct": 22, "components": components},
            {"left_pct": 75, "top_pct": 70, "width_pct": 22, "components": components},
        ]})

    tools = InteractiveCanvasTools(theater, state, text_response_provider=Mock(generate=generate))
    result = tools.update_interactive_canvas("Show two buttons that play the center square")
    assert result["status"] == "displayed"
    first, second = result["surface_ids"]

    def click(surface_id: str) -> dict[str, str]:
        component = state.ui.interactive_surfaces[surface_id]["messages"][0]["createSurface"]["components"][0]
        return canvas.post_a2ui_action(canvas.A2UIActionEnvelope(version="v1.0", action=canvas.A2UIActionBody(
            name=component["action"]["event"]["name"], surfaceId=surface_id, sourceComponentId="root",
            timestamp="2026-11-23T12:00:00Z", context={"gameAction": "untrusted", "userAction": "wrong route"},
        )), Request({"type": "http"}), "board")

    with patch.object(canvas, "_require_canvas_access"), patch.object(canvas, "_state", return_value=state), \
            patch.object(object_registry.db, "get_deployment", return_value={"user_id": 3, "active_orator_id": 3}), \
            patch.object(canvas, "get_current_user", return_value={"id": 3, "username": "ada"}), \
            patch.object(object_registry.live_agent_manager, "get_session") as live_session:
        assert click(first) == {"status": "accepted", "surface_id": first}
        with pytest.raises(HTTPException) as stale:
            click(second)
        live_session.assert_not_called()

    assert stale.value.status_code == 409
    assert first not in state.ui.interactive_surfaces
    assert second in state.ui.interactive_surfaces
    assert state.game.revision == 1
    assert state.game.state["board"][4] == 1
    on_player_action.assert_called_once()
    action = on_player_action.call_args.args[0]
    assert action.username == "ada"


def test_game_action_rejects_viewers_and_illegal_moves(game_route: GameState) -> None:
    request = Request({"type": "http"})
    action = GameAction(name="move", arguments={"source": 40, "target": 42}, revision=0)
    with pytest.raises(HTTPException) as error:
        canvas.post_game_action(action, request, "checkers")
    assert error.value.status_code == 400
    with patch.object(canvas, "can_control_agent_websocket", return_value=False), pytest.raises(HTTPException) as error:
        canvas.post_game_action(GameAction(name="reset", revision=0), request, "checkers")
    assert error.value.status_code == 403
    assert game_route.revision == 0


def test_contributor_can_take_annotated_actions_when_collab_enabled(tmp_path: Path) -> None:
    game = make_preview_checkers_game(tmp_path)
    callback = Mock()
    game.on_player_action = callback
    ui = Mock(viewer_collab_enabled=True)
    state = Mock(game=game, ui=ui)
    request = Request({"type": "http"})

    with patch.object(canvas, "_require_canvas_access"), patch.object(object_registry, "db") as mock_db, \
            patch.object(canvas, "get_current_user"), \
            patch.object(canvas, "can_control_agent_websocket", return_value=False), \
            patch.object(canvas, "is_contributor", return_value=True), \
            patch.object(canvas, "_state", return_value=state):
        mock_db.get_deployment.return_value = {"id": "checkers"}

        # Contributor can select and move (both annotated with permission: "contributor")
        select_res = canvas.post_game_action(
            GameAction(name="select", arguments={"index": 40}, revision=0),
            request,
            "checkers",
        )
        assert select_res is not None
        assert select_res["revision"] == 1
        callback.assert_not_called()

        move_res = canvas.post_game_action(
            GameAction(name="move", arguments={"source": 40, "target": 33}, revision=1),
            request,
            "checkers",
        )
        assert move_res is not None
        assert move_res["revision"] == 2
        callback.assert_called_once()

        # Contributor cannot invoke orator-only 'reset'
        with pytest.raises(HTTPException) as exc_info:
            canvas.post_game_action(GameAction(name="reset", revision=2), request, "checkers")
        assert exc_info.value.status_code == 403
        assert game.revision == 2

        # When collaboration mode is disabled, contributor is blocked even on contributor actions
        ui.viewer_collab_enabled = False
        with pytest.raises(HTTPException) as exc_info_disabled:
            canvas.post_game_action(
                GameAction(name="select", arguments={"index": 17}, revision=2),
                request,
                "checkers",
            )
        assert exc_info_disabled.value.status_code == 403


def test_game_action_checks_theater_access(game_route: GameState) -> None:
    with patch.object(canvas, "_require_canvas_access", side_effect=HTTPException(403)), pytest.raises(HTTPException):
        canvas.post_game_action(GameAction(name="reset", revision=0), Request({"type": "http"}), "private")
    assert game_route.revision == 0


def test_unexpected_game_failure_is_a_controlled_http_error(game_route: GameState) -> None:
    action = GameAction(name="reset", revision=0)
    request = Request({"type": "http"})
    with patch.object(game_route, "act", side_effect=RuntimeError("internal details")), pytest.raises(HTTPException) as error:
        canvas.post_game_action(action, request, "checkers")
    assert error.value.status_code == 500
    assert "internal details" not in error.value.detail
    payload = game_route.payload()
    assert payload is not None
    assert 'unexpected error' in str(payload['error'])
    res = canvas.post_game_action(action, request, "checkers")
    assert res is not None
    assert res["revision"] == 1


def test_canvas_game_requires_fresh_canvas_revision_and_commits_victory_stamp(tmp_path: Path) -> None:
    state = make_example_canvas(tmp_path)
    game = state.game
    assert game is not None and game.program is not None
    game.load({"definition_hash": game.definition_hash, "revision": 0, "state": {
        **game.program.definition.initial, "board": [1 if i == 42 else -1 if i == 35 else 0 for i in range(64)],
    }})
    action = GameAction(name="move", arguments={"source": 42, "target": 28}, revision=0)
    request = Request({"type": "http"})
    with patch.object(canvas, "_require_canvas_access"), patch.object(object_registry, "db"), \
            patch.object(canvas, "get_current_user"), \
            patch.object(canvas, "can_control_agent_websocket", return_value=True), \
            patch.object(canvas, "_state", return_value=state):
        with pytest.raises(HTTPException) as error:
            canvas.post_game_action(action, request, "checkers")
        assert error.value.status_code == 400
        action.canvas_revision = state.canvas_observation().revision
        state.doodles.save_text({"type": "text", "id": "note", "text": "Updated page", "x": 0.1, "y": 0.1, "size": 32})
        with pytest.raises(HTTPException) as error:
            canvas.post_game_action(action, request, "checkers")
        assert error.value.status_code == 409
        assert game.revision == 0 and state.canvas_observation().stamps == {}
        action.canvas_revision = state.canvas_observation().revision
        result = canvas.post_game_action(action, request, "checkers")
        assert result is not None and result["revision"] == 1
        assert game.state["winner"] == 1
        assert len(state.canvas_observation().stamps) == 1
    stamp, = state.doodles.stamp_annotations()
    with patch.object(theaters, "_require_canvas_access_async", AsyncMock()), \
            patch.object(object_registry, "theater_manager", state.theater.manager):
        response = TestClient(canvas.app).get(str(stamp["url"]))
    assert response.status_code == 200
    assert response.content == (state.theater.directory() / "stamps" / "crown.png").read_bytes()


def test_post_game_action_and_get_latest_pass_authenticated_username(tmp_path: Path) -> None:
    game = make_preview_checkers_game(tmp_path)
    callback = Mock()
    game.on_player_action = callback
    ui = Mock(viewer_collab_enabled=True)
    state = Mock(game=game, ui=ui)
    state.get_latest_state.side_effect = lambda username="": {"game_state": game.payload(username=username)}
    request = Request({"type": "http"})

    with patch.object(canvas, "_require_canvas_access"), patch.object(object_registry, "db") as mock_db, \
            patch.object(canvas, "get_current_user", return_value={"id": "u1", "username": "alice"}), \
            patch.object(canvas, "can_control_agent_websocket", return_value=True), \
            patch.object(canvas, "is_contributor", return_value=False), \
            patch.object(canvas, "_state", return_value=state), \
            patch.object(object_registry.theater_manager, "theater") as mock_theater:
        mock_db.get_deployment.return_value = {"id": "checkers"}
        mock_theater.return_value.directory.return_value = tmp_path

        action = GameAction(name="move", arguments={"source": 40, "target": 33}, revision=0)
        res = canvas.post_game_action(action, request, "checkers")
        assert res is not None
        assert res["revision"] == 1
        assert action.username == "alice"
        callback.assert_called_once()
        assert callback.call_args[0][0].username == "alice"

        latest = canvas.get_latest_image(request, "checkers")
        state.get_latest_state.assert_called_once_with(username="alice")
        assert latest["game_state"] is not None
