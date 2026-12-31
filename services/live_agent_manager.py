import asyncio
from contextlib import aclosing
from datetime import datetime, timezone
import json
import logging
import mimetypes
import threading
import time
import uuid
from pathlib import Path
from typing import Dict, Optional, Any, Set, Tuple

from fastapi import WebSocket, WebSocketDisconnect
from google.adk.runners import Runner
from google.adk.events import Event
from google.adk.sessions import InMemorySessionService
from google.genai import types
from pydantic import JsonValue, TypeAdapter, ValidationError

from game_engine.game_runtime import GameAction

from providers import (
    DecisionProvider,
    LiveAgentProvider,
    LiveAgentRunRequest,
    get_live_agent_provider,
    get_sound_effects_provider,
    get_speech_provider,
)

from services.live_agent import build_live_agent_config, build_run_config
from services.disk_artifact_service import DiskArtifactService
from services.live_stream_service import (
    format_canvas_state,
    format_reminder_media_state,
    get_bound_tool_instance,
)
from services.preloaded_in_memory_artifact_service import PreloadedInMemoryArtifactService
from services.priority_live_request_queue import PriorityLiveRequestQueue
from services.scene_staging_reminders import (
    SceneStagingReminderConfig,
    SceneStagingReminders,
)
from services.music_catalog import MusicCatalog
from services.sound_effects_catalog import SoundEffectsCatalog
from storage.database import DatabaseManager
from utils.config_loader import get_app_config, get_theater_config
from components.canvas.canvas_state_service import CanvasStateService
from components.canvas.canvas_state_manager import CanvasStateManager
from components.theater_manager import TheaterManager
from components.reference_manager import ReferenceManager
from components.notepad import Notepad
from utils.auth_cache import auth_session_cache

logger = logging.getLogger(__name__)

TOOL_INJECTION_INTERVAL_SECONDS = 30.0
LIVE_TOOL_REMINDER_INTERVAL_SECONDS = 3.0
DEFAULT_OBSERVABILITY_STARTUP_DELAY_SECONDS = 0.0
DEFAULT_OBSERVABILITY_INTERVAL_SECONDS = 45.0
DEFAULT_VIEWER_SUGGESTION_INTERVAL_SECONDS = 30.0
DEFAULT_COLLABORATION_OBSERVABILITY_COOLDOWN_SECONDS = 5.0
DEFAULT_LIVE_TOOL_BUDGET = 3
AUTO_BEGIN_COOLDOWN_SECONDS = 60 * 60
_TOOL_RESULT_TEXT = TypeAdapter(str)
AUTO_BEGIN_ADVENTURE_ACTION = (
    "Begin or resume the adventure. If this is a resumed adventure, briefly summarize "
    "where the player left off; then introduce the current scene, situation, and an "
    "immediate opportunity for the player."
)


class LiveAgentSession:
    def __init__(
        self,
        theater_id: str,
        runner: Runner,
        tool_bundle: Any,
        canvas_state_manager: CanvasStateManager,
        database_manager: Optional[Any] = None,
        config: Optional[dict] = None,
        theater_manager: Optional[TheaterManager] = None,
        music_catalog: Optional[Any] = None,
        sound_effects_catalog: Optional[SoundEffectsCatalog] = None,
        provider: LiveAgentProvider | None = None,
    ) -> None:
        self.theater_id = theater_id
        self.adk_session_id = f"adk_{theater_id}_{uuid.uuid4().hex[:8]}"
        self.adk_user_id = f"orator_{theater_id}"
        self.runner = runner
        self.agent = runner.agent
        self.session_service = runner.session_service
        self.tool_bundle = tool_bundle
        self.database_manager = database_manager
        self.config = config or {}
        self.canvas_state_manager = canvas_state_manager
        self.theater_manager = theater_manager
        self.music_catalog = music_catalog
        self.sound_effects_catalog = sound_effects_catalog
        provider_config = build_live_agent_config(self.config)
        self.provider = provider if provider is not None else get_live_agent_provider(provider_config.provider)
        self.run_config = self.provider.build_run_config(provider_config)
        self.owner_user_id: Optional[int] = None
        live_agent_config = self.config.get("live_agent", {})
        self.enable_tool_injection = bool(live_agent_config.get("enable_tool_injection", False))
        self.enable_regular_observability: bool = bool(
            live_agent_config.get("enable_regular_observability", True)
        )
        self.observability_startup_delay = self._get_nonnegative_config_seconds(
            live_agent_config.get(
                "observability_startup_delay",
                DEFAULT_OBSERVABILITY_STARTUP_DELAY_SECONDS,
            ),
            "observability_startup_delay",
        )
        self.observability_interval = self._get_nonnegative_config_seconds(
            live_agent_config.get(
                "observability_interval",
                DEFAULT_OBSERVABILITY_INTERVAL_SECONDS,
            ),
            "observability_interval",
        )
        self.viewer_suggestion_interval = self._get_nonnegative_config_seconds(
            live_agent_config.get(
                "viewer_suggestion_interval", DEFAULT_VIEWER_SUGGESTION_INTERVAL_SECONDS,
            ),
            "viewer_suggestion_interval",
        )
        self.collaboration_observability_cooldown = self._get_nonnegative_config_seconds(
            live_agent_config.get(
                "collaboration_observability_cooldown",
                DEFAULT_COLLABORATION_OBSERVABILITY_COOLDOWN_SECONDS,
            ),
            "collaboration_observability_cooldown",
        )




        self.images_created_count: int = 0
        self.music_created_count: int = 0
        self.audio_bytes_received: int = 0
        self.unbilled_images: int = 0
        self.unbilled_music: int = 0
        self.live_agent_tool_calls_count: int = 0
        self.unbilled_live_agent_tool_calls: int = 0
        # Batches remain here until their durable idempotency key has been
        # acknowledged, so a timeout can retry the exact same debit safely.
        self.story_plans_count: int = 0
        self.unbilled_story_plans: int = 0
        story_planning_config = self.config.get("story_planning")
        story_plan_map = story_planning_config if type(story_planning_config) is dict else {}
        self.adventure_mode: bool = bool(story_plan_map.get("adventure_mode", False))
        speech_config = self.config.get("speech")
        speech_map = speech_config if type(speech_config) is dict else {}
        self.character_voicing_enabled = bool(
            (story_plan_map.get("adventure_mode", False) and story_plan_map.get("character_voicing", False))
            or speech_map.get("character_voicing", False)
        )
        self.narration_voicing_enabled = bool(
            story_plan_map.get("adventure_mode", False) and story_plan_map.get("narration_voicing", False)
        )
        self.character_voiced_turns_count: int = 0
        self.unbilled_character_voiced_turns: int = 0
        self.interactive_canvas_used_count: int = 0
        self.unbilled_interactive_canvas: int = 0
        self.layered_animations_created_count: int = 0
        self.unbilled_layered_animations: int = 0
        self.sound_effects_used_count: int = 0
        self.unbilled_sound_effects: int = 0
        self._pending_usage_batches: list[tuple[str, int, int, int, int, int, int, int, int]] = []
        self.created_at = time.time()
        self.last_active_at = time.time()
        self.status = "ready"  # "ready", "active", "stopped"


        self.live_request_queue = PriorityLiveRequestQueue(
            background_content_is_partial=self.provider.background_content_is_partial,
            tool_results_bypass_input_window=self.provider.tool_results_bypass_input_window,
            live_tool_budget=self._get_live_tool_budget(
                live_agent_config.get("live_tool_budget")
            )
        )
        self.websockets: Set[WebSocket] = set()
        self.websocket_user_ids: Dict[WebSocket, Optional[int]] = {}
        self.active_controller_user_id: Optional[int] = None
        self.ws_lock = asyncio.Lock()

        # Retrieve bound tool instances safely
        # Asset-only theaters still expose ``show_image`` while omitting
        # ``create_image``.  Resolve either entry point so the shared image
        # tool receives its Adventure Mode completion and canvas callbacks.
        self.image_tools = (
            get_bound_tool_instance(self.agent, "create_image")
            or get_bound_tool_instance(self.agent, "show_image")
        )
        self.reference_manager: ReferenceManager | None = (
            self.image_tools.reference_manager if self.image_tools is not None else None
        )
        self.animation_tools = get_bound_tool_instance(self.agent, "play_animation")
        self.chat_tools = get_bound_tool_instance(self.agent, "send_chat_message")
        self.story_planning_tools = (
            get_bound_tool_instance(self.agent, "process_user_action")
        )
        self.notepad_tools = (
            get_bound_tool_instance(self.agent, "update_sticky_note")
        )
        self.reference_tools = (
            get_bound_tool_instance(self.agent, "create_or_update_character")
            or get_bound_tool_instance(self.agent, "create_character")
            or get_bound_tool_instance(self.agent, "update_character")
        )
        self.character_tools = self.reference_tools
        self.music_tools = get_bound_tool_instance(self.agent, "play_music")
        self.sound_effect_tools = get_bound_tool_instance(self.agent, "sound_effect_tool")
        self.observability_tools = get_bound_tool_instance(
            self.agent,
            "request_canvas_observability",
        )
        self.interactive_canvas_tools = get_bound_tool_instance(
            self.agent,
            "update_interactive_canvas",
        )
        self.game_tool = get_bound_tool_instance(self.agent, "take_game_action")

        self.scene_staging_reminders: SceneStagingReminders | None = None
        self._setup_tool_callbacks()
        self._setup_scene_staging_reminders()

        self.downstream_task: Optional[asyncio.Task] = None
        self.refresh_task: Optional[asyncio.Task] = None
        self.viewer_suggestion_task: asyncio.Task | None = None
        self.last_viewer_suggestion_sent: float | None = None
        self.tool_injection_task: Optional[asyncio.Task] = None
        self.live_tool_reminder_task: Optional[asyncio.Task] = None
        self.observability_available_at = time.monotonic() + self.observability_startup_delay
        self.last_canvas_state_sent: Optional[float] = None
        self._last_canvas_state_checked: float | None = None
        self._last_observability_text: str | None = None
        self._last_observability_image: types.Part | None = None
        self.last_collaboration_observability_sent: Optional[float] = None
        self.state_lock = threading.Lock()
        self._event_loop: Optional[asyncio.AbstractEventLoop] = None
        self._game_action_lock = threading.Lock()
        self._queued_game_action_ids: set[str] = set()
        self._doodle_snapshot_task: Optional[asyncio.Task] = None
        self._auto_begin_started = False
        self._has_connected = False
        self._summoned = False
        self._chat_turn_id = -1
        self._turn_chat_succeeded = False
        self._turn_other_tool_succeeded = False
        self._tool_turn_id: int = -1
        self._turn_tool_calls: int = 0
        self._turn_model_text: str = ""
        self._turn_had_error: bool = False
        self._turn_nudged: bool = False

    @property
    def notepad(self) -> Notepad:
        """Expose the canvas-owned notepad shared by both narration modes."""
        return self.canvas_state_manager.notepad

    @staticmethod
    def _tool_response_succeeded(response: types.FunctionResponse) -> bool:
        payload = response.response or {}
        if payload.get("error"):
            return False
        status = payload.get("status")
        if status is not None:
            return status in (
                "ok", "success", "accepted", "queued", "started", "processing",
                "displayed", "updated", "applied", "cleared",
            )
        try:
            result = _TOOL_RESULT_TEXT.validate_python(payload.get("result"), strict=True)
        except ValidationError:
            return False
        return bool(result.strip()) and not result.lstrip().lower().startswith(
            ("error", "failed", "failure")
        )

    def _update_chat_turn(self, event: Event) -> None:
        """Keep tool-result accounting across model continuations for one user input."""
        turn_id = self.live_request_queue.user_input_turn_id
        if turn_id != self._chat_turn_id:
            self._chat_turn_id = turn_id
            self._turn_chat_succeeded = False
            self._turn_other_tool_succeeded = False
        for response in event.get_function_responses():
            if not self._tool_response_succeeded(response):
                continue
            if response.name == "send_chat_message":
                self._turn_chat_succeeded = True
            else:
                self._turn_other_tool_succeeded = True
        if self.canvas_state_manager is not None:
            self.canvas_state_manager.tool_response.set_agent_thought_highlighted(
                self._turn_chat_succeeded and not self._turn_other_tool_succeeded
            )

    @staticmethod
    def _get_nonnegative_config_seconds(value: Any, setting_name: str) -> float:
        """Return a non-negative duration, falling back safely for malformed settings."""
        try:
            return max(0.0, float(value))
        except (TypeError, ValueError):
            logger.warning("Invalid %s value %r; using 0 seconds.", setting_name, value)
            return 0.0

    @staticmethod
    def _get_live_tool_budget(value: Any) -> int:
        """Read the number of post-user-input model tool calls to allow."""
        if value is None:
            return DEFAULT_LIVE_TOOL_BUDGET
        try:
            return max(0, int(value))
        except (TypeError, ValueError):
            logger.warning(
                "Invalid live_tool_budget %r; using %d.",
                value,
                DEFAULT_LIVE_TOOL_BUDGET,
            )
            return DEFAULT_LIVE_TOOL_BUDGET

    @property
    def is_alive(self) -> bool:
        """Return True if session is running and not stopped or terminated."""
        if getattr(self, "status", None) == "stopped":
            return False
        if getattr(self, "downstream_task", None) is not None and self.downstream_task.done():
            return False
        return True

    @property
    def is_online(self) -> bool:
        """Expose presence while summoned or connected, until stopped or terminated."""
        return self.is_alive and (self._summoned or self.status == "active")

    @property
    def websocket_connected(self) -> bool:
        return len(self.websockets) > 0

    @property
    def observability_tool_enabled(self) -> bool:
        """Return whether canvas observability tool captures are enabled for this session."""
        observability_config = self.config.get("observability_tool")
        if type(observability_config) is dict and "enabled" in observability_config:
            return bool(observability_config["enabled"])
        return self.observability_tools is not None

    def send_content(self, content: types.Content, *, partial: bool | None = None) -> bool:
        """Send a system or canvas notification to an active Live session."""
        if not self.is_alive:
            logger.debug(f"[LiveAgentSession] Stopped; suppressing content input for session {self.theater_id}.")
            return False
        if partial is None:
            self.live_request_queue.send_content(content)
        else:
            self.live_request_queue.send_content(content, partial=partial)
        return True

    def send_notification(self, content: types.Content) -> bool:
        """Wake the agent for an actionable result without recording player input."""
        if not self.is_alive:
            return False
        if not content.role:
            content.role = "system"
        self.live_request_queue.send_notification(content)
        return True

    def send_user_content(self, content: types.Content) -> bool:
        """Send typed input as a complete Live user-input turn."""
        if not self.is_alive:
            logger.debug(f"[LiveAgentSession] Stopped; suppressing user input for session {self.theater_id}.")
            return False
        if not content.role:
            content.role = "user"
        self.record_user_input()
        if hasattr(self.live_request_queue, "send_user_input"):
            self.live_request_queue.send_user_input(content)
        else:
            self.live_request_queue.send_content(content)
        return True

    def summon(self) -> bool:
        """Initialize a session so it can accept text before microphone connection."""
        if not self.is_alive or self._summoned:
            return False
        self._summoned = True
        self.status = "active"
        self.last_active_at = time.time()
        if self.canvas_state_manager is not None:
            self.canvas_state_manager.notify_changed("latest")
        self._auto_begin_adventure(self._get_last_auto_begin_at())
        return self.send_user_content(types.Content(parts=[types.Part(text=(
            "You have just been summoned. Say hello by sending a chat message."
        ))]))

    def send_realtime(self, blob: types.Blob) -> bool:
        """Send realtime audio/image blob to live_request_queue if user is connected; suppress otherwise."""
        if not self.is_alive or not self.websocket_connected:
            logger.debug(f"[LiveAgentSession] Session inactive or user disconnected; suppressing realtime input for session {self.theater_id}.")
            return False
        self.live_request_queue.send_realtime(blob)
        return True

    def send_activity_start(self) -> bool:
        """Send activity_start to live_request_queue if user is connected."""
        if not self.is_alive or not self.websocket_connected:
            return False
        self.record_user_input()
        self.live_request_queue.send_activity_start()
        return True

    def send_activity_end(self) -> bool:
        """Send activity_end to live_request_queue if user is connected."""
        if not self.is_alive or not self.websocket_connected:
            return False
        self.live_request_queue.send_activity_end()
        return True

    def record_user_input(self) -> None:
        """Mark text or voice input as available to the story planner."""
        if not self.story_planning_tools:
            return
        record_input = getattr(self.story_planning_tools, "record_user_input", None)
        if callable(record_input):
            record_input()

    def record_voice_activity(self, source: str = ""):
        """Compatibility hook for voice activity detection."""
        self.record_user_input()

    def _setup_tool_callbacks(self) -> None:
        def handle_cooldown_expired(tool_name: str) -> None:
            if tool_name in ("process_user_action", "image_cycle"):
                return
            msg = f"[System Notification] The cooldown for '{tool_name}' has expired. You may now call {tool_name} again."
            logger.info(f"[LiveAgentSession] Cooldown expired notification: {msg}")
            try:
                content = types.Content(role="system", parts=[types.Part(text=msg)])
                if tool_name == "request_canvas_observability":
                    self.send_content(content, partial=True)
                else:
                    self.send_content(content)
            except Exception as e:
                logger.error(f"[LiveAgentSession] Failed to send cooldown expired notification: {e}")

        def handle_after_image_tool(tool_name: str, _canvas_info: dict):
            if self.scene_staging_reminders is not None:
                self.scene_staging_reminders.on_tool_called(tool_name)
            self.send_canvas_state()

        def handle_scene_reaction(result: Dict[str, Any]) -> None:
            """Place asynchronous planner output onto the live queue safely."""
            if self.image_tools and not result.get("error"):
                self.image_tools.record_story_plan_completed()
            if self.interactive_canvas_tools and not result.get("error"):
                self.interactive_canvas_tools.record_story_plan_completed()
            message = (
                "[System Notification] [Story Planner Result]\n"
                "System-generated story planner output, not user input. "
                "Use this authoritative result to stage the scene; do not submit it "
                "to process_user_action as a new player action.\n"
                + json.dumps(result, ensure_ascii=False)
            )
            content = types.Content(role="system", parts=[types.Part(text=message)])
            reminder = (
                self.scene_staging_reminders.on_story_turn_completed()
                if self.scene_staging_reminders is not None and not result.get("error")
                else None
            )

            def enqueue() -> None:
                self.send_notification(content)
                if reminder is not None:
                    self.send_notification(reminder)

            if self._event_loop and self._event_loop.is_running():
                self._event_loop.call_soon_threadsafe(enqueue)
            else:
                enqueue()

        def handle_animation_ready(animation_id: str, technique: str = "") -> None:
            technique_str = f" ({technique})" if technique else ""
            msg = f"[System Notification] Animation '{animation_id}'{technique_str} is ready to play. Call play_animation with animation_id='{animation_id}' to display it on canvas."
            logger.info(f"[LiveAgentSession] Animation ready notification: {msg}")
            if self.canvas_state_manager is not None:
                self.canvas_state_manager.notify_animations_updated()
            content = types.Content(role="system", parts=[types.Part(text=msg)])

            def enqueue() -> None:
                self.send_notification(content)

            if self._event_loop and self._event_loop.is_running():
                self._event_loop.call_soon_threadsafe(enqueue)
            else:
                enqueue()

        for tool_suite in (
            self.image_tools,
            self.animation_tools,
            self.chat_tools,
            self.story_planning_tools,
            self.music_tools,
            self.observability_tools,
            self.interactive_canvas_tools,
        ):
            if tool_suite and hasattr(tool_suite, "on_cooldown_expired"):
                tool_suite.on_cooldown_expired = handle_cooldown_expired

        if self.animation_tools:
            self.animation_tools.on_animation_ready = handle_animation_ready
            self.animation_tools.on_animation_created = self.record_layered_animation_created
            self.animation_tools.on_after_tool_call = handle_after_image_tool
            self.animation_tools.on_image_created = self.record_image_created

        if self.story_planning_tools:
            self.story_planning_tools.on_scene_reaction = handle_scene_reaction
            self.story_planning_tools.on_story_response_completed = self.record_story_plan_completed

        if self.image_tools:
            self.image_tools.on_after_tool_call = handle_after_image_tool
            self.image_tools.on_image_created = self.record_image_created

        def handle_after_music_tool(tool_name: str, _canvas_info: dict) -> None:
            if self.scene_staging_reminders is not None:
                self.scene_staging_reminders.on_tool_called(tool_name)

        def handle_play_music(_music_id: str, _tracks: list[str]) -> None:
            if self.scene_staging_reminders is not None:
                self.scene_staging_reminders.reset_music()

        if self.music_tools:
            self.music_tools.on_after_tool_call = handle_after_music_tool
            self.music_tools.on_play_music = handle_play_music
            self.music_tools.on_music_created = self.record_music_created

        if self.sound_effect_tools:
            self.sound_effect_tools.on_sound_effect_used = self.record_sound_effect_used

        if self.canvas_state_manager and self.canvas_state_manager.story is not None:
            self.canvas_state_manager.story.on_sound_effect_used = self.record_sound_effect_used

        if self.observability_tools:
            self.observability_tools.on_observability_requested = (
                self.send_agent_requested_observability
            )

        if self.interactive_canvas_tools:
            self.interactive_canvas_tools.on_interactive_canvas_used = (
                self.record_interactive_canvas_used
            )

        def handle_session_chat_message(text: str):
            async def send_to_ws():
                custom_event = {
                    "author": "agent",
                    "content": {"parts": [{"text": text}]},
                }
                await self.broadcast_text(json.dumps(custom_event))

            try:
                loop = asyncio.get_running_loop()
                loop.create_task(send_to_ws())
            except RuntimeError:
                pass

        if self.chat_tools:
            self.chat_tools.on_send_chat_message = handle_session_chat_message

    def _setup_scene_staging_reminders(self) -> None:
        """Configure Adventure Mode scene staging reminders."""
        if not self.adventure_mode or self.canvas_state_manager is None:
            return
        reminder_config = SceneStagingReminderConfig.from_theater_config(self.config)
        self.scene_staging_reminders = SceneStagingReminders(
            config=reminder_config,
            canvas_state_manager=self.canvas_state_manager,
            image_tools_available=(
                self.image_tools is not None or self.animation_tools is not None
            ),
            music_tools_available=self.music_tools is not None,
        )

    def _send_observability(
        self,
        content: types.Content,
        state_text: str | None = None,
        force: bool = False,
        include_capture_reference: bool = True,
    ) -> bool:
        """Enqueue changed context without completing a turn; caller holds state_lock.

        Track text and visuals separately so alternating text pulses and visual
        snapshots do not cause either unchanged component to be sent again.
        Only remember updates accepted by the live session.
        """
        if not self.is_alive:
            return False
        image = next((part for part in content.parts or [] if part.inline_data is not None), None)
        text_changed = state_text is not None and state_text != self._last_observability_text
        image_changed = image is not None and image != self._last_observability_image
        if not force and not text_changed and not image_changed:
            return False
        if image is not None:
            content = content.model_copy(deep=True)
            content.role = "user"
            capture_handle = (
                self._save_canvas_capture(image)
                if include_capture_reference and self.observability_tool_enabled
                else None
            )
            if capture_handle is not None:
                reference_text = (
                    f"\n[Canvas Capture]: {capture_handle}\n"
                    f"Use <{capture_handle}> in create_image prompt to draw from "
                    "the attached canvas capture, including any visible audience annotations."
                )
                text_part = next((part for part in content.parts if part.text is not None), None)
                if text_part is not None:
                    if state_text is not None and text_part.text == state_text:
                        # Saving the snapshot adds a reference. Advertise that
                        # catalog change now and remember the same state for deduplication.
                        state_text = format_canvas_state(
                            self.canvas_state_manager, self.reference_manager,
                        )
                        text_part.text = state_text
                    text_part.text += reference_text
                else:
                    content.parts.insert(0, types.Part(text=reference_text.lstrip()))
        if not self.send_content(content, partial=True):
            return False
        if state_text is not None:
            self._last_observability_text = state_text
        if image is not None:
            self._last_observability_image = image.model_copy(deep=True)
        return True

    def _save_canvas_capture(self, image: types.Part) -> str | None:
        """Persist observed bytes as an immutable capture and register handle with ReferenceManager."""
        if not self.observability_tool_enabled or image.inline_data is None:
            return None
        ref_mgr = self.reference_manager
        if ref_mgr is None and self.image_tools is not None:
            ref_mgr = self.image_tools.reference_manager
        if ref_mgr is None or not image.inline_data.data:
            return None
        try:
            return ref_mgr.save_canvas_capture(
                image.inline_data.data, image.inline_data.mime_type or "",
            )
        except OSError:
            logger.exception("Could not save canvas capture for theater %s", self.theater_id)
            return None

    def send_viewer_suggestion(self) -> bool:
        """Deliver the leading audience suggestion as an actionable notification."""
        canvas = self.canvas_state_manager
        if (not self.is_alive or not self.websocket_connected or canvas is None
                or not canvas.ui.viewer_collab_enabled):
            return False
        now = time.monotonic()
        with self.state_lock:
            if (self.last_viewer_suggestion_sent is not None
                    and now - self.last_viewer_suggestion_sent < self.viewer_suggestion_interval):
                return False
            suggestions = canvas.chat.get_suggestions()
            if not suggestions:
                return False
            suggestion = suggestions[0]
            text = (
                f"[Viewer Suggestion]: {suggestion['text']} "
                f"(by {suggestion['author']}, {suggestion['upvote_count']} upvotes)"
            )
            if not self.send_notification(types.Content(role="user", parts=[types.Part(text=text)])):
                return False
            canvas.chat.consume_top_suggestion()
            self.last_viewer_suggestion_sent = now
        canvas.persist()
        canvas.notify_changed("chat", "suggestions")
        return True

    async def _run_viewer_suggestion_loop(self) -> None:
        """Poll audience suggestions independently of canvas observability."""
        try:
            while True:
                await asyncio.sleep(max(1.0, self.viewer_suggestion_interval))
                try:
                    self.send_viewer_suggestion()
                except Exception:
                    logger.exception("Failed to deliver viewer suggestion for theater %s", self.theater_id)
        except asyncio.CancelledError:
            return

    def send_canvas_state(self) -> bool:
        """Add changed canvas state as context for the next model turn."""
        if not self.enable_regular_observability:
            return False
        if not self.websocket_connected:
            logger.debug(f"[LiveAgentSession] User disconnected; suppressing canvas state update for session {self.theater_id}.")
            return False
        now = time.monotonic()
        with self.state_lock:
            if now < self.observability_available_at:
                return False
            if (
                self.last_canvas_state_sent is not None
                and now - self.last_canvas_state_sent < self.observability_interval
            ):
                return False
            if (
                self._last_canvas_state_checked is not None
                and now - self._last_canvas_state_checked < self.observability_interval
            ):
                return False
            msg = format_canvas_state(
                self.canvas_state_manager, self.reference_manager,
            )
            try:
                sent = self._send_observability(types.Content(parts=[types.Part(text=msg)]), msg)
            except Exception as e:
                logger.error(f"[LiveAgentSession] Failed to send canvas observability update: {e}", exc_info=True)
                return False
            self._last_canvas_state_checked = now
            if sent:
                self.last_canvas_state_sent = now
        self._schedule_doodle_snapshot()
        if not sent:
            return False
        logger.info("[LiveAgentSession] Canvas state update: %s", msg.replace("\n", " | "))
        return True

    def send_collaboration_toggle_observability(self) -> bool:
        """Send a canvas update for a collaboration toggle, subject to a cooldown.

        A successful update also refreshes ``last_canvas_state_sent``, naturally
        deferring the next periodic canvas observability update.
        """
        if not self.is_alive or not self.websocket_connected:
            logger.debug(
                "[LiveAgentSession] User disconnected or session stopped; suppressing collaboration toggle update for session %s.",
                self.theater_id,
            )
            return False

        now = time.monotonic()
        with self.state_lock:
            if (
                self.last_collaboration_observability_sent is not None
                and now - self.last_collaboration_observability_sent
                < self.collaboration_observability_cooldown
            ):
                logger.debug(
                    "[LiveAgentSession] Collaboration toggle update is cooling down for session %s.",
                    self.theater_id,
                )
                return False

            msg = format_canvas_state(
                self.canvas_state_manager, self.reference_manager,
            )
            try:
                sent = self._send_observability(types.Content(parts=[types.Part(text=msg)]), msg)
            except Exception as e:
                logger.error(
                    "[LiveAgentSession] Failed to send collaboration toggle observability update: %s",
                    e,
                    exc_info=True,
                )
                return False
            scheduled_snapshot = self._can_schedule_doodle_snapshot()
            if sent:
                self.last_canvas_state_sent = now
            if sent or scheduled_snapshot:
                self.last_collaboration_observability_sent = now

        if scheduled_snapshot:
            self._schedule_doodle_snapshot()
        if not sent:
            return False
        logger.info("[LiveAgentSession] Collaboration toggle canvas state update: %s", msg.replace("\n", " | "))
        return True

    def send_agent_requested_observability(
        self, force: bool = False, *, include_capture_reference: bool = True
    ) -> bool:
        """Send an explicit agent-requested canvas update and defer regular pulses.

        Unlike the regular text pulse, this request includes a visual snapshot
        of the current canvas when it is available so the agent can inspect it.
        When viewer doodles are active, the annotated composite is attached in
        the *same* content item as the state text.  Sending the base image and
        then an asynchronous doodle image made it easy for a live turn to act
        on the unannotated image before the annotation arrived.
        Disable include_capture_reference for updates that only need to inspect
        the snapshot, without saving an image-tool reference or advertising it.
        """
        if not self.is_alive or not self.observability_tool_enabled:
            return False
        if not force and not self.websocket_connected:
            logger.debug(
                "[LiveAgentSession] User disconnected; suppressing agent-requested canvas update for session %s.",
                self.theater_id,
            )
            return False

        now = time.monotonic()
        with self.state_lock:
            msg = format_canvas_state(
                self.canvas_state_manager, self.reference_manager,
            )
            parts = [types.Part(text=msg)]
            image_part = self._get_current_canvas_image_part()
            if image_part:
                if (
                    self.canvas_state_manager.ui.viewer_collab_enabled
                    and self.canvas_state_manager.doodles.has_visible_annotations()
                ):
                    parts.append(types.Part(
                        text="[Viewer Annotations]: The attached image is the current canvas with the audience annotations applied."
                    ))
                parts.append(image_part)
            try:
                sent = self._send_observability(
                    types.Content(parts=parts), msg, force=force,
                    include_capture_reference=include_capture_reference,
                )
            except Exception as e:
                logger.error(
                    "[LiveAgentSession] Failed to send agent-requested canvas observability update: %s",
                    e,
                    exc_info=True,
                )
                return False
            # Share the periodic timestamp with every observation source.
            if not sent:
                return False
            self.last_canvas_state_sent = now

        # The visual attached above already includes viewer doodles when
        # collaboration is enabled, so do not enqueue a second, late image.
        logger.info("[LiveAgentSession] Agent-requested canvas state update: %s", msg.replace("\n", " | "))
        return True

    def _get_current_canvas_image_part(self) -> Optional[types.Part]:
        """Return the current visible canvas image as an inline part.

        Prefer the server-rendered doodle composite during collaboration.  It
        is lossless WebP regardless of the source-image format and is also a
        reliable decode path for the Live API.  Fall back to the source image
        when there is no visible annotation or the composite cannot be made.
        """
        canvas = self.canvas_state_manager
        if (
            canvas
            and canvas.ui.viewer_collab_enabled
            and canvas.doodles.has_visible_annotations()
        ):
            try:
                snapshot = canvas.doodles.snapshot_webp(canvas.visual.shown_image_path)
                if snapshot:
                    return types.Part(
                        inline_data=types.Blob(mime_type="image/webp", data=snapshot)
                    )
            except Exception:
                logger.exception(
                    "Could not render doodle composite for observability in theater %s",
                    self.theater_id,
                )

        image_path = canvas.visual.shown_image_path if canvas else None
        if not image_path:
            return None
        try:
            path = Path(image_path)
            if not path.is_file():
                return None
            mime_type, _ = mimetypes.guess_type(path.name)
            if not mime_type or not mime_type.startswith("image/"):
                return None
            image_data = path.read_bytes()
            if not image_data:
                return None
            return types.Part(inline_data=types.Blob(mime_type=mime_type, data=image_data))
        except OSError as error:
            logger.warning(
                "[LiveAgentSession] Could not load current canvas image for observability in theater %s: %s",
                self.theater_id,
                error,
            )
            return None

    def _can_schedule_doodle_snapshot(self) -> bool:
        """Return whether a doodle snapshot capture is allowed and has visible annotations."""
        return bool(
            self.is_alive
            and self.websocket_connected
            and self.observability_tool_enabled
            and self.canvas_state_manager
            and self.canvas_state_manager.ui.viewer_collab_enabled
            and self.canvas_state_manager.doodles.has_visible_annotations()
        )

    def _schedule_doodle_snapshot(self) -> None:
        """Schedule one composite doodle render without blocking the event loop."""
        if not self._can_schedule_doodle_snapshot():
            return

        def start_render() -> None:
            if self._doodle_snapshot_task and not self._doodle_snapshot_task.done():
                return
            self._doodle_snapshot_task = asyncio.create_task(self._send_doodle_snapshot())

        loop = self._event_loop
        if loop and loop.is_running():
            loop.call_soon_threadsafe(start_render)
            return
        try:
            asyncio.get_running_loop().call_soon(start_render)
        except RuntimeError:
            logger.debug("No running event loop available for doodle snapshot in theater %s", self.theater_id)

    async def _send_doodle_snapshot(self) -> None:
        """Render the composite WebP in a worker, then enqueue it for the agent."""
        if not self._can_schedule_doodle_snapshot():
            return
        try:
            snapshot = await asyncio.to_thread(
                self.canvas_state_manager.doodles.snapshot_webp,
                self.canvas_state_manager.visual.shown_image_path,
            )
            if snapshot and self._can_schedule_doodle_snapshot():
                content = types.Content(
                    role="user",
                    parts=[
                        types.Part(text="[Viewer Annotations]: A composite canvas image with audience annotations is attached."),
                        types.Part(inline_data=types.Blob(mime_type="image/webp", data=snapshot)),
                    ],
                )
                with self.state_lock:
                    self._send_observability(content)
        except Exception:
            logger.exception("Failed to render viewer doodle snapshot for theater %s", self.theater_id)

    def start_background_tasks(self) -> None:
        """Start the live runner plus independent refresh and notification loops."""
        self._event_loop = asyncio.get_running_loop()
        if self.game_tool is not None:
            self.game_tool.game.on_player_action = self._handle_player_game_action
            for action, receipt in self.game_tool.game.pending_story_actions():
                self._handle_player_game_action(action, receipt)
        if self.downstream_task is None or self.downstream_task.done():
            self.downstream_task = asyncio.create_task(self._run_downstream())

        if self.refresh_task is None or self.refresh_task.done():
            self.refresh_task = asyncio.create_task(self._run_canvas_refresh())

        if self.viewer_suggestion_task is None or self.viewer_suggestion_task.done():
            self.viewer_suggestion_task = asyncio.create_task(self._run_viewer_suggestion_loop())

        if self.enable_tool_injection and (self.tool_injection_task is None or self.tool_injection_task.done()):
            self.tool_injection_task = asyncio.create_task(self._run_tool_injection_loop())

        if self.provider.requires_tool_reminders and (
            self.live_tool_reminder_task is None or self.live_tool_reminder_task.done()
        ):
            self.live_tool_reminder_task = asyncio.create_task(
                self._run_live_tool_reminder_loop()
            )

        if self.scene_staging_reminders is not None:
            startup_reminder = self.scene_staging_reminders.on_session_started()
            if startup_reminder is not None:
                self.send_content(startup_reminder, partial=True)

        # Canvas observability begins after the configured startup delay.
        self.send_canvas_state()


    def _handle_player_game_action(self, action: GameAction, receipt: dict[str, JsonValue]) -> None:
        """Deliver committed player moves as complete input turns on the Live event loop."""
        event_id = str(receipt["story_event_id"])
        with self._game_action_lock:
            if event_id in self._queued_game_action_ids:
                return
            self._queued_game_action_ids.add(event_id)
        message = (
            "[Player Game Action]\n"
            "This move has already been applied. Respond to the player and play as Narratron "
            "when the game rules permit. Do not repeat the player's move.\n"
            + json.dumps({"action": action.model_dump(mode="json"), "receipt": receipt}, ensure_ascii=False)
        )

        def enqueue() -> None:
            sent = False
            try:
                sent = self.send_user_content(types.Content(role="user", parts=[types.Part(text=message)]))
                if not sent:
                    return
                self.game_tool.game.acknowledge_story_action(event_id)
            except Exception:
                logger.exception("Failed to deliver game action %s to Live", event_id)
            finally:
                if not sent:
                    with self._game_action_lock:
                        self._queued_game_action_ids.discard(event_id)

        if self._event_loop is not None and self._event_loop.is_running():
            self._event_loop.call_soon_threadsafe(enqueue)
        else:
            enqueue()

    def _handle_turn_diagnostics_and_nudge(self, event: Event, tool_call_count: int) -> None:
        """Log model-level errors and nudge once when a user turn ends without tool calls."""
        turn_id = self.live_request_queue.user_input_turn_id
        if turn_id != self._tool_turn_id:
            self._tool_turn_id = turn_id
            self._turn_tool_calls = 0
            self._turn_model_text = ""
            self._turn_had_error = False
            self._turn_nudged = False

        if (
            event.error_code is not None
            or event.error_message is not None
            or event.finish_reason == types.FinishReason.MALFORMED_FUNCTION_CALL
        ):
            self._turn_had_error = True
            logger.warning(
                "[LiveAgentSession] Model error event for theater_id=%s: error_code=%s finish_reason=%s error_message=%s",
                self.theater_id,
                event.error_code,
                event.finish_reason,
                event.error_message,
            )

        if event.content is not None and event.content.parts and event.author != "user":
            for part in event.content.parts:
                if part.text and not part.thought:
                    self._turn_model_text += part.text

        self._turn_tool_calls += tool_call_count
        if (
            event.turn_complete
            and event.interaction_status != types.InteractionStatus.IN_PROGRESS
            and turn_id > 0
            and self._turn_tool_calls == 0
        ):
            logger.warning(
                "[LiveAgentSession] User turn %d completed with no tool calls for theater_id=%s (interrupted=%s, had_error=%s, had_text=%s, reason=%s)",
                turn_id,
                self.theater_id,
                event.interrupted,
                self._turn_had_error,
                bool(self._turn_model_text.strip()),
                event.turn_complete_reason,
            )
            if not event.interrupted and not self._turn_nudged and self.is_alive:
                self._turn_nudged = True
                if self._turn_had_error:
                    nudge_text = (
                        "[System Notification] Your previous response failed before invoking a tool. "
                        "If the orator gave meaningful input, execute the appropriate tool call now."
                    )
                elif self._turn_model_text.strip():
                    nudge_text = (
                        "[System Notification] You responded with plain text outside a tool call, "
                        "which the orator cannot see. Use your tools (such as process_user_action, "
                        "staging tools, or send_chat_message) to fulfill the orator's last input now."
                    )
                else:
                    nudge_text = (
                        "[System Notification] Your previous turn ended without any tool calls. "
                        "If the orator gave meaningful input, invoke the appropriate tool(s) now; "
                        "otherwise remain silent."
                    )
                self.send_notification(
                    types.Content(role="system", parts=[types.Part(text=nudge_text)])
                )

    async def _handle_downstream_stopped(self) -> None:
        """Notify connected clients and close the session after an unexpected stream end."""
        if self.canvas_state_manager is not None:
            try:
                self.canvas_state_manager.tool_response.set_agent_thought("wandering")
            except Exception:
                logger.exception("[LiveAgentSession] Could not update failed agent thought for theater_id=%s", self.theater_id)
        try:
            await self.broadcast_text(json.dumps({
                "type": "agent_failed",
                "detail": "Narratron lost its train of thought and stopped.",
            }))
        finally:
            self.close()

    async def _run_downstream(self) -> None:
        """Consume backend events and broadcast them to attached WebSockets."""
        logger.info("[LiveAgentSession] Starting %s backend for theater_id=%s", self.provider.id, self.theater_id)
        try:
            if await self.session_service.get_session(
                app_name=self.runner.app_name,
                user_id=self.adk_user_id,
                session_id=self.adk_session_id,
            ) is None or self.status == 'stopped':
                await self.session_service.create_session(
                    app_name=self.runner.app_name,
                    user_id=self.adk_user_id,
                    session_id=self.adk_session_id,
                )
                logger.info(f"[LiveAgentSession] Created ADK session {self.adk_session_id} for user {self.adk_user_id}")

            async with aclosing(self.provider.run_live(LiveAgentRunRequest(
                runner=self.runner,
                user_id=self.adk_user_id,
                session_id=self.adk_session_id,
                input_queue=self.live_request_queue,
                run_config=self.run_config,
            ))) as events:
                async for event in events:
                    self._update_chat_turn(event)
                    function_calls = event.get_function_calls()
                    if function_calls:
                        self.record_live_agent_tool_calls(len(function_calls))
                        self.live_request_queue.record_model_tool_calls(len(function_calls))
                        for call in function_calls:
                            logger.info(f"[Agent Tool Call] Function: {call.name}, Args: {call.args}")
                            if self.scene_staging_reminders is not None and call.name:
                                self.scene_staging_reminders.on_tool_called(call.name)
                    self._handle_turn_diagnostics_and_nudge(event, len(function_calls))

                    event_dict = json.loads(event.model_dump_json(exclude_none=True, by_alias=True))
                    if "content" in event_dict and "parts" in event_dict["content"]:
                        event_dict["content"]["parts"] = [
                            part for part in event_dict["content"]["parts"]
                            if "inlineData" not in part
                        ]

                    event_json = json.dumps(event_dict)
                    await self.broadcast_text(event_json)

            if self.status != "stopped":
                logger.warning(
                    "[LiveAgentSession] Live stream ended unexpectedly for theater_id=%s",
                    self.theater_id,
                )
                await self._handle_downstream_stopped()
        except asyncio.CancelledError:
            logger.debug(f"[LiveAgentSession] downstream_task cancelled for theater_id={self.theater_id}")
        except Exception as e:
            logger.error(f"[LiveAgentSession] Exception in downstream_task for theater_id={self.theater_id}: {e}", exc_info=True)
            await self._handle_downstream_stopped()

    async def _run_canvas_refresh(self):
        try:
            while True:
                db_inst = self._get_database()
                owner_id = self._get_owner_id(db_inst)
                if db_inst and owner_id:
                    try:
                        owner = db_inst.get_user_by_id(owner_id)
                        if owner and owner.get("credits", 0.0) <= 0.0:
                            logger.warning(f"[LiveAgentSession] Owner user {owner_id} credit balance <= 0. Auto-stopping agent session for {self.theater_id}.")
                            await self.broadcast_text(json.dumps({
                                "type": "insufficient_credits",
                                "detail": "Agent stopped because the theater owner's credit balance reached 0 or less.",
                                "credits": owner.get("credits", 0.0),
                            }))
                            self.close()
                            return
                    except Exception as err:
                        logger.debug(f"[LiveAgentSession] Periodic credit check error: {err}")
                self.send_canvas_state()
                await asyncio.sleep(60.0)
        except asyncio.CancelledError:
            return

    def inject_tool_definitions(self) -> bool:
        """Formats and populates updated tool definitions into the session's live request queue."""
        if not self.tool_bundle:
            return False
        text = self.tool_bundle.format_descriptions()
        content = types.Content(parts=[types.Part(text=text)])
        return self.send_content(content)

    async def _run_tool_injection_loop(self):
        """Task that populates the live request queue with tool definitions on a 30s interval when enabled."""
        if not self.enable_tool_injection:
            return
        try:
            while True:
                await asyncio.sleep(TOOL_INJECTION_INTERVAL_SECONDS)
                if self.websocket_connected and self.tool_bundle:
                    logger.info(f"[LiveAgentSession] Populating live request queue with tool definitions for session {self.theater_id}")
                    self.inject_tool_definitions()
        except asyncio.CancelledError:
            return

    def send_live_tool_reminder(self) -> bool:
        """Remind the model to use tools while its post-user-input budget remains."""
        if not self.is_alive or not self.live_request_queue.live_tool_window_active:
            return False
        media_state = format_reminder_media_state(
            self.canvas_state_manager.visual,
            self.canvas_state_manager.audio,
        )
        content = types.Content(parts=[types.Part(
            text=(
                "[System Notification] The speaker is silent and you still have tool-call budget. "
                f"You may use your available tools now. {media_state}"
            )
        )])
        return self.send_content(content)

    async def _run_live_tool_reminder_loop(self):
        """Inject a tool reminder every three seconds during a post-user-input tool window."""
        try:
            while True:
                await asyncio.sleep(LIVE_TOOL_REMINDER_INTERVAL_SECONDS)
                if self.send_live_tool_reminder():
                    logger.debug(
                        "[LiveAgentSession] Sent live tool reminder for theater %s.",
                        self.theater_id,
                    )
        except asyncio.CancelledError:
            return


    async def add_websocket(self, websocket: WebSocket, user_id: Optional[int] = None):
        async with self.ws_lock:
            was_disconnected = len(self.websockets) == 0 or self.status == "stopped"
            self.websockets.add(websocket)
            self.websocket_user_ids[websocket] = user_id
            self.status = "active"
            self.last_active_at = time.time()
            self._has_connected = True
            logger.info(f"[LiveAgentSession] WebSocket attached to session {self.theater_id} (total={len(self.websockets)})")

        if was_disconnected:
            logger.info(f"[LiveAgentSession] User reconnected for session {self.theater_id}; re-enabling state information.")
            self.send_canvas_state()
            self._record_theater_connection()
            if self.canvas_state_manager is not None:
                self.canvas_state_manager.notify_changed("latest")

    def _record_theater_connection(self) -> Tuple[Optional[str], Optional[str]]:
        """Record this connection and return the previous lifecycle timestamps."""
        if not getattr(self, "theater_manager", None):
            return None, None
        try:
            return self.theater_manager.record_theater_connected(self.theater_id)
        except Exception:
            logger.exception(
                "[LiveAgentSession] Failed to record theater connection for %s",
                self.theater_id,
            )
            return None, None

    def _record_theater_disconnection(self) -> None:
        """Persist the end of a theater connection without disrupting teardown."""
        if not getattr(self, "theater_manager", None):
            return
        try:
            self.theater_manager.record_theater_disconnected(self.theater_id)
        except Exception:
            logger.exception(
                "[LiveAgentSession] Failed to record theater disconnection for %s",
                self.theater_id,
            )

    def _get_last_auto_begin_at(self) -> Optional[str]:
        """Read the durable auto-begin marker without changing connection state."""
        if not getattr(self, "theater_manager", None):
            return None
        try:
            metadata = self.theater_manager.get_theater(self.theater_id)
            return metadata.last_auto_begin_at if metadata else None
        except Exception:
            logger.exception(
                "[LiveAgentSession] Failed to read the auto-begin marker for %s",
                self.theater_id,
            )
            return None

    def _record_auto_begin(self) -> None:
        """Persist a successful auto-begin without disrupting the live session."""
        if not getattr(self, "theater_manager", None):
            return
        try:
            self.theater_manager.record_auto_begin(self.theater_id)
        except Exception:
            logger.exception(
                "[LiveAgentSession] Failed to record auto-begin for %s",
                self.theater_id,
            )

    @staticmethod
    def _was_auto_begin_within_cooldown(last_auto_begin_at: Optional[str]) -> bool:
        if not last_auto_begin_at:
            return False
        try:
            auto_begin_at = datetime.fromisoformat(last_auto_begin_at.replace("Z", "+00:00"))
            if auto_begin_at.tzinfo is None:
                auto_begin_at = auto_begin_at.replace(tzinfo=timezone.utc)
            return (datetime.now(timezone.utc) - auto_begin_at).total_seconds() < AUTO_BEGIN_COOLDOWN_SECONDS
        except (TypeError, ValueError):
            logger.warning("Invalid last_auto_begin_at value %r; allowing auto-begin.", last_auto_begin_at)
            return False

    def _auto_begin_adventure(
        self,
        last_auto_begin_at: Optional[str] = None,
    ) -> None:
        """Start one configured Adventure Mode opening without involving Live."""
        story_planning_config = self.config.get("story_planning", {})
        if (
            self._auto_begin_started
            or not isinstance(story_planning_config, dict)
            or not story_planning_config.get("adventure_mode", False)
            or not story_planning_config.get("auto_begin", False)
            or not self.story_planning_tools
            or not hasattr(self.story_planning_tools, "process_system_action")
        ):
            return
        if self._was_auto_begin_within_cooldown(last_auto_begin_at):
            logger.info(
                "[LiveAgentSession] Skipping auto-begin for theater %s; it auto-began within the last hour.",
                self.theater_id,
            )
            return

        # The opening is system-initiated, so it must not wait for a spoken
        # player action even when subsequent actions require voice input.
        self.record_user_input()
        self._auto_begin_started = True
        try:
            result = self.story_planning_tools.process_system_action(
                AUTO_BEGIN_ADVENTURE_ACTION, "Starting/Resuming Adventure"
            )
            if not (isinstance(result, dict) and result.get("error")):
                self._record_auto_begin()
            logger.info(
                "[LiveAgentSession] Auto-begin requested for theater %s: %s",
                self.theater_id,
                result,
            )
        except Exception:
            logger.exception(
                "[LiveAgentSession] Failed to auto-begin adventure for theater %s",
                self.theater_id,
            )

    async def revoke_websockets_except(self, active_user_id: int) -> None:
        """Close agent-control sockets belonging to a previous baton holder."""
        async with self.ws_lock:
            sockets_to_close = [
                websocket
                for websocket in self.websockets
                if self.websocket_user_ids.get(websocket) != active_user_id
            ]
        for websocket in sockets_to_close:
            try:
                await websocket.close(code=1008)
            except (RuntimeError, ConnectionResetError):
                pass

    def set_active_controller(self, user_id: Optional[int]) -> None:
        """Hand off live input without disconnecting the agent session.

        The Live API needs the previous audio activity to end before another
        controller begins one.  Emit that boundary here rather than relying on
        a browser frame that may arrive after its baton access was revoked.
        """
        if (
            self.active_controller_user_id is not None
            and self.active_controller_user_id != user_id
        ):
            self.send_activity_end()
        self.active_controller_user_id = user_id

    def can_accept_controller_input(self, user_id: Optional[int]) -> bool:
        """Return whether this socket's user currently holds the baton."""
        return (
            self.active_controller_user_id is None
            or user_id == self.active_controller_user_id
        )

    @property
    def voice_minutes(self) -> float:
        """Calculate voice minutes from total raw PCM 16kHz audio input bytes (1,920,000 bytes/min)."""
        return self.audio_bytes_received / 1920000.0

    def record_image_created(self, image_path: str = ""):
        """Record image created for active theater session and flush usage."""
        self.images_created_count += 1
        self.unbilled_images += 1
        logger.info(f"[LiveAgentSession] Image created recorded for theater {self.theater_id} (total={self.images_created_count})")
        self.flush_usage_to_db()

    def record_music_created(self, music_path: str = ""):
        """Record music track created for active theater session and flush usage."""
        if self.scene_staging_reminders is not None:
            self.scene_staging_reminders.reset_music()
        self.music_created_count += 1
        self.unbilled_music += 1
        logger.info(f"[LiveAgentSession] Music created recorded for theater {self.theater_id} (total={self.music_created_count})")
        self.flush_usage_to_db()

    def record_interactive_canvas_used(self, detail: str = ""):
        """Record interactive canvas tool usage for active theater session and flush usage."""
        self.interactive_canvas_used_count += 1
        self.unbilled_interactive_canvas += 1
        logger.info(f"[LiveAgentSession] Interactive canvas usage recorded for theater {self.theater_id} (total={self.interactive_canvas_used_count})")
        self.flush_usage_to_db()

    def record_layered_animation_created(self, animation_id: str = ""):
        """Record layered animation created for active theater session and flush usage."""
        self.layered_animations_created_count += 1
        self.unbilled_layered_animations += 1
        logger.info(f"[LiveAgentSession] Layered animation created recorded for theater {self.theater_id} (total={self.layered_animations_created_count})")
        self.flush_usage_to_db()

    def record_sound_effect_used(self, detail: str = "") -> None:
        """Record sound effect tool usage for active theater session and flush usage."""
        self.sound_effects_used_count += 1
        self.unbilled_sound_effects += 1
        logger.info(f"[LiveAgentSession] Sound effect usage recorded for theater {self.theater_id} (total={self.sound_effects_used_count})")
        self.flush_usage_to_db()

    def record_story_plan_completed(self):
        """Record a successfully resolved story-planning turn and flush it for billing."""
        if self.image_tools:
            self.image_tools.record_story_plan_completed()
        if self.interactive_canvas_tools:
            self.interactive_canvas_tools.record_story_plan_completed()
        self.story_plans_count += 1
        self.unbilled_story_plans += 1
        if self.character_voicing_enabled or self.narration_voicing_enabled:
            self.character_voiced_turns_count += 1
            self.unbilled_character_voiced_turns += 1
        logger.info(
            "[LiveAgentSession] Story plan completed for theater %s (total=%s)",
            self.theater_id,
            self.story_plans_count,
        )
        self.flush_usage_to_db()

    def record_live_agent_tool_calls(self, count: int) -> None:
        """Bill every model-emitted tool call, including lookups and failed calls."""
        if count <= 0:
            return
        self.live_agent_tool_calls_count += count
        self.unbilled_live_agent_tool_calls += count
        self.flush_usage_to_db()

    def record_audio_input(self, byte_count: int) -> None:
        """Track incoming PCM audio for diagnostics without billing input."""
        if byte_count <= 0:
            return
        self.record_user_input()
        self.audio_bytes_received += byte_count

    def flush_usage_to_db(self) -> None:
        """Settle tool-call and generated-output usage with retry-safe event keys."""
        if (
            self.unbilled_live_agent_tool_calls > 0
            or self.unbilled_images > 0
            or self.unbilled_music > 0
            or self.unbilled_story_plans > 0
            or self.unbilled_character_voiced_turns > 0
            or self.unbilled_interactive_canvas > 0
            or self.unbilled_layered_animations > 0
            or self.unbilled_sound_effects > 0
        ):
            self._pending_usage_batches.append((
                f"live-usage:{self.theater_id}:{uuid.uuid4()}",
                self.unbilled_live_agent_tool_calls,
                self.unbilled_images,
                self.unbilled_music,
                self.unbilled_story_plans,
                self.unbilled_character_voiced_turns,
                self.unbilled_interactive_canvas,
                self.unbilled_layered_animations,
                self.unbilled_sound_effects,
            ))
            self.unbilled_live_agent_tool_calls = 0
            self.unbilled_images = 0
            self.unbilled_music = 0
            self.unbilled_story_plans = 0
            self.unbilled_character_voiced_turns = 0
            self.unbilled_interactive_canvas = 0
            self.unbilled_layered_animations = 0
            self.unbilled_sound_effects = 0

        if not self._pending_usage_batches:
            return

        db_inst = self._get_database()
        owner_id = self._get_owner_id(db_inst)

        if db_inst and owner_id:
            while self._pending_usage_batches:
                event_key, unbilled_tool_calls, unbilled_img, unbilled_mus, unbilled_story_plans, unbilled_character_voiced_turns, unbilled_canvas, unbilled_layered_anim, unbilled_sound_effects = self._pending_usage_batches[0]
                try:
                    updated_user = db_inst.record_user_usage(
                        user_id=owner_id,
                        live_agent_tool_calls=unbilled_tool_calls,
                        voice_minutes=0.0,
                        images_created=unbilled_img,
                        music_created=unbilled_mus,
                        story_plans=unbilled_story_plans,
                        character_voiced_turns=unbilled_character_voiced_turns,
                        interactive_canvas_used=unbilled_canvas,
                        layered_animations_created=unbilled_layered_anim,
                        sound_effects_used=unbilled_sound_effects,
                        idempotency_key=event_key,
                    )
                    self._pending_usage_batches.pop(0)
                    auth_session_cache.invalidate_user(owner_id)
                    logger.info(
                        f"[LiveAgentSession] Flushed usage to DB for user {owner_id} (theater {self.theater_id}): live_agent_tool_calls={unbilled_tool_calls}, images={unbilled_img}, music={unbilled_mus}, story_plans={unbilled_story_plans}, character_voiced_turns={unbilled_character_voiced_turns}, interactive_canvas={unbilled_canvas}, layered_animations={unbilled_layered_anim}, sound_effects={unbilled_sound_effects}"
                    )
                    credits_remaining = updated_user.get("credits", 0.0) if updated_user else 1.0
                    if credits_remaining <= 0.0:
                        logger.warning(
                            f"[LiveAgentSession] Owner user {owner_id} credit balance reached <= 0 ({credits_remaining:.2f}). Gracefully stopping agent session for theater {self.theater_id}."
                        )
                        try:
                            loop = asyncio.get_running_loop()
                            loop.create_task(self.broadcast_text(json.dumps({
                                "type": "insufficient_credits",
                                "detail": "Agent stopped because the theater owner's credit balance reached 0 or less.",
                                "credits": credits_remaining,
                            })))
                        except RuntimeError:
                            pass
                        self.close()
                except Exception as e:
                    # Retain the exact event key and payload.  Retrying it is
                    # safe whether the timed-out commit did or did not land.
                    logger.error(f"[LiveAgentSession] Error flushing usage to DB: {e}")
                    return

    def get_usage(self) -> Dict[str, Any]:
        """Return usage summary dictionary for the active session."""
        return {
            "theater_id": self.theater_id,
            "owner_user_id": self.owner_user_id,
            "voice_minutes": self.voice_minutes,
            "images_created": self.images_created_count,
            "music_created": self.music_created_count,
            "story_plans": self.story_plans_count,
            "character_voiced_turns": self.character_voiced_turns_count,
            "interactive_canvas_used": self.interactive_canvas_used_count,
            "sound_effects_used": self.sound_effects_used_count,
            "total_audio_bytes": self.audio_bytes_received,
            "live_agent_tool_calls": self.live_agent_tool_calls_count,
        }

    def _get_database(self) -> Optional[Any]:
        """Return the database manager supplied by the session manager."""
        return self.database_manager

    def _get_owner_id(self, db_inst: Optional[Any]) -> Optional[int]:
        if self.owner_user_id is None and db_inst:
            try:
                deployment = db_inst.get_deployment(self.theater_id)
                if deployment:
                    self.owner_user_id = deployment.get("user_id")
            except Exception as e:
                logger.debug(f"[LiveAgentSession] Could not fetch deployment owner: {e}")
        return self.owner_user_id

    def save_named_elements_to_session_state(self):
        """Save named elements snapshot to canvas state / session state when agent connection drops."""
        tools = self.story_planning_tools
        if tools:
            if hasattr(tools, "save_to_session_state"):
                tools.save_to_session_state()
            elif hasattr(tools, "get_present_elements") and self.canvas_state_manager:
                if hasattr(self.canvas_state_manager, "set_named_elements"):
                    self.canvas_state_manager.set_named_elements(
                        tools.get_present_elements()
                    )

    async def remove_websocket(self, websocket: WebSocket):
        async with self.ws_lock:
            self.websockets.discard(websocket)
            self.websocket_user_ids.pop(websocket, None)
            self.last_active_at = time.time()
            is_now_disconnected = len(self.websockets) == 0
            if is_now_disconnected and getattr(self, "status", None) != "stopped":
                self.status = "ready"
            logger.info(f"[LiveAgentSession] WebSocket detached from session {self.theater_id} (remaining={len(self.websockets)})")
            if is_now_disconnected:
                logger.info(f"[LiveAgentSession] User disconnected for session {self.theater_id}; inputs are now suppressed.")
                self.save_named_elements_to_session_state()
        if is_now_disconnected:
            self._record_theater_disconnection()
        self.flush_usage_to_db()

    async def broadcast_text(self, text: str):
        async with self.ws_lock:
            for ws in list(self.websockets):
                try:
                    if hasattr(ws, "client_state") and ws.client_state.name != "CONNECTED":
                        continue
                    await ws.send_text(text)
                except (WebSocketDisconnect, RuntimeError, ConnectionResetError) as err:
                    logger.debug(f"[LiveAgentSession] broadcast_text skipped (closed): {err}")
                    self.websockets.discard(ws)
                    self.websocket_user_ids.pop(ws, None)

    def close(self) -> None:
        """Close LiveRequestQueue and cancel background tasks."""
        if self.websocket_connected:
            self._record_theater_disconnection()
        self.status = "stopped"
        if self.canvas_state_manager is not None:
            self.canvas_state_manager.notify_changed("latest")
        self.save_named_elements_to_session_state()
        self.flush_usage_to_db()
        if self.downstream_task and not self.downstream_task.done():
            self.downstream_task.cancel()
        if self.refresh_task and not self.refresh_task.done():
            self.refresh_task.cancel()
        if self.viewer_suggestion_task and not self.viewer_suggestion_task.done():
            self.viewer_suggestion_task.cancel()
        if self.tool_injection_task and not self.tool_injection_task.done():
            self.tool_injection_task.cancel()
        if self.live_tool_reminder_task and not self.live_tool_reminder_task.done():
            self.live_tool_reminder_task.cancel()
        if self._doodle_snapshot_task and not self._doodle_snapshot_task.done():
            self._doodle_snapshot_task.cancel()
        if self.scene_staging_reminders is not None:
            self.scene_staging_reminders.close()
        if self.story_planning_tools is not None:
            self.story_planning_tools.close()
        if self.game_tool is not None:
            game = self.game_tool.game
            if game.on_player_action == self._handle_player_game_action:
                game.on_player_action = None
        try:
            self.live_request_queue.close()
        except Exception as e:
            logger.debug(f"[LiveAgentSession] Error closing live_request_queue: {e}")

from services.live_agent import create_agent, create_tool_bundle_for_session  # noqa: E402


class LiveAgentSessionManager:
    def __init__(
        self,
        theater_manager: TheaterManager,
        database_manager: DatabaseManager,
        music_catalog: MusicCatalog,
        sound_effects_catalog: SoundEffectsCatalog,
        canvas_state_service: CanvasStateService,
        decision_provider: DecisionProvider,
        app_name: str = "narratron-combined",
        config: Optional[dict] = None,
    ) -> None:
        self.app_name = app_name
        self.config = config or {}
        self.theater_manager = theater_manager
        self.database_manager = database_manager
        self.music_catalog = music_catalog
        self.sound_effects_catalog = sound_effects_catalog
        self.canvas_state_service = canvas_state_service
        if decision_provider is None:
            raise ValueError("decision_provider is required.")
        self.decision_provider = decision_provider
        self._sessions: Dict[str, LiveAgentSession] = {}
        self.shared_session_service = InMemorySessionService()

        # Construct run_config internally from configuration
        self.run_config = build_run_config(config=self.config)

    def get_session(self, theater_id: str) -> Optional[LiveAgentSession]:
        """Retrieve an active agent session by theater_id if present."""
        return self._sessions.get(theater_id)

    def get_theater_ids_for_owner(self, owner_user_id: int) -> list[str]:
        """Return theater IDs for sessions owned by owner_user_id."""
        return [
            theater_id
            for theater_id, session in list(self._sessions.items())
            if session.owner_user_id == owner_user_id
        ]

    def get_or_create_session(
        self,
        theater_id: str,
        use_in_memory_artifacts: bool = False,
    ) -> LiveAgentSession:
        """Fetch an existing active session or instantiate a new LiveAgentSession."""
        existing = self.get_session(theater_id)
        if existing and existing.is_alive:
            existing.last_active_at = time.time()
            return existing

        if existing:
            logger.info(f"[LiveAgentSessionManager] Existing session for theater_id={theater_id} is dead or stopped (status={existing.status}). Purging and recreating.")
            existing.close()
            self._sessions.pop(theater_id, None)

        logger.info(f"[LiveAgentSessionManager] Creating new LiveAgentSession for theater_id={theater_id}")

        self.canvas_state_service.apply_pending_package_reload(theater_id)
        canvas_mgr = self.canvas_state_service.get(theater_id)

        theater_config = get_theater_config(theater_id, theater_manager=self.theater_manager)
        story_planning_config = theater_config.get("story_planning", {})
        story_plan_dict = (
            story_planning_config
            if type(story_planning_config) is dict
            else {}
        )
        speech_conf = theater_config.get("speech")
        speech_dict = (
            speech_conf
            if type(speech_conf) is dict
            else {}
        )

        char_voicing = bool(
            (story_plan_dict.get("adventure_mode", False) and story_plan_dict.get("character_voicing", False))
            or speech_dict.get("character_voicing", False)
        )
        narr_voicing = bool(
            story_plan_dict.get("adventure_mode", False) and story_plan_dict.get("narration_voicing", False)
        )

        if char_voicing or narr_voicing:
            app_speech = get_app_config().get("speech", {})
            provider_options = dict(app_speech)
            if "voice_language_code" in speech_dict:
                provider_options.setdefault("voice_language_code", speech_dict["voice_language_code"])

            char_provider_id = str(
                app_speech.get("character_provider")
                or app_speech.get("provider")
                or "gemini-flash-tts"
            )
            narr_provider_id = str(
                app_speech.get("narration_provider")
                or app_speech.get("character_provider")
                or app_speech.get("provider")
                or "google-chirp-3-hd"
            )

            primary_provider = get_speech_provider(char_provider_id, provider_options)
            narration_provider = (
                get_speech_provider(narr_provider_id, provider_options)
                if narr_voicing and narr_provider_id != char_provider_id
                else primary_provider
            )

            accent_aug = speech_dict.get("accent_augmentation")
            if accent_aug is None and "accent_augmentation" in theater_config:
                accent_aug = theater_config.get("accent_augmentation")

            gender_aug = speech_dict.get("gender_augmentation")
            if gender_aug is None and "gender_augmentation" in theater_config:
                gender_aug = theater_config.get("gender_augmentation")

            canvas_mgr.story.enable_scene_speech(
                primary_provider,
                accent_augmentation=True if accent_aug is None else bool(accent_aug),
                gender_augmentation=True if gender_aug is None else bool(gender_aug),
                character_voicing=char_voicing,
                narration_voicing=narr_voicing,
                narration_provider=narration_provider,
                narration_voice=str(app_speech.get("narration_voice") or "").strip() or None,
            )
        adventure_sound_effects = bool(
            story_plan_dict.get("adventure_mode", False)
            and story_plan_dict.get("sound_effects", False)
        )
        if adventure_sound_effects:
            sound_conf = theater_config.get("sound_effects")
            sound_dict = sound_conf if type(sound_conf) is dict else {}
            app_sfx_conf = get_app_config().get("sound_effects")
            app_sfx_dict = app_sfx_conf if type(app_sfx_conf) is dict else {}
            provider_id = str(
                sound_dict.get("provider")
                or app_sfx_dict.get("provider")
                or "fal-sonilo-v1-1-sfx"
            )
            duration_raw = sound_dict.get("duration_seconds", app_sfx_dict.get("duration_seconds", 2.0))
            duration_seconds = float(duration_raw) if duration_raw is not None else 2.0
            canvas_mgr.story.enable_scene_sound_effects(
                provider=get_sound_effects_provider(provider_id),
                decision_provider=self.decision_provider,
                sound_effects_catalog=self.sound_effects_catalog,
                duration_seconds=duration_seconds,
            )
        theater = self.theater_manager.theater(theater_id)
        tool_bundle = create_tool_bundle_for_session(
            theater,
            canvas_manager=canvas_mgr,
            decision_provider=self.decision_provider,
            music_catalog=self.music_catalog,
            sound_effects_catalog=self.sound_effects_catalog,
        )

        provider = get_live_agent_provider(build_live_agent_config(theater_config).provider)
        session_agent = create_agent(theater, tool_bundle=tool_bundle, provider=provider)

        disk_service_path = theater.artifacts_dir()
        if use_in_memory_artifacts:
            artifact_service = PreloadedInMemoryArtifactService()
            test_data_dir = Path(__file__).parent.parent / "testing" / "testdata"
            if test_data_dir.exists():
                artifact_service.preload_directory(test_data_dir, app_name=self.app_name)
        else:
            artifact_service = DiskArtifactService(disk_service_path, storage_changed=theater.storage_changed)

        runner = Runner(
            app_name=self.app_name,
            agent=session_agent,
            session_service=self.shared_session_service,
            artifact_service=artifact_service,
        )

        agent_session = LiveAgentSession(
            theater_id=theater_id,
            runner=runner,
            tool_bundle=tool_bundle,
            database_manager=self.database_manager,
            config=theater_config,
            canvas_state_manager=canvas_mgr,
            theater_manager=self.theater_manager,
            music_catalog=self.music_catalog,
            sound_effects_catalog=self.sound_effects_catalog,
            provider=provider,
        )

        agent_session.start_background_tasks()
        self._sessions[theater_id] = agent_session
        return agent_session

    def stop_session(self, theater_id: str) -> bool:
        """Stop and remove an agent session from memory."""
        session = self._sessions.get(theater_id)
        if not session:
            return False

        logger.info(f"[LiveAgentSessionManager] Stopping agent theater_id={theater_id}")
        session.close()
        del self._sessions[theater_id]
        return True

    def cleanup_idle_sessions(self, ttl_seconds: float = 300.0) -> list:
        """Purge sessions that are disconnected from WebSocket and idle for longer than ttl_seconds."""
        now = time.time()
        expired_ids = []
        for sid, session in list(self._sessions.items()):
            if not session.websocket_connected and (now - session.last_active_at) > ttl_seconds:
                expired_ids.append(sid)

        for sid in expired_ids:
            logger.info(f"[LiveAgentSessionManager] Auto-cleaning idle theater_id={sid}")
            self.stop_session(sid)

        return expired_ids

    async def revoke_agent_access_except(self, theater_id: str, active_user_id: int) -> None:
        """Disconnect any live controller that no longer holds this theater's baton."""
        session = self.get_session(theater_id)
        if session:
            await session.revoke_websockets_except(active_user_id)

    def set_active_controller(self, theater_id: str, user_id: Optional[int]) -> None:
        """Keep a live theater session connected when the baton changes hands."""
        session = self.get_session(theater_id)
        if session:
            session.set_active_controller(user_id)
