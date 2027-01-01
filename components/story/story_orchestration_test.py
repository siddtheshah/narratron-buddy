"""Exercise the production turn scheduler and its durable failure boundaries."""

from components.lore_library import LoreLibrary
from components.notepad import Notepad
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import Protocol
import asyncio
from concurrent.futures import Future, ThreadPoolExecutor
from io import BytesIO
import json
from pathlib import Path
from threading import Event
from typing import Literal
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from pydantic import JsonValue
from google.genai import types
from PIL import Image

from game_engine.game_runtime import GameAction
from game_engine.game_state import GameState
from components.canvas.story_state import StoryState
from components.canvas.visual_state import VisualState
from components.canvas_state import CanvasStateManager
from components.notepad import NoteSnapshot
from components.reference_manager import ReferenceManager
from components.theater_manager import Theater, TheaterManager
from providers import ImageGenerationResult, TextResponseProvider
from providers.text_response_provider import TextResponseRequest, TextResponseResult
from providers.decision_provider import ChoiceAnswer, DecisionProvider, DecisionResult, PredicateAnswer
from services.live_agent_manager import LiveAgentSession
from tools.image import ImageTools
from components.story.story_handoffs import GameControlDecision, NarrationRequest
from components.story.story_recording_journal import RecordingEvent
from components.story.planner_batch import PlannerDecision
from components.story.recorder_batch import NotePatch, RecorderDecision
from components.story.story_session import StorySession
from components.story.story_turn_journal import StoryTurn, StoryTurnJournal
from tools.story.story_tool import StoryTool
from testing.game_fixtures import exchange_definition, make_game


OrchestrationRole = Literal["responder", "player_game", "narratron_game", "game", "recorder", "planner"]


class StoryModel(Protocol):
    def __call__(
        self, session: StorySession, role: OrchestrationRole, prompt: str, *, timeout: float = 60.0, stage_id: str = "",
    ) -> str: ...


@contextmanager
def patch_models(harness: "TurnHarness", model: StoryModel) -> Iterator[None]:
    with patch.object(StorySession, "run", model), patch.object(harness, "response_model", model):
        yield


class TurnHarness:
    def __init__(self, root: Path) -> None:
        self.theater = MagicMock(spec=Theater, wraps=TheaterManager(root).theater("turns"))
        self.theater.theater_id = "turns"
        self.theater.config.return_value = {"story_planning": {"adventure_mode": True, "input_cycle_duration": 0}}
        self.theater.read_planning_schema.return_value = {
            "Inventory": {"owner": "recorder", "initial": "Key"},
            "Ambush": {"owner": "planner", "initial": "Wait"},
        }
        self.theater.lore_documents.return_value = []
        self.calls: list[str] = []
        self.prompts: list[tuple[str, str]] = []
        self.decision = GameControlDecision(factual_updates={"Inventory": "Broken key"})
        self.player_game_decision: GameControlDecision | None = None
        self.narratron_game_decision: GameControlDecision | None = None
        self.should_take_player_game_action: float = 0.05
        self.should_take_narratron_game_action: float = 0.90
        self.fail_player_game = False
        self.fail_narratron_game = False
        self.fail_recording = False
        self.fail_planning = False
        self.fail_response = False
        self.tools: list[StoryTool] = []
        self.response_model: StoryModel = self.default_response_model

    def new_tool(self, game: GameState | None = None, *, story: StoryState | None = None) -> StoryTool:
        canvas = MagicMock(spec=CanvasStateManager)
        canvas.story = StoryState() if story is None else story
        canvas.game = game
        canvas.notepad = Notepad(self.theater, canvas_manager=canvas)
        references = MagicMock(spec=ReferenceManager)
        references.available_scene_images.return_value = {}
        references.export_characters.return_value = []
        references.get_present_characters.return_value = []
        references.export_player_character.return_value = None
        references.get_player_character.return_value = None
        references.lookup_character.return_value.for_model_context.return_value.player = None
        references.lookup_character.return_value.for_model_context.return_value.characters = []
        references.lookup_character.return_value.for_model_context.return_value.model_dump_json.return_value = '{}'
        provider = MagicMock(spec=TextResponseProvider)
        decisions = MagicMock(spec=DecisionProvider)
        decisions.decide.side_effect = lambda _request: DecisionResult(provider="test", model="test", answers={
            **{f"recorder_context_{i}": ChoiceAnswer(name=f"recorder_context_{i}", choice="none") for i in range(4)},
            **{f"planner_context_{i}": PredicateAnswer(name=f"planner_context_{i}", probability=0.0) for i in range(60)},
            "dice_roll": ChoiceAnswer(name="dice_roll", choice="none"),
            "primary_lore_document": ChoiceAnswer(name="primary_lore_document", choice="none"),
            "secondary_lore_document": ChoiceAnswer(name="secondary_lore_document", choice="none"),
            "should_take_player_game_action": PredicateAnswer(
                name="should_take_player_game_action", probability=self.should_take_player_game_action,
            ),
            "should_take_narratron_game_action": PredicateAnswer(
                name="should_take_narratron_game_action", probability=self.should_take_narratron_game_action,
            ),
        })
        # StoryTool can schedule a recovered turn during construction.
        ready_tool = Future[StoryTool]()

        def generate(request: TextResponseRequest) -> TextResponseResult:
            if request.response_schema is RecorderDecision and not ready_tool.done():
                # Startup catches up pending recordings synchronously during construction.
                return TextResponseResult(text=self.model_run("recorder", request.prompt), provider="test", model="test")
            tool = ready_tool.result(timeout=5)
            schema_props = (
                request.response_json_schema.get("properties")
                if request.response_json_schema is not None
                else None
            )
            if request.response_schema is PlannerDecision:
                role: OrchestrationRole = "planner"
                stage_id = ""
            elif request.response_schema is RecorderDecision:
                role = "recorder"
                stage_id = ""
            elif request.response_schema is GameControlDecision or (
                type(schema_props) is dict and "game_actions" in schema_props
            ):
                if "# Player Game Work (" in request.prompt:
                    role = "player_game"
                    stage_id = tool.player_game_module._game_stage_id
                else:
                    role = "narratron_game"
                    stage_id = tool.narratron_game_module._game_stage_id
            else:
                role = "responder"
                stage_id = tool.response_module._story_stage_id
            return TextResponseResult(
                text=self.response_model(
                    tool.story_session, role, request.prompt,
                    stage_id=stage_id,
                ), provider="test", model="test",
            )
        provider.generate.side_effect = generate
        tool = StoryTool(
            self.theater, canvas, provider, references,
            lore_library=LoreLibrary(self.theater), decision_provider=decisions,
        )
        ready_tool.set_result(tool)
        self.tools.append(tool)
        return tool

    def default_response_model(
        self, session: StorySession, role: OrchestrationRole, prompt: str, *, timeout: float = 60.0, stage_id: str = "",
    ) -> str:
        return self.model_run(role, prompt)

    def model_run(self, role: OrchestrationRole, prompt: str) -> str:
        self.calls.append(role)
        self.prompts.append((role, prompt))
        if role == "player_game":
            if self.fail_player_game:
                raise RuntimeError("player game control unavailable")
            return (self.player_game_decision or self.decision).model_dump_json()
        if role == "narratron_game":
            if self.fail_narratron_game:
                raise RuntimeError("narratron game control unavailable")
            if self.narratron_game_decision is not None:
                return self.narratron_game_decision.model_dump_json()
            return self.decision.model_copy(update={"narration_request": None}).model_dump_json()
        if role == "recorder":
            if self.fail_recording:
                raise RuntimeError("recording unavailable")
            return RecorderDecision(
                updates=[NotePatch(topic=k, text=v) for k, v in self.decision.factual_updates.items()],
                reference_updates=list(self.decision.reference_updates),
            ).model_dump_json()
        if role == "planner":
            if self.fail_planning:
                raise RuntimeError("planning unavailable")
            return PlannerDecision(updates=[], scratchpad=None).model_dump_json()
        if self.fail_response:
            raise RuntimeError("narration unavailable")
        return '{"narration": "The key breaks.", "proposed_factual_changes": []}'

    def close(self) -> None:
        for tool in self.tools:
            tool.close()


def assert_foreground_calls(harness: TurnHarness, expected: list[str]) -> None:
    """Background planner calls may interleave with any foreground stage."""
    assert [role for role in harness.calls if role != "planner"] == expected


@pytest.fixture
def harness(tmp_path: Path) -> Iterator[TurnHarness]:
    harness = TurnHarness(tmp_path)

    def run(session: StorySession, role: OrchestrationRole, prompt: str, *, timeout: float = 60.0, stage_id: str = "") -> str:
        return harness.model_run(role, prompt)

    with patch_models(harness, run):
        yield harness
        harness.close()


def test_communicated_turn_records_and_plans_without_request(harness: TurnHarness) -> None:
    tool = harness.new_tool()
    result = tool.resolve_action("Turn the key", drain=True)
    assert result["narration"] == "The key breaks."
    assert_foreground_calls(harness, ["responder", "recorder"])
    assert tool.notepad.snapshot().notes["Inventory"] == "Broken key"
    assert tool.turn_journal.turns()[0].completed
    assert tool.turn_journal.turns()[0].entry_role == "responder"
    assert tool.recording_journal.pending() == []


def test_required_input_releases_story_result_and_canvas_work_without_new_player_input(harness: TurnHarness) -> None:
    harness.theater.config.return_value.update({
        "story_planning": {"adventure_mode": True, "require_user_input": True, "input_cycle_duration": 0},
        "visuals": {"model": "hybrid-flux-gemini", "cycle_length": 0},
    })
    tool = harness.new_tool()
    canvas = tool.canvas_manager
    canvas.visual = VisualState(harness.theater)
    references = tool.reference_manager
    references.available_character_images.return_value = {}
    references.available_scene_images.return_value = {}
    references.image_provider = None
    references.resolve_provider_references.return_value = ([], None)
    references.reconcile_prompt_references.return_value = ("A broken key", {})
    image_tools = ImageTools(harness.theater, canvas, adventure_mode=True, reference_manager=references)
    runner = MagicMock()
    runner.agent.tools = [
        SimpleNamespace(name="process_user_action", func=tool.process_user_action),
        SimpleNamespace(name="create_image", func=image_tools.create_image),
    ]
    session = LiveAgentSession(
        "turns", runner, MagicMock(), canvas_state_manager=canvas,
        config={"live_agent": {"live_tool_budget": 1}},
    )
    raster = BytesIO()
    Image.new("RGB", (8, 8), "blue").save(raster, format="PNG")

    async def run() -> None:
        session._event_loop = asyncio.get_running_loop()
        queue = session.live_request_queue
        assert "error" in tool.process_user_action("Turn the key")
        assert session.send_user_content(types.Content(parts=[types.Part(text="Turn the key")]))
        await queue.get()
        queue.record_model_tool_calls()
        assert tool.process_user_action("Turn the key")["status"] == "processing"
        assert await asyncio.to_thread(tool.wait_for_pending_events, 5)
        result = await asyncio.wait_for(queue.get(), timeout=1)
        assert "[Story Planner Result]" in result.content.parts[0].text
        assert "The key breaks." in result.content.parts[0].text
        assert canvas.story.narration == "The key breaks."
        assert session.story_plans_count == 1
        assert image_tools.is_story_plan_completed
        assert not tool.response_module.is_user_input_detected
        assert "error" in tool.process_user_action("Invent another action")
        assert "started in background" in image_tools.create_image("A broken key", image_name="broken_key")
        await asyncio.to_thread(image_tools.join_generation)
        assert canvas.visual.shown_image_path is not None
        assert Path(canvas.visual.shown_image_path).is_file()
        assert not image_tools.is_story_plan_completed
        assert not tool.is_action_in_flight
        assert not image_tools.is_in_flight("image_cycle")
        session.send_user_content(types.Content(parts=[types.Part(text="Look around")]))
        assert tool.process_user_action("Look around")["status"] == "processing"
        assert await asyncio.to_thread(tool.wait_for_pending_events, 5)
        assert session.story_plans_count == 2
        assert len(tool.turn_journal.turns()) == 2

    with patch("tools.image.image_tool.get_image_provider") as provider:
        provider.return_value.generate.return_value = ImageGenerationResult(
            image_bytes=raster.getvalue(), mime_type="image/png", provider="test", model="test",
        )
        try:
            asyncio.run(run())
        finally:
            image_tools.join_generation()
            canvas.visual.stop_cycle()


def test_zero_planning_budget_preserves_foreground_processing(harness: TurnHarness) -> None:
    harness.theater.config.return_value["story_planning"]["deep_planning"] = {"token_budget_per_event": 0}
    tool = harness.new_tool()
    assert tool.resolve_action("Turn the key", drain=True)["narration"] == "The key breaks."
    tool.retry_pending_turns()
    assert tool.wait_for_pending_events(5)
    assert tool.wait_for_deep_planning(0)
    assert harness.calls == ["responder", "recorder"]
    assert tool.turn_journal.turns()[0].completed
    assert tool.notepad.snapshot().notes["Inventory"] == "Broken key"


def test_zero_planning_budget_skips_pending_work_on_restart(harness: TurnHarness) -> None:
    harness.fail_planning = True
    tool = harness.new_tool()
    tool.resolve_action("Turn the key")
    assert tool.cycle.wait(5)
    assert not tool.wait_for_deep_planning(5)
    tool.close()
    harness.calls.clear()
    harness.fail_planning = False
    harness.theater.config.return_value["story_planning"]["deep_planning"] = {"token_budget_per_event": 0}
    disabled = harness.new_tool()
    disabled.retry_pending_turns()
    assert disabled.wait_for_pending_events(5)
    assert harness.calls == []
    disabled.close()
    harness.theater.config.return_value["story_planning"]["deep_planning"] = {"token_budget_per_event": 10}
    resumed = harness.new_tool()
    assert resumed.wait_for_pending_events(5)
    assert harness.calls == ["planner"]


def test_completion_history_includes_dropped_recording_without_duplicate_output(harness: TurnHarness) -> None:
    tool = harness.new_tool()
    harness.fail_recording = True
    assert "error" not in tool.resolve_action("Turn the key", drain=True)
    assert harness.calls.count("recorder") == 2
    events = tool.recording_journal.recent_history()
    assert [event.kind for event in events] == ["player_action", "story_output"]
    assert events[0].payload == {"action": "Turn the key"}
    assert events[1].payload["narration"] == "The key breaks."
    assert events[1].source_event_ids == (events[0].event_id,)
    assert events[0].source_event_ids == (events[1].event_id,)
    tool.retry_pending_turns()
    assert tool.wait_for_pending_events(5)
    assert tool.recording_journal.recent_history() == events
    assert harness.calls.count("responder") == 1


def test_completion_write_failure_reuses_recorded_result_on_retry(harness: TurnHarness) -> None:
    tool = harness.new_tool()
    with patch.object(tool.recording_journal, "complete_history", side_effect=OSError("journal offline")):
        assert "error" in tool.resolve_action("Turn the key")
    assert tool.recording_journal.recent_history() == []
    assert tool.recording_journal.pending() == []
    tool.retry_pending_turns()
    assert tool.wait_for_pending_events(5)
    assert [event.kind for event in tool.recording_journal.recent_history()] == ["player_action", "story_output"]
    assert_foreground_calls(harness, ["responder", "recorder"])


def test_completion_context_window_survives_restart(harness: TurnHarness) -> None:
    harness.theater.config.return_value["story_planning"]["history_event_limit"] = 2
    tool = harness.new_tool()
    tool.resolve_action("OLDER_PLAYER_ACTION", drain=True)
    tool.resolve_action("LATEST_PLAYER_ACTION", drain=True)
    events = tool.recording_journal.recent_history(2)
    assert len(events) == 2
    tool.close()
    harness.tools.remove(tool)
    restarted = harness.new_tool()
    assert restarted.wait_for_pending_events(5)
    context = restarted.story_session.history_context
    assert context is not None
    for role in ("responder", "recorder", "planner"):
        prompt = context(role)
        assert "OLDER_PLAYER_ACTION" not in prompt
        assert "LATEST_PLAYER_ACTION" in prompt
    assert restarted.recording_journal.recent_history(2) == events


def test_game_completion_is_retained_when_narration_fails(harness: TurnHarness) -> None:
    harness.decision = GameControlDecision(
        narration_request=NarrationRequest(user_action="A trade completed", brief="The merchant hands over the key."),
        reason="A consequential trade.",
    )
    harness.fail_response = True
    tool = harness.new_tool()
    tool._handle_player_game_action(GameAction(name="trade", arguments={}, revision=0), {"revision": 1})
    assert not tool.wait_for_pending_events(5)
    assert tool.turn_journal.turns()[0].player_game_completed
    assert tool.recording_journal.game_control_decision("game:0:recording", stage="player_game") is not None
    assert tool.recording_journal.recent_history() == []
    harness.fail_response = False
    tool.retry_pending_turns()
    assert tool.wait_for_pending_events(5)
    assert harness.calls.count("player_game") == 1
    assert [event.kind for event in tool.recording_journal.recent_history()] == ["game_action", "story_output"]


def test_existing_save_seeds_completed_history_and_finishes_dropped_recording(
    harness: TurnHarness,
) -> None:
    journal = StoryTurnJournal(harness.theater.output_dir() / "story.sqlite")
    try:
        journal.accept(StoryTurn(
            turn_id="legacy-completed", ingress="communicated_action", action="RESOLVED_ACTION",
            response={"narration": "RECORDED_OUTPUT"}, recorder_completed=True, delivered=True,
        ))
        journal.accept(StoryTurn(
            turn_id="legacy-pending", ingress="communicated_action", action="PENDING_ACTION",
            response={"narration": "UNRECORDED_OUTPUT"},
        ))
    finally:
        journal.close()
    harness.fail_recording = True
    tool = harness.new_tool()
    assert tool.wait_for_pending_events(5)
    events = tool.recording_journal.recent_history()
    assert [event.kind for event in events] == ["player_action", "story_output"] * 2
    context = tool.recording_journal.prompt_context("recorder", 20, 10)
    assert "RESOLVED_ACTION" in context
    assert "RECORDED_OUTPUT" in context
    assert "PENDING_ACTION" in context
    assert "UNRECORDED_OUTPUT" in context


def test_planner_backlog_uses_latest_bounded_updates(harness: TurnHarness) -> None:
    harness.theater.config.return_value["story_planning"]["history_event_limit"] = 2
    harness.fail_planning = True
    tool = harness.new_tool()
    for action in ("OLDEST_ACTION", "MIDDLE_ACTION", "NEWEST_ACTION"):
        tool.resolve_action(action)
        assert tool.cycle.wait(5)
        assert not tool.wait_for_deep_planning(5)
    contexts: list[dict[str, JsonValue]] = []

    def plan(handoff: dict[str, JsonValue], source: NoteSnapshot, *, scratchpad: str = "", should_interrupt: Callable[[], bool] | None = None) -> dict[str, str]:
        contexts.append(handoff)
        return {"Ambush": "Plan from the newest established outcome"}

    with patch.object(tool.planning_module, "plan_story_updates", side_effect=plan):
        tool.retry_pending_turns()
        assert tool.wait_for_pending_events(5)
    assert len(contexts) == 1
    updates = json.dumps(contexts[0]["story_updates"])
    assert "recorded_outcome" in updates
    assert "NEWEST_ACTION" in updates
    assert "OLDEST_ACTION" not in updates
    assert tool.notepad.snapshot().notes["Ambush"] == "Plan from the newest established outcome"
    assert "NEWEST_ACTION" in tool.recording_journal.prompt_context("planner", 2, 1)


def test_foreground_lore_tools_append_shared_reads_without_planner_reads_or_private_leaks(
    harness: TurnHarness,
) -> None:
    documents = {
        "rules.txt": "SHARED_RULES",
        "items.txt": "SHARED_ITEMS",
        "RESPONDER.md": "PRIVATE_RESPONDER",
        "RECORDER.md": "PRIVATE_RECORDER",
        "GAME.md": "PRIVATE_GAME",
        "PLANNER.md": "PRIVATE_PLANNER",
        "research.txt": "PLANNER_ONLY_RESEARCH",
    }

    def read_document(document: str) -> str:
        return documents[document]

    harness.theater.lore_documents.return_value = list(documents)
    harness.theater.read_lore_document.side_effect = read_document
    tool = harness.new_tool()
    assert "SHARED_RULES" in tool.response_module.read_lore("rules.txt")
    assert "SHARED_ITEMS" in tool.recorder_module.read_lore("items.txt")
    assert "PRIVATE_RESPONDER" in tool.response_module.read_lore("RESPONDER.md")
    assert "PRIVATE_RECORDER" in tool.recorder_module.read_lore("RECORDER.md")
    assert "PRIVATE_GAME" in tool.player_game_module.read_lore("GAME.md")
    context = tool.story_session.history_context
    assert context is not None
    for role in ("responder", "game", "recorder", "planner"):
        prompt = context(role)
        assert prompt.index("SHARED_RULES") < prompt.index("SHARED_ITEMS")
        assert prompt.count('"source": "lore_read"') == (2 if role == "planner" else 3)
        if role != "responder":
            assert "PRIVATE_RESPONDER" not in prompt
        if role != "recorder":
            assert "PRIVATE_RECORDER" not in prompt
        if role != "game":
            assert "PRIVATE_GAME" not in prompt
    for game_role in ("player_game", "narratron_game"):
        game_prompt = tool.recording_journal.prompt_context(game_role, 20, 10)
        assert game_prompt.index("SHARED_RULES") < game_prompt.index("SHARED_ITEMS")
        assert "PRIVATE_GAME" in game_prompt
        assert "PRIVATE_RESPONDER" not in game_prompt
        assert "PRIVATE_RECORDER" not in game_prompt
    before = context("planner")
    assert "PLANNER_ONLY_RESEARCH" in tool.planning_module.deep_read_lore("research.txt")
    assert context("planner") == before
    tool.response_module.read_lore("")
    assert context("planner") == before
    tool.resolve_action("Turn the key", drain=True)
    prompt = context("planner")
    assert prompt.index("SHARED_ITEMS") < prompt.index('"kind": "player_action"') < prompt.index('"kind": "story_output"')


@pytest.mark.parametrize(("limit", "chunk"), [(20, 10), (6, 3), (0, 1)])
def test_history_chunk_defaults_follow_event_limit(harness: TurnHarness, limit: int, chunk: int) -> None:
    harness.theater.config.return_value["story_planning"].update({
        "history_event_limit": limit, "history_chunk_size": None,
    })
    tool = harness.new_tool()
    assert tool.history_chunk_size == chunk


@pytest.mark.parametrize("with_contract", [False, True])
def test_unstructured_adventure_stages_freeform_notes_and_recovers_after_restart(
    harness: TurnHarness, with_contract: bool,
) -> None:
    harness.theater.config.return_value["story_planning"]["enforce_structured"] = False
    if not with_contract:
        harness.theater.read_planning_schema.return_value = None
    harness.decision = GameControlDecision()
    tool = harness.new_tool()
    assert "Freeform sticky creation is enabled" in tool.recorder_module._build_recorder_instruction()
    planner_instruction = tool.planning_module._build_instruction()
    assert "Freeform sticky creation is enabled" in planner_instruction
    assert "only durable planning vocabulary" not in planner_instruction

    def run(session: StorySession, role: OrchestrationRole, prompt: str, *, timeout: float = 60.0, stage_id: str = "") -> str:
        if role == "recorder":
            harness.decision = GameControlDecision(factual_updates={"Discovery": "Found a key"})
            assert "Discovery" not in tool.notepad.snapshot().notes
        elif role == "planner":
            assert "Possibility" not in tool.notepad.snapshot().notes
            harness.calls.append(role)
            harness.prompts.append((role, prompt))
            return PlannerDecision(updates=[NotePatch(topic="Possibility", text="A guard may investigate")]).model_dump_json()
        return harness.model_run(role, prompt)

    with patch_models(harness, run):
        assert "error" not in tool.resolve_action("Inspect the courtyard", drain=True)
    assert_foreground_calls(harness, ["responder", "recorder"])
    assert tool.notepad.snapshot().notes["Discovery"] == "Found a key"
    assert tool.notepad.snapshot().notes["Possibility"] == "A guard may investigate"
    snapshot = tool.notepad.snapshot()
    tool.close()
    harness.tools.remove(tool)
    restarted = harness.new_tool()
    assert restarted.wait_for_pending_events(5)
    assert restarted.notepad.snapshot() == snapshot


@pytest.mark.parametrize("request_narration", [False, True])
def test_response_recording_can_prepare_game_offer_awaiting_player_consent(
    harness: TurnHarness, tmp_path: Path, request_narration: bool,
) -> None:
    if request_narration:
        harness.decision = harness.decision.model_copy(update={
            "narration_request": NarrationRequest(user_action="Narrate the offer", brief="The offer is ready."),
        })
    tool = harness.new_tool()
    game = make_game(tmp_path / "story-offer", exchange_definition())
    tool.canvas_manager.game = game
    tool.player_game_module.game_state = game
    tool.narratron_game_module.game_state = game
    tool.planning_module.game_state = game

    def model(session: StorySession, role: OrchestrationRole, prompt: str, *, timeout: float = 60.0, stage_id: str = "") -> str:
        if role == "narratron_game":
            assert "# Narratron Game Work (post_response)" in prompt
            for name, arguments in (("narratron_place", '{"item":"green"}'), ("narratron_finalize", "{}")):
                receipt = tool.narratron_game_module.take_game_action(name, arguments, game.revision)
                assert not receipt.startswith("Error:"), receipt
        return harness.model_run(role, prompt)

    with patch_models(harness, model):
        result = tool.resolve_action("Show me your offer", drain=True)
        assert "error" not in result
        assert_foreground_calls(harness, ["responder", "narratron_game", "recorder"])
        assert game.revision == 2
        assert game.state["narratron_offer"] == ["green"]
        assert game.state["narratron_done"] is True
        assert game.state["player_done"] is False
        assert game.state["trades"] == 0
        assert game.state["player_inventory"] == ["red", "blue"]
        turn = tool.turn_journal.turns()[0]
        assert turn.completed
        event = tool._recording_event(turn)
        decision = tool.recording_journal.game_control_decision(event.event_id, stage="narratron_game")
        assert decision is not None
        assert decision.narration_request is None
        assert tool.notepad.snapshot().notes["Inventory"] == "Broken key"
        receipts = tool.recording_journal.narratron_receipts(event.event_id)
        assert len(receipts) == 2
        completed_receipts = [
            entry for entry in tool.recording_journal.recent_history()
            if entry.kind == "game_action" and entry.payload.get("actor") == "narratron"
        ]
        assert [entry.event_id for entry in completed_receipts] == [receipt.event_id for receipt in receipts]
        assert all(tool.recording_journal.recorded_revision(receipt.event_id) is not None for receipt in receipts)
        assert tool.recording_journal.is_game_control_completed(event.event_id)
        assert tool.recording_journal.pending() == []
        tool.recorder_module.record(event)
        assert game.revision == 2
        assert_foreground_calls(harness, ["responder", "narratron_game", "recorder"])
        assert "Error:" in tool.narratron_game_module.take_game_action("narratron_finalize", "{}", game.revision)


@pytest.mark.parametrize("attempt", ["prerequisite", "arguments", "actor"])
def test_response_recording_preserves_game_validation(
    harness: TurnHarness, tmp_path: Path, attempt: str,
) -> None:
    tool = harness.new_tool()
    definition = exchange_definition()
    definition.transitions["narratron_finalize"].guard = "state.player_done && state.player_offer.size() > 0"
    game = make_game(tmp_path / "story-prerequisite", definition)
    game.act(GameAction(name="player_place", arguments={"item": "red"}, revision=0))
    tool.canvas_manager.game = game
    tool.player_game_module.game_state = game
    tool.narratron_game_module.game_state = game
    tool.planning_module.game_state = game
    before = game.serialize()
    errors: list[str] = []
    actions = {
        "prerequisite": ("narratron_finalize", "{}"),
        "arguments": ("narratron_place", '{"item":42}'),
        "actor": ("player_finalize", "{}"),
    }

    def model(session: StorySession, role: OrchestrationRole, prompt: str, *, timeout: float = 60.0, stage_id: str = "") -> str:
        if role == "narratron_game":
            name, arguments = actions[attempt]
            errors.append(tool.narratron_game_module.take_game_action(name, arguments, game.revision))
        return harness.model_run(role, prompt)

    with patch_models(harness, model):
        result = tool.resolve_action("Accept my offer", drain=True)
    assert "error" not in result
    assert len(errors) == 1 and errors[0].startswith("Error:")
    assert "active game stage" not in errors[0]
    assert game.serialize() == before
    assert tool.recording_journal.pending() == []


@pytest.mark.parametrize("boundary", ["receipt_projection", "completion"])
def test_response_recording_retries_receipt_completion_without_repeating_models(
    harness: TurnHarness, tmp_path: Path, boundary: str,
) -> None:
    tool = harness.new_tool()
    game = make_game(tmp_path / "story-recovery", exchange_definition())
    tool.canvas_manager.game = game
    tool.player_game_module.game_state = game
    tool.narratron_game_module.game_state = game
    tool.planning_module.game_state = game

    def fail_receipt_commit(event_id: str, snapshot: NoteSnapshot) -> None:
        raise OSError("receipt projection unavailable")

    def model(session: StorySession, role: OrchestrationRole, prompt: str, *, timeout: float = 60.0, stage_id: str = "") -> str:
        if role == "narratron_game":
            receipt = tool.narratron_game_module.take_game_action("narratron_place", '{"item":"green"}', game.revision)
            assert not receipt.startswith("Error:"), receipt
        return harness.model_run(role, prompt)

    failure = (
        patch.object(tool.recording_journal, "commit", side_effect=fail_receipt_commit)
        if boundary == "receipt_projection"
        else patch.object(tool.recording_journal, "complete_game_control", side_effect=OSError("completion unavailable"))
    )
    with patch_models(harness, model):
        with failure:
            assert "error" in tool.resolve_action("Show me your offer")
        assert game.revision == 1
        assert_foreground_calls(harness, ["responder", "narratron_game", "recorder"])
        tool.retry_pending_turns()
        assert tool.wait_for_pending_events(5)
    assert game.revision == 1
    assert_foreground_calls(harness, ["responder", "narratron_game", "recorder"])
    turn = tool.turn_journal.turns()[0]
    assert turn.completed
    assert tool.recording_journal.is_game_control_completed(tool._recording_event(turn).event_id)
    assert tool.recording_journal.pending() == []


def test_recording_narratron_receipt_cannot_submit_more_actions(
    harness: TurnHarness, tmp_path: Path,
) -> None:
    tool = harness.new_tool()
    game = make_game(tmp_path / "receipt-only", exchange_definition())
    tool.narratron_game_module.game_state = game
    errors: list[str] = []

    def model(session: StorySession, role: OrchestrationRole, prompt: str, *, timeout: float = 60.0, stage_id: str = "") -> str:
        if role == "recorder":
            errors.append(tool.narratron_game_module.take_game_action("narratron_place", '{"item":"green"}', game.revision))
        return harness.model_run(role, prompt)

    event = RecordingEvent(
        event_id="receipt-only", action_id="story-turn", source_event_ids=("story-response",),
        kind="committed_game_action", source_revision=0, payload={"actor": "narratron"},
    )
    with patch_models(harness, model):
        tool.recorder_module.record(event)
    assert len(errors) == 1 and "active" in errors[0] and "game stage" in errors[0]
    assert game.revision == 0
    assert_foreground_calls(harness, ["recorder"])
    assert tool.recording_journal.pending() == []


def test_game_turn_skip_is_explicit_and_planning_runs_in_background(harness: TurnHarness) -> None:
    tool = harness.new_tool()
    action = GameAction(name="move", arguments={}, revision=0)
    receipt = {"revision": 1, "state": {"secret": "raw game secret"}}
    tool._handle_player_game_action(action, receipt)
    assert tool.wait_for_pending_events(5)
    assert_foreground_calls(harness, ["player_game", "recorder"])
    turn = tool.turn_journal.turns()[0]
    assert turn.entry_role == "game"
    assert turn.responder_skipped
    assert turn.narration_reason
    assert turn.completed
    tool._handle_player_game_action(action, receipt)
    assert tool.wait_for_pending_events(5)
    assert_foreground_calls(harness, ["player_game", "recorder"])


@pytest.mark.parametrize("recovery", ["retry", "next_game_action"])
def test_dropped_skipped_game_recording_stays_complete(
    harness: TurnHarness, recovery: str,
) -> None:
    harness.fail_recording = True
    tool = harness.new_tool()
    tool._handle_player_game_action(GameAction(name="move", arguments={}, revision=0), {"revision": 1})
    assert tool.wait_for_pending_events(5)
    first = tool.turn_journal.turns()[0]
    assert first.player_game_completed and first.narratron_game_completed and first.responder_skipped and first.recorder_completed
    assert harness.calls.count("recorder") == 2

    harness.fail_recording = False
    if recovery == "retry":
        tool.retry_pending_turns()
    else:
        tool._handle_player_game_action(GameAction(name="move", arguments={}, revision=1), {"revision": 2})
    assert tool.wait_for_pending_events(5)
    assert all(turn.completed for turn in tool.turn_journal.turns())
    assert harness.calls.count("player_game") == len(tool.turn_journal.turns())


def test_significant_game_turn_narrates_brief_without_recording_again(harness: TurnHarness) -> None:
    harness.decision = GameControlDecision(
        narration_request=NarrationRequest(user_action="A trade completed", brief="The merchant hands over the key."),
        reason="A consequential trade.",
    )
    tool = harness.new_tool()
    tool._handle_player_game_action(GameAction(name="trade", arguments={}, revision=0), {
        "revision": 1, "state": {"raw_game_secret": 42}, "instructions": "private mechanics",
    })
    assert tool.wait_for_pending_events(5)
    assert_foreground_calls(harness, ["player_game", "responder", "recorder"])
    responder_prompt = next(prompt for role, prompt in harness.prompts if role == "responder")
    assert "The merchant hands over the key" in responder_prompt
    assert "raw_game_secret" not in responder_prompt
    assert "private mechanics" not in responder_prompt


def test_game_action_scene_reaction_allows_proposed_fact_changes_without_text_or_voice_input(
    harness: TurnHarness,
) -> None:
    harness.theater.config.return_value["story_planning"]["require_user_input"] = True
    harness.decision = GameControlDecision(
        factual_updates={"Inventory": "Key and crown"},
        narration_request=NarrationRequest(user_action="A trade completed", brief="The merchant hands over the key."),
    )
    tool = harness.new_tool()
    assert not tool.response_module.is_user_input_detected
    delivered = MagicMock()
    tool.on_scene_reaction = delivered

    def model(session: StorySession, role: OrchestrationRole, prompt: str, *, timeout: float = 60.0, stage_id: str = "") -> str:
        response = harness.model_run(role, prompt)
        if role == "responder":
            return json.dumps({
                "narration": "The merchant also gives you a crown.",
                "proposed_factual_changes": [{
                    "topic": "Inventory", "info": "Key and crown", "evidence": "A new gift.",
                }],
            })
        return response

    with patch_models(harness, model):
        tool._handle_player_game_action(GameAction(name="trade", arguments={}, revision=0), {"revision": 1})
        assert tool.wait_for_pending_events(5)
    delivered.assert_called_once()
    reaction = delivered.call_args.args[0]
    assert reaction["narration"] == "The merchant also gives you a crown."
    assert reaction["proposed_factual_changes"] == [{
        "topic": "Inventory", "info": "Key and crown", "evidence": "A new gift.",
    }]
    assert tool.canvas_manager.story.narration == "The merchant also gives you a crown."
    assert tool.notepad.snapshot().notes["Inventory"] == "Key and crown"
    assert_foreground_calls(harness, ["player_game", "responder", "recorder"])
    recorder_prompt = next(prompt for role, prompt in harness.prompts if role == "recorder")
    assert "# Associated Story Response" in recorder_prompt
    assert "Key and crown" in recorder_prompt
    assert tool.turn_journal.turns()[0].completed

    # Subsequent game actions are not blocked and still require no text/voice input.
    tool._handle_player_game_action(GameAction(name="move", arguments={}, revision=1), {"revision": 2})
    assert tool.wait_for_pending_events(5)
    assert len(tool.turn_journal.turns()) == 2
    assert all(turn.completed for turn in tool.turn_journal.turns())


def test_game_action_recording_keeps_stable_source_revision_when_notepad_advances(
    harness: TurnHarness,
) -> None:
    harness.decision = GameControlDecision(
        factual_updates={"Inventory": "Updated key"},
        narration_request=NarrationRequest(user_action="A trade completed", brief="The merchant hands over the key."),
    )
    tool = harness.new_tool()

    def model(session: StorySession, role: OrchestrationRole, prompt: str, *, timeout: float = 60.0, stage_id: str = "") -> str:
        response = harness.model_run(role, prompt)
        if role == "player_game":
            # Simulate background planner advancing notepad.revision between PlayerGameModule and responder.
            tool.notepad.publish_role_updates("planner", {"Ambush": "Shifted"}, source=tool.notepad.snapshot())
        return response

    with patch_models(harness, model):
        tool._handle_player_game_action(GameAction(name="trade", arguments={}, revision=0), {"revision": 1})
        assert tool.wait_for_pending_events(5)
    turn = tool.turn_journal.turns()[0]
    assert turn.completed
    assert turn.response is not None
    assert turn.response["notepad_revision_used"] > turn.source_revision
    assert tool.notepad.snapshot().notes["Inventory"] == "Updated key"
    assert tool.notepad.snapshot().notes["Ambush"] == "Shifted"


@pytest.mark.parametrize("restart", [False, True])
def test_game_entry_repeated_rejections_stay_pending_without_live_agent_error(
    harness: TurnHarness, caplog: pytest.LogCaptureFixture, restart: bool,
) -> None:
    harness.decision = GameControlDecision(
        narration_request=NarrationRequest(user_action="A trade completed", brief="The merchant hands over the key."),
    )
    tool = harness.new_tool()
    delivered = MagicMock()
    tool.on_scene_reaction = delivered

    def model(session: StorySession, role: OrchestrationRole, prompt: str, *, timeout: float = 60.0, stage_id: str = "") -> str:
        response = harness.model_run(role, prompt)
        if role == "responder":
            return json.dumps({
                "narration": "The merchant also gives you a crown.",
                "dice_used": True,
            })
        return response

    with patch_models(harness, model), patch.object(tool, "record_tool_failure") as failure:
        tool._handle_player_game_action(GameAction(name="trade", arguments={}, revision=0), {"revision": 1})
        assert not tool.wait_for_pending_events(5)
        failure.assert_not_called()
    delivered.assert_not_called()
    assert_foreground_calls(harness, ["player_game", "responder"])
    turn = tool.turn_journal.turns()[0]
    assert not tool.is_action_in_flight
    assert turn.player_game_completed
    assert not turn.recorder_completed
    assert turn.response is None
    assert not turn.foreground_ready
    assert not turn.planner_completed
    assert "awaits corrected game-entry narration" in caplog.text
    assert not tool.response_module._game_entry

    if restart:
        tool.close()
        harness.tools.remove(tool)
        tool = harness.new_tool()
    else:
        tool.retry_pending_turns()
    assert tool.wait_for_pending_events(5)
    assert_foreground_calls(harness, ["player_game", "responder", "responder", "recorder"])
    assert tool.turn_journal.turns()[0].completed


def test_failed_recording_never_blocks_dependent_action(harness: TurnHarness) -> None:
    harness.fail_recording = True
    tool = harness.new_tool()
    assert "error" not in tool.resolve_action("Turn the key", drain=True)
    assert "error" not in tool.resolve_action("Use the broken key", drain=True)
    assert tool.notepad.snapshot().notes["Inventory"] == "Key"
    harness.fail_recording = False
    tool.retry_pending_turns()
    assert tool.wait_for_pending_events(5)
    assert harness.calls.count("responder") == 2
    assert harness.calls.count("recorder") == 4
    assert harness.calls.count("planner") >= 1


def test_planner_failure_does_not_undo_recording_or_repeat_foreground(harness: TurnHarness) -> None:
    harness.fail_planning = True
    tool = harness.new_tool()
    tool.resolve_action("Turn the key")
    assert not tool.wait_for_pending_events(5)
    assert tool.turn_journal.turns()[0].foreground_ready
    assert tool.notepad.snapshot().notes["Inventory"] == "Broken key"
    harness.fail_planning = False
    tool.retry_pending_turns()
    assert tool.wait_for_pending_events(5)
    assert harness.calls.count("responder") == 1
    assert harness.calls.count("recorder") == 1


def test_restart_resumes_skipped_game_planning_without_narration(harness: TurnHarness) -> None:
    harness.fail_planning = True
    first = harness.new_tool()
    first._handle_player_game_action(GameAction(name="move", arguments={}, revision=0), {"revision": 1})
    assert not first.wait_for_pending_events(5)
    first.close()
    harness.tools.remove(first)
    harness.calls.clear()
    harness.decision = GameControlDecision(narration_request=NarrationRequest(user_action="Changed decision", brief="Do not use."))
    harness.fail_planning = False
    restarted = harness.new_tool()
    assert restarted.wait_for_pending_events(5)
    assert_foreground_calls(harness, [])
    assert restarted.turn_journal.turns()[0].responder_skipped


def test_public_tool_uses_production_scheduler(harness: TurnHarness) -> None:
    tool = harness.new_tool()
    result = tool.process_user_action("Turn the key")
    assert type(result) is dict
    assert result["status"] == "processing"
    assert tool.wait_for_pending_events(5)
    assert_foreground_calls(harness, ["responder", "recorder"])


def test_story_turn_publishes_processing_activity_until_foreground_work_completes(
    harness: TurnHarness,
) -> None:
    tool = harness.new_tool()
    started, release = Event(), Event()
    resolve = tool.response_module._resolve_user_action

    def block_resolver(
        action: str,
        nudge: str = "",
        *,
        publish: bool = True,
        game_entry: bool = False,
        stage_id: str = "",
        game_brief: str = "",
    ) -> dict[str, JsonValue]:
        started.set()
        assert release.wait(5)
        return resolve(
            action,
            nudge=nudge,
            publish=publish,
            game_entry=game_entry,
            stage_id=stage_id,
            game_brief=game_brief,
        )

    tool.response_module._resolve_user_action = block_resolver
    result = tool.process_user_action("Turn the key")

    assert type(result) is dict
    assert started.wait(5)
    tool.canvas_manager.tool_response.set_activity.assert_called_once_with(
        "user_action", active=True,
    )

    release.set()
    assert tool.wait_for_pending_events(5)
    assert tool.canvas_manager.tool_response.set_activity.call_args_list == [
        (("user_action",), {"active": True}),
        (("user_action",), {"active": False}),
    ]


def test_callbacks_and_sticky_publication_cannot_open_turns(harness: TurnHarness) -> None:
    tool = harness.new_tool()
    tool.resolve_action("Turn the key", drain=True)
    calls = list(harness.calls)
    tool._handle_scene_reaction({"narration": "Already completed."})
    source = tool.notepad.snapshot()
    tool.notepad.publish_role_updates("planner", {"Ambush": "If discovered, investigate."}, source=source)
    assert harness.calls == calls
    assert len(tool.turn_journal.turns()) == 1


def test_next_action_waits_for_recording_commit(harness: TurnHarness) -> None:
    tool = harness.new_tool()
    started, release = Event(), Event()
    reconcile = tool.recorder_module._reconcile

    def record(event: RecordingEvent, source: NoteSnapshot) -> dict[str, str]:
        started.set()
        assert release.wait(5)
        return reconcile(event, source)

    tool.recorder_module._reconcile = record
    first = tool.process_user_action("Turn the key")
    assert type(first) is dict
    assert started.wait(5)
    tool.process_user_action("Use the broken key")
    assert_foreground_calls(harness, ["responder"])
    release.set()
    assert tool.wait_for_pending_events(5)


def test_models_have_only_their_authorized_mutation_tools(harness: TurnHarness) -> None:
    tool = harness.new_tool()
    planner = tool.planning_module.providers
    recorder = tool.recorder_module.providers
    assert recorder is not None and recorder.text is tool.text_response_provider
    assert planner.text is tool.text_response_provider
    assert planner.decisions is tool.decision_provider
    assert tool.planning_module.story_session is None
    assert tool.response_module.text_response_provider is tool.text_response_provider
    assert tool.player_game_module.text_response_provider is tool.text_response_provider
    assert tool.narratron_game_module.text_response_provider is tool.text_response_provider
    with pytest.raises(ValueError, match="cannot write"):
        tool.notepad.validate_role_update("planner", "Inventory", "Stolen")
    with pytest.raises(ValueError, match="cannot write"):
        tool.notepad.validate_role_update("recorder", "Ambush", "Happened")


def test_restart_resumes_pending_narration_without_another_recorder(harness: TurnHarness) -> None:
    harness.decision = GameControlDecision(
        narration_request=NarrationRequest(user_action="A trade completed", brief="The merchant hands over the key."),
        reason="A consequential trade.",
    )
    harness.fail_response = True
    first = harness.new_tool()
    first._handle_player_game_action(GameAction(name="move", arguments={}, revision=0), {"revision": 1})
    assert not first.wait_for_pending_events(5)
    assert_foreground_calls(harness, ["player_game", "responder"])
    first.close()
    harness.tools.remove(first)
    harness.calls.clear()
    harness.fail_response = False
    restarted = harness.new_tool()
    assert restarted.wait_for_pending_events(5)
    assert_foreground_calls(harness, ["responder", "recorder"])
    assert restarted.turn_journal.turns()[0].completed


def test_restart_preserves_latest_planner_checkpoint(harness: TurnHarness) -> None:
    first = harness.new_tool()
    with patch.object(first.planning_module, "plan_story_updates", return_value={"Ambush": "Investigate only if discovered."}):
        first.resolve_action("Turn the key", drain=True)
    revision = first.notepad.revision
    first.close()
    harness.tools.remove(first)
    restarted = harness.new_tool()
    assert restarted.notepad.snapshot().notes == {
        "Inventory": "Broken key", "Ambush": "Investigate only if discovered.",
    }
    assert restarted.notepad.revision >= revision


@pytest.mark.parametrize("ingress", ["game_action", "communicated_action"])
def test_failed_receipt_write_recovers_from_game_commit_without_reexecuting(
    harness: TurnHarness, tmp_path: Path, ingress: Literal["game_action", "communicated_action"],
) -> None:
    tool = harness.new_tool()
    game = make_game(tmp_path / "game-case", exchange_definition())
    tool.canvas_manager.game = game
    tool.player_game_module.game_state = game
    tool.narratron_game_module.game_state = game
    tool.planning_module.game_state = game
    player = GameAction(name="player_place", arguments={"item": "red"}, revision=0)
    game.act(player)
    attempted = False

    def model(session: StorySession, role: OrchestrationRole, prompt: str, *, timeout: float = 60.0, stage_id: str = "") -> str:
        nonlocal attempted
        if role == "narratron_game" and not attempted:
            attempted = True
            tool.narratron_game_module.take_game_action("narratron_place", '{"item":"green"}', 1)
        elif role == "narratron_game":
            assert '"narratron_place"' in prompt
            assert "Already committed Narratron receipts" in prompt
        return harness.model_run(role, prompt)

    with patch_models(harness, model):
        with patch.object(tool.recording_journal, "record_narratron_receipt", side_effect=OSError("journal offline")):
            if ingress == "game_action":
                tool._handle_player_game_action(player, game.pending_story_actions()[0][1])
            else:
                assert "error" in tool.resolve_action("Show me the green item")
            assert not tool.wait_for_pending_events(5)
            assert game.revision == 2
        tool.retry_pending_turns()
        assert tool.wait_for_pending_events(5)
    assert game.revision == 2
    assert len(tool.recording_journal.narratron_receipts(tool.turn_journal.turns()[0].turn_id + ":recording")) == 1
    assert tool.recording_journal.pending() == []
    assert tool.turn_journal.turns()[0].completed


def test_planning_does_not_hold_the_next_action_or_cycle(harness: TurnHarness) -> None:
    tool = harness.new_tool()
    started, release = Event(), Event()
    sources: list[int] = []

    def plan(handoff: dict[str, JsonValue], source: NoteSnapshot, *, scratchpad: str = "", should_interrupt: Callable[[], bool] | None = None) -> dict[str, str]:
        sources.append(source.revision)
        if len(sources) == 1:
            started.set()
            assert release.wait(5)
        return {"Ambush": f"Investigate after revision {source.revision}."}

    with patch.object(tool.planning_module, "plan_story_updates", side_effect=plan):
        tool.process_user_action("Turn the key")
        try:
            assert started.wait(5)
            harness.decision = GameControlDecision(factual_updates={"Inventory": "Second key"})
            tool.process_user_action("Find another key")
            assert tool.cycle.wait(2)
            assert_foreground_calls(harness, ["responder", "recorder"] * 2)
            assert tool.notepad.snapshot().notes["Inventory"] == "Second key"
            assert all(turn.completed for turn in tool.turn_journal.turns())
            assert not tool.is_action_in_flight
        finally:
            release.set()
        assert tool.wait_for_pending_events(5)
    assert max(sources) > sources[0]
    assert len(tool.turn_journal.turns()) == 2
    assert all(turn.completed for turn in tool.turn_journal.turns())


def test_planner_receives_input_during_gathering_and_output_during_display_dwell(harness: TurnHarness) -> None:
    harness.theater.config.return_value["story_planning"].update({
        "input_cycle_duration": 60, "output_cycle_duration": 60,
    })
    with patch("components.story.output_display_cycle.Timer"):
        tool = harness.new_tool()
        tool.resolve_action("Turn the key", drain=True)
        harness.prompts.clear()
        tool.process_user_action("Look behind the door")
        assert tool.wait_for_deep_planning(5)
        assert tool.cycle.payload()["pending"] == 1
        assert not any(role == "planner" for role, _ in harness.prompts)
        assert not any(role == "responder" for role, _ in harness.prompts)
        tool.cycle.flush()
        assert tool.cycle.wait(5)
        assert tool.output_cycle.payload()["accepted_sequence"] > tool.output_cycle.payload()["displayed_sequence"]
        assert tool.wait_for_pending_events(5)
        outputs = [prompt for role, prompt in harness.prompts if role == "planner"]
        assert len(outputs) == 1
        assert '"kind": "recorded_outcome"' in outputs[0]
        assert "Look behind the door" in outputs[0]
        assert "The key breaks." in outputs[0]


def test_next_turn_recording_wins_over_overrunning_planner(harness: TurnHarness) -> None:
    tool = harness.new_tool()
    started, release = Event(), Event()
    attempts: list[int] = []

    def plan(handoff: dict[str, JsonValue], source: NoteSnapshot, *, scratchpad: str = "", should_interrupt: Callable[[], bool] | None = None) -> dict[str, str]:
        attempts.append(source.revision)
        if len(attempts) == 1:
            started.set()
            assert release.wait(5)
            return {"Ambush": "STALE_TURN_1_PLAN"}
        return {"Ambush": "FRESH_TURN_2_PLAN"}

    with patch.object(tool.planning_module, "plan_story_updates", side_effect=plan):
        tool.resolve_action("Turn one action")
        assert started.wait(5)
        harness.decision = GameControlDecision(factual_updates={"Inventory": "Turn 2 artifact"})
        tool.resolve_action("Turn two action")
        assert tool.cycle.wait(5)
        tool._wait_for_previous_recorder(5)
        assert tool.notepad.snapshot().notes["Inventory"] == "Turn 2 artifact"
        release.set()
        assert tool.wait_for_pending_events(5)
    assert len(attempts) == 2
    assert attempts[1] > attempts[0]
    assert tool.notepad.snapshot().notes["Inventory"] == "Turn 2 artifact"
    assert tool.notepad.snapshot().notes["Ambush"] == "FRESH_TURN_2_PLAN"


def test_planner_failure_leaves_cycles_free_and_retries_durable_updates(harness: TurnHarness) -> None:
    harness.fail_planning = True
    tool = harness.new_tool()
    assert "error" not in tool.resolve_action("Turn the key")
    assert tool.cycle.wait(5)
    assert tool.turn_journal.turns()[0].completed
    assert not tool.is_action_in_flight
    assert not tool.wait_for_deep_planning(5)
    assert "error" not in tool.resolve_action("Look behind the door")
    assert tool.cycle.wait(5)
    assert not tool.wait_for_deep_planning(5)
    harness.fail_planning = False
    tool.retry_pending_turns()
    assert tool.wait_for_deep_planning(5)
    assert_foreground_calls(harness, ["responder", "recorder"] * 2)
    context = [prompt for role, prompt in harness.prompts if role == "planner"][-1]
    assert "Turn the key" in context and "Look behind the door" in context


def test_concurrent_planner_publication_does_not_hold_foreground_work(harness: TurnHarness) -> None:
    tool = harness.new_tool()
    assert tool.wait_for_deep_planning(5)
    reconcile = tool.recorder_module._reconcile

    def record(event: RecordingEvent, source: NoteSnapshot) -> dict[str, str]:
        updates = reconcile(event, source)
        tool.notepad.publish_role_updates("planner", {"Ambush": "Guard the door"}, source=tool.notepad.snapshot())
        return updates

    with patch.object(tool.recorder_module, "_reconcile", side_effect=record):
        assert "error" not in tool.resolve_action("Turn the key", drain=True)
    assert harness.calls.count("recorder") == 1
    assert tool.notepad.snapshot().notes == {"Inventory": "Broken key", "Ambush": "Guard the door"}


def test_response_can_complete_using_older_planning_guidance(harness: TurnHarness) -> None:
    tool = harness.new_tool()
    revision = tool.notepad.revision

    def respond(action: str, nudge: str = "") -> dict[str, JsonValue]:
        tool.notepad.publish_role_updates("planner", {"Ambush": "Guard the door"}, source=tool.notepad.snapshot())
        return {"narration": "The key breaks.", "proposed_factual_changes": []}

    with patch.object(tool.response_module, "_generate_response", side_effect=respond):
        response = tool.resolve_action("Turn the key", drain=True)
    assert response["notepad_revision_used"] == revision
    assert "error" not in response
    assert tool.turn_journal.turns()[0].completed
    assert tool.notepad.snapshot().notes["Ambush"] == "Guard the door"


def test_background_planner_cannot_publish_recorder_owned_notes(harness: TurnHarness) -> None:
    tool = harness.new_tool()
    with patch.object(tool.planning_module, "plan_story_updates", return_value={"Inventory": "Stolen by planner"}):
        assert "error" not in tool.resolve_action("Turn the key")
        assert tool.cycle.wait(5)
        assert not tool.wait_for_deep_planning(5)
    assert tool.turn_journal.turns()[0].completed
    assert tool.notepad.snapshot().notes == {"Inventory": "Broken key", "Ambush": "Wait"}
    tool.retry_pending_turns()
    assert tool.wait_for_pending_events(5)


def test_active_planner_assimilates_new_context_and_replenishes_budget(harness: TurnHarness) -> None:
    tool = harness.new_tool()
    started, release = Event(), Event()
    seen_handoffs: list[dict[str, JsonValue]] = []

    def plan(handoff: dict[str, JsonValue], source: NoteSnapshot, *, scratchpad: str = "", should_interrupt: Callable[[], bool] | None = None) -> dict[str, str]:
        seen_handoffs.append(handoff)
        if len(seen_handoffs) == 1:
            tool.planning_module._story_tokens_remaining = 0
            started.set()
            assert release.wait(5)
        else:
            tool.planning_module.reset_story_budget()
            assert tool.planning_module._story_tokens_remaining == tool.planning_module.token_budget_per_event
        return {"Ambush": "Reconciled with the latest outcome"}

    with patch.object(tool.planning_module, "plan_story_updates", side_effect=plan) as planning:
        tool.process_user_action("Turn the key")
        try:
            assert started.wait(5)
            tool.process_user_action("Inspect the door")
            assert tool.cycle.wait(5)
        finally:
            release.set()
        assert tool.wait_for_pending_events(5)
        assert planning.call_count >= 2
    combined = str(seen_handoffs)
    assert "recorded_outcome" in combined
    assert "Inspect the door" in combined


def test_dropped_recording_allows_subsequent_player_game_action(
    harness: TurnHarness, tmp_path: Path,
) -> None:
    tool = harness.new_tool()
    game = make_game(tmp_path / "game-recovery", exchange_definition())
    tool.canvas_manager.game = game
    tool.player_game_module.game_state = game
    tool.narratron_game_module.game_state = game
    tool.planning_module.game_state = game
    game.on_player_action = tool._handle_player_game_action

    harness.fail_recording = True
    assert "error" not in tool.resolve_action("Turn the key", drain=True)
    assert tool.turn_journal.turns()[0].foreground_ready
    harness.fail_recording = False
    game.act(GameAction(name="player_place", arguments={"item": "red"}, revision=0))
    assert tool.wait_for_pending_events(5)
    assert len(tool.turn_journal.turns()) == 2
    assert all(turn.completed for turn in tool.turn_journal.turns())


def test_in_flight_turn_failure_recovers_when_queued_action_runs(harness: TurnHarness) -> None:
    tool = harness.new_tool()
    started, release = Event(), Event()
    attempts = 0
    original_record = tool.recorder_module.record

    def record_once_failing(event: RecordingEvent) -> int:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            started.set()
            assert release.wait(5)
            raise RuntimeError("transient recorder timeout")
        return original_record(event)

    with patch.object(tool.recorder_module, "record", side_effect=record_once_failing):
        first = tool.process_user_action("Turn the key")
        assert type(first) is dict
        assert started.wait(5)
        second = tool.process_user_action("Open the door")
        assert second["status"] == "processing"
        release.set()
        assert tool.wait_for_pending_events(5)
    assert all(turn.completed for turn in tool.turn_journal.turns())


def test_process_user_action_rejects_internal_game_entry_narration_prompt(harness: TurnHarness) -> None:
    tool = harness.new_tool()
    result = tool.process_user_action("Narrate the recorder-established outcome.")
    assert type(result) is dict
    assert "error" in result
    assert tool.turn_journal.turns() == []


def test_cycle_combines_game_receipts_and_all_spoken_actions(harness: TurnHarness) -> None:
    harness.theater.config.return_value["story_planning"]["input_cycle_duration"] = 60
    tool = harness.new_tool()
    tool.resolve_action("Look around", drain=True)
    harness.calls.clear()
    harness.prompts.clear()
    tool._story_log.clear()
    harness.decision = GameControlDecision(
        factual_updates={"Inventory": "Broken key"},
        narration_request=NarrationRequest(user_action="Trade", brief="The merchant trades the key."),
    )
    delivered = MagicMock()
    tool.on_scene_reaction = delivered
    tool.process_user_action("Ask about the merchant")
    tool._handle_player_game_action(GameAction(name="trade", revision=0), {"revision": 1})
    tool.process_user_action("Examine the key")
    assert_foreground_calls(harness, [])
    assert tool._story_log == []

    assert tool.wait_for_pending_events(5)
    assert_foreground_calls(harness, ["player_game", "responder", "recorder", "recorder"])
    prompt = next(prompt for role, prompt in harness.prompts if role == "responder")
    assert "Ask about the merchant" in prompt
    assert "Examine the key" in prompt
    assert "The merchant trades the key." in prompt
    assert "Do not resolve those game actions again" in prompt
    delivered.assert_called_once()
    turns = tool.turn_journal.turns()[1:]
    assert len(turns) == 3
    assert len({turn.cycle_id for turn in turns}) == 1
    assert sum(turn.response is not None for turn in turns) == 1
    assert all(turn.completed for turn in turns)

    completions = tool.recording_journal.recent_history(20)
    spoken = [event.payload["action"] for event in completions if event.kind == "player_action"]
    assert spoken == ["Look around", "Ask about the merchant", "Examine the key"]
    assert len([event for event in completions if event.kind == "game_action"]) == 1
    assert len([event for event in completions if event.kind == "story_output"]) == 2


def test_game_commit_during_speech_processing_queues_without_waiting(
    harness: TurnHarness, tmp_path: Path,
) -> None:
    game = make_game(tmp_path / "concurrent-game", exchange_definition())
    tool = harness.new_tool(game)
    started, release = Event(), Event()
    original = tool.response_module._resolve_user_action

    def resolve(
        action: str, nudge: str = "", *, publish: bool = True,
        game_entry: bool = False, stage_id: str = "", game_brief: str = "",
    ) -> dict[str, JsonValue]:
        if action == "Turn the key":
            started.set()
            assert release.wait(5)
        return original(
            action, nudge, publish=publish, game_entry=game_entry,
            stage_id=stage_id, game_brief=game_brief,
        )

    with patch.object(tool.response_module, "_resolve_user_action", side_effect=resolve):
        tool.process_user_action("Turn the key")
        try:
            assert started.wait(5)
            with ThreadPoolExecutor(max_workers=1) as pool:
                commit = pool.submit(game.act, GameAction(name="player_place", arguments={"item": "red"}, revision=0))
                try:
                    assert commit.result(timeout=2)["revision"] == 1
                    tool.process_user_action("Inspect the red item")
                    assert_foreground_calls(harness, [])
                finally:
                    release.set()
        finally:
            release.set()
        assert tool.wait_for_pending_events(5)
    assert game.revision == 1
    assert all(turn.completed for turn in tool.turn_journal.turns())
    assert tool.recording_journal.pending() == []


@pytest.mark.parametrize("stage", ["response", "recording", "planning"])
@pytest.mark.parametrize("restart_cycle_length", [0, 60])
def test_combined_cycle_recovers_frozen_membership_after_restart(
    harness: TurnHarness, stage: str, restart_cycle_length: float,
) -> None:
    harness.theater.config.return_value["story_planning"]["input_cycle_duration"] = 60
    tool = harness.new_tool()
    tool.resolve_action("Look around", drain=True)
    harness.calls.clear()
    tool.process_user_action("Turn the key")
    tool.process_user_action("Examine the broken key")
    harness.fail_response = stage == "response"
    harness.fail_recording = stage == "recording"
    harness.fail_planning = stage == "planning"
    assert tool.wait_for_pending_events(5) == (stage == "recording")
    original_ids = [turn.turn_id for turn in tool.turn_journal.turns()]
    tool.close()
    harness.tools.remove(tool)
    harness.fail_response = harness.fail_recording = harness.fail_planning = False
    harness.theater.config.return_value["story_planning"]["input_cycle_duration"] = restart_cycle_length
    recovered = harness.new_tool()
    assert recovered.wait_for_pending_events(5)
    turns = recovered.turn_journal.turns()
    assert [turn.turn_id for turn in turns] == original_ids
    assert len({turn.cycle_id for turn in turns[1:]}) == 1
    assert all(turn.completed for turn in turns)
    assert harness.calls.count("responder") == (2 if stage == "response" else 1)
    assert harness.calls.count("recorder") == (2 if stage == "recording" else 1)
    assert harness.calls.count("planner") >= 1
    assert len([entry for entry in recovered._story_log if entry["type"] == "story_response"]) == 2


def test_failing_delivery_callback_cannot_hold_cycle_gate(harness: TurnHarness) -> None:
    tool = harness.new_tool()
    tool.on_scene_reaction = MagicMock(side_effect=RuntimeError("live agent disconnected"))
    tool.process_user_action("Turn the key")
    assert tool.wait_for_pending_events(5)
    assert not tool.is_action_in_flight
    tool.process_user_action("Examine the broken key")
    assert tool.wait_for_pending_events(5)
    assert harness.calls.count("responder") == 2
    assert all(turn.delivered for turn in tool.turn_journal.turns())


def test_system_opening_uses_canvas_cycle(harness: TurnHarness) -> None:
    harness.theater.config.return_value["story_planning"]["input_cycle_duration"] = 60
    tool = harness.new_tool()
    started, release = Event(), Event()
    original = tool.response_module._resolve_user_action

    def resolve(action: str, **kwargs: JsonValue) -> dict[str, JsonValue]:
        started.set()
        assert release.wait(5)
        return original(action, **kwargs)

    with patch.object(tool.response_module, "_resolve_user_action", side_effect=resolve):
        try:
            result = tool.process_system_action("Begin the adventure", "Opening")
            assert result["status"] == "processing"
            assert started.wait(5)
            assert tool.canvas_manager.story.input_cycle.is_active
        finally:
            release.set()
        assert tool.wait_for_pending_events(5)
    assert_foreground_calls(harness, ["responder", "recorder"])


def test_component_action_api_cannot_bypass_canvas_cycle(harness: TurnHarness) -> None:
    harness.theater.config.return_value["story_planning"]["input_cycle_duration"] = 60
    tool = harness.new_tool()
    started, release = Event(), Event()
    original = tool.response_module._resolve_user_action

    def resolve(action: str, **kwargs: JsonValue) -> dict[str, JsonValue]:
        started.set()
        assert release.wait(5)
        return original(action, **kwargs)

    with patch.object(tool.response_module, "_resolve_user_action", side_effect=resolve):
        try:
            assert tool.engine.process_user_action("Turn the key")["status"] == "processing"
            assert started.wait(5)
            assert tool.canvas_manager.story.input_cycle.is_active
        finally:
            release.set()
        assert tool.wait_for_pending_events(5)
    assert_foreground_calls(harness, ["responder", "recorder"])


def test_game_only_cycle_records_each_receipt_and_narrates_once(harness: TurnHarness) -> None:
    harness.theater.config.return_value["story_planning"]["input_cycle_duration"] = 60
    tool = harness.new_tool()
    tool.resolve_action("Look around", drain=True)
    harness.calls.clear()
    tool._story_log.clear()
    harness.decision = GameControlDecision(narration_request=NarrationRequest(user_action="Move", brief="A piece moves."))
    tool._handle_player_game_action(GameAction(name="move", revision=0), {"revision": 1})
    tool._handle_player_game_action(GameAction(name="move", revision=1), {"revision": 2})
    assert tool.wait_for_pending_events(5)
    assert_foreground_calls(harness, ["player_game", "player_game", "responder", "recorder", "recorder"])
    assert all(turn.completed for turn in tool.turn_journal.turns())
    assert len([entry for entry in tool._story_log if entry["type"] == "story_response"]) == 1


def test_out_of_order_callbacks_drain_durable_game_receipts_in_revision_order(
    harness: TurnHarness, tmp_path: Path,
) -> None:
    harness.theater.config.return_value["story_planning"]["input_cycle_duration"] = 60
    game = make_game(tmp_path / "outbox")
    game.act(GameAction(name="add", arguments={"amount": 1}, revision=0))
    game.act(GameAction(name="add", arguments={"amount": 1}, revision=1))
    pending = game.pending_story_actions()
    tool = harness.new_tool()
    tool.canvas_manager.game = game
    tool.player_game_module.game_state = game
    tool.narratron_game_module.game_state = game
    tool.planning_module.game_state = game
    tool._handle_player_game_action(*pending[1])
    tool._handle_player_game_action(*pending[0])
    assert [turn.game_payload["action"]["revision"] for turn in tool.turn_journal.turns()] == [0, 1]
    assert game.pending_story_actions() == []
    assert tool.wait_for_pending_events(5)
    assert game.revision == 2


def test_accepting_same_action_concurrently_creates_one_durable_input(harness: TurnHarness) -> None:
    harness.theater.config.return_value["story_planning"]["input_cycle_duration"] = 60
    tool = harness.new_tool()
    tool.resolve_action("Look around", drain=True)
    harness.calls.clear()
    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(tool.process_user_action, ["Turn the key"] * 4))
    assert len({result["story_turn_id"] for result in results}) == 1
    assert tool.wait_for_pending_events(5)
    assert_foreground_calls(harness, ["responder", "recorder"])


def test_legacy_partially_recorded_turns_keep_separate_saved_responses(harness: TurnHarness) -> None:
    harness.theater.config.return_value["story_planning"]["input_cycle_duration"] = 60
    tool = harness.new_tool()
    for index in range(2):
        tool.turn_journal.accept(StoryTurn(
            turn_id=f"legacy-{index}", ingress="communicated_action", action=f"Action {index}",
            response={"narration": f"Saved response {index}.", "notepad_revision_used": 0},
        ))
    tool.retry_pending_turns()
    assert tool.wait_for_pending_events(5)
    turns = tool.turn_journal.turns()
    assert len({turn.cycle_id for turn in turns}) == 2
    assert_foreground_calls(harness, ["recorder", "recorder"])
    assert all(turn.completed and turn.delivered for turn in turns)


def test_orator_story_update_bypasses_required_input_once(harness: TurnHarness) -> None:
    harness.theater.config.return_value["story_planning"]["require_user_input"] = True
    tool = harness.new_tool()
    assert "error" in tool.process_user_action("Unrequested update")
    tool.request_orator_bypass({"process_user_action"})
    request = "Update the story from the current audience intent and canvas annotations."
    assert tool.process_user_action(request, nudge="Make the sky orange")["status"] == "processing"
    assert tool.wait_for_pending_events(5)
    assert not tool.response_module.is_user_input_detected
    assert tool.turn_journal.turns()[0].action == request
    assert tool.turn_journal.turns()[0].delivered
    assert "error" in tool.process_user_action("Invent another action")
    tool.record_user_input()
    assert tool.process_user_action("Look around")["status"] == "processing"
    assert tool.wait_for_pending_events(5)


def test_rejected_durable_input_does_not_consume_orator_gate(harness: TurnHarness) -> None:
    tool = harness.new_tool()
    tool.response_module.require_user_input = True
    tool.record_user_input()
    with patch.object(tool.turn_journal, "accept", side_effect=OSError("journal offline")):
        with pytest.raises(OSError, match="journal offline"):
            tool.process_user_action("Turn the key")
    assert tool.response_module.is_user_input_detected
    assert not tool.is_action_in_flight
    assert tool.process_user_action("Turn the key")["status"] == "processing"
    assert tool.wait_for_pending_events(5)


def test_story_log_write_failure_does_not_repeat_delivery(harness: TurnHarness) -> None:
    tool = harness.new_tool()
    delivered = MagicMock()
    tool.on_scene_reaction = delivered
    with patch.object(tool.theater, "append_output_file", side_effect=OSError("log offline")):
        tool.process_user_action("Turn the key")
        assert tool.wait_for_pending_events(5)
    tool.retry_pending_turns()
    assert tool.wait_for_pending_events(5)
    delivered.assert_called_once()
    assert_foreground_calls(harness, ["responder", "recorder"])


def test_input_processing_continues_while_latest_output_waits_for_canvas(harness: TurnHarness) -> None:
    harness.theater.config.return_value["story_planning"].update({
        "input_cycle_duration": 0, "output_cycle_duration": 60,
    })
    with patch("components.story.output_display_cycle.Timer"):
        tool = harness.new_tool()
        story = tool.canvas_manager.story

        def resolve(action: str, **kwargs: JsonValue) -> dict[str, JsonValue]:
            return {"narration": action, "dialogue": [{"speaker": "Mara", "text": action}]}

        with patch.object(tool.response_module, "_resolve_user_action", side_effect=resolve):
            for action in ("first", "second", "third"):
                assert tool.resolve_action(action)["narration"] == action
        assert story.narration == "first"
        assert story.scene_dialogue[0]["text"] == "first"
        assert story.input_cycle.wait(5)
        turns = tool.turn_journal.turns()
        assert all(turn.completed and turn.delivered for turn in turns)
        assert story.output_cycle.payload()["displayed_sequence"] == turns[0].position
        assert story.output_cycle.payload()["accepted_sequence"] == turns[2].position
        assert tool.wait_for_pending_events(5)
        assert story.narration == "third"
        assert story.scene_dialogue[0]["text"] == "third"
        assert story.output_cycle.payload()["displayed_sequence"] == turns[2].position


def test_pending_output_survives_restart_after_turn_is_acknowledged(harness: TurnHarness) -> None:
    harness.theater.config.return_value["story_planning"].update({
        "input_cycle_duration": 0, "output_cycle_duration": 60,
    })
    with patch("components.story.output_display_cycle.Timer"):
        tool = harness.new_tool()
        with patch.object(tool.response_module, "_resolve_user_action", side_effect=[
            {"narration": "first"}, {"narration": "second"}, {"narration": "third"},
        ]):
            for action in ("first", "second", "third"):
                tool.resolve_action(action)
        assert tool.cycle.wait(5)
        assert all(turn.delivered for turn in tool.turn_journal.turns())
        saved = tool.canvas_manager.story.serialize()
        tool.close()
        restored = StoryState()
        restored.load(saved)
        restarted = harness.new_tool(story=restored)
        assert restored.narration == "first"
        assert restarted.wait_for_pending_events(5)
        assert restored.narration == "third"
        assert restored.output_cycle.payload()["displayed_sequence"] == 3
        assert_foreground_calls(harness, ["recorder"] * 3)


def test_canvas_update_not_blocked_by_recorder_completion(harness: TurnHarness) -> None:
    tool = harness.new_tool()
    recorder_started, release_recorder = Event(), Event()
    original_record = tool.recorder_module.record

    def slow_record(event: RecordingEvent) -> int:
        recorder_started.set()
        assert release_recorder.wait(5)
        return original_record(event)

    with patch.object(tool.recorder_module, "record", side_effect=slow_record):
        tool.process_user_action("Enter the dark cavern")
        assert recorder_started.wait(5)
        # Canvas has already received the narration while recorder is still running
        assert tool.canvas_manager.story.narration == "The key breaks."
        release_recorder.set()
        assert tool.wait_for_pending_events(5)
    assert tool.turn_journal.turns()[0].completed


def test_new_responder_invocation_waits_for_previous_recorder(harness: TurnHarness) -> None:
    tool = harness.new_tool()
    turn1_recorder_started, release_turn1 = Event(), Event()
    turn2_responder_started = Event()
    original_record = tool.recorder_module.record
    original_generate = tool.response_module._generate_response
    calls: list[str] = []

    def record_gate(event: RecordingEvent) -> int:
        calls.append("recorder_1")
        turn1_recorder_started.set()
        assert release_turn1.wait(5)
        return original_record(event)

    def generate_gate(user_action: str, nudge: str = "") -> dict[str, JsonValue]:
        if "second" in user_action:
            calls.append("responder_2")
            turn2_responder_started.set()
        return original_generate(user_action, nudge=nudge)

    with (
        patch.object(tool.recorder_module, "record", side_effect=record_gate),
        patch.object(tool.response_module, "_generate_response", side_effect=generate_gate),
    ):
        tool.process_user_action("first action")
        assert turn1_recorder_started.wait(5)
        # While turn 1 recorder is active, submit turn 2
        tool.process_user_action("second action")
        # Ensure responder for turn 2 has NOT been called yet
        assert not turn2_responder_started.is_set()
        assert "responder_2" not in calls
        # Release turn 1 recorder
        release_turn1.set()
        assert turn2_responder_started.wait(5)
        assert tool.wait_for_pending_events(5)
    turns = tool.turn_journal.turns()
    assert len(turns) == 2
    assert all(turn.completed for turn in turns)


def test_unrecorded_delivered_turns_caught_up_at_init_time(harness: TurnHarness) -> None:
    journal = StoryTurnJournal(harness.theater.output_dir() / "story.sqlite")
    try:
        journal.accept(StoryTurn(
            turn_id="unrecorded-foreground", ingress="communicated_action", action="Drop the torch",
            response={"narration": "The flame extinguishes in the damp mud.", "notepad_revision_used": 0},
            delivered=True, recorder_completed=False,
        ))
    finally:
        journal.close()
    tool = harness.new_tool()
    assert tool.wait_for_pending_events(5)
    turn = tool.turn_journal.get("unrecorded-foreground")
    assert turn is not None
    assert turn.recorder_completed
    assert turn.completed
    assert_foreground_calls(harness, ["recorder"])


def test_failed_game_action_logs_block_and_recovery_details(
    harness: TurnHarness, caplog: pytest.LogCaptureFixture,
) -> None:
    tool = harness.new_tool()
    with caplog.at_level("DEBUG"):
        with patch.object(tool.player_game_module, "evaluate_ui_action", side_effect=ValueError("invalid game move")):
            tool._handle_player_game_action(GameAction(name="move", arguments={}, revision=0), {"revision": 1})
            assert not tool.wait_for_pending_events(5)
            result = tool.resolve_action("Check the lock")
            assert result == {"error": "An earlier story cycle requires recovery."}
        assert "[StoryEngine] _handle_player_game_action received" in caplog.text
        assert "[StoryEngine] Running PlayerGameModule for UI turn game:0" in caplog.text
        assert "Story cycle game:0 remains pending" in caplog.text
        assert "left incomplete state -> BLOCKING subsequent cycles" in caplog.text
        assert "BLOCKED by earlier incomplete cycle" in caplog.text
        assert "[StoryEngine] wait_for_pending_events returning False" in caplog.text

        tool.retry_pending_turns()
        assert tool.wait_for_pending_events(5)
        assert all(turn.completed for turn in tool.turn_journal.turns())

def test_spoken_player_game_brief_flows_into_responder_before_narratron_and_recorder(
    harness: TurnHarness, tmp_path: Path,
) -> None:
    game = make_game(tmp_path / "unified-spoken", exchange_definition())
    harness.should_take_player_game_action = 0.95
    harness.should_take_narratron_game_action = 0.95
    harness.player_game_decision = GameControlDecision(
        game_actions=(GameAction(name="player_place", arguments={"item": "red"}, revision=0),),
        narrative_brief="The player lays the red relic onto the obsidian slab.",
        reason="Player placed red via speech.",
    )
    harness.narratron_game_decision = GameControlDecision(
        game_actions=(GameAction(name="narratron_place", arguments={"item": "green"}, revision=1),),
        narration_request=None,
        reason="Keeper counters with green.",
    )
    tool = harness.new_tool(game)
    result = tool.resolve_action("Lay the red relic onto the slab", drain=True)
    assert "error" not in result
    assert_foreground_calls(harness, ["player_game", "responder", "narratron_game", "recorder"])
    assert game.revision == 2
    assert game.state["player_offer"] == ["red"]
    assert game.state["narratron_offer"] == ["green"]

    responder_prompt = next(prompt for role, prompt in harness.prompts if role == "responder")
    assert "# Authoritative Game Outcome Brief" in responder_prompt
    assert "The player lays the red relic onto the obsidian slab." in responder_prompt

    recorder_prompt = next(prompt for role, prompt in harness.prompts if role == "recorder")
    assert "# Committed Player Game Receipts" in recorder_prompt
    assert "# Committed Narratron Game Receipts" in recorder_prompt
    assert '"player_place"' in recorder_prompt
    assert '"narratron_place"' in recorder_prompt

    turn = tool.turn_journal.turns()[0]
    assert turn.player_game_completed is True
    assert turn.narratron_game_completed is True
    assert turn.recorder_completed is True
    assert turn.completed is True


def test_ui_routine_move_with_dramatic_narratron_followup_narrates_once(
    harness: TurnHarness, tmp_path: Path,
) -> None:
    game = make_game(tmp_path / "unified-sm2", exchange_definition())
    harness.should_take_narratron_game_action = 0.95
    harness.player_game_decision = GameControlDecision(
        narration_request=None,
        reason="Routine opening move.",
    )
    harness.narratron_game_decision = GameControlDecision(
        game_actions=(GameAction(name="narratron_place", arguments={"item": "green"}, revision=1),),
        narration_request=NarrationRequest(
            user_action="The Keeper counters dramatically",
            brief="The Keeper slams down the emerald relic in answer.",
        ),
        reason="Dramatic counter-move warrants narration.",
    )
    tool = harness.new_tool(game)
    delivered = MagicMock()
    tool.on_scene_reaction = delivered
    game.on_player_action = tool._handle_player_game_action

    game.act(GameAction(name="player_place", arguments={"item": "red"}, revision=0))
    assert tool.wait_for_pending_events(5)

    assert_foreground_calls(harness, ["player_game", "narratron_game", "responder", "recorder"])
    assert game.revision == 2
    delivered.assert_called_once()
    responder_prompt = next(prompt for role, prompt in harness.prompts if role == "responder")
    assert "The Keeper slams down the emerald relic in answer." in responder_prompt
    turn = tool.turn_journal.turns()[0]
    assert turn.player_game_completed is True
    assert turn.narratron_game_completed is True
    assert turn.responder_skipped is False
    assert turn.completed is True


def test_multi_move_ui_batch_with_narratron_followup_does_not_deadlock_recording(
    harness: TurnHarness, tmp_path: Path,
) -> None:
    """Two batched UI moves where the first triggers a Narratron action must record cleanly without FIFO deadlock."""
    game = make_game(tmp_path / "batch-ui-deadlock", exchange_definition())
    harness.theater.config.return_value["story_planning"]["input_cycle_duration"] = 0.25
    harness.should_take_player_game_action = 0.1
    harness.should_take_narratron_game_action = 0.1
    harness.player_game_decision = GameControlDecision(
        narration_request=None,
        reason="Routine UI placement.",
    )
    tool = harness.new_tool(game)
    # Open the gathering window with an initial turn so the next two UI moves batch into one cycle.
    assert "error" not in tool.resolve_action("Enter the exchange hall.", drain=True)

    harness.should_take_narratron_game_action = 0.95
    narratron_calls = 0

    def run_model(
        session: StorySession, role: OrchestrationRole, prompt: str, *, timeout: float = 60.0, stage_id: str = "",
    ) -> str:
        nonlocal narratron_calls
        if role == "narratron_game":
            harness.calls.append(role)
            harness.prompts.append((role, prompt))
            narratron_calls += 1
            if narratron_calls == 1:
                return GameControlDecision(
                    game_actions=(GameAction(name="narratron_place", arguments={"item": "green"}, revision=2),),
                    narration_request=None,
                    reason="Counter after player's first move in batch.",
                ).model_dump_json()
            return GameControlDecision(narration_request=None, reason="No further counter needed.").model_dump_json()
        return harness.model_run(role, prompt)

    harness.response_model = run_model
    game.on_player_action = tool._handle_player_game_action

    # Submit two UI moves rapidly inside one input cycle window -> single batch [g1, g2].
    game.act(GameAction(name="player_place", arguments={"item": "red"}, revision=0))
    game.act(GameAction(name="player_place", arguments={"item": "blue"}, revision=1))
    assert tool.wait_for_pending_events(5)

    turns = tool.turn_journal.turns()[1:]
    assert len(turns) == 2
    assert turns[0].cycle_id == turns[1].cycle_id
    assert all(t.player_game_completed and t.narratron_game_completed and t.recorder_completed and t.completed for t in turns)
    assert tool.recording_journal.pending() == []
    assert game.revision == 3
    assert game.state["narratron_offer"] == ["green"]

    # Follow-up spoken turn must proceed cleanly (proving the theater is not stuck).
    harness.should_take_narratron_game_action = 0.1
    result = tool.resolve_action("Check the exchange table.", drain=True)
    assert "error" not in result


def test_catch_up_recorder_does_not_prematurely_bypass_sm2_for_second_ui_move(
    harness: TurnHarness, tmp_path: Path,
) -> None:
    """If crash occurs between g1 and g2 ui_followup in a batched UI cycle, restart must preserve SM2 for g2."""
    game_dir = tmp_path / "batch-ui-sm2-restart"
    game = make_game(game_dir, exchange_definition())
    harness.theater.config.return_value["story_planning"]["input_cycle_duration"] = 0.25
    harness.should_take_player_game_action = 0.1
    harness.should_take_narratron_game_action = 0.1
    harness.player_game_decision = GameControlDecision(
        narration_request=None,
        reason="Routine UI placement.",
    )
    tool1 = harness.new_tool(game)
    assert "error" not in tool1.resolve_action("Enter the exchange hall.", drain=True)

    harness.should_take_narratron_game_action = 0.95
    narratron_calls = 0

    def fail_on_second_move(
        session: StorySession, role: OrchestrationRole, prompt: str, *, timeout: float = 60.0, stage_id: str = "",
    ) -> str:
        nonlocal narratron_calls
        if role == "narratron_game":
            harness.calls.append(role)
            harness.prompts.append((role, prompt))
            narratron_calls += 1
            if narratron_calls == 1:
                return GameControlDecision(narration_request=None, reason="First move stays routine.").model_dump_json()
            raise RuntimeError("Simulated crash before second move ui_followup")
        return harness.model_run(role, prompt)

    harness.response_model = fail_on_second_move
    game.on_player_action = tool1._handle_player_game_action

    game.act(GameAction(name="player_place", arguments={"item": "red"}, revision=0))
    game.act(GameAction(name="player_place", arguments={"item": "blue"}, revision=1))
    assert tool1.canvas_manager.story.input_cycle.wait(5)

    turns_before = tool1.turn_journal.turns()[1:]
    assert len(turns_before) == 2
    assert turns_before[0].cycle_id == turns_before[1].cycle_id
    assert turns_before[0].player_game_completed and turns_before[0].narratron_game_completed
    assert not turns_before[0].recorder_completed
    assert turns_before[1].player_game_completed and not turns_before[1].narratron_game_completed
    tool1.close()

    # Restart with g2's Narratron followup requesting SM2 narration.
    harness.response_model = harness.default_response_model
    harness.narratron_game_decision = GameControlDecision(
        game_actions=(GameAction(name="narratron_place", arguments={"item": "green"}, revision=2),),
        narration_request=NarrationRequest(
            user_action="The Keeper answers the second placement dramatically.",
            brief="The Keeper slams the green relic onto the table.",
        ),
        reason="Dramatic counter on second batched move.",
    )
    harness.calls.clear()
    game_reloaded = GameState(game_dir, MagicMock(), MagicMock())
    game_reloaded.load(
        {"definition_hash": game.definition_hash, "revision": game.revision, "state": game.state}
    )
    delivered = MagicMock()
    tool2 = harness.new_tool(game_reloaded)
    tool2.on_scene_reaction = delivered
    assert tool2.wait_for_pending_events(5)

    turns_after = tool2.turn_journal.turns()[1:]
    assert turns_after[1].responder_skipped is False
    assert turns_after[1].response is not None
    assert all(t.completed and t.recorder_completed for t in turns_after)
    assert "responder" in harness.calls
    assert game_reloaded.revision == 3
