"""Adventure Mode scene staging reminders for the live agent queue."""

from __future__ import annotations

from collections.abc import Callable, Mapping
import logging
import threading

from google.genai import types
from pydantic import BaseModel, ConfigDict, Field, JsonValue, StrictInt

from components.canvas.audio_state import AudioState
from components.canvas.canvas_state_manager import CanvasStateManager
from components.canvas.visual_state import VisualState
from services.live_stream_service import format_reminder_media_state

logger = logging.getLogger(__name__)

DEFAULT_IMAGE_TURN_INTERVAL = 2
DEFAULT_MUSIC_TURN_INTERVAL = 5

IMAGE_STAGING_TOOL_NAMES: frozenset[str] = frozenset({
    "create_image",
    "show_image",
    "create_animation",
    "play_animation",
})
MUSIC_STAGING_TOOL_NAMES: frozenset[str] = frozenset({
    "play_music",
    "create_music",
})

IMAGE_REMINDER_TEXT = (
    "Visual staging reminder: it has been several story turns since the scene "
    "visual was updated. Consider using your image or animation tools (such as "
    "create_image, show_image, or play_animation) to stage the current scene."
)
MUSIC_REMINDER_TEXT = (
    "Music staging reminder: it has been several story turns since the music "
    "was updated. Check whether the current music still fits the scene and "
    "emotional tone, and use play_music or create_music if a change is appropriate."
)
SESSION_START_IMAGE_REMINDER_TEXT = (
    "Visual staging reminder: when the opening [Story Planner Result] arrives, "
    "stage the scene using your image or animation tools (such as create_image, "
    "show_image, or play_animation)."
)
SESSION_START_MUSIC_REMINDER_TEXT = (
    "Music staging reminder: stage fitting music for the opening scene using "
    "play_music or create_music once the scene context is available."
)


class SceneStagingReminderConfig(BaseModel):
    """Configuration for Adventure Mode scene staging reminders."""

    model_config = ConfigDict(extra="forbid")

    image_turn_interval: StrictInt = Field(default=DEFAULT_IMAGE_TURN_INTERVAL, ge=0)
    music_turn_interval: StrictInt = Field(default=DEFAULT_MUSIC_TURN_INTERVAL, ge=0)

    @classmethod
    def from_theater_config(
        cls,
        config: Mapping[str, JsonValue],
    ) -> SceneStagingReminderConfig:
        """Parse and validate reminder intervals from a theater config mapping."""
        story_planning = config.get("story_planning")
        if story_planning is None:
            return cls()
        if type(story_planning) is not dict:
            raise ValueError("story_planning must be a mapping.")
        raw_reminders = story_planning.get("scene_staging_reminders")
        if raw_reminders is None:
            return cls()
        if type(raw_reminders) is not dict:
            raise ValueError("story_planning.scene_staging_reminders must be a mapping.")
        return cls.model_validate(raw_reminders)


class SceneStagingReminders:
    """Track Adventure Mode turns since staging tool use and produce due reminders."""

    def __init__(
        self,
        config: SceneStagingReminderConfig,
        canvas_state_manager: CanvasStateManager,
        *,
        image_tools_available: bool = True,
        music_tools_available: bool = True,
    ) -> None:
        if canvas_state_manager is None:
            raise ValueError("canvas_state_manager is required.")
        self.config = config
        self._visual_state: VisualState = canvas_state_manager.visual
        self._audio_state: AudioState = canvas_state_manager.audio
        self._image_tools_available = image_tools_available
        self._music_tools_available = music_tools_available

        self._lock = threading.Lock()
        self._image_turns_since_use = 0
        self._music_turns_since_use = 0
        self._session_started = False
        self._closed = False

        self._previous_visual_pinned_cb: Callable[[bool], None] | None = (
            self._visual_state.on_pinned_changed
        )
        self._previous_audio_pinned_cb: Callable[[bool], None] | None = (
            self._audio_state.on_pinned_changed
        )
        self._visual_state.on_pinned_changed = self._handle_visual_pinned_changed
        self._audio_state.on_pinned_changed = self._handle_audio_pinned_changed

    def _handle_visual_pinned_changed(self, pinned: bool) -> None:
        self.on_image_pinned_changed(pinned)
        if self._previous_visual_pinned_cb is not None:
            self._previous_visual_pinned_cb(pinned)

    def _handle_audio_pinned_changed(self, pinned: bool) -> None:
        self.on_music_pinned_changed(pinned)
        if self._previous_audio_pinned_cb is not None:
            self._previous_audio_pinned_cb(pinned)

    @property
    def image_turns_since_use(self) -> int:
        """Return completed story turns since the last visual staging call."""
        with self._lock:
            return self._image_turns_since_use

    @property
    def music_turns_since_use(self) -> int:
        """Return completed story turns since the last music staging call."""
        with self._lock:
            return self._music_turns_since_use

    def reset_image(self) -> None:
        """Reset the visual staging turn counter."""
        with self._lock:
            self._image_turns_since_use = 0

    def reset_music(self) -> None:
        """Reset the music staging turn counter."""
        with self._lock:
            self._music_turns_since_use = 0

    def on_image_pinned_changed(self, pinned: bool) -> None:
        """Reset the visual counter when the canvas becomes pinned."""
        if pinned:
            self.reset_image()

    def on_music_pinned_changed(self, pinned: bool) -> None:
        """Reset the music counter when music becomes pinned."""
        if pinned:
            self.reset_music()

    def on_tool_called(self, tool_name: str) -> None:
        """Reset the matching staging counter when the live agent invokes a staging tool."""
        if tool_name in IMAGE_STAGING_TOOL_NAMES:
            self.reset_image()
        elif tool_name in MUSIC_STAGING_TOOL_NAMES:
            self.reset_music()

    def _build_content(self, triggered_messages: list[str]) -> types.Content:
        media_state = format_reminder_media_state(self._visual_state, self._audio_state)
        message = (
            "[System Notification] [Scene Staging Reminder]\n"
            + "\n".join(triggered_messages)
            + f"\n{media_state}"
        )
        return types.Content(role="system", parts=[types.Part(text=message)])

    def on_session_started(self) -> types.Content | None:
        """Build an initial staging reminder once when the Adventure Mode session starts."""
        triggered_messages: list[str] = []
        with self._lock:
            if self._closed or self._session_started:
                return None
            self._session_started = True

            if self.config.image_turn_interval > 0 and self._image_tools_available:
                self._image_turns_since_use = 0
                if not bool(self._visual_state.pinned):
                    triggered_messages.append(SESSION_START_IMAGE_REMINDER_TEXT)

            if self.config.music_turn_interval > 0 and self._music_tools_available:
                self._music_turns_since_use = 0
                if not bool(self._audio_state.pinned):
                    triggered_messages.append(SESSION_START_MUSIC_REMINDER_TEXT)

        if not triggered_messages:
            return None

        logger.debug(
            "[SceneStagingReminders] Prepared startup scene staging reminder: %s",
            " | ".join(triggered_messages),
        )
        return self._build_content(triggered_messages)

    def on_story_turn_completed(self) -> types.Content | None:
        """Increment staging counters for a completed story turn and return any due reminder."""
        triggered_messages: list[str] = []
        with self._lock:
            if self._closed:
                return None

            if self.config.image_turn_interval > 0 and self._image_tools_available:
                if bool(self._visual_state.pinned):
                    self._image_turns_since_use = 0
                else:
                    self._image_turns_since_use += 1
                    if self._image_turns_since_use >= self.config.image_turn_interval:
                        self._image_turns_since_use = 0
                        triggered_messages.append(IMAGE_REMINDER_TEXT)

            if self.config.music_turn_interval > 0 and self._music_tools_available:
                if bool(self._audio_state.pinned):
                    self._music_turns_since_use = 0
                else:
                    self._music_turns_since_use += 1
                    if self._music_turns_since_use >= self.config.music_turn_interval:
                        self._music_turns_since_use = 0
                        triggered_messages.append(MUSIC_REMINDER_TEXT)

        if not triggered_messages:
            return None

        logger.debug(
            "[SceneStagingReminders] Prepared scene staging reminder: %s",
            " | ".join(triggered_messages),
        )
        return self._build_content(triggered_messages)

    def close(self) -> None:
        """Disable future reminders and restore wrapped canvas pin callbacks."""
        with self._lock:
            if self._closed:
                return
            self._closed = True
        if self._visual_state.on_pinned_changed == self._handle_visual_pinned_changed:
            self._visual_state.on_pinned_changed = self._previous_visual_pinned_cb
        if self._audio_state.on_pinned_changed == self._handle_audio_pinned_changed:
            self._audio_state.on_pinned_changed = self._previous_audio_pinned_cb
