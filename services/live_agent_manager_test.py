from components.canvas.story_state import StoryState
import asyncio
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import tempfile
import time
import unittest
from collections.abc import AsyncGenerator, Callable, Iterator
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, call as mock_call, patch

import pytest

from components.theater_manager import Theater, TheaterManager
from components.notepad import Notepad
from components.canvas.canvas_state_manager import CanvasStateManager
from components.canvas.canvas_state_service import CanvasStateService
from services.music_catalog import MusicCatalog
from services.sound_effects_catalog import SoundEffectsCatalog
from components.reference_manager import ReferenceManager
from game_engine.game_runtime import GameAction
from game_engine.game_state import GameState
from google.adk.events import Event
from google.genai import types
from providers import DecisionProvider, LiveAgentProvider
from providers.gemini_live_agent_provider import GeminiLiveAgentProvider
from services.live_agent_manager import (
    AUTO_BEGIN_ADVENTURE_ACTION,
    LiveAgentSessionManager,
    LiveAgentSession,
)
from tools.observability_tool import ObservabilityTools
from tools.image import ImageTools
from tools.game_tool import GameTool
from tools.tool_bundle import ToolBundle
from testing.game_fixtures import exchange_definition, make_game
from services.priority_live_request_queue import PriorityLiveRequestQueue
from components.canvas.tool_response_state import ToolResponseState
from pricing.pricing_controller import PricingController
from storage.database import LocalDatabaseManager


@pytest.mark.parametrize("other_result, highlighted", [
    ({"result": "Error: image unavailable"}, True),
    ({"error": "Image unavailable"}, True),
    ({"status": "failed"}, True),
    ({"result": "Successfully displayed image"}, False),
    ({"status": "processing"}, False),
])
@pytest.mark.parametrize("chat_first", [True, False])
def test_chat_highlight_counts_successful_tools_across_continuations(
    other_result: dict[str, str], highlighted: bool, chat_first: bool,
) -> None:
    runner = MagicMock()
    runner.agent.tools = []
    canvas = MagicMock()
    canvas.tool_response = ToolResponseState(lambda _: None)
    canvas.tool_response.set_agent_thought("Here's my response")
    session = LiveAgentSession(
        theater_id="chat-highlight", runner=runner, tool_bundle=MagicMock(),
        canvas_state_manager=canvas,
    )
    responses = [
        types.FunctionResponse(name="send_chat_message", response={"result": "Successfully updated thought"}),
        types.FunctionResponse(name="show_image", response=other_result),
    ]
    if not chat_first:
        responses.reverse()
    for response in responses:
        session._update_chat_turn(Event(author="agent", content=types.Content(parts=[
            types.Part(function_response=response),
        ])))
        # Model response boundaries must not forget earlier tool successes.
        session._update_chat_turn(Event(author="agent", turn_complete=True))
    assert canvas.tool_response.agent_thought_payload()["highlighted"] == highlighted

    # The next delivered input starts fresh accounting, even with identical text.
    session.live_request_queue.send_user_input(types.Content(parts=[types.Part(text="Again")]))
    asyncio.run(session.live_request_queue.get())
    canvas.tool_response.set_agent_thought("Here's my response")
    session._update_chat_turn(Event(author="agent", content=types.Content(parts=[
        types.Part(function_response=types.FunctionResponse(
            name="send_chat_message", response={"result": "Successfully updated thought"},
        )),
    ])))
    assert canvas.tool_response.agent_thought_payload()["highlighted"] is True


def test_failed_chat_does_not_highlight_existing_thought() -> None:
    runner = MagicMock()
    runner.agent.tools = []
    canvas = MagicMock()
    canvas.tool_response = ToolResponseState(lambda _: None)
    canvas.tool_response.set_agent_thought("Earlier thought")
    session = LiveAgentSession(
        theater_id="chat-highlight", runner=runner, tool_bundle=MagicMock(),
        canvas_state_manager=canvas,
    )
    session._update_chat_turn(Event(author="agent", content=types.Content(parts=[
        types.Part(function_response=types.FunctionResponse(
            name="send_chat_message", response={"result": "Error sending chat message: unavailable"},
        )),
    ])))
    assert canvas.tool_response.agent_thought_payload()["highlighted"] is False


@pytest.fixture
def billing_theater(tmp_path: Path) -> Iterator[tuple[LocalDatabaseManager, int, int]]:
    database = LocalDatabaseManager(str(tmp_path / "billing.db"), pricing_controller=PricingController())
    try:
        owner = database.register_user("billing_owner", "owner@example.com", "password")
        orator = database.register_user("billing_orator", "orator@example.com", "password")
        owner_id, orator_id = int(owner["id"]), int(orator["id"])
        database.add_user_credits(owner_id, 50.0, 1.0)
        database.record_deployment("billing_stage", owner_id, "KEY")
        database.add_contributor("billing_stage", owner_id, orator_id)
        yield database, owner_id, orator_id
    finally:
        database.close()


@pytest.mark.parametrize("bill_before_handoff", [False, True])
@pytest.mark.parametrize("orator_credits", [0.0, 100.0])
def test_usage_debits_only_owner_across_baton_handoff(
    billing_theater: tuple[LocalDatabaseManager, int, int],
    bill_before_handoff: bool,
    orator_credits: float,
) -> None:
    database, owner_id, orator_id = billing_theater
    if orator_credits > 0:
        database.add_user_credits(orator_id, orator_credits, 1.0)
    orator_before = database.get_user_by_id(orator_id)
    runner = MagicMock()
    runner.agent.tools = []
    session = LiveAgentSession(
        canvas_state_manager=canvas_observability_fixture(),
        theater_id="billing_stage", runner=runner, tool_bundle=MagicMock(),
        database_manager=database,
        config={"story_planning": {"adventure_mode": True, "character_voicing": True}},
    )
    session.set_active_controller(owner_id)
    if bill_before_handoff:
        session.record_live_agent_tool_calls(1)
        assert session.owner_user_id == owner_id

    database.request_baton("billing_stage", owner_id, orator_id)
    database.accept_baton("billing_stage", orator_id)
    session.set_active_controller(orator_id)
    session.record_live_agent_tool_calls(2)
    session.record_image_created("image.webp")
    session.record_music_created("music.mp3")
    session.record_story_plan_completed()
    session.record_interactive_canvas_used()
    session.record_layered_animation_created("animation")
    session.record_sound_effect_used("/theaters/billing_stage/output/sound_effects/boom.mp3")

    owner_after = database.get_user_by_id(owner_id)
    tool_calls = 3 if bill_before_handoff else 2
    expected_cost = database.pricing_controller.calculate_usage_cost(
        live_agent_tool_calls=tool_calls, images_created=1, music_created=1, story_plans=1,
        character_voiced_turns=1, interactive_canvas_used=1, layered_animations_created=1,
        sound_effects_used=1,
    )
    assert owner_after["credits"] == pytest.approx(50.0 - expected_cost)
    assert owner_after["total_live_agent_tool_calls"] == tool_calls
    assert owner_after["total_images_created"] == 1
    assert owner_after["total_music_created"] == 1
    assert owner_after["total_story_plans"] == 1
    assert owner_after["total_character_voiced_turns"] == 1
    assert owner_after["total_interactive_canvas_used"] == 1
    assert owner_after["total_sound_effects_used"] == 1
    assert database.get_user_by_id(orator_id) == orator_before
    assert session.get_usage()["owner_user_id"] == owner_id
    assert session.active_controller_user_id == orator_id
    session.close()


@pytest.mark.parametrize(
    ("owner_credits", "orator_credits"), [(5.0, 0.0), (0.0, 100.0), (-1.0, 100.0)],
)
def test_periodic_credit_check_uses_owner_while_another_user_holds_baton(
    owner_credits: float, orator_credits: float,
) -> None:
    accounts = {
        11: {"id": 11, "credits": owner_credits},
        99: {"id": 99, "credits": orator_credits},
    }
    database = MagicMock()
    database.get_deployment.return_value = {"user_id": 11, "active_orator_id": 99}
    database.get_user_by_id.side_effect = accounts.__getitem__
    runner = MagicMock()
    runner.agent.tools = []
    session = LiveAgentSession(
        canvas_state_manager=canvas_observability_fixture(),
        theater_id="stage", runner=runner, tool_bundle=MagicMock(), database_manager=database,
    )
    session.set_active_controller(99)
    session.send_canvas_state = MagicMock()
    session.broadcast_text = AsyncMock()
    session.close = MagicMock()
    with patch("services.live_agent_manager.asyncio.sleep", AsyncMock(side_effect=asyncio.CancelledError)):
        asyncio.run(session._run_canvas_refresh())

    database.get_user_by_id.assert_called_once_with(11)
    if owner_credits <= 0:
        session.close.assert_called_once_with()
        session.send_canvas_state.assert_not_called()
        message = json.loads(session.broadcast_text.call_args.args[0])
        assert message["type"] == "insufficient_credits"
        assert message["credits"] == owner_credits
        assert "theater owner's credit balance" in message["detail"]
    else:
        session.close.assert_not_called()
        session.broadcast_text.assert_not_awaited()
        session.send_canvas_state.assert_called_once_with()


def test_billing_stops_when_owner_exhausts_credits_despite_funded_baton_holder(
    billing_theater: tuple[LocalDatabaseManager, int, int],
) -> None:
    database, owner_id, orator_id = billing_theater
    database.add_user_credits(orator_id, 100.0, 1.0)
    cost = database.pricing_controller.calculate_usage_cost(live_agent_tool_calls=1)
    assert cost > 0
    database.record_user_usage(owner_id, credit_cost=50.0 - cost)
    database.request_baton("billing_stage", owner_id, orator_id)
    database.accept_baton("billing_stage", orator_id)
    runner = MagicMock()
    runner.agent.tools = []
    session = LiveAgentSession(
        canvas_state_manager=canvas_observability_fixture(),
        theater_id="billing_stage", runner=runner, tool_bundle=MagicMock(), database_manager=database,
    )
    session.set_active_controller(orator_id)
    session.record_live_agent_tool_calls(1)

    assert database.get_user_by_id(owner_id)["credits"] == pytest.approx(0.0)
    assert database.get_user_by_id(orator_id)["credits"] == 100.0
    assert session.status == "stopped"


def canvas_observability_fixture(image_path=None, collaboration_enabled=False, doodles=None):
    canvas = MagicMock()
    canvas.theater = None
    canvas.notepad = MagicMock(spec=Notepad)
    canvas.notepad.get_present_elements.return_value = []
    canvas.story.adventure_mode = False
    canvas.visual.shown_image_path = image_path
    canvas.visual.shown_image_prompt = None
    canvas.audio.current_music_id = None
    canvas.audio.current_playlist = None
    canvas.audio.music_paused = False
    canvas.ui.viewer_collab_enabled = collaboration_enabled
    canvas.chat.consume_top_suggestion.return_value = None
    canvas.doodles.snapshot_batches.return_value = doodles or []
    canvas.doodles.has_visible_annotations.return_value = bool(doodles)
    canvas.doodles.snapshot_webp.return_value = None
    return canvas


def configure_observability_dependencies(session: LiveAgentSession) -> None:
    pad = MagicMock(spec=Notepad)
    pad.get_present_elements.return_value = []
    session.notepad_tools = MagicMock(notepad=pad)
    session.reference_manager = MagicMock(spec=ReferenceManager)
    session.reference_manager.available_character_images.return_value = {}
    session.reference_manager.available_scene_images.return_value = {}
    session.reference_manager.get_player_character.return_value = None


@pytest.mark.parametrize("adventure_mode", [False, True])
def test_session_exposes_canvas_owned_notepad(adventure_mode: bool, tmp_path: Path) -> None:
    theater = MagicMock(spec=Theater)
    theater.config.return_value = {
        "story_planning": {"adventure_mode": adventure_mode, "enforce_structured": False},
    }
    theater.directory.return_value = tmp_path
    theater.read_planning_schema.return_value = {}
    canvas = MagicMock(spec=CanvasStateManager)
    canvas.notepad = Notepad(theater, canvas_manager=canvas)
    runner = MagicMock()
    runner.agent.tools = []
    session = LiveAgentSession(
        theater_id="notepad", runner=runner, tool_bundle=MagicMock(),
        canvas_state_manager=canvas,
    )

    assert session.notepad is canvas.notepad
    session.notepad.update_sticky_note("Location", "Courtyard")
    assert canvas.notepad.get_present_sticky_notes() == [{
        "topic": "Location", "info": "Courtyard", "name": "Location", "content": "Courtyard",
    }]

    canvas.notepad = Notepad(theater, canvas_manager=canvas)
    assert session.notepad is canvas.notepad
    assert session.notepad.get_present_sticky_notes() == []


class TestLiveAgentSessionManager(unittest.TestCase):
    def test_friend_presence_tracks_summoning_and_termination(self) -> None:
        runner = MagicMock()
        runner.agent.tools = []
        session = LiveAgentSession(canvas_state_manager=canvas_observability_fixture(), theater_id="presence", runner=runner, tool_bundle=MagicMock())
        self.assertFalse(session.is_online)
        session.summon()
        self.assertTrue(session.is_online)
        session.status = "ready"
        self.assertTrue(session.is_online)
        session.downstream_task = MagicMock()
        session.downstream_task.done.return_value = True
        self.assertFalse(session.is_online)
        session.downstream_task = None
        session.status = "stopped"
        self.assertFalse(session.is_online)

    def test_summon_and_close_notify_latest_state(self) -> None:
        runner = MagicMock()
        runner.agent.tools = []
        canvas_mgr = canvas_observability_fixture()
        session = LiveAgentSession(
            canvas_state_manager=canvas_mgr,
            theater_id="avatar_presence",
            runner=runner,
            tool_bundle=MagicMock(),
        )
        canvas_mgr.notify_changed.reset_mock()
        session.summon()
        canvas_mgr.notify_changed.assert_any_call("latest")

        canvas_mgr.notify_changed.reset_mock()
        session.close()
        canvas_mgr.notify_changed.assert_any_call("latest")

    def test_downstream_bills_all_calls_even_when_tool_fails(self) -> None:
        async def events() -> AsyncGenerator[Event, None]:
            yield Event(author="agent", content=types.Content(parts=[
                types.Part(function_call=types.FunctionCall(id="lookup", name="browse_images", args={})),
                types.Part(function_call=types.FunctionCall(id="failed", name="create_image", args={})),
            ]))
            yield Event(author="agent", content=types.Content(parts=[
                types.Part(function_response=types.FunctionResponse(
                    id="failed", name="create_image", response={"error": "provider unavailable"},
                )),
            ]))

        runner = MagicMock()
        runner.agent.tools = []
        runner.session_service.get_session = AsyncMock(return_value=MagicMock())
        database = MagicMock()
        database.get_deployment.return_value = {"user_id": 7}
        database.record_user_usage.return_value = {"credits": 1.0}
        provider = MagicMock(spec=LiveAgentProvider)
        provider.id = "alternate"
        provider.background_content_is_partial = False
        provider.requires_tool_reminders = False
        provider.tool_results_bypass_input_window = False
        provider.run_live.return_value = events()
        session = LiveAgentSession(
            canvas_state_manager=canvas_observability_fixture(),
            theater_id="all_calls", runner=runner, tool_bundle=MagicMock(),
            provider=provider, database_manager=database,
        )
        session.broadcast_text = AsyncMock()
        asyncio.run(session._run_downstream())
        database.record_user_usage.assert_called_once()
        self.assertEqual(database.record_user_usage.call_args.kwargs["live_agent_tool_calls"], 2)
        self.assertEqual(session.live_agent_tool_calls_count, 2)

    def test_tool_call_billing_retries_same_batch_without_double_counting(self) -> None:
        runner = MagicMock()
        runner.agent.tools = []
        database = MagicMock()
        database.get_deployment.return_value = {"user_id": 7}
        database.record_user_usage.side_effect = [TimeoutError("unknown commit outcome"), {"credits": 1.0}]
        session = LiveAgentSession(
            canvas_state_manager=canvas_observability_fixture(),
            theater_id="retry_calls", runner=runner, tool_bundle=MagicMock(),
            database_manager=database,
        )
        session.record_live_agent_tool_calls(2)
        session.flush_usage_to_db()
        self.assertEqual(database.record_user_usage.call_args_list[0], database.record_user_usage.call_args_list[1])
        self.assertEqual(session.get_usage()["live_agent_tool_calls"], 2)
        self.assertEqual(session._pending_usage_batches, [])

    def test_viewer_suggestion_loop_uses_configured_interval_and_recovers(self) -> None:
        runner = MagicMock()
        runner.agent.tools = []
        session = LiveAgentSession(
            canvas_state_manager=canvas_observability_fixture(),
            theater_id="suggestions", runner=runner, tool_bundle=MagicMock(),
            config={"live_agent": {"viewer_suggestion_interval": 7}},
        )
        session.send_viewer_suggestion = MagicMock(side_effect=[RuntimeError("temporary failure"), True])
        with patch("services.live_agent_manager.asyncio.sleep", new_callable=AsyncMock) as sleep:
            sleep.side_effect = [None, None, asyncio.CancelledError()]
            asyncio.run(session._run_viewer_suggestion_loop())
        self.assertEqual(session.send_viewer_suggestion.call_count, 2)
        self.assertEqual([call.args for call in sleep.call_args_list], [(7.0,), (7.0,), (7.0,)])

    def test_viewer_suggestions_use_notifications_and_their_own_interval(self) -> None:
        runner = MagicMock()
        runner.agent.tools = []
        canvas = canvas_observability_fixture(collaboration_enabled=True)
        canvas.chat.get_suggestions.return_value = [
            {"author": "Ada", "text": "Open the hidden door", "upvote_count": 2},
        ]
        session = LiveAgentSession(
            theater_id="suggestions", runner=runner, tool_bundle=MagicMock(),
            canvas_state_manager=canvas,
            config={"live_agent": {
                "enable_regular_observability": False, "viewer_suggestion_interval": 12,
            }},
        )
        session.websockets.add(MagicMock())
        session.send_notification = MagicMock(return_value=True)
        with patch("services.live_agent_manager.time.monotonic", return_value=100):
            self.assertTrue(session.send_viewer_suggestion())
        content = session.send_notification.call_args.args[0]
        self.assertEqual(content.role, "user")
        self.assertEqual(content.parts[0].text,
                         "[Viewer Suggestion]: Open the hidden door (by Ada, 2 upvotes)")
        canvas.chat.consume_top_suggestion.assert_called_once_with()
        canvas.persist.assert_called_once_with()
        canvas.notify_changed.assert_called_once_with("chat", "suggestions")
        with patch("services.live_agent_manager.time.monotonic", return_value=111):
            self.assertFalse(session.send_viewer_suggestion())
        with patch("services.live_agent_manager.time.monotonic", return_value=112):
            self.assertTrue(session.send_viewer_suggestion())
        self.assertIsNone(session.last_canvas_state_sent)

    def test_viewer_suggestions_are_retained_until_notification_can_be_sent(self) -> None:
        runner = MagicMock()
        runner.agent.tools = []
        canvas = canvas_observability_fixture(collaboration_enabled=True)
        canvas.chat.get_suggestions.return_value = [
            {"author": "Ada", "text": "Open the door", "upvote_count": 1},
        ]
        session = LiveAgentSession(
            theater_id="suggestions", runner=runner, tool_bundle=MagicMock(),
            canvas_state_manager=canvas,
        )
        session.send_notification = MagicMock(return_value=False)
        self.assertFalse(session.send_viewer_suggestion())
        session.websockets.add(MagicMock())
        canvas.ui.viewer_collab_enabled = False
        self.assertFalse(session.send_viewer_suggestion())
        canvas.ui.viewer_collab_enabled = True
        self.assertFalse(session.send_viewer_suggestion())
        canvas.chat.consume_top_suggestion.assert_not_called()
        self.assertIsNone(session.last_viewer_suggestion_sent)
        session.send_notification.return_value = True
        canvas.chat.get_suggestions.return_value = []
        self.assertFalse(session.send_viewer_suggestion())
        session.status = "stopped"
        self.assertFalse(session.send_viewer_suggestion())

    def test_viewer_suggestions_are_marked_as_user_role(self) -> None:
        runner = MagicMock()
        runner.agent.tools = []
        canvas = canvas_observability_fixture(collaboration_enabled=True)
        canvas.chat.get_suggestions.return_value = [
            {"author": "Ada", "text": "Open the hidden door", "upvote_count": 2},
        ]
        session = LiveAgentSession(
            theater_id="suggestions", runner=runner, tool_bundle=MagicMock(),
            canvas_state_manager=canvas,
        )
        session.websockets.add(MagicMock())
        session.live_request_queue = PriorityLiveRequestQueue(background_content_is_partial=False)
        self.assertTrue(session.send_viewer_suggestion())
        req = asyncio.run(session.live_request_queue.get())
        self.assertEqual(req.content.role, "user")
        self.assertIn("[Viewer Suggestion]: Open the hidden door", req.content.parts[0].text)

    def test_injected_provider_stream_is_closed_when_event_delivery_fails(self) -> None:
        closed: list[bool] = []

        async def events() -> AsyncGenerator[Event, None]:
            try:
                yield Event(author="alternate", turn_complete=True)
            finally:
                closed.append(True)

        runner = MagicMock()
        runner.agent.tools = []
        runner.session_service.get_session = AsyncMock(return_value=MagicMock())
        provider = MagicMock(spec=LiveAgentProvider)
        provider.id = "alternate"
        provider.background_content_is_partial = False
        provider.requires_tool_reminders = True
        provider.tool_results_bypass_input_window = False
        provider.run_live.return_value = events()
        session = LiveAgentSession(
            canvas_state_manager=canvas_observability_fixture(),
            theater_id="alternate", runner=runner, tool_bundle=MagicMock(), provider=provider,
        )
        session.broadcast_text = AsyncMock(side_effect=[RuntimeError("browser disconnected"), None])
        asyncio.run(session._run_downstream())
        self.assertEqual(closed, [True])
        provider.build_run_config.assert_called_once()
        provider.run_live.assert_called_once()
        request = provider.run_live.call_args.args[0]
        self.assertIs(request.input_queue, session.live_request_queue)
        self.assertIs(request.run_config, provider.build_run_config.return_value)
        self.assertIs(request.runner, runner)
        self.assertEqual(request.session_id, session.adk_session_id)
        runner.run_live.assert_not_called()
        self.assertEqual(session.status, "stopped")

    def test_summon_starts_planner_and_greeting_once(self):
        class PlannerTools:
            def record_user_input(self):
                pass

            def process_user_action(self, user_action):
                return {"status": "processing"}

            def process_system_action(self, user_action, message_type):
                return {"status": "processing"}

        planner_tools = PlannerTools()
        mock_agent = MagicMock()
        mock_agent.tools = [
            SimpleNamespace(
                name="process_user_action", func=planner_tools.process_user_action
            )
        ]
        mock_runner = MagicMock()
        mock_runner.agent = mock_agent
        mock_runner.session_service = MagicMock()
        session = LiveAgentSession(
            canvas_state_manager=canvas_observability_fixture(),
            theater_id="auto_begin",
            runner=mock_runner,
            tool_bundle=MagicMock(),
            config={"story_planning": {"adventure_mode": True, "auto_begin": True}},
        )
        session.story_planning_tools.record_user_input = MagicMock()
        session.story_planning_tools.process_system_action = MagicMock(
            return_value={"status": "processing"}
        )
        session.send_user_content = MagicMock(return_value=True)

        session.summon()
        session.summon()

        session.story_planning_tools.record_user_input.assert_called_once()
        session.story_planning_tools.process_system_action.assert_called_once_with(
            AUTO_BEGIN_ADVENTURE_ACTION, "Starting/Resuming Adventure"
        )
        session.send_user_content.assert_called_once()
        greeting = session.send_user_content.call_args.args[0].parts[0].text
        self.assertEqual(greeting, "You have just been summoned. Say hello by sending a chat message.")

    def test_summon_sends_its_greeting_without_audio_activity_boundaries(self):
        mock_agent = MagicMock()
        mock_agent.tools = []
        mock_runner = MagicMock()
        mock_runner.agent = mock_agent
        mock_runner.session_service = MagicMock()
        session = LiveAgentSession(canvas_state_manager=canvas_observability_fixture(), theater_id="summon_turn", runner=mock_runner, tool_bundle=MagicMock())

        self.assertTrue(session.summon())

        async def read_summon_instruction():
            return await session.live_request_queue.get()

        greeting = asyncio.run(read_summon_instruction())
        self.assertEqual(greeting.content.parts[0].text, "You have just been summoned. Say hello by sending a chat message.")
        self.assertIsNone(greeting.activity_start)
        self.assertIsNone(greeting.activity_end)

    def test_auto_begin_is_disabled_unless_both_adventure_flags_are_true(self):
        planner_tools = MagicMock()
        session = LiveAgentSession.__new__(LiveAgentSession)
        session.theater_id = "not_auto_begin"
        session.config = {
            "story_planning": {"adventure_mode": False, "auto_begin": True}
        }
        session.story_planning_tools = planner_tools
        session._auto_begin_started = False

        session._auto_begin_adventure()

        planner_tools.process_user_action.assert_not_called()

    def test_auto_begin_is_skipped_after_a_recent_auto_begin(self):
        planner_tools = MagicMock()
        session = LiveAgentSession.__new__(LiveAgentSession)
        session.theater_id = "recent_auto_begin"
        session.config = {
            "story_planning": {"adventure_mode": True, "auto_begin": True}
        }
        session.story_planning_tools = planner_tools
        session._auto_begin_started = False

        recent_auto_begin = datetime.now(timezone.utc).isoformat()
        session._auto_begin_adventure(recent_auto_begin)

        planner_tools.process_system_action.assert_not_called()

    def test_auto_begin_is_skipped_when_a_new_session_is_resummoned(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            theater_manager = TheaterManager(base_theaters_dir=temp_dir)
            theater_manager.create_theater(name="Auto Begin", theater_id="resummon")

            def make_session():
                mock_agent = MagicMock()
                mock_agent.tools = []
                mock_runner = MagicMock()
                mock_runner.agent = mock_agent
                mock_runner.session_service = MagicMock()
                session = LiveAgentSession(
                    canvas_state_manager=canvas_observability_fixture(),
                    theater_id="resummon",
                    runner=mock_runner,
                    tool_bundle=MagicMock(),
                    theater_manager=theater_manager,
                    config={
                        "story_planning": {
                            "adventure_mode": True,
                            "auto_begin": True,
                        }
                    },
                )
                session.story_planning_tools = MagicMock()
                session.story_planning_tools.process_system_action.return_value = {
                    "status": "processing"
                }
                session.send_user_content = MagicMock(return_value=True)
                return session

            first_session = make_session()
            first_session.summon()
            second_session = make_session()
            second_session.summon()

            first_session.story_planning_tools.process_system_action.assert_called_once()
            second_session.story_planning_tools.process_system_action.assert_not_called()
            self.assertIsNotNone(
                theater_manager.get_theater("resummon").last_auto_begin_at
            )

    def test_failed_auto_begin_is_not_persisted(self):
        planner_tools = MagicMock()
        planner_tools.process_system_action.return_value = {
            "error": "Story action is already in flight."
        }
        session = LiveAgentSession.__new__(LiveAgentSession)
        session.theater_id = "failed_auto_begin"
        session.config = {
            "story_planning": {"adventure_mode": True, "auto_begin": True}
        }
        session.story_planning_tools = planner_tools
        session.theater_manager = MagicMock()
        session._auto_begin_started = False

        session._auto_begin_adventure()

        session.theater_manager.record_auto_begin.assert_not_called()

    def test_baton_handoff_ends_outgoing_audio_without_closing_session(self):
        session = LiveAgentSession.__new__(LiveAgentSession)
        session.active_controller_user_id = 1
        session.send_activity_end = MagicMock()

        session.set_active_controller(2)

        session.send_activity_end.assert_called_once()
        self.assertEqual(session.active_controller_user_id, 2)
        self.assertFalse(session.can_accept_controller_input(1))
        self.assertTrue(session.can_accept_controller_input(2))

    @patch("services.live_agent_manager.create_tool_bundle_for_session")
    @patch("services.live_agent_manager.LiveAgentSession.start_background_tasks")
    @patch("services.live_agent_manager.create_agent")
    def test_get_or_create_session(self, mock_create_agent, mock_tasks, mock_create_bundle):
        mock_agent = MagicMock()
        mock_agent.tools = []
        mock_create_agent.return_value = mock_agent

        mock_database_manager = MagicMock()
        manager = LiveAgentSessionManager(
            music_catalog=MagicMock(spec=MusicCatalog), sound_effects_catalog=MagicMock(spec=SoundEffectsCatalog),
            decision_provider=MagicMock(spec=DecisionProvider),
            canvas_state_service=MagicMock(spec=CanvasStateService),
            theater_manager=TheaterManager(), database_manager=mock_database_manager
        )
        session1 = manager.get_or_create_session(theater_id="s1")

        self.assertIsNotNone(session1)
        self.assertEqual(session1.theater_id, "s1")
        self.assertIs(session1.database_manager, mock_database_manager)
        self.assertTrue(session1.adk_session_id.startswith("adk_s1_"))

        # Retrieving existing session returns the same instance
        session2 = manager.get_or_create_session(theater_id="s1")
        self.assertIs(session1, session2)

    @patch("services.live_agent_manager.create_tool_bundle_for_session")
    @patch("services.live_agent_manager.LiveAgentSession.start_background_tasks")
    @patch("services.live_agent_manager.create_agent")
    def test_get_or_create_session_shares_injected_services(
        self,
        mock_create_agent: MagicMock,
        mock_tasks: MagicMock,
        mock_create_bundle: MagicMock,
    ) -> None:
        mock_agent = MagicMock()
        mock_agent.tools = []
        mock_create_agent.return_value = mock_agent

        canvas_mgr = MagicMock()
        canvas_service = MagicMock()
        canvas_service.get.return_value = canvas_mgr

        manager = LiveAgentSessionManager(
            music_catalog=MagicMock(spec=MusicCatalog), sound_effects_catalog=MagicMock(spec=SoundEffectsCatalog),
            decision_provider=MagicMock(spec=DecisionProvider),
            theater_manager=TheaterManager(),
            database_manager=MagicMock(),
            canvas_state_service=canvas_service,
        )
        session = manager.get_or_create_session(theater_id="test_canvas_prop")

        mock_create_bundle.assert_called_once()
        self.assertIs(mock_create_bundle.call_args.kwargs["canvas_manager"], canvas_mgr)
        self.assertIs(mock_create_bundle.call_args.kwargs["music_catalog"], manager.music_catalog)
        self.assertIs(mock_create_bundle.call_args.kwargs["sound_effects_catalog"], manager.sound_effects_catalog)
        self.assertIs(mock_create_bundle.call_args.kwargs["decision_provider"], manager.decision_provider)
        self.assertIs(session.canvas_state_manager, canvas_mgr)
        self.assertIs(session.music_catalog, manager.music_catalog)
        self.assertIs(session.sound_effects_catalog, manager.sound_effects_catalog)
        canvas_service.get.assert_called_once_with("test_canvas_prop")

    @patch("services.live_agent_manager.create_tool_bundle_for_session")
    @patch("services.live_agent_manager.LiveAgentSession.start_background_tasks")
    @patch("services.live_agent_manager.create_agent")
    def test_character_voicing_uses_configured_speech_provider(
        self,
        mock_create_agent: MagicMock,
        mock_tasks: MagicMock,
        mock_create_bundle: MagicMock,
    ) -> None:
        mock_agent = MagicMock(tools=[])
        mock_create_agent.return_value = mock_agent
        canvas_manager = MagicMock()
        canvas_state_service = MagicMock()
        canvas_state_service.get.return_value = canvas_manager
        configured_provider = MagicMock()
        config = {
            "story_planning": {
                "adventure_mode": True,
                "character_voicing": True,
            },
            "speech": {
                "provider": "gemini-flash-tts",
                "model": "gemini-3.1-flash-tts-preview",
            },
        }

        with (
            patch("services.live_agent_manager.get_theater_config", return_value=config),
            patch("services.live_agent_manager.get_app_config", return_value={"speech": config["speech"]}),
            patch(
                "services.live_agent_manager.get_speech_provider",
                return_value=configured_provider,
            ) as get_provider,
        ):
            manager = LiveAgentSessionManager(
                music_catalog=MagicMock(spec=MusicCatalog), sound_effects_catalog=MagicMock(spec=SoundEffectsCatalog),
            decision_provider=MagicMock(spec=DecisionProvider),
                theater_manager=TheaterManager(),
                database_manager=MagicMock(),
                canvas_state_service=canvas_state_service,
            )
            manager.get_or_create_session(
                theater_id="gemini-voicing",
            )

        get_provider.assert_called_once_with("gemini-flash-tts", config["speech"])
        canvas_manager.story.enable_scene_speech.assert_called_once_with(
            configured_provider,
            accent_augmentation=True,
            gender_augmentation=True,
            character_voicing=True,
            narration_voicing=False,
            narration_provider=configured_provider,
            narration_voice=None,
        )

    @patch("services.live_agent_manager.create_tool_bundle_for_session")
    @patch("services.live_agent_manager.LiveAgentSession.start_background_tasks")
    @patch("services.live_agent_manager.create_agent")
    def test_creates_session_with_chirp_scene_speech_provider(
        self, mock_create_agent: MagicMock, mock_tasks: MagicMock, mock_create_bundle: MagicMock
    ) -> None:
        mock_agent = MagicMock()
        mock_agent.tools = []
        mock_create_agent.return_value = mock_agent

        canvas_manager = MagicMock()
        canvas_manager.story = MagicMock()
        canvas_state_service = MagicMock()
        canvas_state_service.get.return_value = canvas_manager
        configured_provider = MagicMock()

        config = {
            "story_planning": {
                "adventure_mode": True,
                "character_voicing": True,
            },
            "speech": {
                "provider": "google-chirp-3-hd",
            },
        }

        with (
            patch("services.live_agent_manager.get_theater_config", return_value=config),
            patch("services.live_agent_manager.get_app_config", return_value={"speech": config["speech"]}),
            patch(
                "services.live_agent_manager.get_speech_provider",
                return_value=configured_provider,
            ) as get_provider,
        ):
            manager = LiveAgentSessionManager(
                music_catalog=MagicMock(spec=MusicCatalog), sound_effects_catalog=MagicMock(spec=SoundEffectsCatalog),
            decision_provider=MagicMock(spec=DecisionProvider),
                theater_manager=TheaterManager(),
                database_manager=MagicMock(),
                canvas_state_service=canvas_state_service,
            )
            manager.get_or_create_session(
                theater_id="chirp-voicing",
            )

        get_provider.assert_called_once_with("google-chirp-3-hd", config["speech"])
        canvas_manager.story.enable_scene_speech.assert_called_once_with(
            configured_provider,
            accent_augmentation=True,
            gender_augmentation=True,
            character_voicing=True,
            narration_voicing=False,
            narration_provider=configured_provider,
            narration_voice=None,
        )

    @patch("services.live_agent_manager.create_tool_bundle_for_session")
    @patch("services.live_agent_manager.LiveAgentSession.start_background_tasks")
    @patch("services.live_agent_manager.create_agent")
    def test_app_speech_providers_ignore_legacy_theater_overrides(
        self, mock_create_agent: MagicMock, mock_tasks: MagicMock, mock_create_bundle: MagicMock
    ) -> None:
        mock_agent = MagicMock()
        mock_agent.tools = []
        mock_create_agent.return_value = mock_agent

        canvas_manager = MagicMock()
        canvas_manager.story = MagicMock()
        canvas_state_service = MagicMock()
        canvas_state_service.get.return_value = canvas_manager
        gemini_provider = MagicMock(id="gemini-flash-tts")
        chirp_provider = MagicMock(id="google-chirp-3-hd")

        app_speech = {
            "provider": "gemini-flash-tts",
            "model": "gemini-3.8-flash-lite-tts",
            "narration_provider": "google-chirp-3-hd",
        }
        config = {
            "story_planning": {
                "adventure_mode": True,
                "character_voicing": True,
                "narration_voicing": True,
            },
            "speech": {
                "character_provider": "fal-seed-speech",
                "narration_voice": "en-US-Chirp3-HD-Kore",
                "max_attempts": 99,
                "voice_language_code": "en-GB",
                **app_speech,
            },
        }

        with (
            patch("services.live_agent_manager.get_theater_config", return_value=config),
            patch("services.live_agent_manager.get_app_config", return_value={"speech": app_speech}),
            patch(
                "services.live_agent_manager.get_speech_provider",
                side_effect=[gemini_provider, chirp_provider],
            ) as get_provider,
        ):
            manager = LiveAgentSessionManager(
                music_catalog=MagicMock(spec=MusicCatalog), sound_effects_catalog=MagicMock(spec=SoundEffectsCatalog),
            decision_provider=MagicMock(spec=DecisionProvider),
                theater_manager=TheaterManager(),
                database_manager=MagicMock(),
                canvas_state_service=canvas_state_service,
            )
            manager.get_or_create_session(
                theater_id="separate-providers",
            )

        provider_options = {**app_speech, "voice_language_code": "en-GB"}
        self.assertEqual(get_provider.call_args_list, [
            mock_call("gemini-flash-tts", provider_options),
            mock_call("google-chirp-3-hd", provider_options),
        ])
        canvas_manager.story.enable_scene_speech.assert_called_once_with(
            gemini_provider,
            accent_augmentation=True,
            gender_augmentation=True,
            character_voicing=True,
            narration_voicing=True,
            narration_provider=chirp_provider,
            narration_voice=None,
        )

    @patch("services.live_agent_manager.create_tool_bundle_for_session")
    @patch("services.live_agent_manager.LiveAgentSession.start_background_tasks")
    @patch("services.live_agent_manager.create_agent")
    def test_adventure_sound_effects_enables_scene_sound_effects_and_usage_hook(
        self,
        mock_create_agent,
        mock_tasks,
        mock_create_bundle,
    ):
        mock_agent = MagicMock()
        mock_agent.tools = []
        mock_create_agent.return_value = mock_agent
        canvas_manager = MagicMock()
        canvas_state_service = MagicMock(spec=CanvasStateService)
        canvas_state_service.get.return_value = canvas_manager
        sfx_provider = MagicMock()
        decision_provider = MagicMock()
        sfx_catalog = MagicMock(spec=SoundEffectsCatalog)

        config = {
            "story_planning": {
                "adventure_mode": True,
                "sound_effects": True,
            },
            "sound_effects": {
                "provider": "fal-sonilo-v1-1-sfx",
                "decision_provider": "openai-decisions",
                "duration_seconds": 3.0,
            },
        }

        with (
            patch("services.live_agent_manager.get_theater_config", return_value=config),
            patch("services.live_agent_manager.get_app_config", return_value={"sound_effects": config["sound_effects"]}),
            patch("services.live_agent_manager.get_sound_effects_provider", return_value=sfx_provider) as get_sfx,
        ):
            manager = LiveAgentSessionManager(
                music_catalog=MagicMock(spec=MusicCatalog),
                sound_effects_catalog=sfx_catalog,
                theater_manager=TheaterManager(),
                database_manager=MagicMock(),
                canvas_state_service=canvas_state_service,
                decision_provider=decision_provider,
            )
            session = manager.get_or_create_session(theater_id="adv-sfx")

        get_sfx.assert_called_once_with("fal-sonilo-v1-1-sfx")
        canvas_manager.story.enable_scene_sound_effects.assert_called_once_with(
            provider=sfx_provider,
            decision_provider=decision_provider,
            sound_effects_catalog=sfx_catalog,
            duration_seconds=3.0,
        )
        self.assertIs(mock_create_bundle.call_args.kwargs["decision_provider"], decision_provider)
        self.assertEqual(canvas_manager.story.on_sound_effect_used, session.record_sound_effect_used)

    @patch("services.live_agent_manager.create_tool_bundle_for_session")
    @patch("services.live_agent_manager.LiveAgentSession.start_background_tasks")
    @patch("services.live_agent_manager.create_agent")
    def test_stop_session(self, mock_create_agent, mock_tasks, mock_create_bundle):
        mock_agent = MagicMock()
        mock_agent.tools = []
        mock_create_agent.return_value = mock_agent

        manager = LiveAgentSessionManager(
            music_catalog=MagicMock(spec=MusicCatalog), sound_effects_catalog=MagicMock(spec=SoundEffectsCatalog),
            decision_provider=MagicMock(spec=DecisionProvider),
            canvas_state_service=MagicMock(spec=CanvasStateService),
            theater_manager=TheaterManager(), database_manager=MagicMock()
        )
        manager.get_or_create_session(theater_id="s2")
        self.assertIsNotNone(manager.get_session("s2"))

        stopped = manager.stop_session("s2")
        self.assertTrue(stopped)
        self.assertIsNone(manager.get_session("s2"))

        # Stopping non-existent session returns False
        self.assertFalse(manager.stop_session("s2"))

    @patch("services.live_agent_manager.create_tool_bundle_for_session")
    @patch("services.live_agent_manager.LiveAgentSession.start_background_tasks")
    @patch("services.live_agent_manager.create_agent")
    def test_cleanup_idle_sessions(self, mock_create_agent, mock_tasks, mock_create_bundle):
        mock_agent = MagicMock()
        mock_agent.tools = []
        mock_create_agent.return_value = mock_agent

        manager = LiveAgentSessionManager(
            music_catalog=MagicMock(spec=MusicCatalog), sound_effects_catalog=MagicMock(spec=SoundEffectsCatalog),
            decision_provider=MagicMock(spec=DecisionProvider),
            canvas_state_service=MagicMock(spec=CanvasStateService),
            theater_manager=TheaterManager(), database_manager=MagicMock()
        )
        session = manager.get_or_create_session(theater_id="s3")
        # Set last active to 10 minutes ago (600s)
        session.last_active_at = time.time() - 600.0

        expired = manager.cleanup_idle_sessions(ttl_seconds=300.0)
        self.assertIn("s3", expired)
        self.assertIsNone(manager.get_session("s3"))

    def test_run_downstream_creates_adk_session(self):
        import asyncio
        from unittest.mock import AsyncMock

        mock_agent = MagicMock()
        mock_agent.tools = []
        mock_runner = MagicMock()
        mock_runner.app_name = "test_app"

        async def mock_run_live(*args, **kwargs):
            if False:
                yield None

        mock_runner.run_live = MagicMock(side_effect=mock_run_live)
        mock_session_service = MagicMock()
        mock_session_service.get_session = AsyncMock(return_value=None)
        mock_session_service.create_session = AsyncMock()
        mock_runner.agent = mock_agent
        mock_runner.session_service = mock_session_service

        session = LiveAgentSession(
            canvas_state_manager=canvas_observability_fixture(),
            theater_id="test_sess",
            runner=mock_runner,
            tool_bundle=MagicMock(),
        )

        asyncio.run(session._run_downstream())

        mock_session_service.get_session.assert_awaited_once_with(
            app_name="test_app",
            user_id=session.adk_user_id,
            session_id=session.adk_session_id,
        )
        mock_session_service.create_session.assert_awaited_once_with(
            app_name="test_app",
            user_id=session.adk_user_id,
            session_id=session.adk_session_id,
        )
        mock_runner.run_live.assert_called_once()

    def test_run_downstream_failure_notifies_ui_and_marks_thought_wandering(self):
        from unittest.mock import AsyncMock

        mock_agent = MagicMock()
        mock_agent.tools = []
        mock_runner = MagicMock()
        mock_runner.app_name = "test_app"
        mock_runner.agent = mock_agent
        mock_runner.session_service = MagicMock()
        mock_runner.session_service.get_session = AsyncMock(side_effect=RuntimeError("connection lost"))
        canvas_state_manager = MagicMock()

        session = LiveAgentSession(
            theater_id="test_failure",
            runner=mock_runner,
            tool_bundle=MagicMock(),
            canvas_state_manager=canvas_state_manager,
        )
        session.broadcast_text = AsyncMock()

        asyncio.run(session._run_downstream())

        canvas_state_manager.tool_response.set_agent_thought.assert_called_once_with("wandering")
        session.broadcast_text.assert_awaited_once_with(json.dumps({
            "type": "agent_failed",
            "detail": "Narratron lost its train of thought and stopped.",
        }))
        self.assertEqual(session.status, "stopped")

    def test_session_accepts_text_without_a_microphone_connection(self) -> None:
        import asyncio
        mock_agent = MagicMock()
        mock_agent.tools = []
        mock_runner = MagicMock()
        mock_runner.agent = mock_agent
        mock_runner.session_service = MagicMock()

        session = LiveAgentSession(
            canvas_state_manager=canvas_observability_fixture(),
            theater_id="test_suppress",
            runner=mock_runner,
            tool_bundle=MagicMock(),
        )

        session.canvas_state_manager = canvas_observability_fixture()
        configure_observability_dependencies(session)
        session.live_request_queue = MagicMock()
        mock_ws = MagicMock()

        # Connect websocket (which auto-triggers state re-enabling canvas update)
        asyncio.run(session.add_websocket(mock_ws))
        self.assertTrue(session.websocket_connected)
        session.live_request_queue.reset_mock()

        # Send input while connected succeeds
        dummy_content = MagicMock()
        dummy_blob = MagicMock()
        self.assertTrue(session.send_content(dummy_content))
        session.live_request_queue.send_content.assert_called_once_with(dummy_content)
        session.live_request_queue.send_content.reset_mock()

        self.assertTrue(session.send_realtime(dummy_blob))
        session.live_request_queue.send_realtime.assert_called_once_with(dummy_blob)
        session.live_request_queue.send_realtime.reset_mock()

        # Disconnect websocket
        asyncio.run(session.remove_websocket(mock_ws))
        self.assertFalse(session.websocket_connected)

        # Text and system input remain available after Summon, without a mic.
        self.assertTrue(session.send_content(dummy_content))
        session.live_request_queue.send_content.assert_called_once_with(dummy_content)
        session.live_request_queue.send_content.reset_mock()

        # Realtime audio still requires the microphone WebSocket.
        self.assertFalse(session.send_realtime(dummy_blob))
        session.live_request_queue.send_realtime.assert_not_called()

        self.assertFalse(session.send_canvas_state())

    def test_scene_reaction_callback_enqueues_planner_result(self) -> None:
        class PlannerTools:
            def process_user_action(self, user_action: str) -> dict[str, str]:
                return {"status": "processing"}

        planner_tools = PlannerTools()
        mock_image_tools = MagicMock()
        mock_agent = MagicMock()
        mock_agent.tools = [SimpleNamespace(name="process_user_action", func=planner_tools.process_user_action)]
        mock_runner = MagicMock()
        mock_runner.agent = mock_agent
        mock_runner.session_service = MagicMock()
        session = LiveAgentSession(canvas_state_manager=canvas_observability_fixture(), theater_id="planner_queue", runner=mock_runner, tool_bundle=MagicMock())
        session.live_request_queue = MagicMock()
        session.image_tools = mock_image_tools
        session.interactive_canvas_tools = MagicMock()
        session.websockets.add(MagicMock())

        result = {"narration": "A door opens.", "dialogue": [{"speaker": "Guard", "text": "Go inside."}]}
        planner_tools.on_scene_reaction(result)

        session.live_request_queue.send_notification.assert_called_once()
        session.live_request_queue.send_user_input.assert_not_called()
        args, _ = session.live_request_queue.send_notification.call_args
        message = args[0].parts[0].text
        self.assertTrue(message.startswith("[System Notification] [Story Planner Result]\n"))
        self.assertIn("System-generated story planner output, not user input.", message)
        self.assertIn("do not submit it to process_user_action", message)
        self.assertEqual(json.loads(message.split("\n", 2)[2]), result)
        mock_image_tools.record_story_plan_completed.assert_called_once()
        session.interactive_canvas_tools.record_story_plan_completed.assert_called_once()

    def test_failed_scene_reaction_notifies_without_releasing_canvas_tools(self) -> None:
        runner = MagicMock()
        runner.agent.tools = []
        session = LiveAgentSession("failed_story", runner, MagicMock(), canvas_state_manager=canvas_observability_fixture())
        session.image_tools = MagicMock(spec=ImageTools)
        session.interactive_canvas_tools = MagicMock()
        session.story_planning_tools = MagicMock()
        session.live_request_queue = MagicMock()
        session._setup_tool_callbacks()

        session.story_planning_tools.on_scene_reaction({"error": "Recording failed"})

        session.live_request_queue.send_notification.assert_called_once()
        session.image_tools.record_story_plan_completed.assert_not_called()
        session.interactive_canvas_tools.record_story_plan_completed.assert_not_called()

    def test_asset_only_show_image_receives_adventure_completion_callback(self):
        class PlannerTools:
            def process_user_action(self, user_action):
                return {"status": "processing"}

        class AssetOnlyImageTools:
            def __init__(self):
                self.reference_manager = MagicMock(spec=ReferenceManager)
                self.reference_manager.available_character_images.return_value = {}
                self.on_after_tool_call = None
                self.on_image_created = None
                self.record_story_plan_completed = MagicMock()

            def show_image(self, file_path):
                return f"Displayed {file_path}"

        planner_tools = PlannerTools()
        image_tools = AssetOnlyImageTools()
        mock_agent = MagicMock()
        mock_agent.tools = [
            SimpleNamespace(name="process_user_action", func=planner_tools.process_user_action),
            SimpleNamespace(name="show_image", func=image_tools.show_image),
        ]
        mock_runner = MagicMock()
        mock_runner.agent = mock_agent
        mock_runner.session_service = MagicMock()

        session = LiveAgentSession(
            canvas_state_manager=canvas_observability_fixture(),
            theater_id="asset_only_adventure",
            runner=mock_runner,
            tool_bundle=MagicMock(),
        )
        session.live_request_queue = MagicMock()
        session.websockets.add(MagicMock())

        self.assertIs(session.image_tools, image_tools)
        self.assertIs(session.reference_manager, image_tools.reference_manager)
        planner_tools.on_scene_reaction({"narration": "The path opens."})

        image_tools.record_story_plan_completed.assert_called_once()
        self.assertTrue(callable(image_tools.on_after_tool_call))

    def test_user_input_forwarded_to_story_planning_tools(self):
        mock_story_planning = MagicMock()
        mock_agent = MagicMock()
        mock_agent.tools = [SimpleNamespace(name="process_user_action", func=mock_story_planning.process_user_action)]
        mock_runner = MagicMock()
        mock_runner.agent = mock_agent
        mock_runner.session_service = MagicMock()
        session = LiveAgentSession(canvas_state_manager=canvas_observability_fixture(), theater_id="voice_fwd", runner=mock_runner, tool_bundle=MagicMock())
        session.story_planning_tools = mock_story_planning
        session.websockets.add(MagicMock())

        session.record_audio_input(1000)
        mock_story_planning.record_user_input.assert_called_once()

        mock_story_planning.reset_mock()
        session.send_activity_start()
        mock_story_planning.record_user_input.assert_called_once()

        mock_story_planning.reset_mock()
        session.record_voice_activity("mic_detect")
        mock_story_planning.record_user_input.assert_called_once()

        mock_story_planning.reset_mock()
        session.live_request_queue = MagicMock()
        self.assertTrue(session.send_user_content(MagicMock()))
        mock_story_planning.record_user_input.assert_called_once()
        session.live_request_queue.send_user_input.assert_called_once()

    def test_cooldown_expired_skips_process_user_action(self):
        class MockPlannerTools:
            def __init__(self):
                self.on_cooldown_expired = None

            def process_user_action(self, user_action):
                return {}

        class MockImageTools:
            def __init__(self):
                self.reference_manager: ReferenceManager | None = None
                self.on_cooldown_expired = None

            def create_image(self, prompt):
                return {}

        planner_tools = MockPlannerTools()
        image_tools = MockImageTools()
        mock_agent = MagicMock()
        mock_agent.tools = [
            SimpleNamespace(name="process_user_action", func=planner_tools.process_user_action),
            SimpleNamespace(name="create_image", func=image_tools.create_image),
        ]
        mock_runner = MagicMock()
        mock_runner.agent = mock_agent
        mock_runner.session_service = MagicMock()
        session = LiveAgentSession(canvas_state_manager=canvas_observability_fixture(), theater_id="cooldown_filter", runner=mock_runner, tool_bundle=MagicMock())
        session.send_content = MagicMock()

        # Trigger cooldown expired for process_user_action -> Should NOT send content
        planner_tools.on_cooldown_expired("process_user_action")
        session.send_content.assert_not_called()

        image_tools.on_cooldown_expired("image_cycle")
        session.send_content.assert_not_called()

        # Trigger cooldown expired for create_image -> Should send content
        image_tools.on_cooldown_expired("create_image")
        session.send_content.assert_called_once()
        args, _ = session.send_content.call_args
        self.assertIn("create_image", args[0].parts[0].text)
        self.assertEqual(args[0].role, "system")

    def test_observability_cooldown_is_a_non_triggering_system_message(self) -> None:
        async def run_test(background_content_is_partial: bool) -> None:
            theater = MagicMock()
            theater.config.return_value = {"observability_tool": {"cooldown_duration": 30}}
            observability_tools = ObservabilityTools(theater, MagicMock())
            runner = MagicMock()
            runner.agent.tools = [SimpleNamespace(
                name="request_canvas_observability",
                func=observability_tools.request_canvas_observability,
            )]
            session = LiveAgentSession(
                canvas_state_manager=canvas_observability_fixture(),
                theater_id="observability_cooldown", runner=runner, tool_bundle=MagicMock(),
            )
            session.live_request_queue = PriorityLiveRequestQueue(
                background_content_is_partial=background_content_is_partial,
            )
            session.send_notification = MagicMock()
            session.record_user_input = MagicMock()

            self.assertIsNotNone(observability_tools.on_cooldown_expired)
            observability_tools.on_cooldown_expired("request_canvas_observability")
            request = await asyncio.wait_for(session.live_request_queue.get(), timeout=1)

            self.assertEqual(request.content.role, "system")
            self.assertTrue(request.partial)
            self.assertIn("request_canvas_observability", request.content.parts[0].text)
            session.send_notification.assert_not_called()
            session.record_user_input.assert_not_called()

        for background_content_is_partial in (False, True):
            with self.subTest(background_content_is_partial=background_content_is_partial):
                asyncio.run(run_test(background_content_is_partial))

    def test_reenable_state_on_reconnect(self):
        import asyncio
        mock_agent = MagicMock()
        mock_agent.tools = []
        mock_runner = MagicMock()
        mock_runner.agent = mock_agent
        mock_runner.session_service = MagicMock()

        session = LiveAgentSession(
            canvas_state_manager=canvas_observability_fixture(),
            theater_id="test_reconnect",
            runner=mock_runner,
            tool_bundle=MagicMock(),
        )

        session.live_request_queue = MagicMock()
        mock_ws = MagicMock()

        with patch.object(session, "send_canvas_state") as mock_send_canvas:
            # Initially disconnected
            self.assertFalse(session.websocket_connected)

            # Connect websocket -> should trigger a regular canvas state update.
            asyncio.run(session.add_websocket(mock_ws))
            self.assertTrue(session.websocket_connected)
            mock_send_canvas.assert_called_once_with()

    def make_observability_session(self) -> LiveAgentSession:
        runner = MagicMock()
        runner.agent.tools = []
        session = LiveAgentSession(
            canvas_state_manager=canvas_observability_fixture(),
            theater_id="observability", runner=runner, tool_bundle=MagicMock(),
            provider=GeminiLiveAgentProvider(),
            config={
                "live_agent": {"observability_interval": 0, "collaboration_observability_cooldown": 0},
                "observability_tool": {"enabled": True},
            },
        )
        session.websockets.add(MagicMock())
        session.canvas_state_manager = canvas_observability_fixture()
        configure_observability_dependencies(session)
        session.observability_available_at = 0.0
        return session

    def test_observability_is_partial_for_complete_turn_provider(self) -> None:
        session = self.make_observability_session()
        self.assertFalse(session.provider.background_content_is_partial)

        async def run_test() -> None:
            self.assertTrue(session.send_canvas_state())
            request = await session.live_request_queue.get()
            self.assertTrue(request.partial)
            self.assertIn("[Canvas Image]", request.content.parts[0].text)

        asyncio.run(run_test())

    def test_observability_deduplicates_across_sources_and_sends_changed_state(self) -> None:
        session = self.make_observability_session()
        session.live_request_queue = MagicMock()
        self.assertTrue(session.send_canvas_state())
        self.assertFalse(session.send_canvas_state())
        self.assertFalse(session.send_collaboration_toggle_observability())
        self.assertFalse(session.send_agent_requested_observability())
        self.assertEqual(session.live_request_queue.send_content.call_count, 1)

        session.canvas_state_manager.visual.shown_image_prompt = "A changed scene"
        self.assertTrue(session.send_collaboration_toggle_observability())
        self.assertFalse(session.send_canvas_state())
        session.canvas_state_manager.visual.shown_image_prompt = None
        self.assertTrue(session.send_agent_requested_observability())
        self.assertEqual(session.live_request_queue.send_content.call_count, 3)
        for call in session.live_request_queue.send_content.call_args_list:
            self.assertEqual(call.kwargs, {"partial": True})

    def test_observability_deduplicates_images_and_detects_changed_annotations(self) -> None:
        session = self.make_observability_session()
        session.live_request_queue = MagicMock()
        canvas = canvas_observability_fixture(collaboration_enabled=True, doodles=[{"type": "draw"}])
        canvas.doodles.snapshot_webp.return_value = b"first-annotation"
        session.canvas_state_manager = canvas
        self.assertTrue(session.send_agent_requested_observability())
        self.assertFalse(session.send_agent_requested_observability())
        self.assertFalse(session.send_canvas_state())
        asyncio.run(session._send_doodle_snapshot())
        self.assertEqual(session.live_request_queue.send_content.call_count, 1)

        canvas.doodles.snapshot_webp.return_value = b"changed-annotation"
        asyncio.run(session._send_doodle_snapshot())
        self.assertEqual(session.live_request_queue.send_content.call_count, 2)
        self.assertFalse(session.send_agent_requested_observability())
        for call in session.live_request_queue.send_content.call_args_list:
            self.assertEqual(call.kwargs, {"partial": True})

    def test_observability_retries_failed_enqueue_without_caching_state(self) -> None:
        session = self.make_observability_session()
        session.live_request_queue = MagicMock()
        session.live_request_queue.send_content.side_effect = [RuntimeError("enqueue failed"), None]
        self.assertFalse(session.send_canvas_state())
        self.assertIsNone(session.last_canvas_state_sent)
        self.assertTrue(session.send_canvas_state())
        self.assertFalse(session.send_canvas_state())
        self.assertEqual(session.live_request_queue.send_content.call_count, 2)

    def test_canvas_capture_is_reusable_and_preserves_previous_annotations(self) -> None:
        from PIL import Image
        from components.canvas.doodle_state import DoodleState
        from components.canvas.visual_state import VisualState
        from components.reference_manager import ReferenceManager

        with tempfile.TemporaryDirectory() as directory:
            image_path = Path(directory) / "scene.png"
            Image.new("RGB", (80, 80), "black").save(image_path)
            canvas = canvas_observability_fixture(str(image_path), True)
            canvas.theater = TheaterManager(directory).theater("capture")
            canvas.doodles = DoodleState(MagicMock())
            canvas.doodles.doodles = [{
                "type": "draw", "x0": 0.1, "y0": 0.5, "x1": 0.9, "y1": 0.5,
                "color": "#ff0000", "size": 5,
            }]
            session = self.make_observability_session()
            session.canvas_state_manager = canvas
            session.reference_manager = ReferenceManager(canvas.theater, story_state=StoryState())
            session.live_request_queue = MagicMock()

            self.assertTrue(session.send_agent_requested_observability())
            content = session.live_request_queue.send_content.call_args.args[0]
            self.assertEqual(content.role, "user")
            capture_handle = content.parts[0].text.split("[Canvas Capture]: ", 1)[1].splitlines()[0]
            self.assertIn(f"[Available References]: <{capture_handle}>", content.parts[0].text)
            self.assertFalse("/" in capture_handle or "\\" in capture_handle)
            self.assertFalse(capture_handle.endswith(".png"))
            ref_mgr = ReferenceManager(canvas.theater, story_state=StoryState())
            resolved_capture_path = ref_mgr.get_canvas_capture_path(capture_handle)
            self.assertIsNotNone(resolved_capture_path)
            self.assertTrue(Path(resolved_capture_path).is_absolute())
            first_capture = Path(resolved_capture_path).read_bytes()
            self.assertEqual(first_capture, content.parts[-1].inline_data.data)
            self.assertNotEqual(first_capture, image_path.read_bytes())
            references, error = ref_mgr.resolve_provider_references(
                prompt=f"<{capture_handle}>", visual=VisualState(canvas.theater),
            )
            self.assertIsNone(error)
            self.assertEqual(references[0].data, first_capture)
            self.assertEqual(references[0].mime_type, "image/webp")
            self.assertFalse(session.send_agent_requested_observability())

            canvas.doodles.doodles[0]["color"] = "#00ff00"
            asyncio.run(session._send_doodle_snapshot())
            content = session.live_request_queue.send_content.call_args.args[0]
            self.assertEqual(content.role, "user")
            next_handle = content.parts[0].text.split("[Canvas Capture]: ", 1)[1].splitlines()[0]
            self.assertNotEqual(next_handle, capture_handle)
            next_capture_path = ref_mgr.get_canvas_capture_path(next_handle)
            self.assertIsNotNone(next_capture_path)
            self.assertEqual(Path(next_capture_path).read_bytes(), content.parts[-1].inline_data.data)
            self.assertEqual(Path(resolved_capture_path).read_bytes(), first_capture)
            # The annotation-only snapshot registered a new reference; the next
            # full state advertises that catalog change once.
            self.assertTrue(session.send_agent_requested_observability())
            content = session.live_request_queue.send_content.call_args.args[0]
            self.assertIn(f"<{next_handle}>", content.parts[0].text)
            self.assertFalse(session.send_agent_requested_observability())
            self.assertEqual(session.live_request_queue.send_content.call_count, 3)

    def test_story_snapshot_omits_capture_reference_and_preserves_annotations(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            canvas = canvas_observability_fixture(collaboration_enabled=True)
            canvas.theater = TheaterManager(directory).theater("story_snapshot")
            canvas.doodles.has_visible_annotations.return_value = True
            canvas.doodles.snapshot_webp.return_value = b"annotated-png"
            session = self.make_observability_session()
            session.canvas_state_manager = canvas
            session.reference_manager = ReferenceManager(canvas.theater, story_state=StoryState())
            session.live_request_queue = MagicMock()

            self.assertTrue(session.send_agent_requested_observability(
                force=True, include_capture_reference=False,
            ))

            content = session.live_request_queue.send_content.call_args.args[0]
            self.assertEqual(content.role, "user")
            text = "\n".join(part.text for part in content.parts if part.text is not None)
            self.assertNotIn("[Canvas Capture]", text)
            self.assertNotIn("reference_images", text)
            self.assertIn("audience annotations", text)
            self.assertEqual(content.parts[-1].inline_data.data, b"annotated-png")
            self.assertFalse(canvas.theater.canvas_captures_dir().exists())

    def test_canvas_capture_includes_stamp_imagery(self) -> None:
        import io
        from PIL import Image
        from components.canvas.doodle_state import DoodleState

        with tempfile.TemporaryDirectory() as directory:
            image_path = Path(directory) / "scene.png"
            Image.new("RGB", (100, 100), (0, 0, 0)).save(image_path)

            theater = TheaterManager(directory).theater("capture_stamp")
            stamps_dir = theater.stamps_dir()
            stamps_dir.mkdir(parents=True, exist_ok=True)
            stamp_path = stamps_dir / "token.png"
            Image.new("RGBA", (20, 20), (0, 255, 0, 255)).save(stamp_path)

            canvas = canvas_observability_fixture(str(image_path), True)
            canvas.theater = theater
            canvas.doodles = DoodleState(MagicMock(), theater=theater)
            canvas.doodles.save_stamp({
                "type": "stamp",
                "id": "stamp-1",
                "stamp_id": "theater:capture_stamp:token.png",
                "url": "/theaters/capture_stamp/stamps/token.png",
                "name": "Token",
                "x": 0.5,
                "y": 0.5,
                "size": 80.0,
            })

            session = self.make_observability_session()
            session.canvas_state_manager = canvas
            session.reference_manager = ReferenceManager(canvas.theater, story_state=StoryState())
            session.live_request_queue = MagicMock()

            self.assertTrue(session.send_agent_requested_observability())
            content = session.live_request_queue.send_content.call_args.args[0]
            self.assertEqual(content.role, "user")
            self.assertIn("[Canvas Capture]: ", content.parts[0].text)
            capture_handle = content.parts[0].text.split("[Canvas Capture]: ", 1)[1].splitlines()[0]
            ref_mgr = ReferenceManager(canvas.theater, story_state=StoryState())
            capture_path = ref_mgr.get_canvas_capture_path(capture_handle)
            self.assertIsNotNone(capture_path)
            self.assertTrue(Path(capture_path).is_file())

            capture_bytes = Path(capture_path).read_bytes()
            self.assertEqual(capture_bytes, content.parts[-1].inline_data.data)

            with Image.open(io.BytesIO(capture_bytes)) as rendered:
                center_pixel = rendered.convert("RGB").getpixel((50, 50))
                # The green stamp imagery must appear in the saved canvas capture
                self.assertEqual(center_pixel, (0, 255, 0))

    def test_canvas_capture_without_collaboration_and_write_failure(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            image_path = Path(directory) / "scene.jpg"
            image_path.write_bytes(b"scene-image")
            canvas = canvas_observability_fixture(str(image_path))
            canvas.theater = TheaterManager(directory).theater("capture")
            session = self.make_observability_session()
            session.canvas_state_manager = canvas
            session.reference_manager = ReferenceManager(canvas.theater, story_state=StoryState())
            session.live_request_queue = MagicMock()
            self.assertTrue(session.send_agent_requested_observability())
            content = session.live_request_queue.send_content.call_args.args[0]
            capture_handle = content.parts[0].text.split("[Canvas Capture]: ", 1)[1].splitlines()[0]
            ref_mgr = ReferenceManager(canvas.theater, story_state=StoryState())
            capture_path = ref_mgr.get_canvas_capture_path(capture_handle)
            self.assertIsNotNone(capture_path)
            self.assertEqual(Path(capture_path).read_bytes(), b"scene-image")
            self.assertIn(f"<{capture_handle}> in create_image", content.parts[0].text)
            self.assertEqual(content.parts[-1].inline_data.mime_type, "image/jpeg")

            image_path.write_bytes(b"changed-scene")
            with patch("components.reference_manager.Path.write_bytes", side_effect=OSError("disk full")):
                self.assertTrue(session.send_agent_requested_observability())
            content = session.live_request_queue.send_content.call_args.args[0]
            self.assertNotIn("[Canvas Capture]", content.parts[0].text)
            self.assertEqual(content.parts[-1].inline_data.data, b"changed-scene")

    def test_canvas_capture_requires_reference_manager(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            image_path = Path(directory) / "private-scene.jpg"
            image_path.write_bytes(b"scene-image")
            canvas = canvas_observability_fixture(str(image_path))
            canvas.theater = TheaterManager(directory).theater("capture")
            session = self.make_observability_session()
            session.canvas_state_manager = canvas
            session.reference_manager = None
            session.image_tools = None
            session.live_request_queue = MagicMock()
            self.assertTrue(session.send_agent_requested_observability())
            content = session.live_request_queue.send_content.call_args.args[0]
            self.assertNotIn("[Canvas Capture]", content.parts[0].text)
            self.assertNotIn("private-scene.jpg", content.parts[0].text)
            self.assertFalse(canvas.theater.canvas_captures_dir().exists())
            self.assertEqual(content.parts[-1].inline_data.data, b"scene-image")

    def test_stopped_session_does_not_cache_observability(self) -> None:
        session = self.make_observability_session()
        session.live_request_queue = MagicMock()
        session.status = "stopped"
        self.assertFalse(session.send_agent_requested_observability())
        self.assertIsNone(session.last_canvas_state_sent)
        session.live_request_queue.send_content.assert_not_called()
        session.status = "active"
        self.assertTrue(session.send_agent_requested_observability())

    def test_canvas_observability_respects_startup_delay_and_interval(self) -> None:
        mock_agent = MagicMock()
        mock_agent.tools = []
        mock_runner = MagicMock()
        mock_runner.agent = mock_agent
        mock_runner.session_service = MagicMock()
        session = LiveAgentSession(
            canvas_state_manager=canvas_observability_fixture(),
            theater_id="test_observability_timing",
            runner=mock_runner,
            tool_bundle=MagicMock(),
            config={
                "live_agent": {
                    "observability_startup_delay": 10,
                    "observability_interval": 30,
                }
            },
        )
        session.live_request_queue = MagicMock()
        session.websockets.add(MagicMock())
        session.canvas_state_manager = canvas_observability_fixture()
        configure_observability_dependencies(session)

        session.observability_available_at = 110.0
        with patch("services.live_agent_manager.time.monotonic", return_value=100.0):
            self.assertFalse(session.send_canvas_state())

        with patch("services.live_agent_manager.time.monotonic", return_value=110.0):
            self.assertTrue(session.send_canvas_state())
        self.assertEqual(session.live_request_queue.send_content.call_count, 1)

        with patch("services.live_agent_manager.time.monotonic", return_value=139.0):
            self.assertFalse(session.send_canvas_state())

        session.canvas_state_manager.visual.shown_image_prompt = "A new scene"
        with patch("services.live_agent_manager.time.monotonic", return_value=140.0):
            self.assertTrue(session.send_canvas_state())
        self.assertEqual(session.live_request_queue.send_content.call_count, 2)

    def test_collaboration_toggle_observability_is_cooled_down_and_defers_periodic_update(self) -> None:
        mock_agent = MagicMock()
        mock_agent.tools = []
        mock_runner = MagicMock()
        mock_runner.agent = mock_agent
        mock_runner.session_service = MagicMock()
        session = LiveAgentSession(
            canvas_state_manager=canvas_observability_fixture(),
            theater_id="test_collaboration_observability",
            runner=mock_runner,
            tool_bundle=MagicMock(),
            config={
                "live_agent": {
                    "observability_interval": 30,
                    "collaboration_observability_cooldown": 5,
                }
            },
        )
        session.live_request_queue = MagicMock()
        session.websockets.add(MagicMock())
        session.canvas_state_manager = canvas_observability_fixture()
        configure_observability_dependencies(session)
        session.observability_available_at = 0.0

        with patch("services.live_agent_manager.time.monotonic", return_value=100.0):
            self.assertTrue(session.send_collaboration_toggle_observability())
        with patch("services.live_agent_manager.time.monotonic", return_value=102.0):
            self.assertFalse(session.send_collaboration_toggle_observability())
        with patch("services.live_agent_manager.time.monotonic", return_value=129.0):
            self.assertFalse(session.send_canvas_state())
        session.canvas_state_manager.visual.shown_image_prompt = "A new scene"
        with patch("services.live_agent_manager.time.monotonic", return_value=130.0):
            self.assertTrue(session.send_canvas_state())

        self.assertEqual(session.live_request_queue.send_content.call_count, 2)

    def test_agent_requested_observability_defers_the_next_regular_pulse(self) -> None:
        mock_theater = MagicMock(theater_id="test-theater")
        mock_theater.config = MagicMock(return_value={"cooldown_duration": 0})
        observability_tools = ObservabilityTools(mock_theater, MagicMock())
        mock_agent = MagicMock()
        mock_agent.tools = [SimpleNamespace(
            name="request_canvas_observability",
            func=observability_tools.request_canvas_observability,
        )]
        mock_runner = MagicMock()
        mock_runner.agent = mock_agent
        mock_runner.session_service = MagicMock()
        session = LiveAgentSession(
            canvas_state_manager=canvas_observability_fixture(),
            theater_id="test_agent_requested_observability",
            runner=mock_runner,
            tool_bundle=MagicMock(),
            config={"live_agent": {"observability_interval": 30}},
        )
        session.live_request_queue = MagicMock()
        session.websockets.add(MagicMock())
        with tempfile.NamedTemporaryFile(suffix=".png", delete=False) as image_file:
            image_file.write(b"canvas-image")
            image_path = image_file.name
        try:
            session.canvas_state_manager = canvas_observability_fixture(image_path=image_path)
            configure_observability_dependencies(session)
            session.observability_available_at = 0.0

            with patch("services.live_agent_manager.time.monotonic", return_value=100.0):
                self.assertIn("Current canvas state sent", observability_tools.request_canvas_observability())
            with patch("services.live_agent_manager.time.monotonic", return_value=129.0):
                self.assertFalse(session.send_canvas_state())
            session.canvas_state_manager.visual.shown_image_prompt = "A new scene"
            with patch("services.live_agent_manager.time.monotonic", return_value=130.0):
                self.assertTrue(session.send_canvas_state())

            first_content = session.live_request_queue.send_content.call_args_list[0].args[0]
            self.assertEqual(first_content.parts[1].inline_data.mime_type, "image/png")
            self.assertEqual(first_content.parts[1].inline_data.data, b"canvas-image")
            self.assertEqual(session.live_request_queue.send_content.call_count, 2)
        finally:
            os.remove(image_path)

    def test_agent_requested_observability_forced_sends_even_when_unchanged(self) -> None:
        mock_runner = MagicMock()
        mock_runner.agent = MagicMock(tools=[])
        mock_runner.session_service = MagicMock()
        session = LiveAgentSession(
            canvas_state_manager=canvas_observability_fixture(),
            theater_id="test_forced_observability",
            runner=mock_runner,
            tool_bundle=MagicMock(),
            config={"observability_tool": {"enabled": True}},
        )
        session.live_request_queue = MagicMock()
        with tempfile.NamedTemporaryFile(suffix=".png", delete=False) as image_file:
            image_file.write(b"forced-canvas-image")
            image_path = image_file.name
        try:
            session.canvas_state_manager = canvas_observability_fixture(image_path=image_path)
            configure_observability_dependencies(session)
            session.websockets.add(MagicMock())
            # First send (normal)
            self.assertTrue(session.send_agent_requested_observability())
            self.assertEqual(session.live_request_queue.send_content.call_count, 1)

            # Second send (normal, unchanged -> returns False)
            self.assertFalse(session.send_agent_requested_observability())
            self.assertEqual(session.live_request_queue.send_content.call_count, 1)

            # Third send (forced -> sends even though unchanged)
            self.assertTrue(session.send_agent_requested_observability(force=True))
            self.assertEqual(session.live_request_queue.send_content.call_count, 2)
        finally:
            os.remove(image_path)

    def test_agent_requested_observability_attaches_doodles_with_state(self) -> None:
        """The live model must receive the annotation before it can respond."""
        mock_runner = MagicMock()
        mock_runner.agent = MagicMock(tools=[])
        mock_runner.session_service = MagicMock()
        session = LiveAgentSession(
            canvas_state_manager=canvas_observability_fixture(),
            theater_id="test_observability_doodles",
            runner=mock_runner,
            tool_bundle=MagicMock(),
            config={"observability_tool": {"enabled": True}},
        )
        session.live_request_queue = MagicMock()
        session.websockets.add(MagicMock())
        canvas = canvas_observability_fixture(
            collaboration_enabled=True, doodles=[{"type": "draw"}],
        )
        canvas.doodles.snapshot_webp.return_value = b"annotated-png"
        session.canvas_state_manager = canvas
        configure_observability_dependencies(session)

        self.assertTrue(session.send_agent_requested_observability())

        content = session.live_request_queue.send_content.call_args.args[0]
        self.assertEqual(len(content.parts), 3)
        self.assertIn("audience annotations", content.parts[1].text)
        self.assertEqual(content.parts[2].inline_data.mime_type, "image/webp")
        self.assertEqual(content.parts[2].inline_data.data, b"annotated-png")
        canvas.doodles.snapshot_webp.assert_called_once_with(None)

    def test_agent_requested_observability_attaches_text_only_annotation(self) -> None:
        """Text without any stroke must still select the annotated composite."""
        mock_runner = MagicMock()
        mock_runner.agent = MagicMock(tools=[])
        mock_runner.session_service = MagicMock()
        session = LiveAgentSession(
            canvas_state_manager=canvas_observability_fixture(),
            theater_id="test_observability_text_annotation",
            runner=mock_runner,
            tool_bundle=MagicMock(),
            config={"observability_tool": {"enabled": True}},
        )
        session.live_request_queue = MagicMock()
        session.websockets.add(MagicMock())
        canvas = canvas_observability_fixture(
            collaboration_enabled=True,
            doodles=[{"type": "text", "text": "Secret door", "x": 0.2, "y": 0.3}],
        )
        canvas.doodles.snapshot_batches.return_value = []
        canvas.doodles.snapshot_webp.return_value = b"text-annotated-png"
        session.canvas_state_manager = canvas
        configure_observability_dependencies(session)

        self.assertTrue(session.send_agent_requested_observability())

        content = session.live_request_queue.send_content.call_args.args[0]
        self.assertEqual(len(content.parts), 3)
        self.assertIn("audience annotations", content.parts[1].text)
        self.assertEqual(content.parts[2].inline_data.data, b"text-annotated-png")
        canvas.doodles.has_visible_annotations.assert_called()
        canvas.doodles.snapshot_webp.assert_called_once_with(None)

    def test_doodle_snapshot_is_rendered_off_the_event_loop(self) -> None:
        async def run_test() -> None:
            mock_agent = MagicMock()
            mock_agent.tools = []
            mock_runner = MagicMock()
            mock_runner.agent = mock_agent
            mock_runner.session_service = MagicMock()
            session = LiveAgentSession(
                canvas_state_manager=canvas_observability_fixture(),
                theater_id="test_async_doodle_snapshot",
                runner=mock_runner,
                tool_bundle=MagicMock(),
                config={"observability_tool": {"enabled": True}},
            )
            session.live_request_queue = MagicMock()
            session.websockets.add(MagicMock())
            canvas = canvas_observability_fixture(
                collaboration_enabled=True, doodles=[{"type": "draw"}],
            )
            canvas.doodles.snapshot_webp.return_value = b"fake-png"
            session.canvas_state_manager = canvas
            configure_observability_dependencies(session)
            session._event_loop = asyncio.get_running_loop()

            self.assertTrue(session.send_canvas_state())
            # The regular observability text is sent immediately; the image is
            # produced in a worker and delivered separately.
            self.assertEqual(session.live_request_queue.send_content.call_count, 1)
            await asyncio.sleep(0.05)
            self.assertEqual(canvas.doodles.snapshot_webp.call_count, 1)
            self.assertEqual(session.live_request_queue.send_content.call_count, 2)

        asyncio.run(run_test())

    def test_no_canvas_captures_when_observability_tool_disabled_even_with_collaboration_on(self) -> None:
        from PIL import Image
        from components.canvas.doodle_state import DoodleState
        from components.reference_manager import ReferenceManager

        async def run_test() -> None:
            with tempfile.TemporaryDirectory() as directory:
                image_path = Path(directory) / "scene.png"
                Image.new("RGB", (80, 80), "black").save(image_path)
                theater = TheaterManager(directory).theater("no_captures")
                canvas = canvas_observability_fixture(str(image_path), collaboration_enabled=True)
                canvas.theater = theater
                canvas.doodles = DoodleState(MagicMock(), theater=theater)
                canvas.doodles.doodles = [
                    {"type": "draw", "x0": 0.1, "y0": 0.5, "x1": 0.9, "y1": 0.5, "color": "#ff0000", "size": 5},
                    {"type": "text", "id": "t1", "x": 0.2, "y": 0.2, "text": "Look here", "color": "#ffffff", "size": 24},
                ]
                for config in (
                    {"observability_tool": {"enabled": False}, "live_agent": {"enable_regular_observability": True, "observability_interval": 0, "collaboration_observability_cooldown": 0}},
                    {"live_agent": {"enable_regular_observability": True, "observability_interval": 0, "collaboration_observability_cooldown": 0}},
                ):
                    runner = MagicMock()
                    runner.agent = MagicMock(tools=[])
                    runner.session_service = MagicMock()
                    session = LiveAgentSession(
                        canvas_state_manager=canvas,
                        theater_id="no_captures",
                        runner=runner,
                        tool_bundle=MagicMock(),
                        config=config,
                    )
                    session.reference_manager = ReferenceManager(theater, story_state=StoryState())
                    session.live_request_queue = MagicMock()
                    session.websockets.add(MagicMock())
                    session.observability_available_at = 0.0
                    session._event_loop = asyncio.get_running_loop()

                    self.assertFalse(session.observability_tool_enabled)
                    self.assertFalse(session.send_agent_requested_observability(force=True))
                    self.assertTrue(session.send_canvas_state())
                    self.assertFalse(session.send_collaboration_toggle_observability())
                    await session._send_doodle_snapshot()
                    await asyncio.sleep(0.05)

                    inline_part = types.Part(inline_data=types.Blob(mime_type="image/png", data=b"raw-image"))
                    self.assertIsNone(session._save_canvas_capture(inline_part))
                    self.assertFalse(theater.canvas_captures_dir().exists())
                    self.assertEqual(session.reference_manager.available_canvas_captures(), {})
                    # Only the text-only regular observability update should have been sent, never an image.
                    for call in session.live_request_queue.send_content.call_args_list:
                        content = call.args[0]
                        self.assertFalse(any(part.inline_data is not None for part in content.parts))

        asyncio.run(run_test())

    def test_doodle_snapshot_discards_render_when_collaboration_disabled_mid_render(self) -> None:
        async def run_test() -> None:
            runner = MagicMock()
            runner.agent = MagicMock(tools=[])
            runner.session_service = MagicMock()
            canvas = canvas_observability_fixture(collaboration_enabled=True, doodles=[{"type": "draw"}])

            def disable_collab_during_render(_image_path: str | None) -> bytes:
                canvas.ui.viewer_collab_enabled = False
                return b"stale-doodle-webp"

            canvas.doodles.snapshot_webp.side_effect = disable_collab_during_render
            session = LiveAgentSession(
                canvas_state_manager=canvas,
                theater_id="race_collab",
                runner=runner,
                tool_bundle=MagicMock(),
                config={"observability_tool": {"enabled": True}},
            )
            session.live_request_queue = MagicMock()
            session.websockets.add(MagicMock())

            await session._send_doodle_snapshot()
            session.live_request_queue.send_content.assert_not_called()

        asyncio.run(run_test())

    def test_collaboration_toggle_observability_suppresses_when_session_stopped(self) -> None:
        runner = MagicMock()
        runner.agent = MagicMock(tools=[])
        runner.session_service = MagicMock()
        canvas = canvas_observability_fixture(collaboration_enabled=True, doodles=[{"type": "draw"}])
        session = LiveAgentSession(
            canvas_state_manager=canvas,
            theater_id="stopped_collab",
            runner=runner,
            tool_bundle=MagicMock(),
            config={"observability_tool": {"enabled": True}},
        )
        session.live_request_queue = MagicMock()
        session.websockets.add(MagicMock())
        session.status = "stopped"
        session._schedule_doodle_snapshot = MagicMock()

        self.assertFalse(session.send_collaboration_toggle_observability())
        session.live_request_queue.send_content.assert_not_called()
        session._schedule_doodle_snapshot.assert_not_called()

    def test_usage_tracking_and_db_flushing(self) -> None:
        mock_agent = MagicMock()
        mock_agent.tools = []
        mock_runner = MagicMock()
        mock_db = MagicMock()
        mock_runner.agent = mock_agent
        mock_runner.session_service = MagicMock()
        mock_db.get_deployment.return_value = {"user_id": 123}
        mock_db.record_user_usage.return_value = {"credits": 1.0}

        session = LiveAgentSession(
            canvas_state_manager=canvas_observability_fixture(),
            theater_id="test_usage",
            runner=mock_runner,
            tool_bundle=MagicMock(),
            database_manager=mock_db,
        )

        # 1. Record image created -> triggers immediate flush
        session.record_image_created("path/to/img.jpg")
        self.assertEqual(session.images_created_count, 1)
        kwargs = mock_db.record_user_usage.call_args.kwargs
        self.assertEqual(kwargs["user_id"], 123)
        self.assertEqual(kwargs["voice_minutes"], 0.0)
        self.assertEqual(kwargs["images_created"], 1)
        self.assertEqual(kwargs["music_created"], 0)
        self.assertEqual(kwargs["story_plans"], 0)
        self.assertTrue(kwargs["idempotency_key"].startswith("live-usage:test_usage:"))
        mock_db.record_user_usage.reset_mock()

        # 2. Record music created -> triggers immediate flush
        session.record_music_created("path/to/track.mp3")
        self.assertEqual(session.music_created_count, 1)
        kwargs = mock_db.record_user_usage.call_args.kwargs
        self.assertEqual(kwargs["user_id"], 123)
        self.assertEqual(kwargs["voice_minutes"], 0.0)
        self.assertEqual(kwargs["images_created"], 0)
        self.assertEqual(kwargs["music_created"], 1)
        self.assertEqual(kwargs["story_plans"], 0)
        self.assertTrue(kwargs["idempotency_key"].startswith("live-usage:test_usage:"))
        mock_db.record_user_usage.reset_mock()

        # Input audio remains diagnostic usage and never triggers a debit.
        session.record_audio_input(96000)
        self.assertAlmostEqual(session.voice_minutes, 96000 / 1920000.0)
        session.flush_usage_to_db()
        mock_db.record_user_usage.assert_not_called()

        session.record_live_agent_tool_calls(3)
        self.assertEqual(session.get_usage()["live_agent_tool_calls"], 3)
        kwargs = mock_db.record_user_usage.call_args.kwargs
        self.assertEqual(kwargs["user_id"], 123)
        self.assertEqual(kwargs["voice_minutes"], 0.0)
        self.assertEqual(kwargs["live_agent_tool_calls"], 3)
        self.assertEqual(kwargs["images_created"], 0)
        self.assertEqual(kwargs["music_created"], 0)
        self.assertEqual(kwargs["story_plans"], 0)
        self.assertEqual(kwargs["interactive_canvas_used"], 0)
        self.assertTrue(kwargs["idempotency_key"].startswith("live-usage:test_usage:"))
        mock_db.record_user_usage.reset_mock()

        # 4. Record interactive canvas used -> triggers immediate flush
        session.record_interactive_canvas_used()
        self.assertEqual(session.interactive_canvas_used_count, 1)
        kwargs = mock_db.record_user_usage.call_args.kwargs
        self.assertEqual(kwargs["user_id"], 123)
        self.assertEqual(kwargs["interactive_canvas_used"], 1)
        self.assertEqual(kwargs["sound_effects_used"], 0)
        mock_db.record_user_usage.reset_mock()

        # 4b. Record sound effect used -> triggers immediate flush
        session.record_sound_effect_used("/theaters/test_usage/output/sound_effects/boom.mp3")
        self.assertEqual(session.sound_effects_used_count, 1)
        kwargs = mock_db.record_user_usage.call_args.kwargs
        self.assertEqual(kwargs["user_id"], 123)
        self.assertEqual(kwargs["sound_effects_used"], 1)
        mock_db.record_user_usage.reset_mock()

        # 5. Check get_usage dictionary
        usage = session.get_usage()
        self.assertEqual(usage["theater_id"], "test_usage")
        self.assertEqual(usage["owner_user_id"], 123)
        self.assertEqual(usage["images_created"], 1)
        self.assertEqual(usage["music_created"], 1)
        self.assertEqual(usage["story_plans"], 0)
        self.assertEqual(usage["interactive_canvas_used"], 1)
        self.assertEqual(usage["sound_effects_used"], 1)

        session.record_story_plan_completed()
        self.assertEqual(session.story_plans_count, 1)
        kwargs = mock_db.record_user_usage.call_args.kwargs
        self.assertEqual(kwargs["story_plans"], 1)
        self.assertEqual(usage["total_audio_bytes"], 96000)

    def test_sound_effect_tool_callback_records_and_flushes_usage(self) -> None:
        class FakeSoundEffectTools:
            def __init__(self) -> None:
                self.on_sound_effect_used: Callable[[str], None] | None = None

            def sound_effect_tool(self, prompt: str) -> str:
                return prompt

        sound_tools = FakeSoundEffectTools()
        mock_db = MagicMock()
        mock_db.get_deployment.return_value = {"user_id": 123}
        mock_db.record_user_usage.return_value = {"credits": 9.8}
        mock_runner = MagicMock()
        mock_runner.agent = MagicMock(
            tools=[SimpleNamespace(name="sound_effect_tool", func=sound_tools.sound_effect_tool)]
        )
        mock_runner.session_service = MagicMock()
        session = LiveAgentSession(
            canvas_state_manager=canvas_observability_fixture(),
            theater_id="test_sfx_usage",
            runner=mock_runner,
            tool_bundle=MagicMock(),
            database_manager=mock_db,
        )
        self.assertIsNotNone(sound_tools.on_sound_effect_used)
        sound_tools.on_sound_effect_used("/theaters/test_sfx_usage/output/sound_effects/chime.mp3")
        self.assertEqual(session.sound_effects_used_count, 1)
        kwargs = mock_db.record_user_usage.call_args.kwargs
        self.assertEqual(kwargs["user_id"], 123)
        self.assertEqual(kwargs["sound_effects_used"], 1)

    def test_completed_image_flushes_usage_after_agent_failure(self):
        class ImageTools:
            def __init__(self):
                self.reference_manager: ReferenceManager | None = None
                self.on_image_created = None

            def create_image(self, prompt):
                return prompt

        class FailingRunner:
            app_name = "test-app"

            def __init__(self, image_tools):
                self.agent = MagicMock(
                    tools=[SimpleNamespace(name="create_image", func=image_tools.create_image)]
                )
                self.session_service = MagicMock()
                self.session_service.get_session = AsyncMock(return_value=object())

            async def run_live(self, **_kwargs):
                if False:
                    yield None
                raise RuntimeError("agent died")

        async def run_test():
            image_tools = ImageTools()
            mock_db = MagicMock()
            mock_db.get_deployment.return_value = {"user_id": 123}
            mock_db.record_user_usage.return_value = {"credits": 1.0}
            session = LiveAgentSession(
                canvas_state_manager=canvas_observability_fixture(),
                theater_id="late_image_usage",
                runner=FailingRunner(image_tools),
                tool_bundle=MagicMock(),
                database_manager=mock_db,
            )

            await session._run_downstream()
            self.assertEqual(session.status, "stopped")

            # Image generation runs in a separate thread. It may finish after
            # the live agent has failed and closed its request queue.
            image_tools.on_image_created("path/to/late-image.jpg")

            self.assertEqual(session.images_created_count, 1)
            kwargs = mock_db.record_user_usage.call_args.kwargs
            self.assertEqual(kwargs["user_id"], 123)
            self.assertEqual(kwargs["images_created"], 1)
            self.assertTrue(
                kwargs["idempotency_key"].startswith("live-usage:late_image_usage:")
            )

        asyncio.run(run_test())

    def test_character_voicing_adds_usage_for_each_completed_planner_turn(self):
        mock_agent = MagicMock()
        mock_agent.tools = []
        mock_runner = MagicMock()
        mock_runner.agent = mock_agent
        mock_runner.session_service = MagicMock()
        mock_db = MagicMock()
        mock_db.get_deployment.return_value = {"user_id": 123}
        mock_db.record_user_usage.return_value = {"credits": 5.0}
        session = LiveAgentSession(
            canvas_state_manager=canvas_observability_fixture(),
            theater_id="test_voiced_usage",
            runner=mock_runner,
            tool_bundle=MagicMock(),
            database_manager=mock_db,
            config={"story_planning": {"adventure_mode": True, "character_voicing": True}},
        )

        session.record_story_plan_completed()

        kwargs = mock_db.record_user_usage.call_args.kwargs
        self.assertEqual(kwargs["story_plans"], 1)
        self.assertEqual(kwargs["character_voiced_turns"], 1)
        self.assertEqual(session.get_usage()["character_voiced_turns"], 1)

    def test_disabled_character_voicing_does_not_add_usage(self):
        mock_runner = MagicMock()
        mock_runner.agent = MagicMock(tools=[])
        mock_runner.session_service = MagicMock()
        mock_db = MagicMock()
        mock_db.get_deployment.return_value = {"user_id": 123}
        mock_db.record_user_usage.return_value = {"credits": 5.0}
        session = LiveAgentSession(
            canvas_state_manager=canvas_observability_fixture(),
            theater_id="test_unvoiced_usage",
            runner=mock_runner,
            tool_bundle=MagicMock(),
            database_manager=mock_db,
            config={"story_planning": {"adventure_mode": True, "character_voicing": False}},
        )

        session.record_story_plan_completed()

        self.assertFalse(session.character_voicing_enabled)
        self.assertEqual(mock_db.record_user_usage.call_args.kwargs["character_voiced_turns"], 0)

        # Narration voicing enabled debits character_voiced_turns
        mock_db.reset_mock()
        session_narration = LiveAgentSession(
            canvas_state_manager=canvas_observability_fixture(),
            theater_id="test_narration_usage",
            runner=mock_runner,
            tool_bundle=MagicMock(),
            database_manager=mock_db,
            config={"story_planning": {"adventure_mode": True, "character_voicing": False, "narration_voicing": True}},
        )
        session_narration.record_story_plan_completed()
        self.assertTrue(session_narration.narration_voicing_enabled)
        self.assertEqual(mock_db.record_user_usage.call_args.kwargs["character_voiced_turns"], 1)

        # Legacy speech.narration_voicing is ignored; only story_planning.narration_voicing applies
        mock_db.reset_mock()
        session_speech_only = LiveAgentSession(
            canvas_state_manager=canvas_observability_fixture(),
            theater_id="test_speech_narration_ignored",
            runner=mock_runner,
            tool_bundle=MagicMock(),
            database_manager=mock_db,
            config={
                "story_planning": {"adventure_mode": True, "character_voicing": False, "narration_voicing": False},
                "speech": {"narration_voicing": True},
            },
        )
        session_speech_only.record_story_plan_completed()
        self.assertFalse(session_speech_only.narration_voicing_enabled)
        self.assertEqual(mock_db.record_user_usage.call_args.kwargs["character_voiced_turns"], 0)

    def test_inject_tool_definitions(self) -> None:
        import asyncio
        from tools.tool_bundle import ToolBundle

        def sample_tool(query: str) -> str:
            """Sample search tool."""
            return query

        tool_bundle = ToolBundle([sample_tool])
        mock_agent = MagicMock()
        mock_runner = MagicMock()
        mock_runner.agent = mock_agent
        mock_runner.session_service = MagicMock()

        session = LiveAgentSession(
            canvas_state_manager=canvas_observability_fixture(),
            theater_id="test_inject",
            runner=mock_runner,
            tool_bundle=tool_bundle,
        )
        session.canvas_state_manager = canvas_observability_fixture()
        configure_observability_dependencies(session)
        session.live_request_queue = MagicMock()
        mock_ws = MagicMock()
        asyncio.run(session.add_websocket(mock_ws))
        session.live_request_queue.send_content.reset_mock()

        res = session.inject_tool_definitions()
        self.assertTrue(res)
        session.live_request_queue.send_content.assert_called_once()
        args, _ = session.live_request_queue.send_content.call_args
        content = args[0]
        self.assertIn("sample_tool", content.parts[0].text)

    def test_live_tool_reminder_only_sends_during_post_vad_tool_window(self) -> None:
        mock_runner = MagicMock()
        mock_runner.agent = MagicMock()
        mock_runner.session_service = MagicMock()
        session = LiveAgentSession(
            canvas_state_manager=canvas_observability_fixture(),
            theater_id="test_tool_reminder",
            runner=mock_runner,
            tool_bundle=None,
        )
        session.canvas_state_manager = canvas_observability_fixture()
        configure_observability_dependencies(session)
        session.live_request_queue = MagicMock()
        session.live_request_queue.live_tool_window_active = True
        mock_ws = MagicMock()

        asyncio.run(session.add_websocket(mock_ws))
        session.live_request_queue.send_content.reset_mock()

        self.assertTrue(session.send_live_tool_reminder())
        content = session.live_request_queue.send_content.call_args.args[0]
        self.assertIn("tool-call budget", content.parts[0].text)
        self.assertIn("Current image: none | Current music: none", content.parts[0].text)

        session.canvas_state_manager.visual.shown_image_path = "/private/images/secret.png"
        session.canvas_state_manager.visual.shown_image_prompt = "A storm-lit lighthouse"
        session.canvas_state_manager.audio.current_music_id = "storm_theme"
        session.canvas_state_manager.audio.music_paused = False
        session.live_request_queue.send_content.reset_mock()
        self.assertTrue(session.send_live_tool_reminder())
        content = session.live_request_queue.send_content.call_args.args[0]
        self.assertIn(
            "Current image: A storm-lit lighthouse | Current music: storm_theme",
            content.parts[0].text,
        )
        self.assertNotIn("secret.png", content.parts[0].text)

        session.canvas_state_manager.audio.music_paused = True
        session.live_request_queue.send_content.reset_mock()
        self.assertTrue(session.send_live_tool_reminder())
        content = session.live_request_queue.send_content.call_args.args[0]
        self.assertIn("Current music: storm_theme (paused)", content.parts[0].text)

        session.live_request_queue.live_tool_window_active = False
        session.live_request_queue.send_content.reset_mock()
        self.assertFalse(session.send_live_tool_reminder())
        session.live_request_queue.send_content.assert_not_called()

    def test_enable_tool_injection_flag_default(self):
        async def run_test():
            default_runner = MagicMock()
            default_runner.agent = MagicMock()
            default_runner.session_service = MagicMock()
            session_default = LiveAgentSession(
                canvas_state_manager=canvas_observability_fixture(),
                theater_id="test_flag_default",
                runner=default_runner,
                tool_bundle=MagicMock(),
            )
            self.assertFalse(session_default.enable_tool_injection)
            session_default.start_background_tasks()
            self.assertIsNone(session_default.tool_injection_task)
            self.assertIsNotNone(session_default.live_tool_reminder_task)
            if session_default.downstream_task:
                session_default.downstream_task.cancel()
            if session_default.refresh_task:
                session_default.refresh_task.cancel()
            if session_default.live_tool_reminder_task:
                session_default.live_tool_reminder_task.cancel()

            enabled_runner = MagicMock()
            enabled_runner.agent = MagicMock()
            enabled_runner.session_service = MagicMock()
            session_enabled = LiveAgentSession(
                canvas_state_manager=canvas_observability_fixture(),
                theater_id="test_flag_enabled",
                runner=enabled_runner,
                tool_bundle=MagicMock(),
                config={"live_agent": {"enable_tool_injection": True}},
            )

            self.assertTrue(session_enabled.enable_tool_injection)
            session_enabled.start_background_tasks()
            self.assertIsNotNone(session_enabled.tool_injection_task)
            self.assertIsNotNone(session_enabled.live_tool_reminder_task)
            if session_enabled.downstream_task:
                session_enabled.downstream_task.cancel()
            if session_enabled.refresh_task:
                session_enabled.refresh_task.cancel()
            if session_enabled.tool_injection_task:
                session_enabled.tool_injection_task.cancel()
            if session_enabled.live_tool_reminder_task:
                session_enabled.live_tool_reminder_task.cancel()



    def test_remove_websocket_saves_named_elements_to_session_state(self):
        async def run_test():
            session = LiveAgentSession.__new__(LiveAgentSession)
            session.theater_id = "theater_drop"
            session.ws_lock = asyncio.Lock()
            session.websockets = set()
            session.websocket_user_ids = {}
            session.flush_usage_to_db = MagicMock()

            mock_ws = MagicMock()
            session.websockets.add(mock_ws)

            mock_story_planning_tools = MagicMock()
            session.story_planning_tools = mock_story_planning_tools

            await session.remove_websocket(mock_ws)
            mock_story_planning_tools.save_to_session_state.assert_called_once()

        asyncio.run(run_test())

    def test_remove_websocket_preserves_stopped_status(self):
        async def run_test():
            session = LiveAgentSession.__new__(LiveAgentSession)
            session.theater_id = "theater_stopped_test"
            session.ws_lock = asyncio.Lock()
            session.websockets = set()
            session.websocket_user_ids = {}
            session.flush_usage_to_db = MagicMock()
            session.story_planning_tools = None
            session.status = "stopped"

            mock_ws = MagicMock()
            session.websockets.add(mock_ws)

            await session.remove_websocket(mock_ws)

            # status should NOT be reset to 'ready' when session is stopped
            self.assertEqual(session.status, "stopped")

        asyncio.run(run_test())

    def test_is_alive_property(self):
        session = LiveAgentSession.__new__(LiveAgentSession)
        session.status = "ready"
        session.downstream_task = None
        # Before tasks are started, status='ready' is considered alive
        self.assertTrue(session.is_alive)

        # Mock a running task
        mock_task = MagicMock()
        mock_task.done.return_value = False
        session.downstream_task = mock_task
        self.assertTrue(session.is_alive)

        # When task is done
        mock_task.done.return_value = True
        self.assertFalse(session.is_alive)

        # When status is stopped
        mock_task.done.return_value = False
        session.status = "stopped"
        self.assertFalse(session.is_alive)

    def test_reconnection_after_downstream_error_creates_fresh_session_on_attempt_1(self):
        async def run_test():
            from unittest.mock import AsyncMock, patch

            mock_agent = MagicMock()
            mock_agent.tools = []

            mock_runner = MagicMock()
            mock_runner.app_name = "test_app"
            mock_runner.agent = mock_agent

            call_count = 0
            async def mock_run_live(*args, **kwargs):
                nonlocal call_count
                call_count += 1
                if call_count == 1:
                    raise RuntimeError("Gemini Live Disconnected")
                else:
                    while True:
                        await asyncio.sleep(1)
                        yield MagicMock()

            mock_runner.run_live = MagicMock(side_effect=mock_run_live)
            mock_session_service = MagicMock()
            mock_session_service.get_session = AsyncMock(return_value=None)
            mock_session_service.create_session = AsyncMock()
            mock_runner.session_service = mock_session_service

            with patch("services.live_agent_manager.create_tool_bundle_for_session"), \
                 patch("services.live_agent_manager.create_agent", return_value=mock_agent), \
                 patch("services.live_agent_manager.Runner", return_value=mock_runner):

                from services.live_agent_manager import LiveAgentSessionManager, TheaterManager
                manager = LiveAgentSessionManager(
                    music_catalog=MagicMock(spec=MusicCatalog), sound_effects_catalog=MagicMock(spec=SoundEffectsCatalog),
            decision_provider=MagicMock(spec=DecisionProvider),
                    canvas_state_service=MagicMock(spec=CanvasStateService),
                    theater_manager=TheaterManager(),
                    database_manager=MagicMock()
                )

                # Initial session
                session1 = manager.get_or_create_session(theater_id="test_reconnect")
                mock_ws1 = MagicMock()
                mock_ws1.send_text = AsyncMock()
                await session1.add_websocket(mock_ws1)

                # Allow downstream task to hit the error and close
                await asyncio.sleep(0.05)

                self.assertEqual(session1.status, "stopped")
                self.assertFalse(session1.is_alive)

                # Client disconnects upon error
                await session1.remove_websocket(mock_ws1)
                self.assertEqual(session1.status, "stopped")

                # First reconnection attempt:
                session_reconnect_1 = manager.get_or_create_session(theater_id="test_reconnect")
                self.assertIsNot(session_reconnect_1, session1)
                self.assertTrue(session_reconnect_1.is_alive)

                # Allow second downstream task to run
                await asyncio.sleep(0.05)
                self.assertEqual(call_count, 2)

                # Clean up background tasks
                session_reconnect_1.close()

        asyncio.run(run_test())

    def test_animation_ready_callback_sends_system_notification(self) -> None:
        mock_agent = MagicMock()
        mock_animation_tools = MagicMock()
        mock_agent.tools = []

        with patch("services.live_agent_manager.get_bound_tool_instance") as mock_get_tool:
            def side_effect(agent: MagicMock, tool_name: str) -> MagicMock | None:
                if tool_name == "play_animation":
                    return mock_animation_tools
                return None
            mock_get_tool.side_effect = side_effect

            session = LiveAgentSession(
                canvas_state_manager=canvas_observability_fixture(),
                theater_id="test_anim_notif",
                runner=MagicMock(agent=mock_agent, session_service=MagicMock()),
                tool_bundle=MagicMock(),
            )
            session.send_notification = MagicMock()

            # Verify on_animation_ready callback was registered
            self.assertIsNotNone(mock_animation_tools.on_animation_ready)
            self.assertIsNotNone(mock_animation_tools.on_animation_created)

            # Trigger callback
            mock_animation_tools.on_animation_ready("anim_123", "layered")

            # Check that notification was sent
            session.send_notification.assert_called_once()
            content_arg = session.send_notification.call_args.args[0]
            self.assertIn("anim_123", content_arg.parts[0].text)
            self.assertIn("layered", content_arg.parts[0].text)
            self.assertIn("ready to play", content_arg.parts[0].text)

    def test_session_binds_notepad_and_reference_tools_and_passes_to_format_canvas_state(self) -> None:
        mock_agent = MagicMock()
        mock_agent.tools = []
        mock_notepad_tools = MagicMock()
        mock_reference_tools = MagicMock()
        mock_image_tools = MagicMock(spec=ImageTools)
        mock_manager = MagicMock(spec=ReferenceManager)
        mock_image_tools.reference_manager = mock_manager

        with patch("services.live_agent_manager.get_bound_tool_instance") as mock_get_tool:
            def side_effect(agent: MagicMock, tool_name: str) -> MagicMock | None:
                if tool_name == "create_image":
                    return mock_image_tools
                if tool_name == "update_sticky_note":
                    return mock_notepad_tools
                if tool_name in ("create_or_update_character", "create_character", "update_character"):
                    return mock_reference_tools
                return None

            mock_get_tool.side_effect = side_effect

            session = LiveAgentSession(
                canvas_state_manager=canvas_observability_fixture(),
                theater_id="test_notepad_char_tools",
                runner=MagicMock(agent=mock_agent, session_service=MagicMock()),
                tool_bundle=MagicMock(),
                config={"live_agent": {"observability_startup_delay": 0}},
            )
            self.assertIs(session.notepad_tools, mock_notepad_tools)
            self.assertIs(session.reference_tools, mock_reference_tools)
            self.assertIs(session.character_tools, mock_reference_tools)
            self.assertIs(session.reference_manager, mock_manager)

            session.live_request_queue = MagicMock()
            session.websockets.add(MagicMock())
            session.canvas_state_manager = canvas_observability_fixture()
            session.observability_available_at = 0.0

            with patch("services.live_agent_manager.format_canvas_state") as mock_format_canvas_state:
                mock_format_canvas_state.return_value = "Formatted Canvas State"
                with patch("services.live_agent_manager.time.monotonic", return_value=10.0):
                    self.assertTrue(session.send_canvas_state())

                mock_format_canvas_state.assert_called_once_with(
                    session.canvas_state_manager,
                    mock_manager,
                )


def make_live_game_session(game: GameState) -> LiveAgentSession:
    tool = GameTool(game)
    bundle = ToolBundle([tool.take_game_action])
    provider = GeminiLiveAgentProvider()
    runner = MagicMock(agent=SimpleNamespace(tools=bundle.tools), session_service=MagicMock())
    session = LiveAgentSession("game", runner, bundle, canvas_state_manager=canvas_observability_fixture(), provider=provider)
    session.send_canvas_state = MagicMock()
    session.flush_usage_to_db = MagicMock()
    return session


def test_player_game_action_wakes_live_after_notification_budget_expires(tmp_path: Path) -> None:
    async def run() -> None:
        game = make_game(tmp_path, exchange_definition())
        session = make_live_game_session(game)
        blocker = asyncio.Event()
        with patch.object(session, "_run_downstream", side_effect=blocker.wait), \
                patch.object(session, "_run_canvas_refresh", side_effect=blocker.wait), \
                patch.object(session, "_run_viewer_suggestion_loop", side_effect=blocker.wait):
            session.start_background_tasks()
        try:
            session.live_request_queue.send_user_input(types.Content(parts=[types.Part(text="earlier input")]))
            await session.live_request_queue.get()
            session.live_request_queue.record_model_tool_calls(3)
            # The HTTP endpoint applies actions from its worker thread.
            await asyncio.to_thread(game.act, GameAction(name="player_place", arguments={"item": "red"}, revision=0))
            request = await asyncio.wait_for(session.live_request_queue.get(), timeout=1)
            text = request.content.parts[0].text
            assert request.content.role == "user"
            assert "[Player Game Action]" in text
            event = json.loads(text.split("\n")[-1])
            assert event["action"]["name"] == "player_place"
            assert event["receipt"]["revision"] == 1
            assert event["receipt"]["state"]["table"]["player"] == ["red"]
            assert not game.pending_story_actions()
            assert session.live_request_queue.live_tool_window_active
        finally:
            session.close()
            await asyncio.sleep(0)
        assert game.on_player_action is None

    asyncio.run(run())


def test_pending_game_actions_are_replayed_when_session_starts(tmp_path: Path) -> None:
    async def run() -> None:
        game = make_game(tmp_path, exchange_definition())
        game.act(GameAction(name="player_place", arguments={"item": "red"}, revision=0))
        assert len(game.pending_story_actions()) == 1
        session = make_live_game_session(game)
        blocker = asyncio.Event()
        with patch.object(session, "_run_downstream", side_effect=blocker.wait), \
                patch.object(session, "_run_canvas_refresh", side_effect=blocker.wait), \
                patch.object(session, "_run_viewer_suggestion_loop", side_effect=blocker.wait):
            session.start_background_tasks()
            # Starting again before replay dispatch must not queue the move twice.
            session.start_background_tasks()
        try:
            request = await asyncio.wait_for(session.live_request_queue.get(), timeout=1)
            assert "[Player Game Action]" in request.content.parts[0].text
            assert not game.pending_story_actions()
            assert session.live_request_queue._current_user_input_queue.empty()
        finally:
            session.close()
            await asyncio.sleep(0)
        game.act(GameAction(name="player_finalize", revision=1))
        assert len(game.pending_story_actions()) == 1

    asyncio.run(run())


def test_exploratory_actions_do_not_wake_live(tmp_path: Path) -> None:
    definition = exchange_definition()
    definition.transitions["player_place"].triggering = False
    game = make_game(tmp_path, definition)
    session = make_live_game_session(game)
    game.on_player_action = session._handle_player_game_action
    session.send_user_content = MagicMock(return_value=True)
    game.act(GameAction(name="player_place", arguments={"item": "red"}, revision=0))
    session.send_user_content.assert_not_called()
    assert not game.pending_story_actions()
    session.close()


@patch("services.live_agent_manager.logger")
@patch("services.live_agent_manager.LiveAgentSession._get_database")
def test_flush_usage_stops_session_on_credit_exhaustion(
    mock_get_database: MagicMock, _mock_logger: MagicMock,
) -> None:
    mock_runner = MagicMock()
    mock_session_service = MagicMock()
    mock_agent = MagicMock()
    mock_db = MagicMock()
    mock_runner.agent = mock_agent
    mock_runner.session_service = mock_session_service
    mock_get_database.return_value = mock_db
    mock_db.get_deployment.return_value = {"user_id": 10}

    session = LiveAgentSession(
        theater_id="t_exhaust",
        runner=mock_runner,
        tool_bundle=MagicMock(),
        canvas_state_manager=MagicMock(notepad=MagicMock(spec=Notepad)),
    )
    session.unbilled_live_agent_tool_calls = 1
    session.close = MagicMock()

    # Database record_user_usage returns credits <= 0
    mock_db.record_user_usage.return_value = {"id": 10, "credits": 0.0}

    session.flush_usage_to_db()

    kwargs = mock_db.record_user_usage.call_args.kwargs
    assert kwargs["user_id"] == 10
    assert kwargs["voice_minutes"] == 0.0
    assert kwargs["live_agent_tool_calls"] == 1
    assert kwargs["images_created"] == 0
    assert kwargs["idempotency_key"].startswith("live-usage:t_exhaust:")
    # Verify close was invoked due to 0 remaining credits
    session.close.assert_called_once()


def test_run_downstream_unexpected_eof_notifies_ui_and_closes_session() -> None:
    from collections.abc import AsyncGenerator

    mock_agent = MagicMock()
    mock_agent.tools = []
    mock_runner = MagicMock()
    mock_runner.app_name = "test_app"
    mock_runner.agent = mock_agent
    mock_runner.session_service = MagicMock()
    mock_runner.session_service.get_session = AsyncMock(return_value=MagicMock())

    async def finite_events() -> AsyncGenerator[Event, None]:
        if False:
            yield Event(author="narratron_agent")

    provider = MagicMock(spec=LiveAgentProvider)
    provider.id = "test"
    provider.background_content_is_partial = False
    provider.requires_tool_reminders = False
    provider.tool_results_bypass_input_window = False
    provider.run_live.return_value = finite_events()

    canvas_state_manager = MagicMock()
    session = LiveAgentSession(
        theater_id="eof_theater",
        runner=mock_runner,
        tool_bundle=MagicMock(),
        canvas_state_manager=canvas_state_manager,
        provider=provider,
    )
    session.broadcast_text = AsyncMock()

    asyncio.run(session._run_downstream())

    canvas_state_manager.tool_response.set_agent_thought.assert_called_once_with("wandering")
    session.broadcast_text.assert_awaited_once_with(json.dumps({
        "type": "agent_failed",
        "detail": "Narratron lost its train of thought and stopped.",
    }))
    assert session.status == "stopped"


def test_stopped_session_rejects_realtime_and_activity_input_even_with_socket() -> None:
    mock_agent = MagicMock()
    mock_agent.tools = []
    mock_runner = MagicMock()
    mock_runner.app_name = "test_app"
    mock_runner.agent = mock_agent
    mock_runner.session_service = MagicMock()

    session = LiveAgentSession(
        theater_id="stopped_input",
        runner=mock_runner,
        tool_bundle=MagicMock(),
        canvas_state_manager=canvas_observability_fixture(),
    )
    session.websockets.add(MagicMock())
    session.status = "stopped"

    assert session.send_activity_start() is False
    assert session.send_realtime(types.Blob(mime_type="audio/pcm;rate=16000", data=b"\x00\x00")) is False
    assert session.send_activity_end() is False


def test_run_downstream_logs_warning_when_user_turn_completes_without_tool_calls(
    caplog: pytest.LogCaptureFixture,
) -> None:
    from collections.abc import AsyncGenerator

    mock_agent = MagicMock()
    mock_agent.tools = []
    mock_runner = MagicMock()
    mock_runner.app_name = "test_app"
    mock_runner.agent = mock_agent
    mock_runner.session_service = MagicMock()
    mock_runner.session_service.get_session = AsyncMock(return_value=MagicMock())

    async def no_tool_turn_events() -> AsyncGenerator[Event, None]:
        yield Event(
            author="narratron_agent",
            turn_complete=True,
            interaction_status=types.InteractionStatus.IDLE,
        )

    provider = MagicMock(spec=LiveAgentProvider)
    provider.id = "test"
    provider.background_content_is_partial = False
    provider.requires_tool_reminders = False
    provider.tool_results_bypass_input_window = False
    provider.run_live.return_value = no_tool_turn_events()

    session = LiveAgentSession(
        theater_id="silent_turn",
        runner=mock_runner,
        tool_bundle=MagicMock(),
        canvas_state_manager=canvas_observability_fixture(),
        provider=provider,
    )
    session.broadcast_text = AsyncMock()
    session.live_request_queue._user_input_turn_id = 1

    with caplog.at_level("WARNING", logger="services.live_agent_manager"):
        asyncio.run(session._run_downstream())

    assert any(
        "completed with no tool calls" in record.getMessage()
        for record in caplog.records
    )


def test_run_downstream_nudges_once_when_turn_returns_plain_text_without_tools() -> None:
    from collections.abc import AsyncGenerator

    mock_agent = MagicMock()
    mock_agent.tools = []
    mock_runner = MagicMock()
    mock_runner.app_name = "test_app"
    mock_runner.agent = mock_agent
    mock_runner.session_service = MagicMock()
    mock_runner.session_service.get_session = AsyncMock(return_value=MagicMock())

    async def text_only_events() -> AsyncGenerator[Event, None]:
        yield Event(
            author="narratron_agent",
            content=types.Content(role="model", parts=[types.Part(text="I will draw a castle.")]),
        )
        yield Event(
            author="narratron_agent",
            turn_complete=True,
            interaction_status=types.InteractionStatus.IDLE,
        )
        # Second empty completion in the same user turn must not trigger a second nudge.
        yield Event(
            author="narratron_agent",
            turn_complete=True,
            interaction_status=types.InteractionStatus.IDLE,
        )

    provider = MagicMock(spec=LiveAgentProvider)
    provider.id = "openai"
    provider.background_content_is_partial = True
    provider.requires_tool_reminders = False
    provider.tool_results_bypass_input_window = True
    provider.run_live.return_value = text_only_events()

    session = LiveAgentSession(
        theater_id="nudge_text_only",
        runner=mock_runner,
        tool_bundle=MagicMock(),
        canvas_state_manager=canvas_observability_fixture(),
        provider=provider,
    )
    session.broadcast_text = AsyncMock()
    session.send_notification = MagicMock(return_value=True)
    session.live_request_queue._user_input_turn_id = 1

    asyncio.run(session._run_downstream())

    session.send_notification.assert_called_once()
    sent_content = session.send_notification.call_args.args[0]
    assert "plain text outside a tool call" in sent_content.parts[0].text


def test_run_downstream_nudges_on_model_error_and_skips_interrupted_turn() -> None:
    from collections.abc import AsyncGenerator

    mock_agent = MagicMock()
    mock_agent.tools = []
    mock_runner = MagicMock()
    mock_runner.app_name = "test_app"
    mock_runner.agent = mock_agent
    mock_runner.session_service = MagicMock()
    mock_runner.session_service.get_session = AsyncMock(return_value=MagicMock())

    async def error_then_interrupted_events() -> AsyncGenerator[Event, None]:
        yield Event(
            author="narratron_agent",
            error_code="MALFORMED_FUNCTION_CALL",
            turn_complete=True,
            interaction_status=types.InteractionStatus.IDLE,
        )

    provider = MagicMock(spec=LiveAgentProvider)
    provider.id = "gemini"
    provider.background_content_is_partial = False
    provider.requires_tool_reminders = True
    provider.tool_results_bypass_input_window = False
    provider.run_live.return_value = error_then_interrupted_events()

    session = LiveAgentSession(
        theater_id="nudge_error",
        runner=mock_runner,
        tool_bundle=MagicMock(),
        canvas_state_manager=canvas_observability_fixture(),
        provider=provider,
    )
    session.broadcast_text = AsyncMock()
    session.send_notification = MagicMock(return_value=True)
    session.live_request_queue._user_input_turn_id = 1

    asyncio.run(session._run_downstream())
    session.send_notification.assert_called_once()
    assert "failed before invoking a tool" in session.send_notification.call_args.args[0].parts[0].text

    # Interrupted zero-tool turn must not nudge.
    async def interrupted_events() -> AsyncGenerator[Event, None]:
        yield Event(
            author="narratron_agent",
            turn_complete=True,
            interrupted=True,
            interaction_status=types.InteractionStatus.IDLE,
        )

    provider.run_live.return_value = interrupted_events()
    session2 = LiveAgentSession(
        theater_id="nudge_interrupted",
        runner=mock_runner,
        tool_bundle=MagicMock(),
        canvas_state_manager=canvas_observability_fixture(),
        provider=provider,
    )
    session2.broadcast_text = AsyncMock()
    session2.send_notification = MagicMock(return_value=True)
    session2.live_request_queue._user_input_turn_id = 1

    asyncio.run(session2._run_downstream())
    session2.send_notification.assert_not_called()

if __name__ == "__main__":
    unittest.main()
