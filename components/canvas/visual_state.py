from __future__ import annotations

from _thread import RLock
from components.canvas.locking import synchronized

import glob
import logging
import os
from pathlib import Path
import re
import threading
import time
from uuid import NAMESPACE_URL, uuid5
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import Any, Literal, Optional, Tuple, TypeAlias, TypedDict, Union, cast

from pydantic import JsonValue

from components.canvas.canvas_assets import IMAGE_SUFFIXES
from components.canvas.canvas_page import AnimationCanvasPage, CanvasPage, ImageCanvasPage
from components.theater_manager import Theater
from utils.image_utils import (
    extract_image_prompt,
    extract_image_metadata_description,
    extract_image_metadata_title,
)

logger = logging.getLogger("components.canvas.visual_state")

PRIORITY_SHOW = 1
PRIORITY_CREATE = 2

VisualValue: TypeAlias = Union[str, bool, int, float, None, list["VisualValue"], dict[str, "VisualValue"]]


class VisualResource(TypedDict, total=False):
    type: str
    path: str
    raw_path: str
    display_path: str
    allow_pinned: bool
    force_immediate: bool
    transition: str
    effect: str
    prompt: str
    priority: int
    source: str
    id: str
    manifest: dict[str, VisualValue]
    frame_paths: list[str]
    url_for_path: Optional[Callable[[str], str]]


class VisualUpdateResult(TypedDict):
    status: Literal["displayed", "queued", "blocked"]
    resource: VisualResource
    message: str


class VisualState:
    PRIORITY_SHOW = PRIORITY_SHOW
    PRIORITY_CREATE = PRIORITY_CREATE

    def __init__(
        self,
        theater: Theater,
        notify_changed_fn: Optional[Callable[..., None]] = None,
        on_visual_changed_fn: Optional[Callable[[bool], None]] = None,
        lock: RLock | None = None,
    ) -> None:
        self.theater = theater
        self.theater_id: str | None = theater.theater_id
        self.theater_config: dict[str, Any] = theater.config() or {}

        self.notify_changed_fn = notify_changed_fn
        self.on_visual_changed_fn = on_visual_changed_fn
        self.on_show_image: Optional[Callable[..., None]] = None
        self.on_pinned_changed: Optional[Callable[[bool], None]] = None

        # Shared visual configuration and state. Image and animation tools both
        # consume this section, while each keeps its own operational settings.
        visuals_config = self.theater_config.get("visuals", {}) if isinstance(self.theater_config, dict) else {}
        if not isinstance(visuals_config, dict):
            visuals_config = {}
        self.visuals_config = visuals_config
        self.cycle_length: float = float(self.visuals_config.get("cycle_length", 60.0))
        self.canvas_lock = lock if lock is not None else threading.RLock()
        self._cycle_lock = self.canvas_lock
        self._cycle_timer: Optional[threading.Timer] = None
        self._cycle_active: bool = False
        self.current_cycle_visual: Optional[VisualResource] = None
        self.pending_visuals: list[VisualResource] = []
        self._visual_display_started_at: float = time.monotonic()
        self._queue_timer_revision: int = 0

        # Visual assets are shared by all visual tools.  Keeping aliases on the
        # canvas makes lookup independent of whichever tool produced an asset.
        self._image_aliases: dict[str, str] = {}

        self.current_image_basename: str | None = None
        self.shown_image_path: str | None = None
        self.shown_image_time = 0.0
        self.shown_image_prompt = ""
        self.shown_images_history: list[CanvasPage] = []
        self.shown_image_transition = "crossfade"
        self.shown_image_effect = "gleam3"
        self.shown_animation_frames: list[str] = []
        self.shown_layered_animation: dict[str, object] | None = None
        self.shown_video_animation: dict[str, object] | None = None
        self.image_revision = 0
        self.pinned = False
        self._orator_image_until: float = 0.0
        self._history_index: int | None = None
        self.orator_cursor: int | None = None

    @property
    def next_cycle_image(self) -> Optional[VisualResource]:
        """Compatibility view of the first waiting visual, including animations."""
        with self._cycle_lock:
            return self.pending_visuals[0] if self.pending_visuals else None

    @next_cycle_image.setter
    def next_cycle_image(self, resource: Optional[VisualResource]) -> None:
        with self._cycle_lock:
            self.pending_visuals = [resource] if resource is not None else []

    def request_immediate_image(self) -> None:
        """Display the next explicitly requested generated image without cycle pacing."""
        with self._cycle_lock:
            self._orator_image_until = time.monotonic() + 300.0

    def cancel_immediate_image(self) -> None:
        with self._cycle_lock:
            self._orator_image_until = 0.0

    def set_pinned(self, pinned: bool) -> bool:
        """Pin or unpin the current visual, discarding any pending replacement."""
        pinned = bool(pinned)
        with self._cycle_lock:
            if self.pinned == pinned:
                return False
            self.pinned = pinned
            if pinned:
                self._orator_image_until = 0.0
                self.next_cycle_image = None
                self.stop_cycle()
        if self.on_pinned_changed is not None:
            self.on_pinned_changed(pinned)
        if self.notify_changed_fn:
            self.notify_changed_fn("latest")
        return True

    def get_url_for_path(self, file_path: str, theater: Optional[Theater] = None) -> str:
        """Resolve a public or client-accessible URL for an image path."""
        if not file_path:
            return ""
        if file_path.startswith(("http://", "https://", "/theaters/")):
            return file_path
        th = theater or self.theater
        return th.get_url_for_path(file_path)

    @staticmethod
    def _normalize_image_alias(value: str) -> str:
        return re.sub(r"[^a-zA-Z0-9_-]", "_", value).strip("_").lower()

    def register_image_alias(self, alias: str, file_path: str) -> None:
        """Register a visual asset under a stable, case-insensitive alias."""
        if not isinstance(alias, str) or not alias.strip() or not isinstance(file_path, str) or not file_path:
            return
        normalized = self._normalize_image_alias(alias)
        if normalized:
            self._image_aliases[normalized] = file_path

    def register_image(self, file_path: str, *aliases: str) -> None:
        """Register a path and its explicit aliases for later visual lookup."""
        if not isinstance(file_path, str) or not file_path:
            return
        image_path = Path(file_path)
        self.register_image_alias(image_path.stem, file_path)
        for alias in aliases:
            self.register_image_alias(alias, file_path)

    def _index_visual_assets(self) -> None:
        """Index theater reference and generated image files for alias lookup."""
        for directory in (self.theater.references_dir(), self.theater.image_artifacts_dir()):
            if directory is None:
                continue
            root = Path(directory)
            if not root.exists():
                continue
            # Register WebP last so stem aliases prefer it over legacy copies.
            for image_path in sorted(root.rglob("*"), key=lambda path: (path.suffix.lower() == ".webp", path.as_posix())):
                if image_path.is_relative_to(root / "characters"):
                    continue
                if image_path.is_file() and image_path.suffix.lower() in {".png", ".jpg", ".jpeg", ".webp"}:
                    relative = image_path.relative_to(root).as_posix()
                    self.register_image(str(image_path), image_path.name, relative, f"{root.name}/{relative}")

    def resolve_image_handle(self, handle: str) -> str | None:
        """Resolve a registered image handle without accepting filesystem paths."""
        if not handle.strip() or any(separator in handle for separator in ("/", "\\", ":")):
            return None
        normalized = self._normalize_image_alias(handle.strip())
        resolved = self._image_aliases.get(normalized)
        if resolved and Path(resolved).is_file():
            return resolved
        self._index_visual_assets()
        resolved = self._image_aliases.get(normalized)
        return resolved if resolved and Path(resolved).is_file() else None

    def resolve_image_path(self, value: str) -> str | None:
        """Resolve a visual path or alias owned by this canvas state."""
        if not value or not str(value).strip():
            return None
        requested = str(value).strip()
        direct_path = Path(requested)
        if direct_path.is_file():
            allowed_roots = [
                Path(directory).resolve()
                for directory in (self.theater.references_dir(), self.theater.image_artifacts_dir())
                if directory is not None
            ]
            direct_resolved = direct_path.resolve()
            if any(direct_resolved.is_relative_to(root) for root in allowed_roots):
                char_dir = self.theater.characters_dir()
                if char_dir is not None:
                    try:
                        if direct_resolved.is_relative_to(Path(char_dir).resolve()):
                            return None
                    except (ValueError, OSError):
                        pass
                if {"characters", "updated_references"}.intersection(part.lower() for part in direct_resolved.parts):
                    return None
                return str(direct_path)

        normalized = self._normalize_image_alias(requested)
        resolved = self._image_aliases.get(normalized)
        if resolved and Path(resolved).is_file():
            return resolved

        # References may be mounted after the canvas initializes, so refresh
        # the shared index once before treating an alias as missing.
        self._index_visual_assets()
        resolved = self._image_aliases.get(normalized)
        if resolved and Path(resolved).is_file():
            return resolved

        base_name = Path(requested).name
        for directory in (self.theater.references_dir(), self.theater.image_artifacts_dir()):
            if directory is None:
                continue
            root = Path(directory).resolve()
            for candidate in (
                root / requested,
                root / base_name,
                root / f"{requested}.webp",
                root / f"{requested}.png",
                root / f"{requested}.jpg",
                root / f"{requested}.jpeg",
            ):
                resolved_candidate = candidate.resolve()
                if not resolved_candidate.is_relative_to(root):
                    continue
                if resolved_candidate.is_file():
                    if resolved_candidate.is_relative_to(root / "characters"):
                        continue
                    if {"characters", "updated_references"}.intersection(part.lower() for part in resolved_candidate.parts):
                        continue
                    self.register_image(str(candidate), requested)
                    return str(candidate)
        return None

    def has_active_animation(self) -> bool:
        """Check if an animation is currently active on the canvas."""
        return bool(
            self.shown_video_animation
            or self.shown_layered_animation
            or self.shown_animation_frames
        )

    def has_active_visual(self) -> bool:
        """Check if any visual (image or animation) is currently active on the canvas."""
        return bool(
            self.current_cycle_visual
            or self.shown_image_path
            or self.has_active_animation()
            or self.active_game_page()
        )

    def update_image(
        self,
        path: str,
        *,
        display_path: Optional[str] = None,
        transition: str = "crossfade",
        effect: str = "gleam3",
        prompt: str = "",
        priority: int = PRIORITY_SHOW,
        source: str = "show_image",
        allow_pinned: bool = False,
        url_for_path: Optional[Callable[[str], str]] = None,
    ) -> VisualUpdateResult:
        """Request an image update on the canvas, paced by the visual cycle.

        Args:
            path: Original file path or reference image path.
            display_path: Optional existing display asset; defaults to the original path.
            transition: Visual transition ('crossfade', 'fade', 'none').
            effect: Canvas animation effect ('gleam3', 'dream', etc.).
            prompt: Text prompt or description of the image.
            priority: PRIORITY_SHOW (1) or PRIORITY_CREATE (2).
            source: Caller identifier ('show_image', 'create_image').
            url_for_path: Optional path-to-URL resolver.

        Returns:
            dict with 'status' ('displayed' | 'queued' | 'blocked'), 'resource', and 'message'.
        """
        item: VisualResource = {
            "type": "image",
            "path": path,
            "display_path": display_path or path,
            "allow_pinned": allow_pinned,
            "transition": transition or "crossfade",
            "effect": effect or "gleam3",
            "prompt": prompt,
            "priority": priority,
            "source": source,
            "url_for_path": url_for_path,
        }
        return self._enqueue_or_display(item)

    def update_animation(
        self,
        animation_type: str,
        data: Union[dict[str, Any], list[str]],
        *,
        id: str = "",
        prompt: str = "",
        priority: int = PRIORITY_SHOW,
        source: str = "play_animation",
        force_immediate: bool = False,
        url_for_path: Optional[Callable[[str], str]] = None,
    ) -> VisualUpdateResult:
        """Request an animation update on the canvas.

        Args:
            animation_type: 'video', 'layered', or 'triframe'.
            data: Manifest dict (for video/layered) or frame paths list (for triframe).
            id: Animation identifier.
            prompt: Scene prompt.
            priority: Priority level.
            source: Caller identifier ('play_animation', 'create_animation').
            force_immediate: Whether animation should bypass pacing and play immediately.
            url_for_path: Optional path-to-URL resolver.

        Returns:
            dict with 'status' ('displayed' | 'queued' | 'blocked'), 'resource', and 'message'.
        """
        item: VisualResource = {
            "type": animation_type,
            "id": id,
            "prompt": prompt,
            "priority": priority,
            "source": source,
            "force_immediate": force_immediate,
            "url_for_path": url_for_path,
        }
        if animation_type == "triframe" and isinstance(data, list):
            item["frame_paths"] = data
            if data:
                item["path"] = data[0]
        elif isinstance(data, dict):
            item["manifest"] = data
            if animation_type == "video":
                item["path"] = str(data.get("video_path") or data.get("poster_image") or data.get("video_url") or "")
            elif animation_type == "layered":
                item["path"] = str(data.get("base_image") or "")

        return self._enqueue_or_display(item)

    def update_visual(
        self,
        resource: Optional[Union[dict[str, Any], str]] = None,
        **kwargs: Any,
    ) -> VisualUpdateResult:
        """Generic visual update dispatch accepting dict or keyword arguments."""
        if isinstance(resource, str):
            kwargs.setdefault("path", resource)
        elif isinstance(resource, dict):
            kwargs = {**resource, **kwargs}

        res_type = kwargs.pop("type", kwargs.pop("resource_type", "image"))
        if res_type == "image":
            path = kwargs.pop("path", "")
            return self.update_image(path, **kwargs)
        else:
            data = kwargs.pop("manifest", kwargs.pop("frame_paths", kwargs.pop("data", {})))
            return self.update_animation(res_type, data, **kwargs)

    def _enqueue_or_display(self, item: VisualResource) -> VisualUpdateResult:
        """Give each source a fair turn after the current visual's minimum screen time."""
        force_immediate = bool(item.get("force_immediate", False))

        with self._cycle_lock:
            if item.get("allow_pinned", False):
                force_immediate = True
            if self.pinned and not item.get("allow_pinned", False):
                return {
                    "status": "blocked",
                    "resource": item,
                    "message": "The canvas is pinned by the orator; the current visual will remain unchanged.",
                }
            if item.get("source") == "create_image" and self._orator_image_until > time.monotonic():
                force_immediate = True
                self._orator_image_until = 0.0
            has_active = self.has_active_visual()
            is_cold_start = not has_active

            dwell_finished = self.cycle_length > 0 and self._display_time_remaining() <= 0
            display_immediately = force_immediate or is_cold_start or (dwell_finished and not self.pending_visuals)

            if display_immediately:
                self.current_cycle_visual = item
                self.next_cycle_image = None
                self.stop_cycle()
                self._apply_visual(item)
                self._visual_display_started_at = time.monotonic()
                target_desc = item.get("raw_path") or item.get("path") or item.get("id") or item.get("type")
                return {
                    "status": "displayed",
                    "resource": item,
                    "message": f"Successfully displayed {target_desc} with transition '{item.get('transition', 'crossfade')}' and effect '{item.get('effect', 'gleam3')}'."
                }

            source = item.get("source", item.get("type", "image"))
            for index, pending in enumerate(self.pending_visuals):
                if pending.get("source", pending.get("type", "image")) == source:
                    self.pending_visuals[index] = item
                    break
            else:
                self.pending_visuals.append(item)
            self._schedule_next_cycle_tick()

            target_desc = item.get("raw_path") or item.get("path") or item.get("id") or item.get("type")
            return {
                "status": "queued",
                "resource": item,
                "message": f"Visual resource '{target_desc}' queued for its turn with transition '{item.get('transition', 'crossfade')}' and effect '{item.get('effect', 'gleam3')}'."
            }

    def _apply_visual(self, resource: VisualResource) -> bool:
        """Apply a visual resource to the canvas and notify listeners."""
        res_type = resource.get("type") or ("image" if resource.get("path") else "unknown")
        url_for_path = resource.get("url_for_path") or self.theater.get_url_for_path
        changed = False

        if res_type == "image":
            raw_path = str(resource.get("path") or "")
            display_path = str(resource.get("display_path") or raw_path)
            transition = resource.get("transition") or "crossfade"
            effect = resource.get("effect") or "gleam3"
            prompt = resource.get("prompt") or self._resolve_prompt_for_file(raw_path)
            changed = self.show_image(
                display_path,
                transition=transition,
                effect=effect,
                prompt=prompt,
                clear_animation=True,
                url_for_path=url_for_path,
            )
        elif res_type == "video":
            manifest = resource.get("manifest") or {}
            changed = self.show_video_animation(manifest, url_for_path=url_for_path)
        elif res_type == "layered":
            manifest = resource.get("manifest") or {}
            changed = self.show_layered_animation(manifest, url_for_path=url_for_path)
        elif res_type == "triframe":
            frame_paths = resource.get("frame_paths") or []
            prompt = resource.get("prompt", "")
            changed = self.show_triframe(frame_paths, prompt=prompt, url_for_path=url_for_path)

        self.current_cycle_visual = resource
        self._visual_display_started_at = time.monotonic()

        if self.on_visual_changed_fn:
            try:
                self.on_visual_changed_fn(changed)
            except Exception as exc:
                logger.error("[VisualState] Exception in on_visual_changed_fn: %s", exc)
        elif self.notify_changed_fn:
            try:
                self.notify_changed_fn("latest")
            except Exception as exc:
                logger.error("[VisualState] Exception in notify_changed_fn: %s", exc)

        if self.on_show_image and res_type == "image":
            try:
                target = resource.get("display_path") or resource.get("path")
                self.on_show_image(
                    str(target),
                    transition=resource.get("transition", "crossfade"),
                    effect=resource.get("effect", "gleam3"),
                )
            except Exception as exc:
                logger.error("[VisualState] Exception in on_show_image callback: %s", exc)

        return changed

    def advance_cycle(self) -> Optional[VisualResource]:
        """Explicitly promote the first waiting visual, retaining the rest of the queue."""
        with self._cycle_lock:
            if self.pinned:
                return self.current_cycle_visual
            if self.pending_visuals:
                staged = self.pending_visuals.pop(0)
                logger.info(
                    "[VisualState] Cycle rollover: displaying new visual resource (source=%s)",
                    staged.get("source"),
                )
                self._apply_visual(staged)
                self.current_cycle_visual = staged
                self._schedule_next_cycle_tick()
                return self.current_cycle_visual
            else:
                self.stop_cycle()
                return self.current_cycle_visual

    def _display_time_remaining(self) -> float:
        return max(0.0, self.cycle_length - (time.monotonic() - self._visual_display_started_at))

    def _schedule_next_cycle_tick(self) -> None:
        """Schedule only the remaining screen time, and only while a visual is waiting."""
        with self._cycle_lock:
            self.stop_cycle()
            if self.pending_visuals and not self.pinned and self.cycle_length > 0:
                self._cycle_timer = threading.Timer(
                    self._display_time_remaining(), self._on_cycle_tick,
                    args=(self._queue_timer_revision,),
                )
                self._cycle_timer.daemon = True
                self._cycle_timer.start()
                self._cycle_active = True

    def stop_cycle(self) -> None:
        """Stop the background visual cycle timer."""
        with self._cycle_lock:
            self._queue_timer_revision += 1
            if self._cycle_timer:
                self._cycle_timer.cancel()
                self._cycle_timer = None
            self._cycle_active = False

    def _on_cycle_tick(self, revision: Optional[int] = None) -> None:
        with self._cycle_lock:
            if revision is not None and revision != self._queue_timer_revision:
                return
            if self.pinned or not self.pending_visuals:
                self.stop_cycle()
                return
            if self._display_time_remaining() > 0:
                self._schedule_next_cycle_tick()
                return
            self.advance_cycle()

    def __del__(self) -> None:
        try:
            self.stop_cycle()
        except Exception:
            pass

    def initialize_starting_image(self) -> None:
        """Seed an empty canvas from the theater's configured reference image."""
        th = self.theater
        if not th:
            return
        if self.shown_image_path or self.active_game_page() or self._has_generated_image(th):
            return
        cfg = th.config()
        configured = cfg.get("starting_image", "") if isinstance(cfg, dict) else ""
        if not isinstance(configured, str) or not configured.strip():
            return
        image_path = self._find_starting_reference(th, configured.strip())
        if image_path:
            self.show_image(str(image_path), url_for_path=th.get_url_for_path)
            if self.current_cycle_visual is None:
                self.current_cycle_visual = {
                    "type": "image",
                    "path": str(image_path),
                    "transition": "crossfade",
                    "effect": "gleam3",
                    "prompt": self.shown_image_prompt,
                    "source": "starting_image",
                }

    def _resolve_adventure_cover(self, theater: Optional[Theater] = None) -> Optional[Tuple[Path, str]]:
        """Look up adventure cover image from metadata.json if present."""
        th = theater or self.theater
        th_id = self.theater_id or th.theater_id
        if not th_id or not isinstance(th_id, str):
            return None
        theater_dir = th.directory()
        theater_ref_dir = th.references_dir()
        if not isinstance(theater_dir, (str, Path)):
            return None
        theater_dir = Path(theater_dir)
        if not theater_dir.exists():
            return None
        metadata_file = theater_dir / "metadata.json"
        if not metadata_file.exists():
            return None

        try:
            import json
            meta = json.loads(metadata_file.read_text(encoding="utf-8"))
        except Exception as e:
            logger.warning(f"Failed to read metadata.json for theater {th_id}: {e}")
            return None

        cover_image_setting = meta.get("cover_image")
        cover_file: Path | None = None
        if cover_image_setting and isinstance(cover_image_setting, str):
            clean_cover = cover_image_setting
            for prefix in ("references/", "reference_library/"):
                if clean_cover.startswith(prefix):
                    clean_cover = clean_cover[len(prefix):]

            candidates: list[Path] = []
            if theater_ref_dir and isinstance(theater_ref_dir, (str, Path)):
                ref_path = Path(theater_ref_dir)
                candidates.extend([
                    ref_path / cover_image_setting,
                    ref_path / clean_cover,
                    ref_path / Path(cover_image_setting).name,
                ])
            candidates.extend([
                theater_dir / cover_image_setting,
                theater_dir / clean_cover,
            ])
            for cand in candidates:
                if cand.exists() and cand.is_file():
                    cover_file = cand
                    break

            if not cover_file and theater_ref_dir and isinstance(theater_ref_dir, (str, Path)):
                ref_path = Path(theater_ref_dir)
                if ref_path.exists():
                    match_name = Path(cover_image_setting).name.lower()
                    for f in ref_path.rglob("*"):
                        if f.is_file() and f.name.lower() == match_name:
                            cover_file = f
                            break

        if cover_file:
            title = meta.get("title")
            prompt = extract_image_prompt(str(cover_file)) or (
                f"Adventure Cover: {title}" if title else f"Mounted Reference: {cover_file.stem}"
            )
            return cover_file, prompt
        return None

    def _resolve_reference_fallback(self, theater: Optional[Theater] = None) -> Optional[Tuple[Path, str]]:
        """Fallback to first reference image (prioritizing cover-named images)."""
        th = theater or self.theater
        th_id = self.theater_id or th.theater_id
        if not th_id or not isinstance(th_id, str):
            return None
        theater_ref_dir = th.references_dir()
        if not isinstance(theater_ref_dir, (str, Path)):
            return None
        theater_ref_dir = Path(theater_ref_dir)
        if not theater_ref_dir.exists():
            return None
        ref_images = [f for f in theater_ref_dir.iterdir() if f.is_file() and f.suffix.lower() in (".png", ".jpg", ".jpeg", ".webp")]
        if not ref_images:
            return None
        cover_candidates = [f for f in ref_images if "cover" in f.stem.lower()]
        chosen = cover_candidates[0] if cover_candidates else ref_images[0]
        prompt = extract_image_prompt(str(chosen)) or f"Mounted Reference: {chosen.stem}"
        return chosen, prompt

    def _resolve_prompt_for_file(
        self, file_path: Optional[str], fallback_prompt: str = "", theater: Optional[Theater] = None
    ) -> str:
        """Robustly resolve human-readable prompt metadata for an image file."""
        if fallback_prompt:
            return fallback_prompt
        if not file_path or not os.path.exists(file_path):
            return ""
        # 1. Try embedded PNG tEXt or EXIF prompt
        prompt = extract_image_prompt(file_path)
        if prompt:
            return prompt
        # 2. Try embedded EXIF/PNG title or description fields
        title_meta = extract_image_metadata_title(file_path)
        if title_meta:
            return title_meta
        desc_meta = extract_image_metadata_description(file_path)
        if desc_meta:
            return desc_meta

        # 3. Check if image matches adventure cover
        path_obj = Path(file_path)
        meta = None
        th = theater or self.theater
        meta = None
        td = th.directory()
        if isinstance(td, (str, Path)):
            meta_file = Path(td) / "metadata.json"
            if meta_file.exists():
                try:
                    import json
                    meta = json.loads(meta_file.read_text(encoding="utf-8"))
                except Exception:
                    meta = None
        if meta and meta.get("cover_image"):
            cover_name = Path(meta["cover_image"]).name.lower()
            if path_obj.name.lower() == cover_name:
                title = meta.get("title")
                return f"Adventure Cover: {title}" if title else f"Adventure Cover: {path_obj.stem}"

        # 4. Check for adjacent animation manifests (video.json, layered.json, triframe.json)
        parent_dir = path_obj.parent
        for manifest_name in ("video.json", "layered.json", "triframe.json"):
            candidate = parent_dir / manifest_name
            if candidate.is_file():
                try:
                    import json
                    data = json.loads(candidate.read_text(encoding="utf-8"))
                    anim_prompt = data.get("scene_prompt") or data.get("prompt")
                    if anim_prompt:
                        return str(anim_prompt).strip()
                except Exception:
                    pass

        # 5. Character portraits and scenes are conventionally stored as
        # ``references/<kind>/<Display Name>/1.png``. The image number is an
        # implementation detail, not a useful canvas tooltip.
        if path_obj.parent.parent.name.casefold() in {"characters", "scenes"}:
            display_name = path_obj.parent.name.replace("_", " ").strip()
            if display_name:
                return display_name

        # 6. Fallback based on filename stem
        stem_clean = path_obj.stem.replace("_", " ").replace("-", " ").title()
        if "reference" in str(path_obj).lower() or "ref" in path_obj.stem.lower():
            return f"Reference Visual: {stem_clean}"
        return f"Image: {stem_clean}"

    def _resolve_active_image(self, theater: Optional[Theater] = None) -> Tuple[Optional[str], Optional[str], float, str]:
        """Resolve current displayed image: explicit shown image, newest artifact, adventure cover, or mounted reference.

        Returns:
            Tuple of (image_url, file_path_str, timestamp, prompt_text)
        """
        th = theater or self.theater
        if self.active_game_page():
            return None, None, self.shown_image_time, self.shown_image_prompt

        # 1. Explicit shown image
        if self.shown_image_path:
            prompt = self._resolve_prompt_for_file(
                self.shown_image_path,
                self.shown_image_prompt,
                theater=th,
            )
            self.shown_image_prompt = prompt
            time_val = self.shown_image_time
            if not time_val and os.path.exists(self.shown_image_path):
                try:
                    time_val = os.path.getmtime(self.shown_image_path)
                except Exception:
                    pass
            return self.get_url_for_path(self.shown_image_path, th), self.shown_image_path, time_val, prompt

        # 2. Output directory latest generated image
        out = th.output_dir()
        if isinstance(out, (str, Path)):
            image_folder = str(out)
            if os.path.exists(image_folder):
                files: list[str] = []
                for ext in ("*.png", "*.jpg", "*.jpeg", "*.webp"):
                    files.extend(glob.glob(os.path.join(image_folder, ext)))
                if files:
                    newest = max(files, key=os.path.getmtime)
                    prompt = self._resolve_prompt_for_file(newest, theater=th)
                    return self.get_url_for_path(newest, th), newest, os.path.getmtime(newest), prompt

        # 3. Adventure cover from metadata.json
        cover = self._resolve_adventure_cover(th)
        if cover:
            cover_path, prompt = cover
            prompt = self._resolve_prompt_for_file(str(cover_path), prompt, theater=th)
            return self.get_url_for_path(str(cover_path), th), str(cover_path), 0.0, prompt

        # 4. Mounted reference fallback
        ref = self._resolve_reference_fallback(th)
        if ref:
            ref_path, prompt = ref
            prompt = self._resolve_prompt_for_file(str(ref_path), prompt, theater=th)
            return self.get_url_for_path(str(ref_path), th), str(ref_path), 0.0, prompt

        return None, None, 0.0, ""

    @staticmethod
    def _has_generated_image(theater: Theater) -> bool:
        image_dir = theater.image_artifacts_dir()
        return image_dir.exists() and any(
            path.is_file() and path.suffix.lower() in {".png", ".jpg", ".jpeg", ".webp"}
            for path in image_dir.rglob("*")
        )

    @staticmethod
    def _find_starting_reference(theater: Theater, image_name: str) -> Path | None:
        reference_dir = theater.references_dir()
        if not reference_dir.exists():
            return None
        relative_name = image_name.replace("\\", "/").removeprefix("references/")
        candidate = (reference_dir / relative_name).resolve()
        if reference_dir.resolve() in candidate.parents and candidate.is_file() and candidate.suffix.lower() in {".png", ".jpg", ".jpeg", ".webp", ".gif"}:
            return candidate
        normalized_name = re.sub(r"[^a-zA-Z0-9_-]", "_", image_name).lower()
        for image_path in reference_dir.rglob("*"):
            if not image_path.is_file() or image_path.suffix.lower() not in {".png", ".jpg", ".jpeg", ".webp"}:
                continue
            normalized_stem = re.sub(r"[^a-zA-Z0-9_-]", "_", image_path.stem).lower()
            if image_name.lower() in {image_path.name.lower(), image_path.stem.lower()} or normalized_name == normalized_stem:
                return image_path
        return None

    @synchronized
    def show_image(
        self, file_path: str, *, transition: str = "crossfade", effect: str = "gleam3",
        prompt: str = "", clear_animation: bool = True,
        animation: dict[str, object] | None = None, url_for_path: Callable[[str], str] | None = None,
        new_page: bool = False,
    ) -> bool:
        """Record a visual presentation and return whether the scene changed."""
        transition, effect = transition or "crossfade", effect or "gleam3"
        if file_path and file_path == self.shown_image_path:
            transition = "none"
        changed = new_page or file_path != self.shown_image_path or effect != self.shown_image_effect
        if changed or not self.shown_image_time:
            self.shown_image_time = time.time()
            self._visual_display_started_at = time.monotonic()
        self.shown_image_path, self.shown_image_prompt = file_path, prompt
        self.shown_image_transition, self.shown_image_effect = transition, effect
        if clear_animation:
            self.shown_animation_frames = []
            self.shown_layered_animation = None
            self.shown_video_animation = None
            animation = None
        if changed:
            self.image_revision += 1
        if file_path:
            record: dict[str, JsonValue] = {
                "path": file_path, "url": url_for_path(file_path) if url_for_path else file_path,
                "prompt": prompt, "time": self.shown_image_time,
                "transition": transition, "effect": effect,
            }
            if animation:
                record["animation"] = cast(dict[str, JsonValue], animation)
            last = self.shown_images_history[-1] if self.shown_images_history else None
            if (
                new_page
                or last is None
                or last.get("path") != file_path
                or last.get("effect") != effect
                or last.get("animation") != animation
            ):
                page = AnimationCanvasPage(record) if animation else ImageCanvasPage(record)
                self.shown_images_history.append(page)
                self.shown_images_history = self.shown_images_history[-100:]
            else:
                last.update(record)

        if animation:
            anim_type = str(animation.get("type", "animation"))
            self.current_cycle_visual = {
                "type": anim_type,
                "manifest": animation,
                "id": str(animation.get("id", "")),
                "prompt": prompt,
                "path": file_path,
                "priority": self.PRIORITY_SHOW,
                "source": "show_animation",
            }
        elif file_path:
            self.current_cycle_visual = {
                "type": "image",
                "path": file_path,
                "transition": transition,
                "effect": effect,
                "prompt": prompt,
                "priority": self.PRIORITY_SHOW,
                "source": "show_image",
            }
        self.orator_cursor = len(self.shown_images_history) - 1 if self.shown_images_history else None
        self._history_index = self.orator_cursor
        return changed

    @contextmanager
    def _stage_history_change(self) -> Iterator[None]:
        with self.canvas_lock:
            previous = (
                self.shown_image_path, self.shown_image_prompt, self.shown_image_transition,
                self.shown_image_effect, self.shown_image_time, self._visual_display_started_at,
                self.shown_animation_frames, self.shown_layered_animation, self.shown_video_animation,
                self.image_revision, self.current_cycle_visual, self.orator_cursor, self._history_index,
                self.shown_images_history,
            )
            self.shown_images_history = list(self.shown_images_history)
            try:
                yield
            except BaseException:
                (
                    self.shown_image_path, self.shown_image_prompt, self.shown_image_transition,
                    self.shown_image_effect, self.shown_image_time, self._visual_display_started_at,
                    self.shown_animation_frames, self.shown_layered_animation, self.shown_video_animation,
                    self.image_revision, self.current_cycle_visual, self.orator_cursor, self._history_index,
                    self.shown_images_history,
                ) = previous
                raise

    @contextmanager
    def stage_game_scene(self, path: str, url: str) -> Iterator[CanvasPage]:
        """Stage a fresh image page for a game scene command."""
        with self._stage_history_change():
            if self.pending_visuals:
                raise ValueError("Wait for pending canvas visuals before changing the game scene.")
            self.show_image(path, url_for_path=lambda _: url, new_page=True, effect="none")
            yield self.shown_images_history[-1]

    def current_page(self) -> CanvasPage | None:
        if not self.shown_images_history:
            return None
        return self.shown_images_history[-1 if self.orator_cursor is None else self.orator_cursor]

    def active_game_page(self) -> bool:
        page = self.current_page()
        return page is not None and page.kind == "game"

    def game_page(self, definition_hash: str) -> CanvasPage | None:
        return next((page for page in self.shown_images_history if page.matches_game(definition_hash)), None)

    def _legacy_page_id(self, path: str, index: int) -> str:
        return uuid5(NAMESPACE_URL, f"narratron:{self.theater_id}:canvas:{index}:{path}").hex

    @synchronized
    def ensure_initial_page(self) -> bool:
        """Promote the visible fallback to a page that can own annotations."""
        if self.shown_images_history:
            return False
        url, path, timestamp, prompt = self._resolve_active_image()
        if not url or not path:
            return False
        animation = self._animation_payload(self.theater, prompt)
        if not animation and Path(path).suffix.lower() not in IMAGE_SUFFIXES:
            return False
        record: dict[str, JsonValue] = {
            "page_id": self._legacy_page_id(path, 0),
            "path": path,
            "url": url,
            "prompt": prompt,
            "time": timestamp,
            "transition": self.shown_image_transition,
            "effect": self.shown_image_effect,
        }
        if animation:
            record["animation"] = cast(dict[str, JsonValue], animation)
        self.shown_images_history.append(CanvasPage.from_saved(record))
        self._apply_history_item(0, notify=False)
        self.shown_image_time = timestamp
        return True

    @contextmanager
    def stage_game_page(self, page: CanvasPage) -> Iterator[None]:
        """Open a game page, retaining an existing page and its annotations."""
        with self._stage_history_change():
            index = next((i for i, item in enumerate(self.shown_images_history)
                          if item.id == page.id), None)
            if index is None:
                self.shown_images_history = [*self.shown_images_history, page][-100:]
                index = len(self.shown_images_history) - 1
            self._apply_history_item(index, notify=False)
            yield

    def _apply_history_item(self, target_idx: int, *, notify: bool = True) -> bool:
        with self._cycle_lock:
            if not self.shown_images_history or target_idx < 0 or target_idx >= len(self.shown_images_history):
                return False
            target = self.shown_images_history[target_idx]
            self.orator_cursor = target_idx
            self._history_index = target_idx
            self.shown_image_path = target.path
            self.shown_image_prompt = str(target.get("prompt") or "")
            self.shown_image_transition = str(target.get("transition") or "crossfade")
            self.shown_image_effect = str(target.get("effect") or "gleam3")
            self.shown_image_time = time.time()
            self._visual_display_started_at = time.monotonic()
            self.image_revision += 1

            self.shown_animation_frames = []
            self.shown_layered_animation = None
            self.shown_video_animation = None
            self.current_cycle_visual = target.restore(self)

        if not notify:
            return True
        if self.on_visual_changed_fn:
            self.on_visual_changed_fn(True)
        elif self.notify_changed_fn:
            self.notify_changed_fn("latest")

        if self.on_show_image and target.kind == "image" and self.shown_image_path:
            self.on_show_image(
                str(self.shown_image_path),
                transition=self.shown_image_transition,
                effect=self.shown_image_effect,
            )
        return True

    def previous_image(self) -> bool:
        """Revert visual presentation to the previous image/animation in history."""
        with self._cycle_lock:
            curr_idx = len(self.shown_images_history) - 1 if self.orator_cursor is None else self.orator_cursor
            if curr_idx <= 0 or not self.shown_images_history:
                return False
            return self._apply_history_item(curr_idx - 1)

    def select_history_image(self, index: int) -> bool:
        """Present a bookmarked history entry using the normal media restoration path."""
        return self._apply_history_item(index)

    @synchronized
    def select_history_page(self, page_id: str) -> bool:
        for index, page in enumerate(self.shown_images_history):
            if page.id == page_id:
                return self._apply_history_item(index)
        return False

    def next_image(self) -> bool:
        """Advance visual presentation to the next image/animation in history towards head."""
        with self._cycle_lock:
            if not self.shown_images_history:
                return False
            curr_idx = len(self.shown_images_history) - 1 if self.orator_cursor is None else self.orator_cursor
            if curr_idx >= len(self.shown_images_history) - 1:
                return False
            return self._apply_history_item(curr_idx + 1)

    def show_triframe(self, frame_paths: list[str], *, prompt: str = "",
                       url_for_path: Callable[[str], str] | None = None) -> bool:
        if len(frame_paths) != 3 or any(not path for path in frame_paths):
            raise ValueError("A tri-frame animation requires exactly three image paths.")
        self.shown_animation_frames = list(frame_paths)
        self.shown_layered_animation = self.shown_video_animation = None
        animation = {"type": "triframe", "frames": [url_for_path(path) if url_for_path else path for path in frame_paths],
                     "frame_paths": list(frame_paths), "frame_duration_ms": 1400,
                     "crossfade_duration_ms": 500, "scene_prompt": prompt}
        return self.show_image(frame_paths[0], transition="crossfade", effect="none", prompt=prompt,
                               clear_animation=False, animation=animation, url_for_path=url_for_path)

    def show_layered_animation(self, manifest: dict[str, object], *,
                               url_for_path: Callable[[str], str] | None = None) -> bool:
        layers = manifest.get("layers") if isinstance(manifest, dict) else None
        if not isinstance(layers, list) or len(layers) < 2:
            raise ValueError("A layered animation requires at least two layers.")
        base_path = str(manifest.get("base_image") or layers[0].get("path") or "")
        if not base_path:
            raise ValueError("A layered animation requires a base image path.")
        prompt = str(manifest.get("scene_prompt") or manifest.get("prompt") or "")
        self.shown_animation_frames = []
        self.shown_video_animation = None
        self.shown_layered_animation = {"id": manifest.get("id"), "scene_prompt": prompt, "layers": [
            {"name": item.get("name", f"layer_{index + 1}"), "description": item.get("description", ""),
             "effect": item.get("effect", "none"), "order": item.get("order", index),
             "url": url_for_path(str(item["path"])) if url_for_path else str(item["path"])}
            for index, item in enumerate(layers) if isinstance(item, dict) and item.get("path")
        ]}
        return self.show_image(base_path, transition="crossfade", effect="none", prompt=prompt,
                               clear_animation=False, animation={"type": "layered", **self.shown_layered_animation},
                               url_for_path=url_for_path)

    def show_video_animation(self, manifest: dict[str, object], *,
                             url_for_path: Callable[[str], str] | None = None) -> bool:
        video_path = str(manifest.get("video_path") or manifest.get("path") or "")
        video_url = manifest.get("video_url") or (url_for_path(video_path) if video_path and url_for_path else video_path)
        if not video_url:
            raise ValueError("A video animation requires a video URL or valid video path.")
        poster_path = str(manifest.get("poster_image") or "")
        prompt = str(manifest.get("scene_prompt") or manifest.get("prompt") or "")
        local_url = url_for_path(video_path) if video_path and url_for_path else video_path
        self.shown_animation_frames = []
        self.shown_layered_animation = None
        self.shown_video_animation = {"id": manifest.get("id"), "scene_prompt": prompt, "video_url": video_url,
            "local_video_url": local_url, "fallback_url": local_url,
            "poster_url": url_for_path(poster_path) if poster_path and url_for_path else poster_path or None,
            "video_duration_seconds": manifest.get("video_duration_seconds", manifest.get("duration_seconds", manifest.get("duration", 5))),
            "loop": manifest.get("loop", True), "muted": manifest.get("muted", True)}
        display_target = poster_path or video_path or str(video_url)
        return self.show_image(display_target, transition="crossfade", effect="none", prompt=prompt,
                               clear_animation=False, animation={"type": "video", **self.shown_video_animation},
                               url_for_path=url_for_path)

    def load(self, data: dict[str, object]) -> None:
        self.pinned = bool(data.get("pinned", False))
        for name in ("current_image_basename", "shown_image_path", "shown_image_prompt", "shown_image_transition", "shown_image_effect"):
            value = data.get(name)
            if isinstance(value, str):
                setattr(self, name, value)
        if isinstance(data.get("shown_image_time"), (int, float)):
            self.shown_image_time = float(data["shown_image_time"])
        elif isinstance(data.get("time"), (int, float)):
            self.shown_image_time = float(data["time"])
        history = data.get("shown_images_history")
        self.shown_images_history = []
        if type(history) is list:
            for index, item in enumerate(history):
                if type(item) is str:
                    item = {"path": item, "url": self.get_url_for_path(item)}
                if type(item) is dict:
                    record = dict(item)
                    if not record.get("page_id"):
                        record["page_id"] = self._legacy_page_id(str(record.get("path") or ""), index)
                    self.shown_images_history.append(CanvasPage.from_saved(record))
        frames = data.get("shown_animation_frames", [])
        self.shown_animation_frames = [frame for frame in frames if isinstance(frame, str)] if isinstance(frames, list) else []
        self.shown_layered_animation = data.get("shown_layered_animation") if isinstance(data.get("shown_layered_animation"), dict) else None
        self.shown_video_animation = data.get("shown_video_animation") if isinstance(data.get("shown_video_animation"), dict) else None
        if self.shown_image_path and self.current_cycle_visual is None:
            self.current_cycle_visual = {
                "type": "image",
                "path": self.shown_image_path,
                "transition": self.shown_image_transition,
                "effect": self.shown_image_effect,
                "prompt": self.shown_image_prompt,
                "source": "loaded_state",
            }
        cursor_val = data.get("orator_cursor")
        if cursor_val is not None:
            self.orator_cursor = int(cursor_val)
            self._history_index = self.orator_cursor
        elif self.shown_images_history:
            self.orator_cursor = len(self.shown_images_history) - 1
            self._history_index = self.orator_cursor
        else:
            self.orator_cursor = None
            self._history_index = None

        if self.orator_cursor is not None and self.shown_images_history:
            self.orator_cursor = max(0, min(self.orator_cursor, len(self.shown_images_history) - 1))
            self._history_index = self.orator_cursor

    def serialize(self) -> dict[str, object]:
        return {"current_image_basename": self.current_image_basename, "shown_image_path": self.shown_image_path,
                "shown_image_prompt": self.shown_image_prompt,
                "shown_images_history": [dict(page) for page in self.shown_images_history],
                "shown_image_transition": self.shown_image_transition, "shown_image_effect": self.shown_image_effect,
                "shown_animation_frames": list(self.shown_animation_frames), "shown_layered_animation": self.shown_layered_animation,
                "shown_video_animation": self.shown_video_animation, "pinned": self.pinned,
                "orator_cursor": self.orator_cursor}

    def preview_image_url(self) -> str | None:
        """Resolve the canvas still image without serializing its full history."""
        image_url, _, _, _ = self._resolve_active_image()
        return image_url

    def _animation_payload(self, theater: Theater, prompt: str) -> dict[str, object] | None:
        if self.shown_animation_frames:
            return {
                "type": "triframe",
                "frame_paths": list(self.shown_animation_frames),
                "frames": [
                    self.get_url_for_path(path, theater)
                    for path in self.shown_animation_frames
                ],
                "frame_duration_ms": 1400,
                "crossfade_duration_ms": 500,
                "scene_prompt": self.shown_image_prompt or prompt,
            }
        if self.shown_layered_animation:
            return {"type": "layered", **self.shown_layered_animation}
        if self.shown_video_animation:
            return {"type": "video", **self.shown_video_animation}
        return None

    def payload(self) -> dict[str, object]:
        th = self.theater
        image_url, selected_file, selected_time, prompt_text = self._resolve_active_image(th)

        if selected_file:
            self.current_image_basename = os.path.basename(selected_file)
            self.shown_image_prompt = prompt_text

        transition = self.shown_image_transition or "crossfade"
        effect = self.shown_image_effect or "gleam3"

        formatted_history: list[dict[str, object]] = []
        for page in self.shown_images_history:
            presentation = page.presentation(self.get_url_for_path)
            if page.path:
                prompt = str(presentation.get("prompt") or "")
                presentation["prompt"] = self._resolve_prompt_for_file(page.path, prompt, theater=th)
            formatted_history.append(dict(presentation))

        anim_info = self._animation_payload(th, prompt_text)

        if selected_file and not formatted_history:
            item: dict[str, object] = {
                "kind": "animation" if anim_info else "image",
                "path": selected_file,
                "url": image_url if image_url is not None else selected_file,
                "prompt": prompt_text,
                "time": selected_time,
                "transition": transition,
                "effect": effect,
            }
            if anim_info:
                item["animation"] = anim_info
            formatted_history.append(item)

        cursor_index = (
            len(formatted_history) - 1
            if self.orator_cursor is None
            else self.orator_cursor
        )
        if formatted_history:
            cursor_index = max(0, min(cursor_index, len(formatted_history) - 1))
        else:
            cursor_index = 0

        result: dict[str, object] = {
            "latest": image_url,
            "time": selected_time,
            "prompt": prompt_text,
            "transition": transition,
            "effect": effect,
            "history": formatted_history,
            "pinned": self.pinned,
            "orator_cursor": cursor_index,
        }
        if anim_info:
            result["animation"] = anim_info
        return result
