"""Unit and session integration tests for Adventure Mode scene staging reminders."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from google.genai import types
from pydantic import JsonValue, ValidationError
import pytest
import yaml

from components.canvas.canvas_state_manager import CanvasStateManager
from components.theater_manager import TheaterManager
from services.live_agent_manager import LiveAgentSession
from services.scene_staging_reminders import (
    DEFAULT_IMAGE_TURN_INTERVAL,
    DEFAULT_MUSIC_TURN_INTERVAL,
    IMAGE_REMINDER_TEXT,
    MUSIC_REMINDER_TEXT,
    SESSION_START_IMAGE_REMINDER_TEXT,
    SESSION_START_MUSIC_REMINDER_TEXT,
    SceneStagingReminderConfig,
    SceneStagingReminders,
)


class _DummyStoryTools:
    def __init__(self) -> None:
        self.on_scene_reaction: Callable[[dict[str, JsonValue]], None] | None = None
        self.on_story_response_completed: Callable[[], None] | None = None
        self.on_cooldown_expired: Callable[[str], None] | None = None
        self.closed = False

    def process_user_action(self, user_action: str, nudge: str = "") -> dict[str, JsonValue]:
        return {"user_action": user_action, "nudge": nudge}

    def close(self) -> None:
        self.closed = True


class _DummyVisualTools:
    def __init__(self) -> None:
        self.on_after_tool_call: Callable[[str, dict[str, JsonValue]], None] | None = None
        self.on_image_created: Callable[[str], None] | None = None
        self.on_cooldown_expired: Callable[[str], None] | None = None
        self.reference_manager = None
        self.story_plans_recorded = 0

    def create_image(self, prompt: str) -> str:
        return prompt

    def record_story_plan_completed(self) -> None:
        self.story_plans_recorded += 1


class _DummyAnimationTools:
    def __init__(self) -> None:
        self.on_after_tool_call: Callable[[str, dict[str, JsonValue]], None] | None = None
        self.on_animation_ready: Callable[[str, str], None] | None = None
        self.on_animation_created: Callable[[str], None] | None = None
        self.on_image_created: Callable[[str], None] | None = None
        self.on_cooldown_expired: Callable[[str], None] | None = None

    def play_animation(self, animation_id: str) -> str:
        return animation_id


class _DummyMusicTools:
    def __init__(self) -> None:
        self.on_after_tool_call: Callable[[str, dict[str, JsonValue]], None] | None = None
        self.on_play_music: Callable[[str, list[str]], None] | None = None
        self.on_music_created: Callable[[str], None] | None = None
        self.on_cooldown_expired: Callable[[str], None] | None = None

    def play_music(self, music_id: str) -> str:
        return music_id


def _make_canvas(tmp_path: Path, theater_id: str = "test-theater") -> CanvasStateManager:
    theater = TheaterManager(base_theaters_dir=tmp_path).theater(theater_id)
    return CanvasStateManager(theater)


def _content_text(content: types.Content) -> str:
    return "".join(part.text or "" for part in content.parts or [])


def test_config_defaults_and_theater_yaml_defaults() -> None:
    default_cfg = SceneStagingReminderConfig.from_theater_config({})
    assert default_cfg.image_turn_interval == DEFAULT_IMAGE_TURN_INTERVAL
    assert default_cfg.music_turn_interval == DEFAULT_MUSIC_TURN_INTERVAL

    root = Path(__file__).resolve().parent.parent
    for rel_path in ("theater_default.yaml", "example_theater/theater.yaml"):
        loaded = yaml.safe_load((root / rel_path).read_text(encoding="utf-8"))
        parsed = SceneStagingReminderConfig.from_theater_config(loaded)
        assert parsed.image_turn_interval > 0
        assert parsed.music_turn_interval > 0


@pytest.mark.parametrize(
    "bad_config",
    [
        {"story_planning": "not-a-dict"},
        {"story_planning": {"scene_staging_reminders": "not-a-dict"}},
        {"story_planning": {"scene_staging_reminders": {"image_turn_interval": -1}}},
        {"story_planning": {"scene_staging_reminders": {"music_turn_interval": True}}},
        {"story_planning": {"scene_staging_reminders": {"image_turn_interval": "2"}}},
        {"story_planning": {"scene_staging_reminders": {"unknown_key": 3}}},
    ],
)
def test_config_rejects_invalid_values(bad_config: dict[str, JsonValue]) -> None:
    with pytest.raises((ValueError, ValidationError)):
        SceneStagingReminderConfig.from_theater_config(bad_config)


def test_reminders_increment_fire_and_reset_on_intervals(tmp_path: Path) -> None:
    canvas = _make_canvas(tmp_path)
    reminders = SceneStagingReminders(
        config=SceneStagingReminderConfig(image_turn_interval=2, music_turn_interval=4),
        canvas_state_manager=canvas,
    )

    # Turn 1: increments to (1, 1), no reminder.
    assert reminders.on_story_turn_completed() is None
    assert reminders.image_turns_since_use == 1
    assert reminders.music_turns_since_use == 1

    # Turn 2: image reminder fires and resets image counter; music is at 2.
    turn2 = reminders.on_story_turn_completed()
    assert turn2 is not None
    assert IMAGE_REMINDER_TEXT in _content_text(turn2)
    assert MUSIC_REMINDER_TEXT not in _content_text(turn2)
    assert reminders.image_turns_since_use == 0
    assert reminders.music_turns_since_use == 2

    # Turn 3: (1, 3), no reminder.
    assert reminders.on_story_turn_completed() is None
    assert reminders.image_turns_since_use == 1
    assert reminders.music_turns_since_use == 3

    # Turn 4: both image and music reminders fire together and both reset.
    turn4 = reminders.on_story_turn_completed()
    assert turn4 is not None
    combined_text = _content_text(turn4)
    assert IMAGE_REMINDER_TEXT in combined_text
    assert MUSIC_REMINDER_TEXT in combined_text
    assert reminders.image_turns_since_use == 0
    assert reminders.music_turns_since_use == 0
    reminders.close()


def test_tool_calls_reset_matching_counters(tmp_path: Path) -> None:
    canvas = _make_canvas(tmp_path)
    reminders = SceneStagingReminders(
        config=SceneStagingReminderConfig(image_turn_interval=2, music_turn_interval=2),
        canvas_state_manager=canvas,
    )

    assert reminders.on_story_turn_completed() is None
    assert reminders.image_turns_since_use == 1
    assert reminders.music_turns_since_use == 1

    # Non-staging tools do not reset either counter.
    reminders.on_tool_called("browse_animations")
    reminders.on_tool_called("send_chat_message")
    assert reminders.image_turns_since_use == 1
    assert reminders.music_turns_since_use == 1

    # Visual and music staging tools reset their respective counters.
    reminders.on_tool_called("create_image")
    assert reminders.image_turns_since_use == 0
    assert reminders.music_turns_since_use == 1

    reminders.on_tool_called("play_music")
    assert reminders.music_turns_since_use == 0

    assert reminders.on_story_turn_completed() is None
    reminders.on_tool_called("play_animation")
    reminders.on_tool_called("create_music")
    assert reminders.image_turns_since_use == 0
    assert reminders.music_turns_since_use == 0
    reminders.close()


def test_pinning_resets_immediately_and_blocks_increment_while_pinned(tmp_path: Path) -> None:
    canvas = _make_canvas(tmp_path)
    assert canvas.visual is not None
    assert canvas.audio is not None

    reminders = SceneStagingReminders(
        config=SceneStagingReminderConfig(image_turn_interval=2, music_turn_interval=2),
        canvas_state_manager=canvas,
    )

    # Turn 1 -> (1, 1)
    assert reminders.on_story_turn_completed() is None
    assert reminders.image_turns_since_use == 1
    assert reminders.music_turns_since_use == 1

    # Visual becomes pinned -> resets image counter immediately; music stays at 1.
    canvas.visual.set_pinned(True)
    assert reminders.image_turns_since_use == 0
    assert reminders.music_turns_since_use == 1

    # Turn 2 while visual is pinned -> image does not increment; music fires.
    turn2 = reminders.on_story_turn_completed()
    assert turn2 is not None
    assert MUSIC_REMINDER_TEXT in _content_text(turn2)
    assert IMAGE_REMINDER_TEXT not in _content_text(turn2)
    assert reminders.image_turns_since_use == 0
    assert reminders.music_turns_since_use == 0

    # Unpin visual -> starts fresh from 0; Turn 3 sets image to 1, music to 1.
    canvas.visual.set_pinned(False)
    assert reminders.on_story_turn_completed() is None
    assert reminders.image_turns_since_use == 1
    assert reminders.music_turns_since_use == 1

    # Pin and immediately unpin audio before Turn 4 -> music counter was reset to 0.
    canvas.audio.set_pinned(True)
    assert reminders.music_turns_since_use == 0
    canvas.audio.set_pinned(False)

    # Turn 4 -> image fires (1 -> 2), music only reaches 1 (was reset on pin).
    turn4 = reminders.on_story_turn_completed()
    assert turn4 is not None
    assert IMAGE_REMINDER_TEXT in _content_text(turn4)
    assert MUSIC_REMINDER_TEXT not in _content_text(turn4)
    assert reminders.music_turns_since_use == 1
    reminders.close()


def test_zero_intervals_and_unavailable_tools_disable_reminders(tmp_path: Path) -> None:
    canvas = _make_canvas(tmp_path)
    reminders = SceneStagingReminders(
        config=SceneStagingReminderConfig(image_turn_interval=0, music_turn_interval=1),
        canvas_state_manager=canvas,
        image_tools_available=True,
        music_tools_available=False,
    )
    assert reminders.on_session_started() is None
    assert reminders.on_story_turn_completed() is None
    reminders.close()


def test_session_start_reminder_fires_once_and_respects_pin(tmp_path: Path) -> None:
    canvas = _make_canvas(tmp_path)
    assert canvas.audio is not None
    canvas.audio.set_pinned(True)

    reminders = SceneStagingReminders(
        config=SceneStagingReminderConfig(image_turn_interval=2, music_turn_interval=5),
        canvas_state_manager=canvas,
    )

    startup = reminders.on_session_started()
    assert startup is not None
    text = _content_text(startup)
    assert SESSION_START_IMAGE_REMINDER_TEXT in text
    assert SESSION_START_MUSIC_REMINDER_TEXT not in text

    # Idempotent: calling again returns None.
    assert reminders.on_session_started() is None
    reminders.close()


def test_close_restores_pin_callbacks_and_stops_reminders(tmp_path: Path) -> None:
    canvas = _make_canvas(tmp_path)
    assert canvas.visual is not None
    assert canvas.audio is not None

    seen_visual_pins: list[bool] = []
    seen_audio_pins: list[bool] = []
    canvas.visual.on_pinned_changed = seen_visual_pins.append
    canvas.audio.on_pinned_changed = seen_audio_pins.append

    reminders = SceneStagingReminders(
        config=SceneStagingReminderConfig(image_turn_interval=1, music_turn_interval=1),
        canvas_state_manager=canvas,
    )
    canvas.visual.set_pinned(True)
    canvas.audio.set_pinned(True)
    assert seen_visual_pins == [True]
    assert seen_audio_pins == [True]

    reminders.close()
    assert canvas.visual.on_pinned_changed == seen_visual_pins.append
    assert canvas.audio.on_pinned_changed == seen_audio_pins.append
    assert reminders.on_story_turn_completed() is None


def test_live_agent_session_wires_adventure_mode_reminders_and_cleans_up(tmp_path: Path) -> None:
    canvas = _make_canvas(tmp_path, "adv-theater")
    assert canvas.visual is not None
    assert canvas.audio is not None

    story_tools = _DummyStoryTools()
    image_tools = _DummyVisualTools()
    music_tools = _DummyMusicTools()

    runner = MagicMock()
    runner.agent.tools = [
        SimpleNamespace(name="process_user_action", func=story_tools.process_user_action),
        SimpleNamespace(name="create_image", func=image_tools.create_image),
        SimpleNamespace(name="play_music", func=music_tools.play_music),
    ]

    # Non-adventure mode does not enable reminders.
    non_adv_session = LiveAgentSession(
        theater_id="non-adv",
        runner=runner,
        tool_bundle=MagicMock(),
        canvas_state_manager=canvas,
        config={"story_planning": {"adventure_mode": False}},
    )
    assert non_adv_session.scene_staging_reminders is None

    # Adventure mode wires reminders onto session post-turn handling and canvas pin states.
    session = LiveAgentSession(
        theater_id="adv-theater",
        runner=runner,
        tool_bundle=MagicMock(),
        canvas_state_manager=canvas,
        config={
            "story_planning": {
                "adventure_mode": True,
                "scene_staging_reminders": {
                    "image_turn_interval": 2,
                    "music_turn_interval": 3,
                },
            }
        },
    )
    assert session.scene_staging_reminders is not None
    assert story_tools.on_scene_reaction is not None

    # Error reaction does not increment counters.
    story_tools.on_scene_reaction({"error": "planner failed"})
    err_req = asyncio.run(session.live_request_queue.get())
    assert err_req.content is not None
    assert "[Story Planner Result]" in _content_text(err_req.content)
    assert session.scene_staging_reminders.image_turns_since_use == 0
    assert session.scene_staging_reminders.music_turns_since_use == 0

    # Turn 1: only [Story Planner Result] is queued.
    story_tools.on_scene_reaction({"narration": "You enter the foyer."})
    req1 = asyncio.run(session.live_request_queue.get())
    assert req1.content is not None
    assert "[Story Planner Result]" in _content_text(req1.content)
    assert session.live_request_queue._priority_content_queue.empty()

    # Turn 2: [Story Planner Result] followed by image staging reminder.
    story_tools.on_scene_reaction({"narration": "A lantern flickers ahead."})
    req2 = asyncio.run(session.live_request_queue.get())
    req3 = asyncio.run(session.live_request_queue.get())
    assert req2.content is not None and "[Story Planner Result]" in _content_text(req2.content)
    assert req3.content is not None
    assert "[Scene Staging Reminder]" in _content_text(req3.content)
    assert IMAGE_REMINDER_TEXT in _content_text(req3.content)
    assert MUSIC_REMINDER_TEXT not in _content_text(req3.content)

    # Pinning audio resets music counter (was 2) so Turn 3 does not fire music reminder.
    canvas.audio.set_pinned(True)
    assert session.scene_staging_reminders.music_turns_since_use == 0
    story_tools.on_scene_reaction({"narration": "The corridor widens."})
    req4 = asyncio.run(session.live_request_queue.get())
    assert req4.content is not None and "[Story Planner Result]" in _content_text(req4.content)
    assert session.live_request_queue._priority_content_queue.empty()

    # Tool callbacks on image/music reset counters.
    assert image_tools.on_after_tool_call is not None
    assert music_tools.on_play_music is not None
    image_tools.on_after_tool_call("create_image", {})
    assert session.scene_staging_reminders.image_turns_since_use == 0
    canvas.audio.set_pinned(False)
    story_tools.on_scene_reaction({"narration": "A distant melody plays."})
    asyncio.run(session.live_request_queue.get())
    assert session.scene_staging_reminders.music_turns_since_use == 1
    music_tools.on_play_music("tavern", ["/playlists/tavern/a.mp3"])
    assert session.scene_staging_reminders.music_turns_since_use == 0

    # Closing session restores canvas pin callbacks.
    session.close()
    assert canvas.visual.on_pinned_changed is None
    assert canvas.audio.on_pinned_changed is None


@pytest.mark.asyncio
async def test_live_agent_session_injects_staging_reminder_on_start(tmp_path: Path) -> None:
    canvas = _make_canvas(tmp_path, "adv-start")

    story_tools = _DummyStoryTools()
    image_tools = _DummyVisualTools()
    music_tools = _DummyMusicTools()

    runner = MagicMock()
    runner.agent.tools = [
        SimpleNamespace(name="process_user_action", func=story_tools.process_user_action),
        SimpleNamespace(name="create_image", func=image_tools.create_image),
        SimpleNamespace(name="play_music", func=music_tools.play_music),
    ]

    session = LiveAgentSession(
        theater_id="adv-start",
        runner=runner,
        tool_bundle=MagicMock(),
        canvas_state_manager=canvas,
        config={
            "story_planning": {
                "adventure_mode": True,
                "scene_staging_reminders": {
                    "image_turn_interval": 2,
                    "music_turn_interval": 5,
                },
            }
        },
    )

    blocker = asyncio.Event()
    with (
        patch.object(session, "_run_downstream", side_effect=blocker.wait),
        patch.object(session, "_run_canvas_refresh", side_effect=blocker.wait),
        patch.object(session, "_run_viewer_suggestion_loop", side_effect=blocker.wait),
        patch.object(session, "_run_live_tool_reminder_loop", side_effect=blocker.wait),
    ):
        session.start_background_tasks()
        session.start_background_tasks()
        try:
            req = await asyncio.wait_for(session.live_request_queue.get(), timeout=1.0)
            assert req.partial is True
            assert req.content is not None
            text = _content_text(req.content)
            assert "[Scene Staging Reminder]" in text
            assert SESSION_START_IMAGE_REMINDER_TEXT in text
            assert SESSION_START_MUSIC_REMINDER_TEXT in text
            assert "Current image: none | Current music: none" in text
            assert session.live_request_queue._current_non_audio_queue.empty()
        finally:
            session.close()


def test_scene_staging_reminder_includes_current_image_and_music(tmp_path: Path) -> None:
    canvas = _make_canvas(tmp_path)
    canvas.visual.shown_image_path = "/private/images/tower.png"
    canvas.visual.shown_image_prompt = "Mossy stone tower at dusk"
    canvas.audio.current_music_id = "evening_flute"
    canvas.audio.music_paused = False

    reminders = SceneStagingReminders(
        config=SceneStagingReminderConfig(image_turn_interval=1, music_turn_interval=1),
        canvas_state_manager=canvas,
    )
    content = reminders.on_story_turn_completed()
    assert content is not None
    text = _content_text(content)
    assert "Current image: Mossy stone tower at dusk | Current music: evening_flute" in text
    assert "tower.png" not in text

    canvas.audio.music_paused = True
    paused_content = reminders.on_story_turn_completed()
    assert paused_content is not None
    paused_text = _content_text(paused_content)
    assert "Current music: evening_flute (paused)" in paused_text
    reminders.close()
