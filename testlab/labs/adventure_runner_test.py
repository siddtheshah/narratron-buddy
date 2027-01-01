"""Unit and integration tests for Local Adventure Runner in Test Lab."""

import json
from pathlib import Path
from unittest.mock import MagicMock, patch
from pydantic import JsonValue
from components.notepad import NoteSnapshot
from components.story.story_handoffs import GameControlDecision, NarrationRequest
from components.story.story_recording_journal import RecordingEvent
from components.story.planner_batch import PlannerDecision
from components.story.recorder_batch import RecorderDecision
from components.story.story_session import StoryRole, StorySession
from components.story.story_response_module import SceneReaction
from providers.decision_provider import (
    ChoiceAnswer,
    DecisionAnswer,
    DecisionProvider,
    DecisionRequest,
    DecisionResult,
    PredicateAnswer,
)
from providers.text_response_provider import TextResponseRequest, TextResponseResult
from game_engine.game_runtime import GameAction
from components.reference_manager import Character
from testing.game_fixtures import counter_definition, exchange_definition
from fastapi.testclient import TestClient
import pytest
import yaml

from testlab import server
from testlab.labs import adventure_runner
from testlab.labs.adventure_runner import (
    AdventureSession,
    AutoPlayer,
    AutoplayLogger,
    MockCanvasState,
    MockToolBundle,
    PanelFormFieldValue,
    PlayerTurnDecision,
    PlayerControlDecision,
    format_repl_turn,
    load_adventure_config,
    main,
    run_autoplay,
)
from testlab.server import app

pytestmark = pytest.mark.usefixtures("offline_lab_text_providers")


@pytest.mark.parametrize("filename", ["game.yaml", "game.yml", "game.json"])
def test_adventure_game_moves_use_real_callback_and_reset(sample_adventure: Path, filename: str) -> None:
    game_dir = sample_adventure / "game"
    game_dir.mkdir()
    definition = exchange_definition()
    content = definition.model_dump_json() if filename == "game.json" else yaml.safe_dump(definition.model_dump(mode="json"))
    (game_dir / filename).write_text(content, encoding="utf-8")
    (game_dir / "panel.html").write_text('<p data-panel-text="trades"></p>', encoding="utf-8")
    session = AdventureSession("synthetic-test-adventure")
    try:
        assert session.game is session.story_tool.planning_module.game_state
        assert session.game is session.story_tool.player_game_module.game_state
        assert session.game is session.story_tool.narratron_game_module.game_state
        assert "game_state" not in session.story_tool.response_module.__dict__
        assert session.get_state()["game"]["revision"] == 0
        move = GameAction(name="player_place", arguments={"item": "red"}, revision=0)
        result = session.take_game_action(move)
        assert result["revision"] == 1
        turn = session.story_tool.turn_journal.turns()[0]
        assert turn.game_payload["receipt"]["revision"] == 1
        assert turn.completed and turn.responder_skipped
        assert session.history[-1]["game_action"] == move.model_dump(mode="json")
        assert session.history[-1]["narration"] == ""
        session.reset()
        assert session.game.revision == 0
        assert session.game.state["player_offer"] == []
        assert session.mock_tools.canvas_state is session.mock_canvas
        assert session.history == []
        (game_dir / filename).unlink()
        session.reset()
        assert session.get_state()["game"] is None
    finally:
        session.cleanup()


def test_adventure_game_http_validation_and_autoplay(sample_adventure: Path, tmp_path: Path) -> None:
    from testlab import server

    game_dir = sample_adventure / "game"
    game_dir.mkdir()
    (game_dir / "game.json").write_text(exchange_definition().model_dump_json(), encoding="utf-8")
    (game_dir / "panel.html").write_text('<p data-panel-text="trades"></p>', encoding="utf-8")
    session = AdventureSession("synthetic-test-adventure")
    try:
        server._adventure_runner_sessions[session.session_id] = session
        url = f"/api/adventure-runner/sessions/{session.session_id}/game/action"
        move = GameAction(name="player_place", arguments={"item": "red"}, revision=0)
        with TestClient(app) as client:
            assert client.post(url, json=move.model_dump()).status_code == 200
            assert client.post(url, json=move.model_dump()).status_code == 409
            denied = GameAction(name="narratron_place", arguments={"item": "green"}, revision=1)
            assert client.post(url, json=denied.model_dump()).status_code == 400
            illegal = GameAction(name="player_place", arguments={"item": "missing"}, revision=1)
            assert client.post(url, json=illegal.model_dump()).status_code == 400
        provider = MagicMock()
        provider.generate.return_value.parsed = PlayerTurnDecision(
            thought="Offer the other item.",
            game_action=GameAction(name="player_place", arguments={"item": "blue"}, revision=1),
        )
        player = AutoPlayer(text_provider=provider)
        with patch.object(session, "send_message") as send:
            summary = run_autoplay(session, max_turns=1, player=player, log_path=tmp_path / "moves.json")
            send.assert_not_called()
        assert summary["turns_completed"] == 1
        assert session.game.state["player_offer"] == ["red", "blue"]
        assert session.history[-1]["game_action"]["revision"] == 1
        prompt = provider.generate.call_args.args[0].prompt
        assert '"revision": 1' in prompt
        assert "Visible Game Panel" in prompt
        assert '"narratron_place"' not in prompt
    finally:
        server._adventure_runner_sessions.pop(session.session_id, None)
        session.cleanup()


def test_autoplayer_raw_game_decision_and_clears_previous_move() -> None:
    provider = MagicMock()
    player = AutoPlayer(text_provider=provider)
    provider.generate.return_value.parsed = None
    provider.generate.return_value.text = '```json\n{"game_action":{"name":"select","arguments":{"square":12},"revision":2}}\n```'
    player.decide_action({}, [], 1)
    assert player.game_action.name == "select"
    provider.generate.return_value.text = 'Thought: wait\nAction: I ask about the rules.'
    assert player.decide_action({}, [], 2)[1] == "I ask about the rules."
    assert player.game_action is None


def test_game_turn_waits_for_narratron_response(sample_adventure: Path) -> None:
    game_dir = sample_adventure / "game"
    game_dir.mkdir()
    (game_dir / "game.json").write_text(exchange_definition().model_dump_json(), encoding="utf-8")
    (game_dir / "panel.html").write_text('<p data-panel-text="trades"></p>', encoding="utf-8")
    session = AdventureSession("synthetic-test-adventure")

    def run_game_model(
        event: RecordingEvent,
        snapshot: NoteSnapshot,
        *,
        phase: str = "ui_followup",
        story_response: dict[str, JsonValue] | None = None,
    ) -> GameControlDecision:
        session.story_tool.narratron_game_module.take_game_action("narratron_place", '{"item":"green"}', 1)
        return GameControlDecision()

    try:
        with (
            patch.object(session.story_tool.narratron_game_module, "should_apply_narratron_action", return_value=True),
            patch.object(session.story_tool.narratron_game_module, "_run_model", side_effect=run_game_model),
        ):
            result = session.take_game_action(GameAction(name="player_place", arguments={"item": "red"}, revision=0))
        assert result["revision"] == 2
        assert session.game.state["narratron_offer"] == ["green"]
        assert session.history[-1]["planning_completed"] is True
        assert session.story_tool.wait_for_pending_events(timeout=0)
    finally:
        session.cleanup()


def test_autoplayer_copies_enabled_control_arguments() -> None:
    provider = MagicMock()
    provider.generate.return_value.parsed = PlayerControlDecision(thought="Select the piece.", game_control=0)
    player = AutoPlayer(text_provider=provider)
    state = {"game": {"revision": 7, "view": [{
        "kind": "column", "props": {}, "children": [
            {"kind": "button", "props": {"label": "Disabled", "disabled": True},
             "action": {"name": "select", "arguments": {"index": 0}}},
            {"kind": "button", "props": {"label": "c3 Red piece"},
             "action": {"name": "select", "arguments": {"index": 42}}},
        ],
    }]}}
    thought, action = player.decide_action(state, [], 1)
    assert thought == "Select the piece."
    assert player.game_action == GameAction(name="select", arguments={"index": 42}, revision=7)
    assert '"index":42' in action
    request = provider.generate.call_args.args[0]
    assert request.response_schema is PlayerControlDecision
    assert "Enabled Game Controls" in request.prompt
    assert "0: {\"label\": \"c3 Red piece\"}" in request.prompt
    provider.generate.return_value.parsed = None
    provider.generate.return_value.text = '```json\n{"thought":"Click it.","action":null,"game_control":0}\n```'
    assert player.decide_action(state, [], 2)[0] == "Click it."
    assert player.game_action == GameAction(name="select", arguments={"index": 42}, revision=7)


def test_autoplayer_disables_game_controls_when_panel_has_no_clickable_buttons() -> None:
    provider = MagicMock()
    provider.generate.return_value.parsed = PlayerControlDecision(
        thought="Speak in character.",
        action="I slide a piece forward and challenge the Caretaker.",
        game_control=None,
    )
    player = AutoPlayer(text_provider=provider)
    # Custom HTML/JS panel: headless=False, no declarative button nodes in view.
    state = {"game": {"revision": 0, "headless": False, "state": {"turn": "red"}}}
    thought, action = player.decide_action(state, [], 1)
    assert thought == "Speak in character."
    assert action == "I slide a piece forward and challenge the Caretaker."
    assert player.game_action is None
    req = provider.generate.call_args.args[0]
    assert "no visible game panel controls" in (req.system_instruction or "")


def test_autoplayer_resolves_panel_html_bound_controls_and_form_values() -> None:
    provider = MagicMock()
    provider.generate.return_value.parsed = PlayerControlDecision(
        thought="Send a flirty message.",
        game_control=0,
        form_values=[
            PanelFormFieldValue(name="body", value="  Meet me under the stars?  "),
            PanelFormFieldValue(name="priority", value="2"),
            PanelFormFieldValue(name="urgent", value="false"),
        ],
    )
    player = AutoPlayer(text_provider=provider)
    panel_html = """<!doctype html>
<html><body>
  <div data-panel-form="send_text">
    <input type="text" name="body" maxlength="100" required placeholder="Type a message">
    <input type="checkbox" name="urgent" checked>
    <input type="radio" name="priority" value="1" data-panel-int required>
    <input type="radio" name="priority" value="2" data-panel-int>
    <button data-panel-action="send_text" data-panel-arg-contact="selected">Send</button>
  </div>
  <button data-panel-action-bind="btn.action" data-panel-args="btn.args" data-panel-disabled="btn.disabled">
    <span data-panel-text="btn.label"></span>
  </button>
</body></html>"""
    state = {
        "game": {
            "revision": 3,
            "panel_html": panel_html,
            "view": [
                {
                    "kind": "column",
                    "props": {
                        "selected": "aphrodite",
                        "btn": {
                            "action": "select_sq",
                            "args": {"index": 40},
                            "disabled": False,
                            "label": "a3 Red piece",
                        },
                    },
                    "children": [
                        {"kind": "button", "props": {"id": "send_text"}, "action": {"name": "send_text", "arguments": {}}},
                        {"kind": "button", "props": {"id": "select_sq"}, "action": {"name": "select", "arguments": {}}},
                    ],
                }
            ],
        }
    }

    thought, action = player.decide_action(state, [], 1)
    assert thought == "Send a flirty message."
    assert player.game_action == GameAction(
        name="send_text",
        arguments={"contact": "aphrodite", "body": "Meet me under the stars?", "urgent": False, "priority": 2},
        revision=3,
    )
    assert '"body":"Meet me under the stars?"' in action
    req = provider.generate.call_args.args[0]
    assert "data-panel-form" not in req.prompt
    assert '0: "Send" -> send_text({"contact": "aphrodite"})' in req.prompt
    assert '1: "a3 Red piece" -> select({"index": 40})' in req.prompt

    # Clicking the non-form panel-bound control passes its bound arguments directly.
    provider.generate.return_value.parsed = PlayerControlDecision(thought="Pick a3.", game_control=1)
    thought2, _ = player.decide_action(state, [], 2)
    assert thought2 == "Pick a3."
    assert player.game_action == GameAction(name="select", arguments={"index": 40}, revision=3)


def test_autoplayer_rejects_form_control_when_required_field_missing() -> None:
    provider = MagicMock()
    # First call (structured) omits required form_values; fallback returns plain text action.
    fallback_result = MagicMock()
    fallback_result.parsed = None
    fallback_result.text = '{"thought": "Speak instead.", "action": "I smile and wave."}'
    structured_result = MagicMock()
    structured_result.parsed = PlayerControlDecision(thought="Click send without text.", game_control=0)
    provider.generate.side_effect = [structured_result, fallback_result]

    player = AutoPlayer(text_provider=provider)
    panel_html = """<!doctype html>
<html><body>
  <div data-panel-form="send_text">
    <input type="text" name="body" required>
    <button data-panel-action="send_text" data-panel-arg-contact="selected">Send</button>
  </div>
</body></html>"""
    state = {
        "game": {
            "revision": 1,
            "panel_html": panel_html,
            "view": [
                {
                    "kind": "column",
                    "props": {"selected": "aphrodite"},
                    "children": [
                        {"kind": "button", "props": {"id": "send_text"}, "action": {"name": "send_text", "arguments": {}}},
                    ],
                }
            ],
        }
    }

    thought, action = player.decide_action(state, [], 1)
    assert thought == "Speak instead."
    assert action == "I smile and wave."
    assert player.game_action is None


def test_game_narration_finishes_before_return_and_state_serializes(sample_adventure: Path) -> None:
    session = AdventureSession("synthetic-test-adventure")
    reaction = {"turn_id": 1, "user_action": "Red moves.", "narration": "Ivory replies.", "dialogue": []}
    character = Character(name="The Caretaker", gender="nonbinary")
    try:
        with (
            patch.object(session.story_tool.response_module, "_resolve_user_action", return_value=reaction) as resolve,
            patch.object(session.story_tool.engine, "_handle_scene_reaction") as handle,
        ):
            decision = GameControlDecision(narration_request=NarrationRequest(user_action="Red moves.", brief="Ivory replies."))
            with patch.object(session.story_tool.player_game_module, "_run_model", return_value=decision):
                session.story_tool._handle_player_game_action(GameAction(name="move", arguments={}, revision=0), {"revision": 1})
                assert session.story_tool.wait_for_pending_events(5)
            assert resolve.call_count == 1
            assert resolve.call_args.kwargs["game_entry"] is True
            assert resolve.call_args.kwargs["nudge"] == "Ivory replies."
            turn = session.story_tool.turn_journal.turns()[0]
            handle.assert_called_once_with(reaction, sequence=turn.position)
        with patch.object(session.story_tool, "get_present_characters", return_value=[character]):
            state = json.loads(json.dumps(session.get_state()))
            assert state["characters"][0]["name"] == "The Caretaker"
    finally:
        session.cleanup()


def test_runner_follows_app_story_models_and_respects_overrides(sample_adventure: Path) -> None:
    config = {
        "interactive_canvas": {"model": "test-canvas"},
        "story_planning": {"responder_model": "test-response", "planner_model": "test-plan"},
    }
    with (
        patch.object(adventure_runner, "get_app_config", return_value=config),
        patch("utils.config_loader.get_app_config", return_value=config),
    ):
        session = AdventureSession(str(sample_adventure))
        try:
            assert session.agent.model.model == "test-plan"
            assert session.story_tool.response_module.responder_model == "test-response"
            assert session.story_tool.planning_module.deep_planner_model == session.planner_model == "test-plan"
            assert AutoPlayer().model == "test-plan"
        finally:
            session.cleanup()
        session = AdventureSession(
            str(sample_adventure),
            agent_model="agent-override",
            planner_model="plan-override",
            responder_model="resp-override",
            recorder_model="rec-override",
            game_model="game-override",
        )
        try:
            assert session.agent.model.model == "agent-override"
            assert session.story_tool.response_module.responder_model == "resp-override"
            assert session.story_tool.planning_module.deep_planner_model == session.planner_model == "plan-override"
            assert session.story_tool.recorder_module.model == "rec-override"
            assert session.story_tool.player_game_module.game_model == "game-override"
            assert session.story_tool.narratron_game_module.game_model == "game-override"
            assert session.game_model == "game-override"
            assert AutoPlayer(model="player-override").model == "player-override"
        finally:
            session.cleanup()
        session = AdventureSession(str(sample_adventure), planner_model="plan-only")
        try:
            assert session.story_tool.response_module.responder_model == "test-response"
            assert session.story_tool.planning_module.deep_planner_model == session.planner_model == "plan-only"
        finally:
            session.cleanup()


def test_synchronous_action_uses_production_order_before_deterministic_drain(sample_adventure: Path) -> None:
    session = AdventureSession(adventure_id_or_path="synthetic-test-adventure")
    reaction = {"turn_id": 1, "narration": "The hearing begins.", "dialogue": [], "planning_signals": []}
    order: list[str] = []

    def respond(action: str, nudge: str = "") -> dict[str, JsonValue]:
        order.append("responder")
        return reaction

    def run(shared: StorySession, role: StoryRole, prompt: str, *, timeout: float = 60.0, stage_id: str = "") -> str:
        order.append(role)
        return "No changes."

    generate = session.story_tool.text_response_provider.generate

    def record(request: TextResponseRequest) -> TextResponseResult:
        if request.response_schema is PlannerDecision:
            order.append("planner")
            return TextResponseResult(text='{"updates":[],"scratchpad":null}', provider="test", model="test")
        if request.response_schema is RecorderDecision:
            order.append("recorder")
        return generate(request)

    try:
        with (
            patch.object(session.story_tool.response_module, "_generate_response", side_effect=respond),
            patch.object(StorySession, "run", run),
            patch.object(session.story_tool.text_response_provider, "generate", side_effect=record),
        ):
            session._process_user_action_wrapper("  Begin the hearing.  ")
        assert [role for role in order if role != "planner"] == ["responder", "recorder"]
        assert "planner" in order
        assert session.story_tool.turn_journal.turns()[0].completed
        assert session.story_tool._story_log[-1]["type"] == "story_response"
    finally:
        session.cleanup()


@pytest.fixture
def sample_adventure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, offline_lab_text_providers: MagicMock,
) -> Path:
    """Create an isolated, synthetic adventure directory for unit testing without depending on disk assets."""
    def run(shared: StorySession, role: StoryRole, prompt: str, *, timeout: float = 60.0, stage_id: str = "") -> str:
        return "No changes."

    def generate(request: TextResponseRequest) -> TextResponseResult:
        if request.response_schema is PlannerDecision:
            return TextResponseResult(text='{"updates":[],"scratchpad":null}', provider="test", model="test")
        if request.response_schema is RecorderDecision:
            return TextResponseResult(text='{"updates":[],"reference_updates":[]}', provider="test", model="test")
        if request.response_schema is SceneReaction:
            return TextResponseResult(text='{"narration":"The synthetic scene changes."}', provider="test", model="test")
        schema_props = (
            request.response_json_schema.get("properties")
            if request.response_json_schema is not None
            else None
        )
        if request.response_schema is GameControlDecision or (
            type(schema_props) is dict and "game_actions" in schema_props
        ):
            return TextResponseResult(text=GameControlDecision().model_dump_json(), provider="test", model="test")
        assert request.response_json_schema is not None
        return TextResponseResult(
            text="", provider="test", model="test",
            parsed={
                **{f"recorder_context_{i}": "none" for i in range(4)},
                **{f"planner_context_{i}": False for i in range(6)},
                "primary_lore_document": "none",
                "secondary_lore_document": "none",
                "dice_roll": "none",
                "should_take_player_game_action": False,
                "should_take_narratron_game_action": False,
            },
        )

    def decide(request: DecisionRequest) -> DecisionResult:
        answers: dict[str, DecisionAnswer] = {}
        for question in request.questions:
            if question.question_type == "predicate":
                answers[question.name] = PredicateAnswer(name=question.name, probability=0.0)
            else:
                answers[question.name] = ChoiceAnswer(name=question.name, choice="none")
        return DecisionResult(answers=answers, provider="test", model="test")

    offline_lab_text_providers.model = "test"
    offline_lab_text_providers.generate.side_effect = generate
    decision_provider = MagicMock(spec=DecisionProvider)
    decision_provider.id = "test"
    decision_provider.display_name = "Test Decision Provider"
    decision_provider.model = "test"
    decision_provider.decide.side_effect = decide
    monkeypatch.setattr(
        adventure_runner,
        "get_configured_decision_provider",
        lambda _config: decision_provider,
    )
    monkeypatch.setattr(StorySession, "run", run)
    adventures_dir = tmp_path / "adventures"
    adventures_dir.mkdir(parents=True, exist_ok=True)
    adv_dir = adventures_dir / "synthetic-test-adventure"
    adv_dir.mkdir(parents=True, exist_ok=True)

    meta = {
        "id": "synthetic-test-adventure",
        "title": "Synthetic Test Adventure",
        "description": "A synthetic adventure package for unit tests.",
        "genre": "Test Genre",
        "tags": ["test"],
    }
    (adv_dir / "metadata.json").write_text(json.dumps(meta), encoding="utf-8")

    theater_yaml = """
live_agent:
  special_instructions: "Maintain a synthetic test persona for unit testing."
interactive_canvas:
  enabled: true
story_planning:
  adventure_mode: true
  enforce_structured: true
"""
    (adv_dir / "theater.yaml").write_text(theater_yaml.strip(), encoding="utf-8")
    (adv_dir / "planning.yaml").write_text(
        "Synthetic Widget:\n  owner: recorder\n  initial: A synthetic widget for testing.\n"
        "Synthetic Radar:\n  owner: recorder\n  initial: A synthetic radar.\n",
        encoding="utf-8",
    )

    lore_dir = adv_dir / "lore"
    lore_dir.mkdir(parents=True, exist_ok=True)
    (lore_dir / "01_synthetic_lore.txt").write_text("Synthetic lore content about testing rig.", encoding="utf-8")

    monkeypatch.setattr("testlab.labs.adventure_runner.ADVENTURES_DIR", adventures_dir)
    theaters_dir = tmp_path / "theaters"
    theaters_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr("testlab.labs.adventure_runner.THEATERS_DIR", theaters_dir)

    return adv_dir


def test_load_adventure_config(sample_adventure):
    config, adv_path, adv_id = load_adventure_config("synthetic-test-adventure")
    assert adv_id == "synthetic-test-adventure"
    assert adv_path.is_dir()
    assert config["story_planning"]["adventure_mode"] is True
    assert "Synthetic Widget" in yaml.safe_load((adv_path / "planning.yaml").read_text(encoding="utf-8"))
    assert config["interactive_canvas"]["enabled"] is True


def test_mock_tool_bundle_behavior_and_logging():
    canvas = MockCanvasState()
    bundle = MockToolBundle(
        canvas_state=canvas,
        available_references=[{"name": "test_ref", "path": "/ref.png"}],
    )

    # 1. References
    refs = bundle.list_references()
    assert len(refs) == 1
    assert refs[0]["name"] == "test_ref"

    # 2. Image
    img_res = bundle.create_image("A funky nebula cruiser", image_name="cruiser_1", effect="gleam3")
    assert "cruiser_1" in img_res
    assert canvas.current_image == "cruiser_1"
    assert canvas.current_image_effect == "gleam3"

    # 3. Music
    music_res = bundle.play_music("bassline_groove")
    assert "bassline_groove" in music_res
    assert canvas.current_music == "bassline_groove"
    assert canvas.music_status == "playing"

    bundle.pause_music()
    assert canvas.music_status == "paused"

    # 4. Chat
    bundle.send_chat_message("Synthesizing bass frequencies...")
    assert canvas.current_thought == "Synthesizing bass frequencies..."

    # 5. Interactive canvas
    a2ui_res = bundle.update_interactive_canvas("Render Groove HUD")
    assert "Groove HUD" in a2ui_res
    assert canvas.last_interactive_canvas_request == "Render Groove HUD"

    # 6. Show Image with reference handle
    show_res = bundle.show_image("cruiser_1", transition="crossfade", effect="gleam3")
    assert "cruiser_1" in show_res
    assert canvas.current_image == "cruiser_1"

    # 7. User Help
    help_res = bundle.user_help_tool("How do I mute music?")
    assert "How do I mute music?" in help_res
    assert canvas.last_user_help_question == "How do I mute music?"

    # 8. Animation
    anim_res = bundle.create_animation("Cruiser jump to warp", "warp_jump")
    assert "warp_jump" in anim_res or "anim_" in anim_res
    assert canvas.active_animation is not None

    # 9. Verify tool logs
    assert len(canvas.tool_logs) >= 8
    logged_tools = [log_entry["tool"] for log_entry in canvas.tool_logs]
    assert "create_image" in logged_tools
    assert "show_image" in logged_tools
    assert "play_music" in logged_tools
    assert "send_chat_message" in logged_tools
    assert "user_help_tool" in logged_tools
    assert "update_interactive_canvas" in logged_tools
    assert "create_animation" in logged_tools


def test_adventure_session_assembly_and_prompt(sample_adventure):
    session = AdventureSession(adventure_id_or_path="synthetic-test-adventure")
    try:
        assert session.adventure_id == "synthetic-test-adventure"
        assert session.agent is not None
        assert session.story_tool is not None

        # Verify prompt includes adventure's special instructions
        instruction = session.agent.instruction
        assert "synthetic test persona" in instruction.lower()
        assert "Interactive Canvas" in instruction

        # Verify tool catalog matches services/live_agent.py expectations
        tool_names = [getattr(t, "__name__", str(t)) for t in session.tools]
        assert "create_image" in tool_names
        assert "play_music" in tool_names
        assert "send_chat_message" in tool_names
        assert "user_help_tool" in tool_names
        assert "process_user_action" in tool_names or "_process_user_action_wrapper" in tool_names
        assert "update_interactive_canvas" in tool_names
        assert {"browse_images", "search_image_by_metadata"}.isdisjoint(tool_names)
        assert {"list_references", "search_references"}.issubset(tool_names)
        assert "## Preloaded References Context" in instruction

        # Initial state verification
        state = session.get_state()
        assert len(state["sticky_notes"]) >= 2
        sticky_topics = [s["topic"] for s in state["sticky_notes"]]
        assert "Synthetic Widget" in sticky_topics
        assert "Synthetic Radar" in sticky_topics
    finally:
        session.cleanup()


def test_adventure_session_turn_execution_mocked(sample_adventure):
    session = AdventureSession(adventure_id_or_path="synthetic-test-adventure")
    try:
        mock_reaction = {
            "narration": "The bass synthesizer reverberates across the bridge.",
            "scene_reference": "Syncopated Bridge",
            "dialogue": [{"speaker": "Captain Funk", "text": "Groove locked in!"}],
            "manifested_characters": [],
            "planning_signals": [
                "A mysterious funk distress signal may arrive.",
                "The navigation transducer is heating up.",
                "A rival vessel is nearby in swing warp.",
            ],
        }

        # Mock responder and deep planner execution so no live model calls are made.
        with (
            patch.object(
                session.story_tool.response_module,
                "_generate_response",
                return_value=mock_reaction,
            ),
            patch.object(
                session.story_tool.planning_module,
                "plan_story_updates",
                return_value={},
            ),
        ):
            # Simulate ADK runner execution
            mock_events = [
                MagicMock(
                    is_final_response=lambda: True,
                    content=MagicMock(parts=[MagicMock(text="The console hums with vibrant energy. Captain Funk nods.")]),
                )
            ]

            async def fake_run_async(*args, **kwargs):
                # Call tool during turn simulation
                session._process_user_action_wrapper("I power on the transducer console.")
                session.mock_tools.play_music("groove_alpha")
                session.mock_tools.create_image("A gleaming neon synthesizer cockpit", image_name="synth_cockpit")
                for e in mock_events:
                    yield e

            with patch.object(session.runner, "run_async", side_effect=fake_run_async):
                res = session.send_message("I power on the transducer console.")

                assert "turn" in res
                turn = res["turn"]
                assert "Captain Funk" in turn["agent_response"]
                assert "narration" in turn
                assert turn["narration"] != ""
                assert "dialogue" in turn
                assert len(turn["dialogue"]) == 1
                assert turn["dialogue"][0]["speaker"] == "Captain Funk"
                assert turn["dialogue"][0]["text"] == "Groove locked in!"
                assert len(turn["tool_calls"]) == 3
                tool_names = [tc["tool"] for tc in turn["tool_calls"]]
                assert "process_user_action" in tool_names
                assert "play_music" in tool_names
                assert "create_image" in tool_names

                # Check updated state
                assert res["state"]["sticky_notes"] is not None
                assert session.mock_canvas.current_music == "groove_alpha"
                assert session.mock_canvas.music_status == "playing"
    finally:
        session.cleanup()


def test_adventure_runner_lab_api_routes(sample_adventure):
    client = TestClient(app)

    # 1. GET /adventure-runner page
    page = client.get("/adventure-runner")
    assert page.status_code == 200
    script = client.get("/testlab-static/generated/labs/adventure-runner.js")
    assert script.status_code == 200
    assert script.headers["content-type"].split(";")[0] in {"text/javascript", "application/javascript"}

    # 2. GET index has adventure-runner card
    index = client.get("/")
    assert index.status_code == 200
    assert 'href="/adventure-runner"' in index.text

    # 3. GET /api/adventure-runner/adventures
    advs_res = client.get("/api/adventure-runner/adventures")
    assert advs_res.status_code == 200
    adventures = advs_res.json()["adventures"]
    assert any(a["id"] == "synthetic-test-adventure" for a in adventures)

    # 4. POST /api/adventure-runner/sessions
    create_res = client.post(
        "/api/adventure-runner/sessions",
        json={"adventure_id": "synthetic-test-adventure", "nodes_ahead": 3},
    )
    assert create_res.status_code == 200
    session_data = create_res.json()
    session_id = session_data["id"]
    assert session_data["adventure_id"] == "synthetic-test-adventure"
    assert len(session_data["state"]["sticky_notes"]) >= 2

    # 5. GET /api/adventure-runner/sessions/{id}
    get_res = client.get(f"/api/adventure-runner/sessions/{session_id}")
    assert get_res.status_code == 200
    assert get_res.json()["id"] == session_id

    # 6. POST /api/adventure-runner/sessions/{id}/messages (mocking runner)
    from testlab.server import _adventure_runner_sessions
    active_session = _adventure_runner_sessions[session_id]

    mock_reaction = {
        "narration": "The synth console springs to life.",
        "scene_reference": "Cockpit",
        "dialogue": [],
        "manifested_characters": [],
        "planning_signals": ["Beat 1", "Beat 2", "Beat 3"],
    }

    async def fake_run_async(*args, **kwargs):
        active_session._process_user_action_wrapper("Look around")
        active_session.mock_tools.send_chat_message("Scanning sector")
        yield MagicMock(
            is_final_response=lambda: True,
            content=MagicMock(parts=[MagicMock(text="You observe the glittering dust of the syncopated nebula.")]),
        )

    with (
        patch.object(
            active_session.story_tool.response_module,
            "_generate_response",
            return_value=mock_reaction,
        ),
        patch.object(
            active_session.story_tool.planning_module,
            "plan_story_updates",
            return_value={},
        ),
        patch.object(active_session.runner, "run_async", side_effect=fake_run_async),
    ):
            msg_res = client.post(
                f"/api/adventure-runner/sessions/{session_id}/messages",
                json={"message": "Look around"},
            )
            assert msg_res.status_code == 200
            turn_data = msg_res.json()
            assert "glittering dust" in turn_data["turn"]["agent_response"]
            assert "lore_activity" in turn_data["turn"]
            assert "lore_docs_browsed" in turn_data["turn"]

    # 7. GET /api/adventure-runner/sessions/{id}/lore
    lore_list_res = client.get(f"/api/adventure-runner/sessions/{session_id}/lore")
    assert lore_list_res.status_code == 200
    lore_docs = lore_list_res.json()["documents"]
    assert len(lore_docs) > 0
    first_doc = lore_docs[0]

    # 8. GET /api/adventure-runner/sessions/{id}/lore/{doc_path}
    lore_doc_res = client.get(f"/api/adventure-runner/sessions/{session_id}/lore/{first_doc}")
    assert lore_doc_res.status_code == 200
    assert len(lore_doc_res.json()["content"]) > 0

    # 9. POST /api/adventure-runner/sessions/{id}/reset
    reset_res = client.post(f"/api/adventure-runner/sessions/{session_id}/reset")
    assert reset_res.status_code == 200
    assert len(reset_res.json()["history"]) == 0

    # Cleanup
    active_session.cleanup()


def test_send_message_inside_running_event_loop(sample_adventure):
    import asyncio

    session = AdventureSession(adventure_id_or_path="synthetic-test-adventure")
    try:
        mock_reaction = {
            "narration": "The synth console springs to life.",
            "scene_reference": "Cockpit",
            "dialogue": [],
            "manifested_characters": [],
            "planning_signals": ["Beat 1", "Beat 2", "Beat 3"],
        }

        async def fake_run_async(*args, **kwargs):
            session._process_user_action_wrapper("Test inside loop")
            yield MagicMock(
                is_final_response=lambda: True,
                content=MagicMock(parts=[MagicMock(text="Response from agent.")]),
            )

        with (
            patch.object(
                session.story_tool.response_module,
                "_generate_response",
                return_value=mock_reaction,
            ),
            patch.object(
                session.story_tool.planning_module,
                "plan_story_updates",
                return_value={},
            ),
            patch.object(session.runner, "run_async", side_effect=fake_run_async),
        ):
                # Call send_message directly from within an active asyncio event loop
                async def run_in_active_loop():
                    return session.send_message("Test inside loop")

                res = asyncio.run(run_in_active_loop())
                assert "error" not in res
                assert res["turn"]["agent_response"] == "Response from agent."
    finally:
        session.cleanup()


def test_lore_browsing_tracked_in_turn(sample_adventure):
    session = AdventureSession(adventure_id_or_path="synthetic-test-adventure")
    try:
        # Simulate StoryTool reading lore during a turn
        session.story_tool.reset_lore_call_counts()
        session.story_tool.read_lore("01_synthetic_lore.txt")
        session.story_tool.search_lore("testing rig")

        browsed = session.story_tool.get_lore_docs_browsed_this_turn()
        assert "01_synthetic_lore.txt" in browsed
        activity = session.story_tool.get_lore_activity_this_turn()
        assert any(a["type"] == "read_file" for a in activity)
        assert any(a["type"] == "search" for a in activity)
    finally:
        session.cleanup()


def test_format_repl_turn():
    # 1. Turn with both narration and dialogue
    turn_full = {
        "agent_response": "The obsidian halls echo with heavy footsteps.",
        "narration": "The obsidian halls echo with heavy footsteps.",
        "dialogue": [
            {"speaker": "Overlord Malakor", "text": "Who disturbs my throne?", "kind": "speech"},
            {"speaker": "Vizier Vespera", "text": "He seems anxious.", "kind": "thought"},
        ],
        "tool_calls": [
            {"tool": "process_user_action", "result": {}},
            {"tool": "show_image", "result": "Displaying image 'throne_room'"},
        ],
    }
    output = format_repl_turn(turn_full)
    assert "Narratron > The obsidian halls echo with heavy footsteps." in output
    assert "[Dialogue]:" in output
    assert '* Overlord Malakor: "Who disturbs my throne?"' in output
    assert "* Vizier Vespera (thought): (He seems anxious.)" in output
    assert "[Peripherals Staged]:" in output
    assert "* show_image: Displaying image 'throne_room'" in output
    # process_user_action should not be printed under peripherals
    assert "* process_user_action" not in output

    # 2. Turn with narration only (no dialogue, no peripherals)
    turn_narration_only = {
        "agent_response": "You silently wait in the shadows.",
        "narration": "You silently wait in the shadows.",
        "dialogue": [],
        "tool_calls": [],
    }
    output_simple = format_repl_turn(turn_narration_only)
    assert output_simple == "Narratron > You silently wait in the shadows."
    assert "[Dialogue]" not in output_simple
    assert "[Peripherals Staged]" not in output_simple


def test_player_turn_decision_and_cleaning():
    decision = PlayerTurnDecision(
        thought="Test if the doors can be kicked open",
        action="I kick the ornate mahogany door with full force.",
    )
    assert decision.thought == "Test if the doors can be kicked open"
    assert "mahogany door" in decision.action

    # Cleaning prefixes and quotes
    assert AutoPlayer._clean_action('Player: "I inspect the shelf."') == "I inspect the shelf."
    assert AutoPlayer._clean_action("Action > I wave my hands.") == "I wave my hands."
    assert AutoPlayer._clean_action("'I whisper to Morvath.'") == "I whisper to Morvath."

    # Fallback JSON parsing
    json_text = '```json\n{"thought": "Try comedic greeting", "action": "I bow dramatically and honk a horn."}\n```'
    th, act = AutoPlayer._parse_fallback(json_text)
    assert th == "Try comedic greeting"
    assert act == "I bow dramatically and honk a horn."

    # Fallback line-based parsing
    line_text = "Thought: Assessing the room layout\nAction: I look around the room for any hidden levers."
    th2, act2 = AutoPlayer._parse_fallback(line_text)
    assert th2 == "Assessing the room layout"
    assert act2 == "I look around the room for any hidden levers."


def test_auto_player_prompt_and_decide_action():
    mock_provider = MagicMock()
    player = AutoPlayer(
        adventure_title="Test Odyssey",
        adventure_description="A test space adventure.",
        instructions="Be zany and try to break the game",
        text_provider=mock_provider,
    )

    # 1. Check prompt assembly on Turn 1 (no history, stickies hidden by default)
    p1 = player._build_prompt(
        session_state={"sticky_notes": [{"topic": "Power Unit", "info": "Active"}]},
        history=[],
        turn_index=1,
    )
    assert "Turn 1" in p1
    assert "Power Unit" not in p1
    assert "The adventure is just beginning" in p1

    # Check with include_stickies=True
    player_with_stickies = AutoPlayer(
        adventure_title="Test Odyssey",
        adventure_description="A test space adventure.",
        instructions="Be zany and try to break the game",
        text_provider=mock_provider,
        include_stickies=True,
    )
    p1_with_stickies = player_with_stickies._build_prompt(
        session_state={"sticky_notes": [{"topic": "Power Unit", "info": "Active"}]},
        history=[],
        turn_index=1,
    )
    assert "Power Unit" in p1_with_stickies

    # 2. Check prompt assembly on Turn 2 (with history)
    mock_history = [
        {
            "turn_index": 1,
            "user_message": "I press the red switch.",
            "narration": "Alarms blare in three octaves.",
            "dialogue": [{"speaker": "Captain Funk", "text": "What did you touch?!"}],
        }
    ]
    p2 = player._build_prompt(
        session_state={"sticky_notes": []},
        history=mock_history,
        turn_index=2,
    )
    assert "Turn 2" in p2
    assert "I press the red switch." in p2
    assert "Captain Funk" in p2

    # 3. Check decide_action when structured generation succeeds
    mock_res = MagicMock()
    mock_res.parsed = PlayerTurnDecision(
        thought="I want to see if the alarm turns off if I press it again.",
        action="I press the red switch a second time with enthusiasm.",
    )
    mock_provider.generate.return_value = mock_res

    thought, action = player.decide_action(
        session_state={},
        history=mock_history,
        turn_index=2,
    )
    assert "alarm turns off" in thought
    assert "second time" in action

    # 4. Check decide_action when structured generation fails and falls back
    mock_provider.generate.side_effect = [
        Exception("Schema generation not supported"),
        MagicMock(text="Thought: Trying another button\nAction: I push the blue button instead."),
    ]
    thought_fb, action_fb = player.decide_action(
        session_state={},
        history=[],
        turn_index=1,
    )
    assert thought_fb == "Trying another button"
    assert action_fb == "I push the blue button instead."


def test_autoplay_logger_incremental_markdown_and_summary(tmp_path):
    log_file = tmp_path / "test_autoplay_log.md"
    logger = AutoplayLogger(
        adventure_id="test-adventure",
        adventure_title="Test Adventure",
        session_id="test_session_123",
        instructions="Be zany and try to break the game",
        agent_model="gemini-3.8-flash",
        planner_model="gemini-3.8-flash",
        autoplay_model="gemini-3.8-flash",
        max_turns=2,
        log_path=log_file,
    )

    # 1. Start log
    initial_state = {
        "sticky_notes": [{"topic": "Secret Map", "info": "Hidden behind the painting."}],
    }
    logger.start_log(initial_state)
    assert log_file.is_file()
    content_start = log_file.read_text(encoding="utf-8")
    assert "# Autoplay Session Log: Test Adventure" in content_start
    assert "Be zany and try to break the game" in content_start
    assert "Secret Map" in content_start

    # 2. Log Turn 1
    turn_1 = {
        "user_message": "I tap the painting three times.",
        "narration": "A hollow click resonates from behind the frame.",
        "dialogue": [{"speaker": "Butler Giles", "text": "Please refrain from touching the heirlooms.", "kind": "speech"}],
        "tool_calls": [{"tool": "play_music", "result": "Playing eerie_notes"}],
    }
    state_after_1 = {
        "sticky_notes": [{"topic": "Secret Safe", "info": "The secret safe is revealed."}],
    }
    logger.log_turn(1, "Testing painting mechanism", "I tap the painting three times.", turn_1, state_after_1)
    content_turn1 = log_file.read_text(encoding="utf-8")
    assert "### Turn 1" in content_turn1
    assert "Testing painting mechanism" in content_turn1
    assert "A hollow click resonates" in content_turn1
    assert "Butler Giles" in content_turn1
    assert "play_music" in content_turn1
    assert "The secret safe is revealed." in content_turn1

    # 3. Finalize
    final_state = {
        "sticky_notes": [{"topic": "Secret Safe", "info": "The secret safe is revealed."}],
        "mock_canvas": {"current_music": "eerie_notes"},
    }
    logger.finalize(final_state, interrupted=False)
    content_final = log_file.read_text(encoding="utf-8")
    assert "## Autoplay Session Summary" in content_final
    assert "Completed Turns**: 1 / 2" in content_final
    assert "Completed successfully" in content_final


def test_autoplay_logger_json(tmp_path):
    json_log = tmp_path / "test_log.json"
    logger = AutoplayLogger(
        adventure_id="test-adv",
        adventure_title="Test Adv",
        session_id="session_json_1",
        instructions="Sneak around",
        agent_model="model_a",
        planner_model="model_p",
        autoplay_model="model_ap",
        max_turns=1,
        log_path=json_log,
    )

    logger.start_log({})
    logger.log_turn(1, "Think sneak", "I creep into the kitchen", {"narration": "Floor creaks"}, {})
    logger.finalize({}, interrupted=False)

    assert json_log.is_file()
    data = json.loads(json_log.read_text(encoding="utf-8"))
    assert data["adventure_id"] == "test-adv"
    assert data["instructions"] == "Sneak around"
    assert len(data["turns"]) == 1
    assert data["turns"][0]["action"] == "I creep into the kitchen"


def test_run_autoplay_execution(sample_adventure, tmp_path):
    session = AdventureSession(adventure_id_or_path="synthetic-test-adventure")
    try:
        log_file = tmp_path / "autoplay_run.md"

        mock_turn = {
            "turn_index": 1,
            "user_message": "I investigate the synthetic widget.",
            "agent_response": "The widget spins with synthetic joy.",
            "narration": "The widget spins with synthetic joy.",
            "dialogue": [],
            "tool_calls": [],
        }

        # Mock player decision
        mock_player = MagicMock(spec=AutoPlayer)
        mock_player.model = "test-player"
        mock_player.instructions = "Be zany and try to break the game"
        mock_player.game_action = None
        mock_player.decide_action.return_value = (
            "Trying to make the widget oscillate",
            "I investigate the synthetic widget.",
        )

        with patch.object(session, "send_message", return_value={"turn": mock_turn, "state": session.get_state()}):
            summary = run_autoplay(
                session=session,
                instructions="Be zany and try to break the game",
                max_turns=2,
                log_path=log_file,
                player=mock_player,
            )

            assert summary["turns_completed"] == 2
            assert summary["max_turns"] == 2
            assert summary["interrupted"] is False
            assert log_file.is_file()

            content = log_file.read_text(encoding="utf-8")
            assert "Autoplay Session Log: Synthetic Test Adventure" in content
            assert "Adventure ID**: `synthetic-test-adventure`" in content
            assert "I investigate the synthetic widget." in content
            assert "The widget spins with synthetic joy." in content
            assert "Completed Turns**: 2 / 2" in content
    finally:
        session.cleanup()


def test_main_cli_autoplay_flags(monkeypatch):
    import sys

    test_args = [
        "adventure_runner.py",
        "--adventure",
        "synthetic-test-adventure",
        "--autoplay_instructions",
        "Be zany and try to break the game",
        "-n",
        "3",
        "--autoplay-delay",
        "0.0",
    ]
    monkeypatch.setattr(sys, "argv", test_args)

    with patch("testlab.labs.adventure_runner.AdventureSession") as mock_session_cls:
        mock_session = MagicMock()
        mock_session.get_state.return_value = {"sticky_notes": []}
        mock_session_cls.return_value = mock_session

        with patch("testlab.labs.adventure_runner.run_autoplay") as mock_run_autoplay:
            mock_run_autoplay.return_value = {"turns_completed": 3}
            ret = main()

            assert ret == 0
            mock_run_autoplay.assert_called_once()
            call_kwargs = mock_run_autoplay.call_args.kwargs
            assert call_kwargs["instructions"] == "Be zany and try to break the game"
            assert call_kwargs["max_turns"] == 3
            assert call_kwargs["include_stickies"] is False
            mock_session.cleanup.assert_called_once()


def test_adventure_session_tool_profile_non_adventure_mode(sample_adventure, monkeypatch):
    # Rewrite theater.yaml with adventure_mode=False
    theater_yaml = """
story_planning:
  adventure_mode: false
live_agent:
  special_instructions: "Narrate an ongoing chronicle."
"""
    (sample_adventure / "theater.yaml").write_text(theater_yaml.strip(), encoding="utf-8")

    session = AdventureSession(adventure_id_or_path="synthetic-test-adventure")
    try:
        tool_names = [getattr(t, "__name__", str(t)) for t in session.tools]
        assert "update_sticky_note" in tool_names
        assert "create_or_update_character" in tool_names
        assert "create_or_update_scene" in tool_names
        assert "lookup_character" in tool_names
        assert "clear_characters" in tool_names
        assert "process_user_action" not in tool_names
        assert "_process_user_action_wrapper" not in tool_names
        assert "play_animation" in tool_names
        assert "browse_animations" in tool_names
        assert "create_animation" not in tool_names
        assert "user_help_tool" in tool_names
        assert {"browse_images", "search_image_by_metadata"}.isdisjoint(tool_names)
        assert {"list_references", "search_references"}.issubset(tool_names)
    finally:
        session.cleanup()


def test_adventure_session_tool_profile_disabled_peripherals(sample_adventure, monkeypatch):
    theater_yaml = """
story_planning:
  adventure_mode: true
image_generation:
  enabled: false
user_help:
  enabled: false
music:
  use_generated_music: true
animation:
  generation_enabled: true
"""
    (sample_adventure / "theater.yaml").write_text(theater_yaml.strip(), encoding="utf-8")

    session = AdventureSession(adventure_id_or_path="synthetic-test-adventure")
    try:
        tool_names = [getattr(t, "__name__", str(t)) for t in session.tools]
        assert "create_image" not in tool_names
        assert "user_help_tool" not in tool_names
        assert "create_music" in tool_names
        assert "create_animation" in tool_names
        assert "play_animation" in tool_names
        assert "browse_animations" in tool_names
        assert "show_image" in tool_names
    finally:
        session.cleanup()


def test_adventure_lab_game_moves_and_reset(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, offline_lab_text_providers: MagicMock,
) -> None:
    adventures = tmp_path / "adventures"
    adventure = adventures / "counter"
    (adventure / "game").mkdir(parents=True)
    (adventure / "game/game.json").write_text(counter_definition().model_dump_json(), encoding="utf-8")
    (adventure / "game/panel.html").write_text('<p data-panel-text="text"></p><button data-panel-action="increment">Add</button>', encoding="utf-8")
    (adventure / "theater.yaml").write_text(
        "story_planning:\n  adventure_mode: true\n", encoding="utf-8",
    )
    (adventure / "planning.yaml").write_text(
        "Current Scene:\n  owner: recorder\n  initial: Counter room\n", encoding="utf-8",
    )
    monkeypatch.setattr(adventure_runner, "ADVENTURES_DIR", adventures)
    monkeypatch.setattr(adventure_runner, "THEATERS_DIR", tmp_path / "theaters")
    monkeypatch.setattr(server, "_adventure_runner_sessions", {})

    def generate(request: TextResponseRequest) -> TextResponseResult:
        if request.response_schema is PlannerDecision:
            return TextResponseResult(text='{"updates":[],"scratchpad":null}', provider="test", model="test")
        if request.response_schema is RecorderDecision:
            return TextResponseResult(text='{"updates":[],"reference_updates":[]}', provider="test", model="test")
        schema_props = (
            request.response_json_schema.get("properties")
            if request.response_json_schema is not None
            else None
        )
        if request.response_schema is GameControlDecision or (
            type(schema_props) is dict and "game_actions" in schema_props
        ):
            return TextResponseResult(text=GameControlDecision().model_dump_json(), provider="test", model="test")
        return TextResponseResult(
            text="", provider="test", model="test",
            parsed={
                **{f"recorder_context_{i}": "none" for i in range(4)},
                **{f"planner_context_{i}": False for i in range(6)},
                "primary_lore_document": "none",
                "secondary_lore_document": "none",
                "dice_roll": "none",
                "should_take_player_game_action": False,
                "should_take_narratron_game_action": False,
            },
        )

    offline_lab_text_providers.generate.side_effect = generate

    def offline_story_role(
        session: StorySession, role: StoryRole, prompt: str, *, timeout: float = 60.0, stage_id: str = "",
    ) -> str:
        """A minor game move: record it, skip narration, and plan nothing."""
        if role == "planner":
            return "No planning changes."
        raise AssertionError("A routine counter move must not invoke the responder.")

    monkeypatch.setattr(StorySession, "run", offline_story_role)
    client = TestClient(server.app)

    try:
        list_resp = client.get("/api/adventure-runner/adventures")
        assert list_resp.status_code == 200
        adventures_payload = list_resp.json()
        assert [adv["id"] for adv in adventures_payload["adventures"]] == ["counter"]

        create_resp = client.post(
            "/api/adventure-runner/sessions",
            json={"adventure_id": "counter"},
        )
        assert create_resp.status_code == 200
        created = create_resp.json()
        session_id = created["id"]
        assert created["state"]["game"]["revision"] == 0
        assert created["state"]["game"]["view"][0]["props"]["text"] == "Count: 0"

        action_resp = client.post(
            f"/api/adventure-runner/sessions/{session_id}/game/action",
            json={"name": "add", "arguments": {"amount": 1}, "revision": 0},
        )
        assert action_resp.status_code == 200
        action_payload = action_resp.json()
        assert action_payload["revision"] == 1
        assert action_payload["view"][0]["props"]["text"] == "Count: 1"

        session_resp = client.get(f"/api/adventure-runner/sessions/{session_id}")
        assert session_resp.status_code == 200
        session_payload = session_resp.json()
        assert session_payload["state"]["game"]["view"][0]["props"]["text"] == "Count: 1"
        assert "Game action: add" in session_payload["history"][0]["user_message"]

        reset_resp = client.post(f"/api/adventure-runner/sessions/{session_id}/reset")
        assert reset_resp.status_code == 200
        reset_payload = reset_resp.json()
        assert reset_payload["state"]["game"]["revision"] == 0
        assert reset_payload["state"]["game"]["view"][0]["props"]["text"] == "Count: 0"
        assert reset_payload["history"] == []
    finally:
        for session in server._adventure_runner_sessions.values():
            session.cleanup()
        client.close()


def test_recording_text_response_provider_and_autoplay_metrics(tmp_path):
    from providers.text_response_provider import TextResponseProvider
    from testlab.labs.adventure_runner import (
        _RecordingTextResponseProvider,
        _summarize_autoplay_metrics,
    )

    class StubProvider(TextResponseProvider):
        id = "stub"
        display_name = "Stub"
        model = "gemini-4-helium"

        def generate(self, request: TextResponseRequest) -> TextResponseResult:
            return TextResponseResult(
                text="ok",
                provider=self.id,
                model=request.model or self.model,
                usage={
                    "prompt_token_count": 5000,
                    "cached_content_token_count": 3000,
                    "thoughts_token_count": 400,
                    "candidates_token_count": 120,
                },
            )

    recorder = _RecordingTextResponseProvider(StubProvider())
    recorder.generate(
        TextResponseRequest(
            prompt="prefix body",
            model="gemini-4-helium",
            cache_key="responder:test_session",
            cache_prefix="prefix",
        )
    )
    calls = recorder.drain_calls()
    assert len(calls) == 1
    assert calls[0]["role"] == "responder"
    assert calls[0]["model"] == "gemini-4-helium"
    assert calls[0]["prompt_tokens"] == 5000
    assert calls[0]["cached_tokens"] == 3000
    assert calls[0]["thought_tokens"] == 400
    assert calls[0]["output_tokens"] == 120
    assert recorder.drain_calls() == []

    metrics = {
        "autoplay_decide_s": 1.2,
        "turn_s": 8.4,
        "total_s": 9.6,
        "text_calls": calls,
        "prompt_tokens": 5000,
        "cached_tokens": 3000,
        "thought_tokens": 400,
        "output_tokens": 120,
    }
    log_json = tmp_path / "metrics.json"
    autoplay_logger = AutoplayLogger(
        adventure_id="test_adv",
        adventure_title="Test Adventure",
        session_id="sess_1",
        instructions="explore",
        agent_model="gemini-3.5-flash-lite",
        planner_model="gemini-3.5-flash-lite",
        autoplay_model="gemini-3.5-flash-lite",
        max_turns=1,
        log_path=log_json,
    )
    autoplay_logger.start_log({})
    autoplay_logger.log_turn(1, "look", "I look around.", {"narration": "Dark hall."}, {}, metrics=metrics)
    autoplay_logger.finalize({})

    payload = json.loads(log_json.read_text(encoding="utf-8"))
    assert payload["turns"][0]["metrics"]["turn_s"] == 8.4
    summary = payload["summary_metrics"]
    assert summary == _summarize_autoplay_metrics(payload["turns"])
    assert summary["prompt_tokens"] == 5000
    assert summary["cached_tokens"] == 3000
    assert summary["cache_hit_pct"] == 60.0
    assert summary["turn_latency"]["mean_s"] == 8.4
    assert summary["by_role"]["responder"]["cache_hit_pct"] == 60.0


def test_player_turn_decision_validates_when_run_as_module() -> None:
    import runpy

    namespace = runpy.run_module("testlab.labs.adventure_runner")
    decision_cls = namespace["PlayerTurnDecision"]
    assert decision_cls.__pydantic_complete__ is True
    validated = decision_cls.model_validate(
        {
            "thought": "Check the console.",
            "action": "I inspect the console.",
            "game_action": {"name": "basic_attack", "arguments": {}, "revision": 1},
        }
    )
    assert validated.thought == "Check the console."
    assert validated.game_action is not None
    assert validated.game_action.name == "basic_attack"


def test_adventure_session_does_not_import_object_registry(
    sample_adventure: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import sys

    monkeypatch.setitem(sys.modules, "object_registry", None)
    session = AdventureSession("synthetic-test-adventure")
    try:
        assert session.story_tool is not None
    finally:
        session.cleanup()


def test_autoplay_captures_player_and_narratron_game_and_decision_tokens(
    sample_adventure: Path, tmp_path: Path, offline_lab_text_providers: MagicMock,
) -> None:
    game_dir = sample_adventure / "game"
    game_dir.mkdir()
    (game_dir / "game.json").write_text(exchange_definition().model_dump_json(), encoding="utf-8")
    (game_dir / "panel.html").write_text('<p data-panel-text="trades"></p>', encoding="utf-8")

    def generate(request: TextResponseRequest) -> TextResponseResult:
        usage = {
            "prompt_token_count": 1200,
            "cached_content_token_count": 200,
            "thoughts_token_count": 50,
            "candidates_token_count": 80,
        }
        if request.response_schema is PlannerDecision:
            return TextResponseResult(
                text='{"updates":[],"scratchpad":null}',
                provider="test",
                model="test-plan",
                usage=usage,
            )
        if request.response_schema is RecorderDecision:
            return TextResponseResult(
                text='{"updates":[],"reference_updates":[]}',
                provider="test",
                model="test-rec",
                usage=usage,
            )
        if request.response_schema is SceneReaction:
            return TextResponseResult(
                text='{"narration":"You lay down the crimson token and the Keeper replies."}',
                provider="test",
                model="test-resp",
                usage=usage,
            )
        if request.cache_key is not None and request.cache_key.startswith("player_game:"):
            return TextResponseResult(
                text=GameControlDecision(
                    game_actions=(GameAction(name="player_place", arguments={"item": "red"}, revision=0),),
                    narrative_brief="The player placed the red stone on the tray.",
                    reason="Spoken player placement.",
                ).model_dump_json(),
                provider="test",
                model="test-game",
                usage={
                    "prompt_token_count": 2100,
                    "cached_content_token_count": 0,
                    "thoughts_token_count": 30,
                    "candidates_token_count": 90,
                },
            )
        if request.cache_key is not None and request.cache_key.startswith("narratron_game:"):
            return TextResponseResult(
                text=GameControlDecision(
                    game_actions=(GameAction(name="narratron_place", arguments={"item": "green"}, revision=1),),
                    reason="Keeper counters with green.",
                ).model_dump_json(),
                provider="test",
                model="test-game",
                usage={
                    "prompt_token_count": 1900,
                    "cached_content_token_count": 0,
                    "thoughts_token_count": 20,
                    "candidates_token_count": 70,
                },
            )
        raise AssertionError(f"Unexpected text request: cache_key={request.cache_key}")

    def decide(request: DecisionRequest) -> DecisionResult:
        answers: dict[str, DecisionAnswer] = {}
        for question in request.questions:
            if question.name in ("should_take_player_game_action", "should_take_narratron_game_action"):
                answers[question.name] = PredicateAnswer(name=question.name, probability=0.95)
            elif question.question_type == "predicate":
                answers[question.name] = PredicateAnswer(name=question.name, probability=0.0)
            else:
                answers[question.name] = ChoiceAnswer(name=question.name, choice="none")
        return DecisionResult(
            answers=answers,
            provider="test",
            model="test-decision",
            usage={"input_tokens": 300, "output_tokens": 12},
        )

    offline_lab_text_providers.generate.side_effect = generate
    session = AdventureSession("synthetic-test-adventure")
    session.decision_provider_telemetry._inner.decide.side_effect = decide

    from collections.abc import AsyncIterator
    from google.genai import types as genai_types

    async def fake_run_async(
        *,
        user_id: str,
        session_id: str,
        new_message: genai_types.Content,
    ) -> AsyncIterator[MagicMock]:
        del user_id, session_id, new_message
        session.process_user_action("I place the red stone on the tray.")
        yield MagicMock(
            is_final_response=lambda: True,
            content=MagicMock(parts=[MagicMock(text="You place the red stone.")]),
        )

    mock_player = MagicMock(spec=AutoPlayer)
    mock_player.model = "test-player"
    mock_player.instructions = "Play the exchange"
    mock_player.game_action = None
    mock_player.decide_action.return_value = ("Place red.", "I place the red stone on the tray.")

    log_json = tmp_path / "game_tokens.json"
    try:
        with patch.object(session.runner, "run_async", side_effect=fake_run_async):
            summary = run_autoplay(
                session=session,
                max_turns=1,
                player=mock_player,
                log_path=log_json,
            )
        metrics = summary["summary_metrics"]
        by_role = metrics["by_role"]
        assert "player_game" in by_role
        assert by_role["player_game"]["prompt_tokens"] == 2100
        assert by_role["player_game"]["output_tokens"] == 90
        assert "narratron_game" in by_role
        assert by_role["narratron_game"]["prompt_tokens"] == 1900
        assert by_role["narratron_game"]["output_tokens"] == 70
        assert "responder" in by_role
        assert "recorder" in by_role
        assert "planner" in by_role
        assert "other" not in by_role
        decision_roles = metrics["decision_by_role"]
        assert "player_game_decision" in decision_roles
        assert "narratron_game_decision" in decision_roles
        assert decision_roles["player_game_decision"]["input_tokens"] == 300
        assert metrics["decision_calls"] >= 2

        payload = json.loads(log_json.read_text(encoding="utf-8"))
        turn_entry = payload["turns"][0]["turn"]
        assert turn_entry["game_narrative_brief"] == "The player placed the red stone on the tray."
        assert turn_entry["player_game_receipts"][0]["action"]["name"] == "player_place"
        assert turn_entry["narratron_game_receipts"][0]["action"]["name"] == "narratron_place"
    finally:
        session.cleanup()


def test_autoplayer_prompt_omits_headless_game_and_panel_html_blobs() -> None:
    provider = MagicMock()
    player = AutoPlayer(text_provider=provider)
    headless_prompt = player._build_prompt(
        session_state={
            "game": {"revision": 1, "headless": True, "view": []},
            "game_snapshot": {"revision": 1, "state": {"secret_journal_room": "Sanctum"}},
        },
        history=[],
        turn_index=1,
    )
    assert "Visible Game Panel" not in headless_prompt
    assert "Enabled Game Controls" not in headless_prompt
    assert "secret_journal_room" not in headless_prompt

    panel_prompt = player._build_prompt(
        session_state={
            "game": {
                "revision": 2,
                "panel_html": "<style>.huge { color: red; }</style>",
                "panel_assets": {"board": "<svg/>"},
                "view": [],
            },
        },
        history=[],
        turn_index=1,
    )
    assert "Visible Game Panel" in panel_prompt
    assert '"revision": 2' in panel_prompt
    assert "panel_html" not in panel_prompt
    assert "panel_assets" not in panel_prompt


def test_load_adventure_config_strips_avatar_from_theater_yaml(sample_adventure: Path) -> None:
    theater_path = sample_adventure / "theater.yaml"
    theater_path.write_text(
        theater_path.read_text(encoding="utf-8")
        + "\navatar:\n  enabled: true\n  package: some-missing-avatar\n",
        encoding="utf-8",
    )
    config, _, _ = load_adventure_config("synthetic-test-adventure")
    assert "avatar" not in config


def test_autoplay_records_time_to_story_response_and_bypasses_game_when_no_game(
    sample_adventure: Path, tmp_path: Path,
) -> None:
    session = AdventureSession("synthetic-test-adventure")
    from collections.abc import AsyncIterator
    from google.genai import types as genai_types

    async def fake_run_async(
        *,
        user_id: str,
        session_id: str,
        new_message: genai_types.Content,
    ) -> AsyncIterator[MagicMock]:
        del user_id, session_id, new_message
        session.process_user_action("I inspect the synthetic rig.")
        yield MagicMock(
            is_final_response=lambda: True,
            content=MagicMock(parts=[MagicMock(text="The rig hums softly.")]),
        )

    mock_player = MagicMock(spec=AutoPlayer)
    mock_player.model = "test-player"
    mock_player.instructions = "Inspect the rig"
    mock_player.game_action = None
    mock_player.decide_action.return_value = ("Inspect.", "I inspect the synthetic rig.")

    log_md = tmp_path / "nogame.md"
    try:
        with patch.object(session.runner, "run_async", side_effect=fake_run_async):
            summary = run_autoplay(
                session=session,
                max_turns=1,
                player=mock_player,
                log_path=log_md,
            )
        metrics = summary["summary_metrics"]
        story_resp = metrics["story_response_latency"]
        engine_resp = metrics["story_engine_response_latency"]
        turn_lat = metrics["turn_latency"]
        assert story_resp["count"] == 1
        assert engine_resp["count"] == 1
        assert story_resp["mean_s"] <= turn_lat["mean_s"]
        assert engine_resp["mean_s"] <= story_resp["mean_s"]

        by_role = metrics["by_role"]
        assert "player_game" not in by_role
        assert "narratron_game" not in by_role
        decision_roles = metrics["decision_by_role"]
        assert "player_game_decision" not in decision_roles
        assert "narratron_game_decision" not in decision_roles
        assert "game_lore_decision" not in decision_roles

        md_text = log_md.read_text(encoding="utf-8")
        assert "**Time to Story Response**:" in md_text
        assert "**Full Turn Drain (incl. background)**:" in md_text
    finally:
        session.cleanup()


def test_autoplay_tracks_and_logs_planner_reference_updates(
    sample_adventure: Path, tmp_path: Path,
) -> None:
    from collections.abc import AsyncIterator
    from google.genai import types as genai_types
    from components.story.story_handoffs import CanonicalReferenceUpdate

    session = AdventureSession("synthetic-test-adventure")
    original_inner = session.text_provider_telemetry._inner
    original_generate = original_inner.generate

    def wrapped_generate(request: TextResponseRequest) -> TextResponseResult:
        if request.response_schema is PlannerDecision:
            return TextResponseResult(
                text=PlannerDecision(
                    reference_updates=[
                        CanonicalReferenceUpdate(
                            kind="character",
                            name="The Caretaker",
                            personality="Wary of the player's curiosity",
                            motivation="Keep the vault sealed",
                            gender="male",
                        ),
                    ],
                ).model_dump_json(),
                provider="test",
                model="test-planner",
                usage={"prompt_token_count": 500, "candidates_token_count": 40},
            )
        return original_generate(request)

    async def fake_run_async(
        *,
        user_id: str,
        session_id: str,
        new_message: genai_types.Content,
    ) -> AsyncIterator[MagicMock]:
        del user_id, session_id, new_message
        session.process_user_action("I ask the Caretaker about the vault.")
        yield MagicMock(
            is_final_response=lambda: True,
            content=MagicMock(parts=[MagicMock(text="The Caretaker narrows his eyes.")]),
        )

    mock_player = MagicMock(spec=AutoPlayer)
    mock_player.model = "test-player"
    mock_player.instructions = "Talk to the Caretaker"
    mock_player.game_action = None
    mock_player.decide_action.return_value = ("Ask.", "I ask the Caretaker about the vault.")

    log_md = tmp_path / "planner_refs.md"
    try:
        with (
            patch.object(original_inner, "generate", side_effect=wrapped_generate),
            patch.object(session.runner, "run_async", side_effect=fake_run_async),
        ):
            summary = run_autoplay(
                session=session,
                max_turns=1,
                player=mock_player,
                log_path=log_md,
            )
        metrics = summary["summary_metrics"]
        assert metrics["planner_reference_updates"] == 1
        md_text = log_md.read_text(encoding="utf-8")
        assert "**Reference Updates**: planner `1`, recorder `0`" in md_text
        assert "character:The Caretaker" in md_text
        assert "### Ending Characters" in md_text
        assert "Wary of the player's curiosity" in md_text
    finally:
        session.cleanup()
