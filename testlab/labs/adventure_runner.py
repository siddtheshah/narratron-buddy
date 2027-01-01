"""Local adventure runner for testing narrative consistency with real story planning and mocked peripherals.

Open ``/adventure-runner``, start a session, and choose the Game tab to play the
adventure's ``game/game.yaml`` (or ``game.yml`` or ``game.json``). The runner copies
the game package into an isolated theater and shares its live game state with the
story responder and planner. Player moves use the main canvas runtime's validation,
revision checks, and planner callbacks. Moves and resulting narration appear in
session history. Reset reloads the package into a fresh game.

The CLI autoplayer can submit in-character text or use an enabled game control.
It receives the visible game panel, including enabled buttons, their exact
arguments, and the current revision. Game moves run as the player, and the story
planner controls Narratron actions. Autoplay waits for queued planning before
choosing its next move and never retries a committed game move.

Usage:
    # Interactive CLI mode:
    uv run python testlab/labs/adventure_runner.py --adventure example_adventure

    # Non-interactive smoke test:
    uv run python testlab/labs/adventure_runner.py --adventure example_adventure --smoke

    # Autonomous player mode (Autoplay):
    uv run python testlab/labs/adventure_runner.py --adventure example_adventure --autoplay --turns 10

    # Autoplay with custom directives and persona:
    uv run python testlab/labs/adventure_runner.py --adventure example_adventure --autoplay --turns 20 \
        --autoplay-instructions "Play in a realistic style: cautious, pragmatic mortal assistant prioritizing survival."
"""

from __future__ import annotations

from components.lore_library import LoreLibrary
import argparse
import asyncio
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import json
import logging
import os
from pathlib import Path
from threading import RLock
import re
import shutil
import statistics
import sys
import time
from typing import Any, Callable, Dict, List, Optional, Tuple
import uuid

from dotenv import load_dotenv

ROOT_DIR = Path(__file__).resolve().parents[2]
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

if hasattr(sys.stdout, "reconfigure"):
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
if hasattr(sys.stderr, "reconfigure"):
    try:
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

ADVENTURES_DIR = ROOT_DIR / "adventures"
THEATERS_DIR = ROOT_DIR / "theaters"
load_dotenv(ROOT_DIR / ".env")

from jinja2 import StrictUndefined, Template
from google.adk.agents import Agent
from google.adk.apps.app import App
from google.adk.runners import Runner
from google.adk.sessions import InMemorySessionService
from google.genai import types
from pydantic import BaseModel, Field, JsonValue
from game_engine.game_source import GAME_FILENAMES, find_game_file
from game_engine.game_runtime import GameAction, RenderedNode
from game_engine.panel_controls import (
    PanelFormField,
    ResolvedPanelControl,
    resolve_panel_controls,
)

from components.canvas.canvas_state_service import CanvasStateService
from components.reference_manager import ReferenceManager
from components.story.planner_batch import PlannerDecision
from components.story.recorder_batch import RecorderDecision
from tools.reference_tool import ReferenceTool
from components.theater_manager import TheaterManager
from services.live_agent import (
    AGENT_INSTRUCTION_TEMPLATE,
    AUDIENCE_SUGGESTIONS_TEMPLATE,
    get_playlists_context,
    get_references_context,
)
from tools.story import StoryTool, VertexGemini
from tools.notepad_tool import NotepadTool
from tools.tool_bundle import ToolBundle
from providers import get_configured_decision_provider, get_text_response_provider
from providers.decision_provider import DecisionProvider, DecisionRequest, DecisionResult
from providers.text_response_provider import TextResponseProvider, TextResponseRequest, TextResponseResult
from utils.config_loader import (
    apply_app_config,
    deep_merge,
    get_app_config,
    get_theater_default_config,
    save_theater_config,
)

logger = logging.getLogger(__name__)


class MockCanvasState:
    """Tracks mock visual, audio, thought, and interactive UI state for testing."""

    def __init__(self) -> None:
        self.current_image: Optional[str] = None
        self.current_image_prompt: Optional[str] = None
        self.current_image_effect: Optional[str] = None
        self.current_music: Optional[str] = None
        self.music_status: str = "stopped"
        self.current_thought: Optional[str] = None
        self.last_user_help_question: Optional[str] = None
        self.last_interactive_canvas_request: Optional[str] = None
        self.active_animation: Optional[str] = None
        self.tool_logs: List[Dict[str, Any]] = []

    def log_call(self, tool_name: str, args: Dict[str, Any], result: Any) -> None:
        """Record a tool invocation in the chronological trace."""
        entry = {
            "timestamp": time.time(),
            "iso_time": datetime.now(timezone.utc).isoformat(),
            "tool": tool_name,
            "args": args,
            "result": result,
        }
        self.tool_logs.append(entry)
        logger.debug("[MockToolCall] %s -> %s", tool_name, result)

    def as_dict(self) -> Dict[str, Any]:
        return {
            "current_image": self.current_image,
            "current_image_prompt": self.current_image_prompt,
            "current_image_effect": self.current_image_effect,
            "current_music": self.current_music,
            "music_status": self.music_status,
            "current_thought": self.current_thought,
            "last_user_help_question": self.last_user_help_question,
            "last_interactive_canvas_request": self.last_interactive_canvas_request,
            "active_animation": self.active_animation,
            "tool_logs_count": len(self.tool_logs),
        }


class MockToolBundle:
    """Mock implementations of peripheral theater tools that log calls and update mock canvas state."""

    def __init__(
        self,
        canvas_state: MockCanvasState,
        available_references: Optional[List[Dict[str, str]]] = None,
        available_playlists: Optional[Dict[str, List[str]]] = None,
        on_tool_call: Optional[Callable[[str, Dict[str, Any], Any], None]] = None,
    ) -> None:
        self.canvas_state = canvas_state
        self.references = available_references or []
        self.playlists = available_playlists or {}
        self.on_tool_call = on_tool_call
        self._created_images: List[str] = []

    def _record(self, tool_name: str, args: Dict[str, Any], result: Any) -> Any:
        self.canvas_state.log_call(tool_name, args, result)
        if self.on_tool_call:
            try:
                self.on_tool_call(tool_name, args, result)
            except Exception as e:
                logger.warning("Error in tool call callback: %s", e)
        return result

    # --- Reference Tools ---

    def list_references(self) -> List[Dict[str, str]]:
        """List preloaded reference images from the session references directory."""
        return self._record("list_references", {}, list(self.references))

    # --- Image Tools ---

    def create_image(
        self,
        image_prompt: str,
        image_name: str,
        display: bool = True,
        effect: str = "gleam3",
    ) -> str:
        """Creates an image based on a prompt and attaches referenced visual assets."""
        self._created_images.append(image_name)
        if display:
            self.canvas_state.current_image = image_name
            self.canvas_state.current_image_prompt = image_prompt
            self.canvas_state.current_image_effect = effect
        result = f"Created and staged image '{image_name}' with effect '{effect}'."
        return self._record(
            "create_image",
            {
                "image_prompt": image_prompt,
                "image_name": image_name,
                "display": display,
                "effect": effect,
            },
            result,
        )

    def show_image(
        self,
        reference_handle: str,
        transition: str = "crossfade",
        effect: str = "gleam3",
    ) -> str:
        """Shows an image on the canvas using its stable reference handle."""
        self.canvas_state.current_image = reference_handle
        self.canvas_state.current_image_effect = effect
        result = f"Displaying image '{reference_handle}' (transition={transition}, effect={effect})."
        return self._record(
            "show_image",
            {"reference_handle": reference_handle, "transition": transition, "effect": effect},
            result,
        )

    # --- Chat Tools ---

    def send_chat_message(self, text: str) -> str:
        """Updates the pinned Narratron's current thought panel above chat."""
        self.canvas_state.current_thought = text
        result = f"Updated thought panel: {text}"
        return self._record("send_chat_message", {"text": text}, result)

    # --- User Help Tools ---

    def user_help_tool(self, question: str) -> str:
        """Answer a Narratron interface question and post the answer to shared chat.

        Args:
            question: The user's question about the Narratron interface or controls.
        """
        self.canvas_state.last_user_help_question = question
        result = f"User help answer posted in chat for question: {question}"
        return self._record("user_help_tool", {"question": question}, result)

    # --- Music Tools ---

    def play_music(self, music_id: str) -> str:
        """Choose music or a playlist to play on the canvas."""
        self.canvas_state.current_music = music_id
        self.canvas_state.music_status = "playing"
        result = f"Playing music track/playlist '{music_id}'."
        return self._record("play_music", {"music_id": music_id}, result)

    def pause_music(self) -> str:
        """Pause the current music track or playlist."""
        self.canvas_state.music_status = "paused"
        result = "Music paused."
        return self._record("pause_music", {}, result)

    def resume_music(self) -> str:
        """Resume the paused music track or playlist."""
        self.canvas_state.music_status = "playing"
        result = "Music resumed."
        return self._record("resume_music", {}, result)

    def create_music(self, prompt: str, handle: Optional[str] = None) -> str:
        """Generate custom background music and play it on the canvas."""
        music_id = handle or f"gen_track_{len(self.canvas_state.tool_logs) + 1}"
        self.canvas_state.current_music = music_id
        self.canvas_state.music_status = "playing"
        result = f"Generated and playing custom track '{music_id}' for prompt: {prompt}."
        return self._record("create_music", {"prompt": prompt, "handle": handle}, result)

    # --- Character and Scene Reference Tools (Non-Adventure Mode) ---

    def create_or_update_character(
        self,
        name: str,
        description: str = "",
        personality: str = "",
        motivation: str = "",
        quirk: str = "",
        gender: str = "",
        voice_tags: str = "",
    ) -> str:
        """Add or update an NPC character in the current narration session."""
        result = f"Character '{name}' profile updated."
        return self._record(
            "create_or_update_character",
            {
                "name": name,
                "description": description,
                "personality": personality,
                "motivation": motivation,
                "quirk": quirk,
                "gender": gender,
                "voice_tags": voice_tags,
            },
            result,
        )

    def create_or_update_scene(
        self,
        name: str,
        description: str = "",
    ) -> str:
        """Add or update a scene reference in the current narration session."""
        result = f"Scene '{name}' reference updated."
        return self._record(
            "create_or_update_scene",
            {"name": name, "description": description},
            result,
        )

    def lookup_character(self, query: str = "") -> str:
        """List all session characters or search by name or trait."""
        result = f"Character lookup for '{query}': no matching characters."
        return self._record("lookup_character", {"query": query}, result)

    def clear_characters(self) -> str:
        """Clear all active character profiles."""
        result = "All character profiles cleared."
        return self._record("clear_characters", {}, result)

    # --- Interactive Canvas (A2UI) Tools ---

    def update_interactive_canvas(self, request: str) -> str:
        """Ask the canvas-aware A2UI designer to add or update UI for the current state."""
        self.canvas_state.last_interactive_canvas_request = request
        result = f"Interactive canvas updated with request: {request}"
        return self._record("update_interactive_canvas", {"request": request}, result)

    def clear_interactive_canvas(self) -> str:
        """Remove all surfaces when the UI should be reset completely."""
        self.canvas_state.last_interactive_canvas_request = None
        result = "Interactive canvas cleared."
        return self._record("clear_interactive_canvas", {}, result)

    # --- Animation Tools ---

    def create_animation(
        self,
        scene_prompt: str,
        animation_name: str,
        reference_images: Optional[List[str] | str] = None,
    ) -> str:
        """Creates an animation."""
        anim_id = f"anim_{uuid.uuid4().hex[:6]}"
        self.canvas_state.active_animation = anim_id
        result = f"Animation generation started in background with ID '{anim_id}'."
        return self._record(
            "create_animation",
            {
                "scene_prompt": scene_prompt,
                "animation_name": animation_name,
                "reference_images": reference_images,
            },
            result,
        )

    def play_animation(self, animation_id: str) -> str:
        """Plays a ready triframe animation on the canvas."""
        self.canvas_state.active_animation = animation_id
        result = f"Playing animation '{animation_id}' on canvas."
        return self._record("play_animation", {"animation_id": animation_id}, result)

    def browse_animations(self) -> List[Dict[str, Any]]:
        """Browse saved animations."""
        return self._record("browse_animations", {}, [])

    # --- Observability Tools ---

    def request_canvas_observability(self) -> str:
        """Requests current visual and interactive status of the canvas."""
        result = f"Canvas observability snapshot: image={self.canvas_state.current_image}, music={self.canvas_state.current_music} ({self.canvas_state.music_status}), thought={self.canvas_state.current_thought}"
        return self._record("request_canvas_observability", {}, result)


def list_available_adventures(adventures_dir: Optional[Path] = None) -> List[Dict[str, Any]]:
    """Scan adventures directory and return metadata for all valid adventures."""
    adv_dir = adventures_dir or ADVENTURES_DIR
    if not adv_dir.is_dir():
        return []

    adventures: List[Dict[str, Any]] = []
    for item in sorted(adv_dir.iterdir()):
        if not item.is_dir() or item.name.startswith("."):
            continue
        yaml_path = item / "theater.yaml"
        meta_path = item / "metadata.json"
        meta: Dict[str, Any] = {}
        if meta_path.is_file():
            try:
                meta = json.loads(meta_path.read_text(encoding="utf-8"))
            except Exception as e:
                logger.warning("Error reading metadata.json for %s: %s", item.name, e)

        title = meta.get("title") or item.name.replace("-", " ").title()
        description = meta.get("description") or f"Adventure package for {item.name}."
        lore_files = [path for path in (item / "lore").rglob("*") if path.is_file() and path.suffix.lower() in {".txt", ".md"}]
        reference_files = [
            f for f in list(item.glob("references/**/*")) + list(item.glob("reference_library/**/*"))
            if f.is_file() and f.suffix.lower() in {".png", ".jpg", ".jpeg", ".webp"}
        ]
        playlist_tracks = [
            f for f in item.glob("playlists/**/*")
            if f.is_file() and f.suffix.lower() in {".mp3", ".wav", ".ogg", ".flac", ".m4a"}
        ]

        adventures.append({
            "id": meta.get("id") or item.name,
            "path": str(item.resolve()),
            "title": title,
            "description": description,
            "genre": meta.get("genre", "Interactive Adventure"),
            "tags": meta.get("tags", []),
            "has_theater_yaml": yaml_path.is_file(),
            "lore_count": len(lore_files),
            "reference_count": len(reference_files),
            "track_count": len(playlist_tracks),
            "created_at": meta.get("created_at") or datetime.fromtimestamp(item.stat().st_ctime, timezone.utc).isoformat(),
        })
    return adventures


def load_adventure_config(adventure_id_or_path: str) -> Tuple[Dict[str, Any], Path, str]:
    """Resolve adventure directory and load merged configuration."""
    adv_path = Path(adventure_id_or_path)
    if not adv_path.is_dir():
        adv_path = ADVENTURES_DIR / adventure_id_or_path

    if not adv_path.is_dir():
        raise FileNotFoundError(f"Adventure directory not found: {adventure_id_or_path}")

    adv_id = adv_path.name
    import yaml

    config = get_theater_default_config()
    yaml_path = adv_path / "theater.yaml"
    if yaml_path.is_file():
        try:
            with open(yaml_path, "r", encoding="utf-8") as f:
                disk_config = yaml.safe_load(f) or {}
                if disk_config:
                    deep_merge(config, disk_config)
        except Exception as e:
            logger.warning("Failed to load %s: %s", yaml_path, e)

    app_config = get_app_config()
    apply_app_config(config, app_config)
    config.pop("avatar", None)

    return config, adv_path, adv_id


def default_text_model() -> str:
    """Use the app's story_planning text model from app.yaml for simulated text roles."""
    sp_cfg = get_app_config().get("story_planning", {})
    return str(sp_cfg.get("planner_model") or sp_cfg.get("responder_model") or "gemini-3.5-flash-lite")


class _RunnerTheaterManager(TheaterManager):
    """Keep explicit test models local when the engine reloads application settings."""

    def __init__(
        self,
        root: Path,
        *,
        responder_override: str | None = None,
        planner_override: str | None = None,
        recorder_override: str | None = None,
        game_override: str | None = None,
    ) -> None:
        super().__init__(base_theaters_dir=root)
        self.responder_override = responder_override
        self.planner_override = planner_override
        self.recorder_override = recorder_override
        self.game_override = game_override

    def get_theater_config(self, theater_id: str) -> dict[str, JsonValue]:
        config = super().get_theater_config(theater_id)
        _override_story_models(
            config,
            responder_model=self.responder_override,
            planner_model=self.planner_override,
            recorder_model=self.recorder_override,
            game_model=self.game_override,
        )
        return config


def _override_story_models(
    config: dict[str, JsonValue],
    *,
    responder_model: str | None = None,
    planner_model: str | None = None,
    recorder_model: str | None = None,
    game_model: str | None = None,
) -> None:
    story_overrides: dict[str, JsonValue] = {}
    if responder_model:
        story_overrides["responder_model"] = responder_model
    if planner_model:
        story_overrides["planner_model"] = planner_model
        story_overrides["deep_planning"] = {"model": planner_model}
    if recorder_model:
        story_overrides["recorder_model"] = recorder_model
    if game_model:
        story_overrides["game_model"] = game_model
    if story_overrides:
        deep_merge(config, {"story_planning": story_overrides})


def _call_role_from_cache_key(cache_key: str | None) -> str:
    if cache_key is not None and ":" in cache_key:
        return cache_key.split(":", 1)[0]
    return "other"


def _decision_role_from_request(request: DecisionRequest) -> str:
    names = {question.name for question in request.questions}
    if "should_take_player_game_action" in names or "should_narrate_move" in names:
        return "player_game_decision"
    if "should_take_narratron_game_action" in names:
        return "narratron_game_decision"
    if any(name.startswith("recorder_context_") for name in names):
        return "recorder_decision"
    if any(name.startswith("planner_context_") for name in names):
        return "planner_decision"
    if "dice_roll" in names:
        return "responder_decision"
    if "primary_lore_document" in names:
        if request.input_text.startswith("Committed Event ("):
            return "game_lore_decision"
        return "responder_lore_decision"
    return "decision"


def _int_usage_value(usage: dict[str, JsonValue], key: str) -> int:
    raw = usage.get(key)
    if raw is None:
        return 0
    return int(str(raw))


def _cache_hit_pct(cached_tokens: int, prompt_tokens: int) -> float:
    if prompt_tokens <= 0:
        return 0.0
    return round((cached_tokens / prompt_tokens) * 100.0, 1)


def _latency_summary(values: list[float]) -> dict[str, float]:
    if not values:
        return {"count": 0.0, "mean_s": 0.0, "median_s": 0.0, "min_s": 0.0, "max_s": 0.0, "p95_s": 0.0}
    ordered = sorted(values)
    p95_index = min(len(ordered) - 1, int(round(0.95 * (len(ordered) - 1))))
    return {
        "count": float(len(ordered)),
        "mean_s": round(statistics.mean(ordered), 3),
        "median_s": round(statistics.median(ordered), 3),
        "min_s": round(ordered[0], 3),
        "max_s": round(ordered[-1], 3),
        "p95_s": round(ordered[p95_index], 3),
    }


def _compute_story_response_timings(
    turn_started: float,
    story_action_started: float | None,
    responder_completed: float | None,
) -> tuple[float | None, float | None]:
    """Compute end-to-end and foreground story-engine time-to-story-response in seconds."""
    if responder_completed is None:
        return None, None
    story_response_s = round(max(0.0, responder_completed - turn_started), 3)
    story_engine_response_s = (
        round(max(0.0, responder_completed - story_action_started), 3)
        if story_action_started is not None
        else None
    )
    return story_response_s, story_engine_response_s


def _extract_reference_updates_from_result(
    request: TextResponseRequest,
    result: TextResponseResult,
) -> list[dict[str, JsonValue]]:
    """Extract reference_updates payloads from PlannerDecision or RecorderDecision outputs."""
    schema = request.response_schema
    if schema is not PlannerDecision and schema is not RecorderDecision:
        return []
    try:
        if result.parsed is not None:
            decision = schema.model_validate(result.parsed)
        elif result.text:
            decision = schema.model_validate_json(result.text)
        else:
            return []
    except ValueError:
        return []
    return [update.model_dump(mode="json") for update in decision.reference_updates]


def _role_reference_updates(
    text_calls: list[dict[str, JsonValue]],
    role: str,
) -> list[dict[str, JsonValue]]:
    collected: list[dict[str, JsonValue]] = []
    for call in text_calls:
        if call.get("role") != role:
            continue
        raw_updates = call.get("reference_updates")
        if type(raw_updates) is list:
            for item in raw_updates:
                if type(item) is dict:
                    collected.append(dict(item))
    return collected


def _format_reference_update_brief(update: dict[str, JsonValue]) -> str:
    kind = str(update.get("kind") or "character")
    name = str(update.get("name") or "")
    changed_parts: list[str] = []
    for field_name in ("personality", "motivation", "quirk", "description", "gender", "voice_tags"):
        val = update.get(field_name)
        if val is None or val == "" or val == []:
            continue
        if type(val) is list:
            changed_parts.append(f"{field_name}=[{', '.join(str(v) for v in val)}]")
        else:
            text = str(val).strip()
            if len(text) > 90:
                text = text[:87] + "..."
            changed_parts.append(f"{field_name}={text!r}")
    detail = f" ({', '.join(changed_parts)})" if changed_parts else ""
    return f"{kind}:{name}{detail}"


def _summarize_autoplay_metrics(turns_data: list[dict[str, Any]]) -> dict[str, JsonValue]:
    story_response_latencies: list[float] = []
    story_engine_response_latencies: list[float] = []
    decide_latencies: list[float] = []
    turn_latencies: list[float] = []
    total_latencies: list[float] = []
    by_role: dict[str, dict[str, Any]] = {}
    decision_by_role: dict[str, dict[str, Any]] = {}
    total_prompt = 0
    total_cached = 0
    total_thoughts = 0
    total_output = 0
    total_calls = 0
    total_decision_calls = 0
    total_decision_input = 0
    total_decision_output = 0
    planner_reference_updates_count = 0
    recorder_reference_updates_count = 0

    for entry in turns_data:
        metrics = entry.get("metrics")
        if metrics is None:
            continue
        raw_story_response = metrics.get("story_response_s")
        if type(raw_story_response) is float or type(raw_story_response) is int:
            story_response_latencies.append(float(raw_story_response))
        raw_engine_response = metrics.get("story_engine_response_s")
        if type(raw_engine_response) is float or type(raw_engine_response) is int:
            story_engine_response_latencies.append(float(raw_engine_response))
        decide_latencies.append(float(metrics["autoplay_decide_s"]))
        turn_latencies.append(float(metrics["turn_s"]))
        total_latencies.append(float(metrics["total_s"]))
        for call in metrics.get("text_calls") or []:
            role = str(call["role"])
            bucket = by_role.setdefault(
                role,
                {
                    "calls": 0,
                    "prompt_tokens": 0,
                    "cached_tokens": 0,
                    "thought_tokens": 0,
                    "output_tokens": 0,
                    "latencies_s": [],
                },
            )
            bucket["calls"] += 1
            bucket["prompt_tokens"] += int(call["prompt_tokens"])
            bucket["cached_tokens"] += int(call["cached_tokens"])
            bucket["thought_tokens"] += int(call["thought_tokens"])
            bucket["output_tokens"] += int(call["output_tokens"])
            bucket["latencies_s"].append(float(call["elapsed_s"]))
            total_calls += 1
            total_prompt += int(call["prompt_tokens"])
            total_cached += int(call["cached_tokens"])
            total_thoughts += int(call["thought_tokens"])
            total_output += int(call["output_tokens"])
            raw_ref_updates = call.get("reference_updates")
            if type(raw_ref_updates) is list:
                if role == "planner":
                    planner_reference_updates_count += len(raw_ref_updates)
                elif role == "recorder":
                    recorder_reference_updates_count += len(raw_ref_updates)
        for call in metrics.get("decision_calls") or []:
            role = str(call["role"])
            bucket = decision_by_role.setdefault(
                role,
                {
                    "calls": 0,
                    "input_tokens": 0,
                    "output_tokens": 0,
                    "latencies_s": [],
                },
            )
            bucket["calls"] += 1
            bucket["input_tokens"] += int(call["input_tokens"])
            bucket["output_tokens"] += int(call["output_tokens"])
            bucket["latencies_s"].append(float(call["elapsed_s"]))
            total_decision_calls += 1
            total_decision_input += int(call["input_tokens"])
            total_decision_output += int(call["output_tokens"])

    roles_summary: dict[str, JsonValue] = {}
    for role, bucket in sorted(by_role.items()):
        lat_stats = _latency_summary(bucket["latencies_s"])
        roles_summary[role] = {
            "calls": bucket["calls"],
            "prompt_tokens": bucket["prompt_tokens"],
            "cached_tokens": bucket["cached_tokens"],
            "cache_hit_pct": _cache_hit_pct(bucket["cached_tokens"], bucket["prompt_tokens"]),
            "thought_tokens": bucket["thought_tokens"],
            "output_tokens": bucket["output_tokens"],
            "mean_latency_s": lat_stats["mean_s"],
            "max_latency_s": lat_stats["max_s"],
        }

    decision_roles_summary: dict[str, JsonValue] = {}
    for role, bucket in sorted(decision_by_role.items()):
        lat_stats = _latency_summary(bucket["latencies_s"])
        decision_roles_summary[role] = {
            "calls": bucket["calls"],
            "input_tokens": bucket["input_tokens"],
            "output_tokens": bucket["output_tokens"],
            "mean_latency_s": lat_stats["mean_s"],
            "max_latency_s": lat_stats["max_s"],
        }

    return {
        "story_response_latency": _latency_summary(story_response_latencies),
        "story_engine_response_latency": _latency_summary(story_engine_response_latencies),
        "turn_latency": _latency_summary(turn_latencies),
        "total_latency": _latency_summary(total_latencies),
        "autoplay_decide_latency": _latency_summary(decide_latencies),
        "text_calls": total_calls,
        "prompt_tokens": total_prompt,
        "cached_tokens": total_cached,
        "cache_hit_pct": _cache_hit_pct(total_cached, total_prompt),
        "thought_tokens": total_thoughts,
        "output_tokens": total_output,
        "by_role": roles_summary,
        "decision_calls": total_decision_calls,
        "decision_input_tokens": total_decision_input,
        "decision_output_tokens": total_decision_output,
        "decision_by_role": decision_roles_summary,
        "planner_reference_updates": planner_reference_updates_count,
        "recorder_reference_updates": recorder_reference_updates_count,
    }


def _format_turn_metrics_lines(turn_idx: int, max_turns: int, metrics: dict[str, Any]) -> list[str]:
    hit_pct = _cache_hit_pct(int(metrics["cached_tokens"]), int(metrics["prompt_tokens"]))
    decision_calls = metrics.get("decision_calls") or []
    decision_summary = ""
    if decision_calls:
        decision_summary = (
            f" | decisions={len(decision_calls)} in={int(metrics.get('decision_input_tokens', 0))} "
            f"out={int(metrics.get('decision_output_tokens', 0))}"
        )
    raw_story_response = metrics.get("story_response_s")
    raw_engine_response = metrics.get("story_engine_response_s")
    if type(raw_story_response) is float or type(raw_story_response) is int:
        engine_part = (
            f"engine={float(raw_engine_response):.2f}s, "
            if (type(raw_engine_response) is float or type(raw_engine_response) is int)
            else ""
        )
        latency_header = (
            f"story_response={float(raw_story_response):.2f}s "
            f"({engine_part}full_turn={metrics['turn_s']:.2f}s, decide={metrics['autoplay_decide_s']:.2f}s)"
        )
    else:
        latency_header = (
            f"story_response=skipped "
            f"(full_turn={metrics['turn_s']:.2f}s, decide={metrics['autoplay_decide_s']:.2f}s)"
        )
    lines = [
        f"[Turn {turn_idx}/{max_turns} Metrics] {latency_header} | "
        f"calls={len(metrics['text_calls'])} prompt={metrics['prompt_tokens']} "
        f"cached={metrics['cached_tokens']} ({hit_pct:.1f}%) "
        f"thoughts={metrics['thought_tokens']} out={metrics['output_tokens']}{decision_summary}"
    ]
    for call in metrics["text_calls"]:
        call_hit = _cache_hit_pct(int(call["cached_tokens"]), int(call["prompt_tokens"]))
        lines.append(
            f"  - {call['role']} ({call['model']}): {call['elapsed_s']:.2f}s "
            f"prompt={call['prompt_tokens']} cached={call['cached_tokens']} ({call_hit:.1f}%) "
            f"thoughts={call['thought_tokens']} out={call['output_tokens']}"
        )
    for call in decision_calls:
        lines.append(
            f"  - [decision] {call['role']} ({call['model']}): {call['elapsed_s']:.2f}s "
            f"in={call['input_tokens']} out={call['output_tokens']} questions={call['questions']}"
        )
    for role_label, key in (("planner", "planner_reference_updates"), ("recorder", "recorder_reference_updates")):
        role_refs = metrics.get(key) or []
        if role_refs:
            formatted = "; ".join(_format_reference_update_brief(item) for item in role_refs)
            lines.append(f"  - [reference_updates] {role_label} ({len(role_refs)}): {formatted}")
    return lines


class _RecordingTextResponseProvider(TextResponseProvider):
    """Wraps a TextResponseProvider to record per-call latency, token, and cache telemetry."""

    def __init__(self, inner: TextResponseProvider) -> None:
        self._inner = inner
        self.id = inner.id
        self.display_name = inner.display_name
        self.model = inner.model
        self._lock = RLock()
        self._calls: list[dict[str, JsonValue]] = []
        self._role_completed_monotonic: dict[str, float] = {}

    def generate(self, request: TextResponseRequest) -> TextResponseResult:
        started = time.perf_counter()
        result = self._inner.generate(request)
        completed = time.perf_counter()
        elapsed_s = completed - started
        usage: dict[str, JsonValue] = dict(result.usage)
        role = _call_role_from_cache_key(request.cache_key)
        record: dict[str, JsonValue] = {
            "role": role,
            "model": result.model,
            "elapsed_s": round(elapsed_s, 3),
            "prompt_tokens": _int_usage_value(usage, "prompt_token_count"),
            "cached_tokens": _int_usage_value(usage, "cached_content_token_count"),
            "thought_tokens": _int_usage_value(usage, "thoughts_token_count"),
            "output_tokens": _int_usage_value(usage, "candidates_token_count"),
            "cache_prefix_chars": len(request.cache_prefix) if request.cache_prefix is not None else 0,
            "prompt_chars": len(request.prompt),
            "reference_updates": _extract_reference_updates_from_result(request, result),
        }
        with self._lock:
            self._calls.append(record)
            self._role_completed_monotonic[role] = completed
        return result

    def last_completed_monotonic(self, role: str) -> float | None:
        with self._lock:
            return self._role_completed_monotonic.get(role)

    def drain_calls(self) -> list[dict[str, JsonValue]]:
        with self._lock:
            drained = list(self._calls)
            self._calls.clear()
            self._role_completed_monotonic.clear()
        return drained

    def delete_cache(self, cache_key: str) -> None:
        self._inner.delete_cache(cache_key)

    def close(self) -> None:
        self._inner.close()


class _RecordingDecisionProvider(DecisionProvider):
    """Wraps a DecisionProvider to record per-call latency and token telemetry."""

    def __init__(self, inner: DecisionProvider) -> None:
        self._inner = inner
        self.id = inner.id
        self.display_name = inner.display_name
        self.model = inner.model
        self._lock = RLock()
        self._calls: list[dict[str, JsonValue]] = []

    def decide(self, request: DecisionRequest) -> DecisionResult:
        started = time.perf_counter()
        result = self._inner.decide(request)
        elapsed_s = time.perf_counter() - started
        usage: dict[str, JsonValue] = dict(result.usage)
        input_tokens = (
            _int_usage_value(usage, "input_tokens")
            or _int_usage_value(usage, "total_input_tokens")
            or _int_usage_value(usage, "prompt_token_count")
        )
        output_tokens = (
            _int_usage_value(usage, "output_tokens")
            or _int_usage_value(usage, "total_output_tokens")
            or _int_usage_value(usage, "candidates_token_count")
        )
        record: dict[str, JsonValue] = {
            "role": _decision_role_from_request(request),
            "model": result.model,
            "elapsed_s": round(elapsed_s, 3),
            "questions": [question.name for question in request.questions],
            "input_tokens": input_tokens,
            "output_tokens": output_tokens,
            "input_chars": len(request.input_text),
        }
        with self._lock:
            self._calls.append(record)
        return result

    def drain_calls(self) -> list[dict[str, JsonValue]]:
        with self._lock:
            drained = list(self._calls)
            self._calls.clear()
        return drained


class AdventureSession:
    """Manages an isolated text-agent session running an adventure with a real StoryTool."""

    def __init__(
        self,
        adventure_id_or_path: str,
        agent_model: Optional[str] = None,
        planner_model: Optional[str] = None,
        responder_model: Optional[str] = None,
        recorder_model: Optional[str] = None,
        game_model: Optional[str] = None,
        nodes_ahead: Optional[int] = None,
        session_id: Optional[str] = None,
        drain_story_turns: bool = True,
    ) -> None:
        self.adventure_id_or_path = adventure_id_or_path
        self.agent_model_override = agent_model
        self.planner_model_override = planner_model
        self.responder_model_override = responder_model
        self.recorder_model_override = recorder_model
        self.game_model_override = game_model
        self.nodes_ahead_override = nodes_ahead
        self.session_id = session_id or f"adv_runner_{Path(adventure_id_or_path).name}_{uuid.uuid4().hex[:8]}"
        self.drain_story_turns = drain_story_turns
        self.created_at = time.time()
        self.lock = RLock()

        self.mock_canvas = MockCanvasState()
        self.history: List[Dict[str, Any]] = []

        # Setup TheaterManager workspace populated from adventure lore and references
        self.theaters_root = THEATERS_DIR / f"_temp_runner_{self.session_id}"
        self.theater_manager = _RunnerTheaterManager(
            self.theaters_root,
            responder_override=responder_model,
            planner_override=planner_model,
            recorder_override=recorder_model,
            game_override=game_model,
        )

        self._init_components()

    def _init_components(self) -> None:
        """Load configs from disk, populate workspace, and build tools and agents."""
        self.config, self.adventure_path, self.adventure_id = load_adventure_config(self.adventure_id_or_path)

        self.agent_model = self.agent_model_override or default_text_model()
        self.config.setdefault("live_agent", {})["model_id"] = self.agent_model
        _override_story_models(
            self.config,
            responder_model=self.responder_model_override,
            planner_model=self.planner_model_override,
            recorder_model=self.recorder_model_override,
            game_model=self.game_model_override,
        )

        self._populate_theater_workspace()

        self.canvas_state_service = CanvasStateService(self.theater_manager)

        # Initialize the real StoryTool
        sp_config = self.config.get("story_planning", {})
        adventure_mode = bool(sp_config.get("adventure_mode", False))
        self.responder_model = str(
            sp_config.get("responder_model")
            or sp_config.get("model")
            or default_text_model()
        )
        self.recorder_model = str(
            sp_config.get("recorder_model")
            or self.responder_model
        )
        self.game_model = str(
            sp_config.get("game_model")
            or self.responder_model
        )
        self.planner_model = str(
            sp_config.get("deep_planning", {}).get("model")
            or sp_config.get("deep_planner_model")
            or sp_config.get("planner_model")
            or self.responder_model
        )
        story_planning_text_provider = get_text_response_provider(
            str(sp_config.get("text_provider", "gemini-3")),
            {"model": self.responder_model},
        )
        self.text_provider_telemetry = _RecordingTextResponseProvider(story_planning_text_provider)
        story_planning_decision_provider = get_configured_decision_provider(get_app_config())
        self.decision_provider_telemetry = _RecordingDecisionProvider(story_planning_decision_provider)
        self._last_story_action_started_monotonic: float | None = None
        theater = self.theater_manager.theater(self.session_id)
        canvas_manager = self.canvas_state_service.get(self.session_id)
        canvas_manager.story.adventure_mode = adventure_mode
        self.game = canvas_manager.game
        reference_manager = ReferenceManager(
            theater=theater,
            canvas_manager=canvas_manager,
            story_state=canvas_manager.story,
            decision_provider=self.decision_provider_telemetry,
        )
        self.story_tool = (
            StoryTool(
                theater, lore_library=LoreLibrary(theater),
                canvas_manager=canvas_manager,
                text_response_provider=self.text_provider_telemetry,
                reference_manager=reference_manager,
                decision_provider=self.decision_provider_telemetry,
            )
            if adventure_mode
            else NotepadTool(theater, canvas_manager=canvas_manager)
        )

        self.reference_tools = ReferenceTool(theater, reference_manager, canvas_manager)

        # Build mock peripheral tool bundle
        references = self.theater_manager.get_theater_references(self.session_id)
        playlists = self.theater_manager.get_theater_playlists(self.session_id)
        self.mock_tools = MockToolBundle(
            canvas_state=self.mock_canvas,
            available_references=references,
            available_playlists=playlists,
        )

        # Build tools catalog matching services/agent.py
        self.tools = self._build_tool_catalog()

        # Build ADK Agent & Runner
        self.agent = self._create_agent()
        self.session_service = InMemorySessionService()
        app_name = re.sub(r"[^a-zA-Z0-9_]", "_", f"adv_runner_{self.session_id}")
        self.app = App(name=app_name, root_agent=self.agent)
        self.runner = Runner(app=self.app, session_service=self.session_service, auto_create_session=True)

    def _populate_theater_workspace(self) -> None:
        """Mirror lore and reference files from adventure path into the isolated theater workspace."""
        theater = self.theater_manager.theater(self.session_id)
        lore_target = theater.lore_dir()
        ref_target = theater.references_dir()
        playlists_target = theater.playlists_dir()

        # Clean existing targets to ensure no stale or deleted files remain
        if lore_target.exists():
            shutil.rmtree(lore_target)
        if ref_target.exists():
            shutil.rmtree(ref_target)
        if playlists_target.exists():
            shutil.rmtree(playlists_target)

        lore_target.mkdir(parents=True, exist_ok=True)
        ref_target.mkdir(parents=True, exist_ok=True)
        playlists_target.mkdir(parents=True, exist_ok=True)

        adv_lore = self.adventure_path / "lore"
        if adv_lore.is_dir():
            shutil.copytree(adv_lore, lore_target, dirs_exist_ok=True)

        adv_ref = self.adventure_path / "references"
        if adv_ref.is_dir():
            shutil.copytree(adv_ref, ref_target, dirs_exist_ok=True)

        adv_ref_lib = self.adventure_path / "reference_library"
        if adv_ref_lib.is_dir():
            shutil.copytree(adv_ref_lib, ref_target, dirs_exist_ok=True)

        adv_playlists = self.adventure_path / "playlists"
        if adv_playlists.is_dir():
            shutil.copytree(adv_playlists, playlists_target, dirs_exist_ok=True)

        game_target = theater.directory() / "game"
        game_target.mkdir(exist_ok=True)
        for filename in GAME_FILENAMES:
            (game_target / filename).unlink(missing_ok=True)
        adventure_game = find_game_file(self.adventure_path)
        if adventure_game is not None:
            shutil.copytree(self.adventure_path / "game", game_target, dirs_exist_ok=True)

        for name in ("planning.yaml", "planning.yml"):
            adv_planning = self.adventure_path / name
            if adv_planning.is_file():
                shutil.copy2(adv_planning, theater.directory() / "planning.yaml")
                break

        save_theater_config(self.session_id, self.config, theater_manager=self.theater_manager)

    def process_user_action(self, user_action: str, nudge: str = "") -> Dict[str, Any]:
        """Wrapper for process_user_action that resolves synchronously and delivers the planner result."""
        self._last_story_action_started_monotonic = time.perf_counter()
        clean_action = str(user_action or "").strip()
        clean_nudge = str(nudge or "").strip()
        logger.info("[AdventureRunner] process_user_action called: action=%r, nudge=%r", clean_action, clean_nudge)

        result = self.story_tool.resolve_action(clean_action, nudge=clean_nudge, drain=self.drain_story_turns)

        self.mock_canvas.log_call(
            "process_user_action",
            {"user_action": clean_action, "nudge": clean_nudge},
            result,
        )
        return {
            "status": "completed",
            "message": f"[Story Planner Result] {json.dumps(result, ensure_ascii=False)}",
            "scene_reaction": result,
        }

    # Backward compatibility alias
    _process_user_action_wrapper = process_user_action

    def _build_tool_catalog(self) -> List[Callable[..., Any]]:
        """Build tool bundle matching the exact catalog of services/live_agent.py."""
        config = self.config
        story_planning_config = config.get("story_planning", {})
        adventure_mode = bool(story_planning_config.get("adventure_mode", False))
        image_config = config.get("image_generation", {})
        image_generation_enabled = bool(image_config.get("enabled", True))
        user_help_config = config.get("user_help", {})
        user_help_config = user_help_config if type(user_help_config) is dict else {}
        user_help_enabled = bool(user_help_config.get("enabled", True))

        tools: List[Callable[..., Any]] = [
            self.mock_tools.show_image,
            self.mock_tools.send_chat_message,
            self.reference_tools.list_references,
            self.reference_tools.search_references,
        ]

        if user_help_enabled:
            tools.append(self.mock_tools.user_help_tool)

        tools.extend([
            self.mock_tools.play_music,
            self.mock_tools.pause_music,
            self.mock_tools.resume_music,
        ])

        if image_generation_enabled:
            tools.append(self.mock_tools.create_image)

        if adventure_mode:
            tools.append(self.process_user_action)
        else:
            tools.append(self.story_tool.update_sticky_note)
            tools.extend([
                self.mock_tools.create_or_update_character,
                self.mock_tools.create_or_update_scene,
                self.mock_tools.lookup_character,
                self.mock_tools.clear_characters,
            ])

        if bool(config.get("interactive_canvas", {}).get("enabled", False)):
            tools.extend([
                self.mock_tools.update_interactive_canvas,
                self.mock_tools.clear_interactive_canvas,
            ])

        if bool(config.get("music", {}).get("use_generated_music", False)):
            tools.append(self.mock_tools.create_music)

        tools.extend([
            self.mock_tools.play_animation,
            self.mock_tools.browse_animations,
        ])
        if bool(config.get("animation", {}).get("generation_enabled", False)):
            tools.append(self.mock_tools.create_animation)

        if bool((config.get("observability_tool") or {}).get("enabled", False)):
            tools.append(self.mock_tools.request_canvas_observability)

        return tools

    def _create_agent(self) -> Agent:
        """Create ADK Agent using AGENT_INSTRUCTION_TEMPLATE and adventure config."""
        theater = self.theater_manager.theater(self.session_id)
        adventure_mode = bool(self.config.get("story_planning", {}).get("adventure_mode", False))
        reference_manager = self.reference_tools.reference_manager
        preloaded_references: List[Dict[str, str]] = reference_manager.list_references()
        if not adventure_mode:
            preloaded_references.extend(self.mock_tools.references)
        tool_bundle = ToolBundle(self.tools, preloaded_references=preloaded_references)

        references = get_references_context(tool_bundle)
        if not references.strip():
            references = "No preloaded reference images found."
        ref_context = "\n\n## Preloaded References Context (Loaded at Agent Init)\n" + references

        user_help_config = self.config.get("user_help", {})
        user_help_config = user_help_config if type(user_help_config) is dict else {}

        playlists = get_playlists_context(theater)
        if type(playlists) is not str or not playlists.strip():
            playlists = "No preloaded music playlists found."
        playlist_context = "\n\n## Preloaded Music Playlists Context (Loaded at Agent Init)\n" + playlists

        special_instructions = str(self.config.get("live_agent", {}).get("special_instructions", "")).strip()

        observability_enabled = bool((self.config.get("observability_tool") or {}).get("enabled", False))
        image_generation_enabled = bool(self.config.get("image_generation", {}).get("enabled", True))

        audience_suggestions = Template(
            AUDIENCE_SUGGESTIONS_TEMPLATE,
        ).render(
            adventure_mode=adventure_mode,
            observability_enabled=observability_enabled,
            image_generation_enabled=image_generation_enabled,
        ).strip()

        instruction = Template(
            AGENT_INSTRUCTION_TEMPLATE,
            undefined=StrictUndefined,
        ).render(
            ref_context=ref_context,
            playlist_context=playlist_context,
            special_instructions=special_instructions,
            animation_generation_enabled=bool(self.config.get("animation", {}).get("generation_enabled", False)),
            image_generation_enabled=image_generation_enabled,
            use_generated_music=bool(self.config.get("music", {}).get("use_generated_music", False)),
            game_enabled=False,
            adventure_mode=adventure_mode,
            interactive_canvas_enabled=bool(self.config.get("interactive_canvas", {}).get("enabled", False)),
            user_help_enabled=bool(user_help_config.get("enabled", True)),
            observability_enabled=observability_enabled,
            audience_suggestions=audience_suggestions,
            theater_id=self.session_id,
            theater_name=self.adventure_id,
            config=self.config,
            agent=self.config.get("live_agent", {}),
            text_only_output=bool(self.config.get("live_agent", {}).get("text_only_output", False)),
        ).strip()

        vertex_project = (
            self.config.get("vertex_project")
            or self.config.get("gcloud", {}).get("project_id")
            or os.getenv("GOOGLE_CLOUD_PROJECT")
        )
        vertex_location = str(
            self.config.get("vertex_location") or os.getenv("GOOGLE_CLOUD_LOCATION") or "global"
        )

        return Agent(
            name="adventure_text_agent",
            model=VertexGemini(
                model=self.agent_model,
                project_id=vertex_project,
                location=vertex_location,
            ),
            instruction=instruction,
            tools=self.tools,
        )

    def _latest_turn_game_trace(
        self, start_turn_count: int
    ) -> tuple[str | None, list[dict[str, JsonValue]], list[dict[str, JsonValue]]]:
        """Collect pre-response narrative brief and committed player/Narratron game receipts for new turns."""
        adventure_mode = bool(self.config.get("story_planning", {}).get("adventure_mode", False))
        if not adventure_mode:
            return None, [], []
        new_turns = self.story_tool.turn_journal.turns()[start_turn_count:]
        if not new_turns:
            return None, [], []
        briefs: list[str] = []
        player_receipts: list[dict[str, JsonValue]] = []
        narratron_receipts: list[dict[str, JsonValue]] = []
        for turn in new_turns:
            if turn.narrative_brief and turn.narrative_brief.strip():
                briefs.append(turn.narrative_brief.strip())
            event_id = f"{turn.turn_id}:recording"
            for receipt in self.story_tool.recording_journal.player_receipts(event_id):
                raw_state = receipt.receipt.get("state")
                last_event = raw_state.get("last_event") if type(raw_state) is dict else None
                player_receipts.append(
                    {
                        "action": receipt.action.model_dump(mode="json"),
                        "revision": receipt.receipt.get("revision"),
                        "last_event": last_event,
                    }
                )
            for receipt in self.story_tool.recording_journal.narratron_receipts(event_id):
                raw_state = receipt.receipt.get("state")
                last_event = raw_state.get("last_event") if type(raw_state) is dict else None
                narratron_receipts.append(
                    {
                        "action": receipt.action.model_dump(mode="json"),
                        "revision": receipt.receipt.get("revision"),
                        "last_event": last_event,
                    }
                )
        combined_brief = "\n".join(briefs) if briefs else None
        return combined_brief, player_receipts, narratron_receipts

    def take_game_action(self, action: GameAction) -> dict[str, JsonValue]:
        """Commit a player move and drain the same planning callback used by the canvas."""
        with self.lock:
            if self.game is None or self.game.program is None:
                raise ValueError("This adventure has no game.")
            started = time.time()
            self._last_story_action_started_monotonic = time.perf_counter()
            log_start = len(self.mock_canvas.tool_logs)
            adventure_mode = bool(self.config.get("story_planning", {}).get("adventure_mode", False))
            start_story_turns = len(self.story_tool.turn_journal.turns()) if adventure_mode else 0
            previous_reaction = self.story_tool._last_scene_reaction if adventure_mode else {}
            self.game.act(action, actor="player")
            drained = not adventure_mode or not self.drain_story_turns or self.story_tool.wait_for_pending_events(
                timeout=float(self.story_tool.deep_planner_timeout_seconds)
                * (self.story_tool.deep_heartbeat_failure_retries + 1) + 5.0,
            )
            reaction = self.story_tool._last_scene_reaction if adventure_mode else {}
            if reaction is previous_reaction:
                reaction = {}
            game_brief, player_receipts, narratron_receipts = self._latest_turn_game_trace(start_story_turns)
            self.mock_canvas.log_call("player_game_action", action.model_dump(mode="json"), self.game.payload())
            self.history.append({
                "turn_index": len(self.history) + 1,
                "timestamp": started,
                "user_message": f"Game action: {action.name} {json.dumps(action.arguments)}",
                "game_action": action.model_dump(mode="json"),
                "agent_response": reaction.get("narration", ""),
                "narration": reaction.get("narration", ""),
                "dialogue": reaction.get("dialogue", []),
                "tool_calls": self.mock_canvas.tool_logs[log_start:],
                "planning_completed": drained,
                "game_narrative_brief": game_brief,
                "player_game_receipts": player_receipts,
                "narratron_game_receipts": narratron_receipts,
            })
            if not drained:
                self.game.report_error("Move committed, but the planner did not finish before the timeout.")
            return self.game.payload() or {}

    def send_message(self, user_message: str) -> dict[str, JsonValue]:
        with self.lock:
            return self._send_message(user_message)

    def _send_message(self, user_message: str) -> dict[str, JsonValue]:
        """Send a user text message to advance the story and collect agent thoughts, tool calls, and narration."""
        clean_input = str(user_message or "").strip()
        if not clean_input:
            return {"error": "User message cannot be empty."}

        turn_start_time = time.time()
        self._last_story_action_started_monotonic = None
        start_tool_log_count = len(self.mock_canvas.tool_logs)
        adventure_mode = bool(self.config.get("story_planning", {}).get("adventure_mode", False))
        start_story_turns = len(self.story_tool.turn_journal.turns()) if adventure_mode else 0

        def _execute_turn_in_clean_thread() -> Dict[str, Any]:
            async def _run_async_turn() -> Dict[str, Any]:
                final_text_parts: List[str] = []
                async for event in self.runner.run_async(
                    user_id="player",
                    session_id=self.session_id,
                    new_message=types.Content(role="user", parts=[types.Part(text=clean_input)]),
                ):
                    if event.is_final_response() and event.content and event.content.parts:
                        for part in event.content.parts:
                            if part.text:
                                final_text_parts.append(part.text)

                final_text = "".join(final_text_parts).strip()
                return {"text": final_text}

            return asyncio.run(_run_async_turn())

        try:
            with ThreadPoolExecutor(max_workers=1) as executor:
                turn_result = executor.submit(_execute_turn_in_clean_thread).result()
        except Exception as e:
            logger.exception("[AdventureRunner] Turn execution error: %s", e)
            return {
                "error": f"Agent turn failed: {e}",
                "user_message": clean_input,
                "state": self.get_state(),
            }

        new_tool_calls = self.mock_canvas.tool_logs[start_tool_log_count:]

        lore_activity: List[Dict[str, Any]] = []
        lore_docs_browsed: List[str] = []
        narration: str = ""
        dialogue: List[Dict[str, Any]] = []

        for call in new_tool_calls:
            if call.get("tool") == "process_user_action" and type(call.get("result")) is dict:
                call_res = call["result"]
                lore_activity.extend(call_res.get("lore_activity", []))
                lore_docs_browsed.extend(call_res.get("lore_docs_browsed", []))
                if call_res.get("narration"):
                    narration = str(call_res["narration"]).strip()
                if type(call_res.get("dialogue")) is list:
                    dialogue = call_res["dialogue"]

        lore_docs_browsed = list(dict.fromkeys(lore_docs_browsed))

        # Fallback to last scene reaction if process_user_action wasn't in new_tool_calls
        if not narration or not dialogue:
            last_reaction = self.story_tool._last_scene_reaction if adventure_mode else {}
            if type(last_reaction) is dict:
                if not narration and last_reaction.get("narration"):
                    narration = str(last_reaction["narration"]).strip()
                if not dialogue and type(last_reaction.get("dialogue")) is list:
                    dialogue = last_reaction["dialogue"]

        game_brief, player_receipts, narratron_receipts = self._latest_turn_game_trace(start_story_turns)

        agent_text = str(turn_result.get("text") or "").strip()
        effective_narration = narration or agent_text
        effective_agent_response = agent_text or narration

        history_item = {
            "turn_index": len(self.history) + 1,
            "timestamp": turn_start_time,
            "user_message": clean_input,
            "agent_response": effective_agent_response,
            "narration": effective_narration,
            "dialogue": dialogue,
            "tool_calls": new_tool_calls,
            "lore_activity": lore_activity,
            "lore_docs_browsed": lore_docs_browsed,
            "game_narrative_brief": game_brief,
            "player_game_receipts": player_receipts,
            "narratron_game_receipts": narratron_receipts,
        }
        self.history.append(history_item)

        return {
            "turn": history_item,
            "state": self.get_state(),
            "mock_canvas": self.mock_canvas.as_dict(),
        }

    def get_state(self) -> Dict[str, Any]:
        """Return the current narrative state snapshot."""
        adventure_mode = bool(self.config.get("story_planning", {}).get("adventure_mode", False))
        last_reaction = dict(self.story_tool._last_scene_reaction) if adventure_mode else {}
        game_snapshot = (
            self.game.story_snapshot("narratron")
            if self.game is not None and self.game.program is not None
            else None
        )
        return {
            "session_id": self.session_id,
            "adventure_id": self.adventure_id,
            "created_at": self.created_at,
            "sticky_notes": self.story_tool.get_present_sticky_notes(),
            "characters": [character.model_dump(mode="json") for character in self.story_tool.get_present_characters()],
            "notepad": self.story_tool.notepad.export_state(),
            "last_scene_reaction": last_reaction,
            "lore_documents": self.theater_manager.get_lore_documents(self.session_id),
            "mock_canvas": self.mock_canvas.as_dict(),
            "turns_count": len(self.history),
            "game": self.game.payload() if self.game is not None else None,
            "game_snapshot": game_snapshot,
        }

    def reset(self) -> None:
        """Reset session state, re-read configs/lore/references from disk, and re-initialize story planner and agent."""
        with self.lock:
            if bool(self.config.get("story_planning", {}).get("adventure_mode", False)):
                if not self.story_tool.wait_for_pending_events(timeout=float(self.story_tool.deep_planner_timeout_seconds) + 5.0):
                    raise ValueError("The planner is still running. Wait before resetting the adventure.")
                self.story_tool.close()
                for name in ("story.sqlite", "story_adk.sqlite"):
                    journal = self.theater_manager.theater(self.session_id).output_dir() / name
                    journal.unlink(missing_ok=True)
            self.text_provider_telemetry.close()
            state_file = self.theater_manager.theater(self.session_id).directory() / "theater.json"
            if state_file.is_file():
                document = json.loads(state_file.read_text(encoding="utf-8"))
                document["canvas_state"] = {}
                state_file.write_text(json.dumps(document), encoding="utf-8")
            self.mock_canvas = MockCanvasState()
            self._init_components()
            self.history.clear()

    def cleanup(self) -> None:
        """Remove temporary session theater files."""
        if bool(self.config.get("story_planning", {}).get("adventure_mode", False)):
            self.story_tool.close()
        self.text_provider_telemetry.close()
        if self.theaters_root.exists():
            try:
                shutil.rmtree(self.theaters_root)
            except Exception as e:
                logger.warning("Failed to clean up %s: %s", self.theaters_root, e)


def format_repl_turn(turn: Dict[str, Any]) -> str:
    """Format an adventure turn for interactive REPL display including narration, dialogue, and staged peripherals."""
    narration = str(turn.get("narration") or turn.get("agent_response") or "").strip()
    dialogue = turn.get("dialogue") or []
    tool_calls = turn.get("tool_calls") or []

    lines: List[str] = [f"Narratron > {narration}"]

    if dialogue:
        lines.append("")
        lines.append("  [Dialogue]:")
        for d in dialogue:
            speaker = str(d.get("speaker") or "NPC").strip()
            text = str(d.get("text") or "").strip()
            kind = str(d.get("kind") or "speech").lower()
            if kind == "thought":
                lines.append(f"    * {speaker} (thought): ({text})")
            else:
                lines.append(f"    * {speaker}: \"{text}\"")

    peripherals = [tc for tc in tool_calls if tc.get("tool") != "process_user_action"]
    if peripherals:
        lines.append("")
        lines.append("  [Peripherals Staged]:")
        for tc in peripherals:
            if tc.get("tool") == "player_game_action":
                lines.append(f"    * player_game_action: {tc['args']['name']} (revision {tc['result']['revision']})")
                continue
            lines.append(f"    * {tc.get('tool')}: {tc.get('result')}")

    return "\n".join(lines)


# ==============================================================================
# Autonomous Player (Autoplay) Components
# ==============================================================================

class PanelFormFieldValue(BaseModel):
    """A single form field value supplied when submitting a form-backed game control."""

    name: str = Field(
        description="Exact form field name from the chosen control's form_fields.",
    )
    value: str = Field(
        description="Value to enter into the form field (integers and booleans are converted automatically).",
    )


class PlayerControlDecision(BaseModel):
    """Structured decision made by an autonomous player agent."""

    thought: str = Field(
        default="",
        description="Internal strategic reasoning, tactical thought, or reflection based on player directives.",
    )
    action: str | None = Field(
        default=None,
        description="The exact in-character action, statement, or dialogue the player performs (1-3 sentences).",
    )
    game_control: int | None = Field(
        default=None,
        description="Number of an enabled game control from the prompt. Use instead of a text action to click that control.",
    )
    form_values: list[PanelFormFieldValue] | None = Field(
        default=None,
        description="Required when choosing a form-backed game control: list of {name, value} entries for its form_fields.",
    )


class PlayerTurnDecision(PlayerControlDecision):
    """Also accept explicit game actions from older player integrations."""

    game_action: GameAction | None = Field(
        default=None,
        description="A player game button action copied from the current visible game view, with its current revision. Use instead of text action when clicking a game control.",
    )


PlayerTurnDecision.model_rebuild(
    _types_namespace={
        "GameAction": GameAction,
        "PanelFormFieldValue": PanelFormFieldValue,
    }
)


def _format_resolved_panel_control(number: int, control: ResolvedPanelControl) -> str:
    args_json = json.dumps(control.arguments, ensure_ascii=False)
    label_json = json.dumps(control.label, ensure_ascii=False)
    suffix = ""
    if control.form_fields:
        serialized_fields = [
            field.model_dump(mode="json", exclude_defaults=True)
            for field in control.form_fields
        ]
        suffix = f" [form_fields: {json.dumps(serialized_fields, ensure_ascii=False)}]"
    return f"{number}: {label_json} -> {control.action_name}({args_json}){suffix}"


def _apply_panel_form_values(
    base_arguments: dict[str, JsonValue],
    form_fields: list[PanelFormField],
    form_values: list[PanelFormFieldValue],
) -> dict[str, JsonValue]:
    provided: dict[str, str] = {entry.name: entry.value for entry in form_values}
    merged: dict[str, JsonValue] = dict(base_arguments)

    for field_spec in form_fields:
        if field_spec.kind == "text":
            raw = provided.get(field_spec.name)
            if raw is None and type(field_spec.default_value) is str:
                raw = field_spec.default_value
            trimmed = (raw or "").strip()
            if field_spec.required and not trimmed:
                raise ValueError(f"Missing required form field '{field_spec.name}'.")
            if field_spec.max_length is not None and len(trimmed) > field_spec.max_length:
                trimmed = trimmed[: field_spec.max_length]
            merged[field_spec.name] = trimmed
        elif field_spec.kind == "checkbox":
            raw = provided.get(field_spec.name)
            if raw is not None:
                merged[field_spec.name] = raw.strip().lower() in {"true", "1", "yes", "on"}
            else:
                merged[field_spec.name] = bool(field_spec.default_value)
        elif field_spec.kind == "radio":
            raw = provided.get(field_spec.name)
            parsed_val: str | int | None = None
            if raw is not None:
                if field_spec.as_int:
                    try:
                        parsed_val = int(raw.strip(), 10)
                    except ValueError as exc:
                        raise ValueError(
                            f"Invalid integer '{raw}' for radio field '{field_spec.name}'."
                        ) from exc
                else:
                    parsed_val = raw
            elif field_spec.default_value is not None and (
                type(field_spec.default_value) is str or type(field_spec.default_value) is int
            ):
                parsed_val = field_spec.default_value

            if parsed_val is None:
                if field_spec.required:
                    raise ValueError(f"Missing required radio field '{field_spec.name}'.")
                continue
            if field_spec.options and parsed_val not in field_spec.options:
                raise ValueError(
                    f"Invalid option '{parsed_val}' for radio field '{field_spec.name}'."
                )
            merged[field_spec.name] = parsed_val

    return merged


class AutoPlayer:
    """Autonomous LLM player agent that simulates human player actions in an adventure."""

    DEFAULT_INSTRUCTIONS = (
        "Explore the world dynamically: investigate suspicious elements, converse with key "
        "characters, make creative choices, and advance the plot."
    )

    def __init__(
        self,
        adventure_title: str = "",
        adventure_description: str = "",
        instructions: str = "",
        model: str | None = None,
        provider_id: str = "gemini-3",
        text_provider: TextResponseProvider | None = None,
        include_stickies: bool = False,
    ) -> None:
        self.adventure_title = adventure_title or "Interactive Adventure"
        self.adventure_description = adventure_description or "An interactive text story."
        self.instructions = (
            instructions.strip() if instructions and instructions.strip() else self.DEFAULT_INSTRUCTIONS
        )
        self.model = model or default_text_model()
        self.provider_id = provider_id
        self.include_stickies = include_stickies
        self.game_action: GameAction | None = None
        self.game_controls: list[GameAction] = []
        self._game_control_forms: list[list[PanelFormField]] = []
        self.text_provider = text_provider or get_text_response_provider(
            self.provider_id,
            options={"model": self.model},
        )

    def _build_system_instruction(self, *, has_visible_game: bool = True) -> str:
        game_guideline = (
            "\n8. The visible game panel is available each turn. To click an enabled control, return game_control "
            "with its number from Enabled Game Controls; leave action empty. If the chosen control lists form_fields, "
            "also return form_values with {name, value} entries for its required fields. "
            "Disabled controls cannot be clicked. Never invent moves or take Narratron actions. "
            "For speech or story actions, return action and leave game_control null."
            if has_visible_game
            else "\n8. This adventure has no visible game panel controls; always return an in-character text "
            "action and leave game_control null."
        )
        return (
            f"You are an autonomous AI playing an interactive text adventure game titled '{self.adventure_title}'.\n"
            f"Premise: {self.adventure_description}\n\n"
            f"YOUR PLAYSTYLE DIRECTIVES & PERSONA:\n"
            f"{self.instructions}\n\n"
            f"GUIDELINES FOR PLAYING:\n"
            f"1. You are acting as the HUMAN PLAYER in this story. Speak or act as the protagonist.\n"
            f"2. Read the latest narration, scene changes, and dialogue from NPCs carefully.\n"
            f"3. Strictly adhere to your playstyle directives (e.g. if instructed to be zany and break the game, "
            f"take audacious, unexpected, rule-bending, or absurd actions; if cautious or heroic, act accordingly).\n"
            f"4. Decide on: (a) an internal 'thought' explaining your tactical reasoning or comedic intent, and "
            f"(b) a concrete in-character 'action' (1-3 sentences).\n"
            f"5. Do NOT narrate the outcome of your own action. Only state what you say or attempt to do. "
            f"The Narratron game master will determine what happens.\n"
            f"6. Do NOT prefix your action with 'Player:' or 'Action:'. Provide only the direct in-character action/speech.\n"
            f"7. If your character experiences death, disintegration, execution, or a definitive fatal loss, and play continues, acknowledge your demise and restart the adventure as a new character/candidate from the beginning (e.g. Assistant #16 or a new adventurer)."
            f"{game_guideline}"
        )

    def _build_prompt(
        self,
        session_state: Dict[str, Any],
        history: List[Dict[str, Any]],
        turn_index: int,
    ) -> str:
        sticky_notes = session_state.get("sticky_notes") or []
        sticky_summary = "\n".join(
            f"- {s.get('topic')}: {s.get('info')}" for s in sticky_notes[:8]
        ) or "None recorded yet."
        self.game_controls = []
        self._game_control_forms = []
        game = session_state.get("game")
        game_context = ""
        if type(game) is dict and not game.get("headless"):
            compact_game = {
                key: value
                for key, value in game.items()
                if key not in ("panel_html", "panel_assets", "client")
            }
            game_context = "\n\nVisible Game Panel:\n" + json.dumps(compact_game, ensure_ascii=False)
            if "view" in game:
                controls: list[str] = []
                parsed_view = [RenderedNode.model_validate(value) for value in game["view"]]
                panel_html = game.get("panel_html")
                if type(panel_html) is str and panel_html:
                    resolved = resolve_panel_controls(panel_html, parsed_view)
                    for item in resolved:
                        number = len(self.game_controls)
                        self.game_controls.append(
                            GameAction(
                                name=item.action_name,
                                arguments=item.arguments,
                                revision=game["revision"],
                            )
                        )
                        self._game_control_forms.append(item.form_fields)
                        controls.append(_format_resolved_panel_control(number, item))
                else:

                    def collect(node: RenderedNode) -> None:
                        if node.kind == "button" and node.action is not None and not node.props.get("disabled"):
                            number = len(self.game_controls)
                            self.game_controls.append(GameAction(
                                name=node.action.name, arguments=node.action.arguments, revision=game["revision"],
                            ))
                            self._game_control_forms.append([])
                            controls.append(f"{number}: {json.dumps(node.props, ensure_ascii=False)} -> {node.action.model_dump_json()}")
                        for child in node.children:
                            collect(child)

                    for node in parsed_view:
                        collect(node)
                if controls:
                    game_context += "\n\nEnabled Game Controls (choose game_control number):\n" + "\n".join(controls)

        if not history:
            initial_clues = (
                f"\n\nInitial Clues & Setting Elements:\n{sticky_summary}"
                if self.include_stickies
                else ""
            )
            return (
                f"The adventure is just beginning!{initial_clues}{game_context}\n\n"
                f"This is Turn {turn_index}. Based on your playstyle directives, decide on your very first action "
                f"or dialogue to kick off the adventure."
            )

        # Include last 3 turns of history for immediate context
        recent_turns = history[-3:]
        history_blocks: List[str] = []
        for h in recent_turns:
            h_turn = h.get("turn_index", "?")
            h_user = h.get("user_message", "")
            h_narr = h.get("narration") or h.get("agent_response") or ""
            h_dial = h.get("dialogue") or []

            dial_lines = []
            for d in h_dial:
                spk = d.get("speaker", "NPC")
                txt = d.get("text", "")
                dial_lines.append(f"    * {spk}: \"{txt}\"")
            dial_str = "\n".join(dial_lines) if dial_lines else "    (No spoken dialogue)"

            block = (
                f"[Turn {h_turn}]\n"
                f"  Player Action: {h_user}\n"
                f"  Narratron: {h_narr}\n"
                f"  Dialogue:\n{dial_str}"
            )
            history_blocks.append(block)

        history_str = "\n\n".join(history_blocks)
        clues_block = (
            f"\n\nCurrent Known Clues & Environment State:\n{sticky_summary}"
            if self.include_stickies
            else ""
        )

        return (
            f"Recent Story Chronicle:\n"
            f"{history_str}{clues_block}{game_context}\n\n"
            f"This is Turn {turn_index}. Based on the latest narrative and your playstyle directives, "
            f"what do you do or say next?"
        )

    def decide_action(
        self,
        session_state: Dict[str, Any],
        history: List[Dict[str, Any]],
        turn_index: int,
    ) -> tuple[str, str]:
        """Query the LLM to decide the player's internal thought and action."""
        self.game_action = None
        prompt = self._build_prompt(session_state, history, turn_index)
        has_clickable_controls = bool(self.game_controls)
        system_instruction = self._build_system_instruction(has_visible_game=has_clickable_controls)

        # Attempt structured response first
        try:
            req = TextResponseRequest(
                prompt=prompt,
                system_instruction=system_instruction,
                temperature=0.85,
                response_schema=PlayerControlDecision,
            )
            result = self.text_provider.generate(req)
            if result.parsed is not None:
                decision = PlayerTurnDecision.model_validate(result.parsed, from_attributes=True)
                if decision.game_control is not None:
                    return self._choose_control(decision)
                if decision.game_action is not None:
                    self.game_action = decision.game_action
                    return decision.thought.strip(), f"Game action: {decision.game_action.model_dump_json()}"
                action = self._clean_action(decision.action or "")
                if action:
                    return decision.thought.strip(), action
            raw_text = result.text or ""
            return self._parse_response(raw_text)
        except Exception as e:
            logger.warning("[AutoPlayer] Structured generation failed, trying raw text: %s", e)

        # Fallback to plain text generation without schema
        fallback_suffix = (
            '\n\nReturn JSON with thought and either action (in-character text) or game_control '
            '(the number of an enabled game control).'
            if has_clickable_controls
            else '\n\nReturn JSON with thought and action (in-character text only).'
        )
        try:
            req = TextResponseRequest(
                prompt=prompt + fallback_suffix,
                system_instruction=system_instruction,
                temperature=0.85,
            )
            result = self.text_provider.generate(req)
            raw_text = result.text or ""
            return self._parse_response(raw_text)
        except Exception as e:
            logger.error("[AutoPlayer] Action generation failed: %s", e)
            return "Experiencing a moment of confusion.", "I take a cautious step forward and look around carefully."

    def _choose_control(self, decision: PlayerControlDecision) -> tuple[str, str]:
        number = decision.game_control
        if number is None or number < 0 or number >= len(self.game_controls):
            raise ValueError("Choose a numbered enabled game control from the current panel.")
        base_action = self.game_controls[number]
        form_fields = self._game_control_forms[number] if number < len(self._game_control_forms) else []
        if form_fields:
            merged_args = _apply_panel_form_values(
                base_action.arguments,
                form_fields,
                decision.form_values or [],
            )
            self.game_action = GameAction(
                name=base_action.name,
                arguments=merged_args,
                revision=base_action.revision,
            )
        else:
            self.game_action = base_action
        return decision.thought.strip(), f"Game action: {self.game_action.model_dump_json()}"

    def _parse_response(self, text: str) -> tuple[str, str]:
        clean = text.strip()
        match = re.search(r"```(?:json)?\s*(\{.*\})\s*```", clean, re.DOTALL)
        try:
            decision = PlayerTurnDecision.model_validate_json(match.group(1) if match else clean)
            if decision.game_control is not None:
                return self._choose_control(decision)
            if decision.game_action is not None:
                self.game_action = decision.game_action
                return decision.thought.strip(), f"Game action: {decision.game_action.model_dump_json()}"
        except ValueError:
            pass
        return self._parse_fallback(text)

    @staticmethod
    def _clean_action(action: str) -> str:
        clean = re.sub(r"^(?:player|action)\s*[:>]\s*", "", action, flags=re.IGNORECASE).strip()
        if len(clean) >= 2 and (clean[0] == clean[-1] and clean[0] in ('"', "'")):
            clean = clean[1:-1].strip()
        return clean

    @classmethod
    def _parse_fallback(cls, text: str) -> tuple[str, str]:
        clean = text.strip()
        json_match = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", clean, re.DOTALL)
        candidate = json_match.group(1).strip() if json_match else clean
        try:
            data = json.loads(candidate)
            decision = PlayerTurnDecision.model_validate(data)
            if decision.action:
                return decision.thought.strip(), cls._clean_action(decision.action)
        except Exception:
            pass

        thought = ""
        action_parts = []
        for line in clean.splitlines():
            line_str = line.strip()
            if not line_str:
                continue
            if line_str.lower().startswith("thought:"):
                thought = line_str[8:].strip()
            elif line_str.lower().startswith("action:"):
                action_parts.append(line_str[7:].strip())
            else:
                action_parts.append(line_str)

        action = " ".join(action_parts).strip() if action_parts else clean
        action = cls._clean_action(action)
        if not action:
            action = "I pause and assess my current surroundings."
        return thought, action


def _format_game_snapshot_lines(snapshot: dict[str, JsonValue] | None) -> list[str]:
    if type(snapshot) is not dict:
        return []
    revision = snapshot.get("revision")
    state = snapshot.get("state")
    if type(state) is not dict:
        return [f"- **Game Revision**: `{revision}`"]
    lines: list[str] = [f"- **Revision**: `{revision}`"]
    current_room = state.get("current_room")
    if type(current_room) is dict:
        lvl = state.get("player_level")
        row = state.get("player_row")
        col = state.get("player_col")
        exits_raw = current_room.get("exits")
        exit_parts: list[str] = []
        if type(exits_raw) is list:
            for item in exits_raw:
                if type(item) is dict:
                    lock_note = ""
                    if not item.get("can_pass") and item.get("required_item"):
                        lock_note = f" [LOCKED: {item['required_item']}]"
                    exit_parts.append(
                        f"{item.get('dir')}->{item.get('target_name')}{lock_note}"
                    )
        lines.append(
            f"- **Location**: `{current_room.get('name')}` (L{lvl}, r{row}, c{col}) | "
            f"discovered=`{state.get('discovered_count')}` moves=`{state.get('move_count')}` "
            f"journal_held=`{state.get('journal_held')}` escaped=`{state.get('escaped')}`"
        )
        if exit_parts:
            lines.append(f"- **Real Exits**: {', '.join(exit_parts)}")
        features = current_room.get("features")
        if type(features) is list and features:
            lines.append(f"- **Room Features**: {', '.join(str(f) for f in features)}")
        if current_room.get("key_item"):
            lines.append(f"- **Room Key Item**: `{current_room.get('key_item')}`")
        if current_room.get("has_journal"):
            lines.append("- **Room Has Journal**: `true`")
        items = state.get("items")
        if type(items) is list:
            lines.append(f"- **Game Items**: {', '.join(str(i) for i in items) or '(none)'}")
        if state.get("last_event"):
            lines.append(f"- **Last Game Event**: {state.get('last_event')}")
    else:
        compact = json.dumps(state, ensure_ascii=False)
        if len(compact) > 400:
            compact = compact[:400] + "..."
        lines.append(f"- **State**: `{compact}`")
    return lines


class AutoplayLogger:
    """Manages incremental and final logging for autoplay sessions in evaluation_results/."""

    def __init__(
        self,
        adventure_id: str,
        adventure_title: str,
        session_id: str,
        instructions: str,
        agent_model: str,
        planner_model: str,
        autoplay_model: str,
        max_turns: int,
        log_path: Optional[str | Path] = None,
        responder_model: str = "",
        recorder_model: str = "",
        game_model: str = "",
    ) -> None:
        self.adventure_id = adventure_id
        self.adventure_title = adventure_title
        self.session_id = session_id
        self.instructions = instructions
        self.agent_model = agent_model
        self.planner_model = planner_model
        self.responder_model = responder_model
        self.recorder_model = recorder_model
        self.game_model = game_model
        self.autoplay_model = autoplay_model
        self.max_turns = max_turns

        if log_path:
            self.path = Path(log_path)
        else:
            log_dir = ROOT_DIR / "evaluation_results"
            log_dir.mkdir(parents=True, exist_ok=True)
            timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
            self.path = log_dir / f"autoplay_{adventure_id}_{timestamp}.md"

        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.is_json = self.path.suffix.lower() == ".json"
        self.start_time = time.time()
        self.turns_data: List[Dict[str, Any]] = []

    def start_log(self, initial_state: Dict[str, Any]) -> None:
        """Write the initial header to the log file."""
        if self.is_json:
            self._write_json()
            return

        sticky_notes = initial_state.get("sticky_notes") or []
        sticky_lines = [f"- **{s.get('topic')}**: {s.get('info')}" for s in sticky_notes] or ["- None recorded."]
        notes_str = "\n".join(sticky_lines)

        model_lines = [
            f"- **Agent Model**: `{self.agent_model}`",
            f"- **Planner Model**: `{self.planner_model}`",
        ]
        if self.responder_model:
            model_lines.append(f"- **Responder Model**: `{self.responder_model}`")
        if self.recorder_model:
            model_lines.append(f"- **Recorder Model**: `{self.recorder_model}`")
        if self.game_model:
            model_lines.append(f"- **Game Model**: `{self.game_model}`")
        model_lines.append(f"- **Autoplay Model**: `{self.autoplay_model}`")

        game_lines = _format_game_snapshot_lines(initial_state.get("game_snapshot"))
        initial_game_section = (
            ["", "### Initial Game State", *game_lines]
            if game_lines
            else []
        )

        content = [
            f"# Autoplay Session Log: {self.adventure_title}",
            "",
            f"- **Adventure ID**: `{self.adventure_id}`",
            f"- **Session ID**: `{self.session_id}`",
            f"- **Start Time**: `{datetime.now(timezone.utc).isoformat()}`",
            f"- **Autoplay Instructions**: \"{self.instructions}\"",
            *model_lines,
            f"- **Max Turns**: {self.max_turns}",
            "",
            "---",
            "",
            "## Initial Scene & Notes",
            notes_str,
            *initial_game_section,
            "",
            "---",
            "",
            "## Turn-by-Turn Chronicle",
            "",
        ]
        self.path.write_text("\n".join(content), encoding="utf-8")

    def log_turn(
        self,
        turn_index: int,
        thought: str,
        action: str,
        turn_result: Dict[str, Any],
        state_after: Dict[str, Any], metrics: Optional[Dict[str, Any]] = None,
    ) -> None:
        """Incrementally append a completed turn to the log file."""
        turn_record = {
            "turn_index": turn_index,
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "thought": thought,
            "action": action,
            "turn": turn_result,
            "game": state_after.get("game"),
            "game_snapshot": state_after.get("game_snapshot"),
            "metrics": metrics,
        }
        self.turns_data.append(turn_record)

        if self.is_json:
            self._write_json()
            return

        narration = turn_result.get("narration") or turn_result.get("agent_response") or ""
        dialogue = turn_result.get("dialogue") or []
        tool_calls = turn_result.get("tool_calls") or []

        dial_lines = []
        for d in dialogue:
            spk = d.get("speaker", "NPC")
            txt = d.get("text", "")
            kind = d.get("kind", "speech")
            if kind == "thought":
                dial_lines.append(f"  - *{spk} (thought)*: ({txt})")
            else:
                dial_lines.append(f"  - **{spk}**: \"{txt}\"")
        dial_str = "\n".join(dial_lines) if dial_lines else "  *(No spoken dialogue)*"

        periph_lines = []
        for tc in tool_calls:
            if tc.get("tool") == "process_user_action":
                continue
            if tc.get("tool") == "player_game_action" and type(tc.get("result")) is dict:
                args_dict = tc.get("args") if type(tc.get("args")) is dict else {}
                periph_lines.append(
                    f"  - `player_game_action`: {args_dict.get('name')} (revision {tc['result'].get('revision')})"
                )
            else:
                periph_lines.append(f"  - `{tc.get('tool')}`: {tc.get('result')}")
        periph_str = "\n".join(periph_lines) if periph_lines else "  *(None)*"

        stickies = state_after.get("sticky_notes") or []
        sticky_lines = [
            f"  - **{s.get('topic')}**: {s.get('info')}" if type(s) is dict else f"  - {s}"
            for s in stickies
        ] if stickies else ["  *(None)*"]
        sticky_str = "\n".join(sticky_lines)

        game_trace_lines: list[str] = []
        game_brief = turn_result.get("game_narrative_brief")
        player_receipts = turn_result.get("player_game_receipts") or []
        narratron_receipts = turn_result.get("narratron_game_receipts") or []
        snapshot_lines = _format_game_snapshot_lines(state_after.get("game_snapshot"))
        if game_brief or player_receipts or narratron_receipts or snapshot_lines:
            game_trace_lines.append("**Game Engine State & Receipts**:")
            if game_brief:
                game_trace_lines.append(f"- **Pre-Response Brief**: {game_brief}")
            if player_receipts:
                game_trace_lines.append(
                    "- **Player Receipts**: "
                    + "; ".join(
                        f"`{r['action']['name']}`({json.dumps(r['action'].get('arguments', {}), ensure_ascii=False)}) -> rev {r.get('revision')}"
                        for r in player_receipts
                    )
                )
            if narratron_receipts:
                game_trace_lines.append(
                    "- **Narratron Receipts**: "
                    + "; ".join(
                        f"`{r['action']['name']}`({json.dumps(r['action'].get('arguments', {}), ensure_ascii=False)}) -> rev {r.get('revision')}"
                        for r in narratron_receipts
                    )
                )
            game_trace_lines.extend(snapshot_lines)
            game_trace_lines.append("")

        metrics_lines: list[str] = []
        if metrics is not None:
            hit_pct = _cache_hit_pct(int(metrics["cached_tokens"]), int(metrics["prompt_tokens"]))
            decision_calls = metrics.get("decision_calls") or []
            raw_story_response = metrics.get("story_response_s")
            raw_engine_response = metrics.get("story_engine_response_s")
            if type(raw_story_response) is float or type(raw_story_response) is int:
                engine_part = (
                    f"story engine foreground: `{float(raw_engine_response):.2f}s`, "
                    if (type(raw_engine_response) is float or type(raw_engine_response) is int)
                    else ""
                )
                primary_latency_line = (
                    f"- **Time to Story Response**: `{float(raw_story_response):.2f}s` "
                    f"({engine_part}full turn drain: `{metrics['turn_s']:.2f}s`, decide: `{metrics['autoplay_decide_s']:.2f}s`)"
                )
            else:
                primary_latency_line = (
                    f"- **Time to Story Response**: *(Responder skipped)* "
                    f"(full turn drain: `{metrics['turn_s']:.2f}s`, decide: `{metrics['autoplay_decide_s']:.2f}s`)"
                )
            metrics_lines = [
                "**Latency & Token Telemetry**:",
                primary_latency_line,
                f"- **Text Tokens**: prompt `{metrics['prompt_tokens']}`, cached `{metrics['cached_tokens']}` (`{hit_pct:.1f}%`), thoughts `{metrics['thought_tokens']}`, output `{metrics['output_tokens']}`",
            ]
            for call in metrics.get("text_calls") or []:
                call_hit = _cache_hit_pct(int(call["cached_tokens"]), int(call["prompt_tokens"]))
                metrics_lines.append(
                    f"  - `{call['role']}` (`{call['model']}`): `{call['elapsed_s']:.2f}s` — "
                    f"prompt `{call['prompt_tokens']}`, cached `{call['cached_tokens']}` (`{call_hit:.1f}%`), "
                    f"thoughts `{call['thought_tokens']}`, output `{call['output_tokens']}`"
                )
            if decision_calls:
                metrics_lines.append(
                    f"- **Decision Calls**: `{len(decision_calls)}` — "
                    f"input `{int(metrics.get('decision_input_tokens', 0))}`, "
                    f"output `{int(metrics.get('decision_output_tokens', 0))}`"
                )
                for call in decision_calls:
                    metrics_lines.append(
                        f"  - `[decision] {call['role']}` (`{call['model']}`): `{call['elapsed_s']:.2f}s` — "
                        f"input `{call['input_tokens']}`, output `{call['output_tokens']}` (`{call['questions']}`)"
                    )
            planner_refs = metrics.get("planner_reference_updates") or []
            recorder_refs = metrics.get("recorder_reference_updates") or []
            if planner_refs or recorder_refs:
                metrics_lines.append(
                    f"- **Reference Updates**: planner `{len(planner_refs)}`, recorder `{len(recorder_refs)}`"
                )
                for item in planner_refs:
                    metrics_lines.append(f"  - `[planner]` {_format_reference_update_brief(item)}")
                for item in recorder_refs:
                    metrics_lines.append(f"  - `[recorder]` {_format_reference_update_brief(item)}")
            metrics_lines.append("")

        turn_md = [
            f"### Turn {turn_index}",
            f"- **Timestamp**: `{turn_record['timestamp']}`",
            f"- **Player Thought**: *{thought}*" if thought else "- **Player Thought**: *(None)*",
            f"- **Player Action**: {action}",
            "",
            "**Narratron Narration**:",
            f"> {narration}",
            "",
            "**Dialogue**:",
            dial_str,
            "",
            "**Peripherals Staged**:",
            periph_str,
            "",
            "**Active Sticky Notes**:",
            sticky_str,
            "",
            *game_trace_lines,
            *metrics_lines,
            "---",
            "",
        ]
        with open(self.path, "a", encoding="utf-8") as f:
            f.write("\n".join(turn_md))

    def finalize(self, final_state: Dict[str, Any], interrupted: bool = False) -> None:
        """Write summary section to the log file."""
        if self.is_json:
            self._write_json(final_state=final_state, interrupted=interrupted)
            return

        elapsed = time.time() - self.start_time
        stickies = final_state.get("sticky_notes") or []
        sticky_lines = [
            f"{i+1}. **{s.get('topic')}**: {s.get('info')}" if type(s) is dict else f"{i+1}. {s}"
            for i, s in enumerate(stickies)
        ] if stickies else ["- None"]
        sticky_str = "\n".join(sticky_lines)

        summary_metrics = _summarize_autoplay_metrics(self.turns_data)
        story_resp_lat = summary_metrics["story_response_latency"]
        engine_resp_lat = summary_metrics["story_engine_response_latency"]
        turn_lat = summary_metrics["turn_latency"]
        total_lat = summary_metrics["total_latency"]
        decide_lat = summary_metrics["autoplay_decide_latency"]
        role_rows: list[str] = []
        for role, stats in summary_metrics["by_role"].items():
            role_rows.append(
                f"| `{role}` | {stats['calls']} | {stats['mean_latency_s']:.2f}s | {stats['max_latency_s']:.2f}s | "
                f"{stats['prompt_tokens']} | {stats['cached_tokens']} | {stats['cache_hit_pct']:.1f}% | "
                f"{stats['thought_tokens']} | {stats['output_tokens']} |"
            )
        role_table = (
            [
                "| Role | Calls | Mean Lat | Max Lat | Prompt | Cached | Hit % | Thoughts | Output |",
                "| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
                *role_rows,
                "",
            ]
            if role_rows
            else []
        )
        decision_rows: list[str] = []
        for role, stats in summary_metrics["decision_by_role"].items():
            decision_rows.append(
                f"| `{role}` | {stats['calls']} | {stats['mean_latency_s']:.2f}s | {stats['max_latency_s']:.2f}s | "
                f"{stats['input_tokens']} | {stats['output_tokens']} |"
            )
        decision_table = (
            [
                f"- **Decision Calls**: `{summary_metrics['decision_calls']}` — input `{summary_metrics['decision_input_tokens']}`, output `{summary_metrics['decision_output_tokens']}`",
                "",
                "| Decision Role | Calls | Mean Lat | Max Lat | Input | Output |",
                "| --- | ---: | ---: | ---: | ---: | ---: |",
                *decision_rows,
                "",
            ]
            if decision_rows
            else []
        )
        story_resp_lines: list[str] = []
        if story_resp_lat["count"] > 0:
            engine_suffix = (
                f" (story engine foreground mean `{engine_resp_lat['mean_s']:.2f}s`, median `{engine_resp_lat['median_s']:.2f}s`, p95 `{engine_resp_lat['p95_s']:.2f}s`)"
                if engine_resp_lat["count"] > 0
                else ""
            )
            story_resp_lines.append(
                f"- **Time to Story Response**: mean `{story_resp_lat['mean_s']:.2f}s`, median `{story_resp_lat['median_s']:.2f}s`, p95 `{story_resp_lat['p95_s']:.2f}s`, min `{story_resp_lat['min_s']:.2f}s`, max `{story_resp_lat['max_s']:.2f}s`{engine_suffix}"
            )
        summary_lines = [
            *story_resp_lines,
            f"- **Full Turn Drain (incl. background)**: mean `{turn_lat['mean_s']:.2f}s`, median `{turn_lat['median_s']:.2f}s`, p95 `{turn_lat['p95_s']:.2f}s`, min `{turn_lat['min_s']:.2f}s`, max `{turn_lat['max_s']:.2f}s`",
            f"- **Total Latency (incl. decide)**: mean `{total_lat['mean_s']:.2f}s`, median `{total_lat['median_s']:.2f}s`, p95 `{total_lat['p95_s']:.2f}s`, max `{total_lat['max_s']:.2f}s` (decide mean `{decide_lat['mean_s']:.2f}s`)",
            f"- **Text Tokens**: prompt `{summary_metrics['prompt_tokens']}`, cached `{summary_metrics['cached_tokens']}` (`{summary_metrics['cache_hit_pct']:.1f}%`), thoughts `{summary_metrics['thought_tokens']}`, output `{summary_metrics['output_tokens']}`",
            f"- **Reference Updates**: planner `{summary_metrics['planner_reference_updates']}`, recorder `{summary_metrics['recorder_reference_updates']}`",
            "",
            *role_table,
            *decision_table,
        ]
        final_game_lines = _format_game_snapshot_lines(final_state.get("game_snapshot"))
        final_game_section = (
            ["", "### Ending Game State", *final_game_lines]
            if final_game_lines
            else []
        )
        final_chars = final_state.get("characters") or []
        final_char_lines = [
            f"- **{c.get('name')}**: personality={c.get('personality') or 'N/A'} | "
            f"motivation={c.get('motivation') or 'N/A'} | description={c.get('description') or 'N/A'}"
            for c in final_chars
            if type(c) is dict
        ]
        final_chars_section = (
            ["", "### Ending Characters", *final_char_lines]
            if final_char_lines
            else []
        )
        status_str = "Interrupted by user" if interrupted else "Completed successfully"
        summary_md = [
            "## Autoplay Session Summary",
            "",
            f"- **Status**: {status_str}",
            f"- **Completed Turns**: {len(self.turns_data)} / {self.max_turns}",
            f"- **Elapsed Time**: {elapsed:.1f} seconds",
            *summary_lines,
            "",
            "### Ending Sticky Notes",
            sticky_str,
            *final_chars_section,
            *final_game_section,
            "",
            "### Final Canvas State",
            f"```json\n{json.dumps(final_state.get('mock_canvas', {}), indent=2)}\n```",
            "",
        ]
        with open(self.path, "a", encoding="utf-8") as f:
            f.write("\n".join(summary_md))

    def _write_json(self, final_state: Optional[Dict[str, Any]] = None, interrupted: bool = False) -> None:
        payload = {
            "adventure_id": self.adventure_id,
            "adventure_title": self.adventure_title,
            "session_id": self.session_id,
            "instructions": self.instructions,
            "agent_model": self.agent_model,
            "planner_model": self.planner_model,
            "responder_model": self.responder_model,
            "recorder_model": self.recorder_model,
            "game_model": self.game_model,
            "autoplay_model": self.autoplay_model,
            "max_turns": self.max_turns,
            "start_time": datetime.fromtimestamp(self.start_time, timezone.utc).isoformat(),
            "interrupted": interrupted,
            "turns": self.turns_data,
            "summary_metrics": _summarize_autoplay_metrics(self.turns_data),
            "final_state": final_state or {},
        }
        self.path.write_text(json.dumps(payload, indent=2), encoding="utf-8")


def run_autoplay(
    session: AdventureSession,
    instructions: str = "",
    max_turns: int = 10,
    autoplay_model: str | None = None,
    log_path: Optional[str | Path] = None,
    delay: float = 0.0,
    player: Optional[AutoPlayer] = None,
    initial_action: str = "",
    include_stickies: bool = False,
) -> Dict[str, Any]:
    """Execute an autonomous play session driven by an LLM player agent."""
    adv_meta_file = session.adventure_path / "metadata.json"
    title = session.adventure_id
    description = ""
    if adv_meta_file.is_file():
        try:
            m = json.loads(adv_meta_file.read_text(encoding="utf-8"))
            title = m.get("title", title)
            description = m.get("description", description)
        except Exception:
            pass

    if player is None:
        player = AutoPlayer(
            adventure_title=title,
            adventure_description=description,
            instructions=instructions,
            model=autoplay_model,
            include_stickies=include_stickies,
        )

    logger_inst = AutoplayLogger(
        adventure_id=session.adventure_id,
        adventure_title=title,
        session_id=session.session_id,
        instructions=player.instructions,
        agent_model=session.agent_model,
        planner_model=session.planner_model,
        responder_model=session.responder_model,
        recorder_model=session.recorder_model,
        game_model=session.game_model,
        autoplay_model=player.model,
        max_turns=max_turns,
        log_path=log_path,
    )

    state = session.get_state()
    logger_inst.start_log(state)

    print("\n========================================================")
    print("  AUTOPLAY MODE ACTIVE")
    print(f"  Adventure: {session.adventure_id} ({title})")
    print(f"  Instructions: \"{player.instructions}\"")
    print(f"  Turns: {max_turns} | Autoplay Model: {player.model}")
    print(f"  Log File: {logger_inst.path}")
    print("========================================================\n")

    interrupted = False
    try:
        for turn_idx in range(1, max_turns + 1):
            current_state = session.get_state()

            # Determine player action
            session.text_provider_telemetry.drain_calls()
            session.decision_provider_telemetry.drain_calls()
            decide_started = time.perf_counter()
            if turn_idx == 1 and initial_action:
                thought = "Using initial action supplied via command line."
                action = initial_action
                player.game_action = None
            else:
                print(f"[Turn {turn_idx}/{max_turns}] AutoPlayer is deciding next action...")
                thought, action = player.decide_action(
                    session_state=current_state,
                    history=session.history,
                    turn_index=turn_idx,
                )
            decide_s = time.perf_counter() - decide_started

            print(f"\n>>> [Turn {turn_idx}/{max_turns}]")
            if thought:
                print(f"AutoPlayer [Thought]: {thought}")
            print(f"AutoPlayer > {action}")
            print("\n[Thinking & Planning...]")

            # Attempt turn with retry logic for transient API or rate limit errors
            turn_started = time.perf_counter()
            max_turn_retries = 3
            res: Dict[str, Any] = {}
            for attempt in range(1, max_turn_retries + 1):
                if player.game_action is not None:
                    try:
                        session.take_game_action(player.game_action)
                        res = {"turn": session.history[-1], "state": session.get_state()}
                    except ValueError as exc:
                        res = {"error": str(exc)}
                    # A move may already be committed; never replay it on a retry.
                    break
                res = session.send_message(action)
                if "error" not in res:
                    break
                err_msg = str(res.get("error", "Unknown error"))
                logger.warning("[Autoplay] Turn %s attempt %s failed: %s", turn_idx, attempt, err_msg)
                if attempt < max_turn_retries:
                    backoff = attempt * 4.0
                    print(f"\n[Turn {turn_idx}] Attempt {attempt} failed ({err_msg[:100]}...). Retrying in {backoff:.1f}s...")
                    time.sleep(backoff)

            turn_s = time.perf_counter() - turn_started
            responder_completed = session.text_provider_telemetry.last_completed_monotonic("responder")
            story_response_s, story_engine_response_s = _compute_story_response_timings(
                turn_started,
                session._last_story_action_started_monotonic,
                responder_completed,
            )
            text_calls = session.text_provider_telemetry.drain_calls()
            decision_calls = session.decision_provider_telemetry.drain_calls()
            turn_metrics: dict[str, Any] = {
                "story_response_s": story_response_s,
                "story_engine_response_s": story_engine_response_s,
                "autoplay_decide_s": round(decide_s, 3),
                "turn_s": round(turn_s, 3),
                "total_s": round(decide_s + turn_s, 3),
                "text_calls": text_calls,
                "prompt_tokens": sum(int(call["prompt_tokens"]) for call in text_calls),
                "cached_tokens": sum(int(call["cached_tokens"]) for call in text_calls),
                "thought_tokens": sum(int(call["thought_tokens"]) for call in text_calls),
                "output_tokens": sum(int(call["output_tokens"]) for call in text_calls),
                "decision_calls": decision_calls,
                "decision_input_tokens": sum(int(call["input_tokens"]) for call in decision_calls),
                "decision_output_tokens": sum(int(call["output_tokens"]) for call in decision_calls),
                "planner_reference_updates": _role_reference_updates(text_calls, "planner"),
                "recorder_reference_updates": _role_reference_updates(text_calls, "recorder"),
            }
            for line in _format_turn_metrics_lines(turn_idx, max_turns, turn_metrics):
                print(line)

            if "error" in res:
                print(f"\n[Error on Turn {turn_idx}]: {res['error']}")
                logger_inst.log_turn(
                    turn_idx, thought, action, {"error": res["error"]}, current_state, metrics=turn_metrics
                )
                break

            turn = res["turn"]
            state_after = res["state"]
            print(f"\n{format_repl_turn(turn)}\n")

            logger_inst.log_turn(
                turn_index=turn_idx,
                thought=thought,
                action=action,
                turn_result=turn,
                state_after=state_after,
                metrics=turn_metrics,
            )

            if turn.get("planning_completed") is False:
                print("\nMove committed; stopping autoplay because planning has not completed.")
                break

            if delay > 0 and turn_idx < max_turns:
                time.sleep(delay)

    except (KeyboardInterrupt, EOFError):
        print("\n\n[Autoplay interrupted by user]")
        interrupted = True
    finally:
        final_state = session.get_state()
        logger_inst.finalize(final_state, interrupted=interrupted)

    summary_metrics = _summarize_autoplay_metrics(logger_inst.turns_data)
    story_resp_lat = summary_metrics["story_response_latency"]
    engine_resp_lat = summary_metrics["story_engine_response_latency"]
    turn_lat = summary_metrics["turn_latency"]
    total_lat = summary_metrics["total_latency"]
    print("\n========================================================")
    print("  AUTOPLAY FINISHED")
    print(f"  Completed Turns: {len(logger_inst.turns_data)} / {max_turns}")
    if story_resp_lat["count"] > 0:
        engine_suffix = (
            f" (story engine mean={engine_resp_lat['mean_s']:.2f}s median={engine_resp_lat['median_s']:.2f}s)"
            if engine_resp_lat["count"] > 0
            else ""
        )
        print(
            f"  Time to Story Response: mean={story_resp_lat['mean_s']:.2f}s median={story_resp_lat['median_s']:.2f}s "
            f"p95={story_resp_lat['p95_s']:.2f}s max={story_resp_lat['max_s']:.2f}s{engine_suffix}"
        )
    print(
        f"  Full Turn Drain: mean={turn_lat['mean_s']:.2f}s median={turn_lat['median_s']:.2f}s "
        f"p95={turn_lat['p95_s']:.2f}s max={turn_lat['max_s']:.2f}s "
        f"(total incl. decide mean={total_lat['mean_s']:.2f}s)"
    )
    print(
        f"  Text Tokens: prompt={summary_metrics['prompt_tokens']} "
        f"cached={summary_metrics['cached_tokens']} ({summary_metrics['cache_hit_pct']:.1f}%) "
        f"thoughts={summary_metrics['thought_tokens']} out={summary_metrics['output_tokens']}"
    )
    for role, stats in summary_metrics["by_role"].items():
        print(
            f"    - {role}: calls={stats['calls']} mean={stats['mean_latency_s']:.2f}s "
            f"max={stats['max_latency_s']:.2f}s prompt={stats['prompt_tokens']} "
            f"cached={stats['cached_tokens']} ({stats['cache_hit_pct']:.1f}%)"
        )
    if summary_metrics["decision_calls"]:
        print(
            f"  Decision Calls: {summary_metrics['decision_calls']} "
            f"in={summary_metrics['decision_input_tokens']} "
            f"out={summary_metrics['decision_output_tokens']}"
        )
        for role, stats in summary_metrics["decision_by_role"].items():
            print(
                f"    - [decision] {role}: calls={stats['calls']} mean={stats['mean_latency_s']:.2f}s "
                f"max={stats['max_latency_s']:.2f}s in={stats['input_tokens']} out={stats['output_tokens']}"
            )
    print(
        f"  Reference Updates: planner={summary_metrics['planner_reference_updates']} "
        f"recorder={summary_metrics['recorder_reference_updates']}"
    )
    print(f"  Log File Saved: {logger_inst.path}")
    print("========================================================\n")

    return {
        "log_path": str(logger_inst.path),
        "turns_completed": len(logger_inst.turns_data),
        "max_turns": max_turns,
        "interrupted": interrupted,
        "summary_metrics": summary_metrics,
        "final_state": final_state,
    }


# ==============================================================================
# CLI Entry Point
# ==============================================================================

def main() -> int:
    parser = argparse.ArgumentParser(description="Local Adventure Runner for narrative consistency testing.")
    parser.add_argument("--adventure", default="example_adventure", help="Adventure folder name or path.")
    parser.add_argument("--agent-model", help="Override the text agent model (defaults to app.yaml).")
    parser.add_argument("--responder-model", help="Override only story_planning.responder_model.")
    parser.add_argument("--planner-model", help="Override only story_planning.planner_model and deep_planning.model.")
    parser.add_argument("--recorder-model", help="Override only story_planning.recorder_model.")
    parser.add_argument("--game-model", help="Override only story_planning.game_model.")
    parser.add_argument("--nodes", type=int, default=3, help="Nodes ahead buffer.")
    parser.add_argument("--smoke", action="store_true", help="Run a single automated smoke action and exit.")
    parser.add_argument("--action", default="", help="Optional single action to execute.")

    # Autoplay arguments
    parser.add_argument("--autoplay", action="store_true", help="Run in autonomous player mode.")
    parser.add_argument(
        "--autoplay-instructions",
        "--autoplay_instructions",
        dest="autoplay_instructions",
        default="",
        help="Instructions or persona directing the autonomous player (e.g. 'Be zany and try to break the game').",
    )
    parser.add_argument(
        "--turns",
        "-n",
        "--autoplay-turns",
        "--autoplay_turns",
        dest="autoplay_turns",
        type=int,
        default=10,
        help="Number of turns to execute in autoplay mode (default: 10).",
    )
    parser.add_argument(
        "--autoplay-model",
        "--autoplay_model",
        dest="autoplay_model",
        help="Override the app story text model for the autoplay player.",
    )
    parser.add_argument(
        "--autoplay-log",
        "--autoplay_log",
        "--log-file",
        "--log_file",
        dest="autoplay_log",
        default="",
        help="File path to save the autoplay session log (defaults to evaluation_results/autoplay_<adventure>_<timestamp>.md).",
    )
    parser.add_argument(
        "--autoplay-delay",
        "--autoplay_delay",
        dest="autoplay_delay",
        type=float,
        default=0.0,
        help="Pause in seconds between autoplay turns (default: 0.0).",
    )
    parser.add_argument(
        "--autoplay-include-stickies",
        "--autoplay_include_stickies",
        dest="autoplay_include_stickies",
        action="store_true",
        default=False,
        help="Include active sticky notes in the prompt presented to the autonomous player (hidden by default).",
    )

    args = parser.parse_args()

    print("\n========================================================")
    print("  NARRATRON LOCAL ADVENTURE RUNNER")
    print(f"  Adventure: {args.adventure}")
    print("========================================================\n")

    try:
        session = AdventureSession(
            adventure_id_or_path=args.adventure,
            agent_model=args.agent_model,
            planner_model=args.planner_model,
            responder_model=args.responder_model,
            recorder_model=args.recorder_model,
            game_model=args.game_model,
            nodes_ahead=args.nodes,
        )
    except Exception as e:
        print(f"Failed to initialize adventure session: {e}")
        return 1

    print(
        f"  Agent: {session.agent_model} | Responder: {session.responder_model} | "
        f"Planner: {session.planner_model} | Recorder: {session.recorder_model} | Game: {session.game_model}"
    )
    state = session.get_state()
    print(f"Loaded adventure '{args.adventure}' successfully.")
    print(f"Active Sticky Notes ({len(state['sticky_notes'])}):")
    for s in state["sticky_notes"]:
        print(f"  * {s.get('topic')}: {s.get('info')}")
    for line in _format_game_snapshot_lines(state.get("game_snapshot")):
        print(f"  {line}")

    # 1. Smoke test mode
    if args.smoke:
        action = args.action or "I power up the synthesizer console and check our navigation coordinates."
        print(f"\n[Smoke Test] Sending action: {action!r}\n")
        session.text_provider_telemetry.drain_calls()
        session.decision_provider_telemetry.drain_calls()
        smoke_started = time.perf_counter()
        res = session.send_message(action)
        smoke_s = time.perf_counter() - smoke_started
        responder_completed = session.text_provider_telemetry.last_completed_monotonic("responder")
        story_response_s, story_engine_response_s = _compute_story_response_timings(
            smoke_started,
            session._last_story_action_started_monotonic,
            responder_completed,
        )
        text_calls = session.text_provider_telemetry.drain_calls()
        decision_calls = session.decision_provider_telemetry.drain_calls()
        if "error" in res:
            print(f"Smoke test failed: {res['error']}")
            session.cleanup()
            return 1
        turn = res["turn"]
        print("--- Agent Response ---")
        print(turn["agent_response"])
        if turn.get("narration") and turn["narration"] != turn["agent_response"]:
            print("\n--- Narration ---")
            print(turn["narration"])
        if turn.get("dialogue"):
            print(f"\n--- Dialogue ({len(turn['dialogue'])}) ---")
            for d in turn["dialogue"]:
                speaker = str(d.get("speaker") or "NPC").strip()
                text = str(d.get("text") or "").strip()
                kind = str(d.get("kind") or "speech").lower()
                if kind == "thought":
                    print(f"  [{speaker} (thought)] ({text})")
                else:
                    print(f"  [{speaker}] \"{text}\"")
        if turn.get("game_narrative_brief") or turn.get("player_game_receipts") or turn.get("narratron_game_receipts"):
            print("\n--- Game Pipeline ---")
            if turn.get("game_narrative_brief"):
                print(f"  [Brief] {turn['game_narrative_brief']}")
            for receipt in turn.get("player_game_receipts") or []:
                print(f"  [Player Receipt] {receipt}")
            for receipt in turn.get("narratron_game_receipts") or []:
                print(f"  [Narratron Receipt] {receipt}")
        smoke_game_lines = _format_game_snapshot_lines(res["state"].get("game_snapshot"))
        if smoke_game_lines:
            print("\n--- Game State ---")
            for line in smoke_game_lines:
                print(f"  {line}")
        print(f"\n--- Tool Calls ({len(turn['tool_calls'])}) ---")
        for tc in turn["tool_calls"]:
            print(f"  [{tc['tool']}] -> {tc['result']}")
        print("\n--- Resulting Sticky Notes ---")
        for s in res["state"].get("sticky_notes", []):
            print(f"  [{s.get('topic')}] {s.get('info')}")
        smoke_characters = res["state"].get("characters") or []
        if smoke_characters:
            print(f"\n--- Resulting Characters ({len(smoke_characters)}) ---")
            for c in smoke_characters:
                print(
                    f"  [{c.get('name')}] personality={c.get('personality')!r} | "
                    f"motivation={c.get('motivation')!r} | description={c.get('description')!r}"
                )
        smoke_metrics: dict[str, Any] = {
            "story_response_s": story_response_s,
            "story_engine_response_s": story_engine_response_s,
            "autoplay_decide_s": 0.0,
            "turn_s": round(smoke_s, 3),
            "total_s": round(smoke_s, 3),
            "text_calls": text_calls,
            "prompt_tokens": sum(int(call["prompt_tokens"]) for call in text_calls),
            "cached_tokens": sum(int(call["cached_tokens"]) for call in text_calls),
            "thought_tokens": sum(int(call["thought_tokens"]) for call in text_calls),
            "output_tokens": sum(int(call["output_tokens"]) for call in text_calls),
            "decision_calls": decision_calls,
            "decision_input_tokens": sum(int(call["input_tokens"]) for call in decision_calls),
            "decision_output_tokens": sum(int(call["output_tokens"]) for call in decision_calls),
            "planner_reference_updates": _role_reference_updates(text_calls, "planner"),
            "recorder_reference_updates": _role_reference_updates(text_calls, "recorder"),
        }
        print("\n--- Token & Latency Telemetry ---")
        for line in _format_turn_metrics_lines(1, 1, smoke_metrics):
            print(line)
        session.cleanup()
        return 0

    # 2. Autoplay mode
    is_autoplay = args.autoplay or bool(args.autoplay_instructions)
    if is_autoplay:
        try:
            run_autoplay(
                session=session,
                instructions=args.autoplay_instructions,
                max_turns=args.autoplay_turns,
                autoplay_model=args.autoplay_model,
                log_path=args.autoplay_log or None,
                delay=args.autoplay_delay,
                initial_action=args.action,
                include_stickies=args.autoplay_include_stickies,
            )
        finally:
            session.cleanup()
        return 0

    # 3. Interactive REPL mode
    print("\nEnter player actions below. Type 'exit', 'quit', or 'reset'.\n")
    try:
        while True:
            try:
                user_input = input("Player > ").strip()
            except (KeyboardInterrupt, EOFError):
                break

            if not user_input:
                continue
            if user_input.lower() in ("exit", "quit"):
                break
            if user_input.lower() == "reset":
                session.reset()
                print("[Session reset to beginning]")
                continue

            print("\n[Thinking & Planning...]")
            res = session.send_message(user_input)
            if "error" in res:
                print(f"[Error]: {res['error']}\n")
                continue

            turn = res["turn"]
            print(f"\n{format_repl_turn(turn)}\n")
    finally:
        session.cleanup()

    print("\nSession ended.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

