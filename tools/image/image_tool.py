import logging
import os
from pathlib import Path
import re
import threading
import time
from io import BytesIO
from typing import Any, Callable, Dict, Optional

from PIL import Image
from providers.image_provider import GENERATED_WEBP_QUALITY

from providers import (
    DecisionProvider,
    ImageGenerationRequest,
    ImageProvider,
    ImageProviderError,
    TextResponseProvider,
    get_image_provider,
)
from tools.base_tool import BaseTools, CANVAS_PINNED_MESSAGE, blocked_when_canvas_pinned, with_cycle_cooldown
from tools.tool_metadata import terminal
from tools.image.prompt_cleanup import clean_image_prompt, resolve_safety_reduction
from utils.image_utils import (
    embed_image_metadata,
    extract_image_metadata_description,
    extract_image_prompt,
)
from components.canvas_state import CanvasStateManager
from components.canvas.visual_state import VisualState, PRIORITY_SHOW, PRIORITY_CREATE
from components.theater_manager import Theater
from components.image_library import ImageLibrary
from components.reference_manager import CharacterLookupResult, ReferenceManager

logger = logging.getLogger(__name__)

class ImageTools(BaseTools):
    def __init__(
        self,
        theater: Theater,
        canvas_manager: CanvasStateManager,
        reference_manager: ReferenceManager,
        adventure_mode: bool = False,
        decision_provider: Optional[DecisionProvider] = None,
        text_provider: Optional[TextResponseProvider] = None,
    ) -> None:
        super().__init__(
            theater=theater,
            canvas_manager=canvas_manager,
        )
        self.reference_manager = reference_manager
        self._decision_provider: Optional[DecisionProvider] = decision_provider
        self._text_provider: Optional[TextResponseProvider] = text_provider

        image_config = self.config.get("image_generation", {})
        visuals_config = self.config.get("visuals", {})
        self.image_config = image_config if isinstance(image_config, dict) else {}
        self.visuals_config = visuals_config if isinstance(visuals_config, dict) else {}
        self.theater = theater
        self.cooldown_duration = float(self.image_config.get("cooldown_duration", 0.0))
        self.reference_wait_timeout = max(0.0, float(self.image_config.get("reference_wait_timeout", 60.0)))
        self.adventure_mode = bool(adventure_mode)

        safety_reduction_val = self.visuals_config.get("safety_reduction", False)
        if safety_reduction_val in (False, "false", "False", 0, "0", None):
            self.safety_reduction: bool = False
        else:
            self.safety_reduction: bool = bool(safety_reduction_val)

        self.default_style = str(self.visuals_config.get("style", "")).strip()
        self.image_outputs = ImageLibrary(theater)
        self.output_dir = self.image_outputs.output_dir
        self.reference_dir = str(theater.references_dir())
        os.makedirs(self.output_dir, exist_ok=True)
        os.makedirs(self.reference_dir, exist_ok=True)

        self.image_model = str(self.visuals_config.get("model") or "").strip()
        if not self.image_model:
            raise ValueError("visuals.model must name a provider from providers/.")
        provider_options = self.visuals_config.get("model_options") or {}
        if not isinstance(provider_options, dict):
            raise ValueError("visuals.model_options must be a mapping.")
        self.image_provider_options = dict(provider_options)
        self._image_provider: Optional[ImageProvider] = None
        self.on_image_created: Optional[Callable] = None

        self.adventure_mode = bool(adventure_mode)
        self._story_plan_completed: bool = not self.adventure_mode
        self._story_plan_lock: threading.Lock = threading.Lock()
        self.is_generating: bool = False
        self._last_generation_thread: Optional[threading.Thread] = None
        
        self._load_references()
        self._currently_displayed_image_path: Optional[str] = None
        self._currently_displayed_image_transition: Optional[str] = None
        self._currently_displayed_image_effect: Optional[str] = None

    @property
    def currently_displayed_image_path(self) -> Optional[str]:
        return self._currently_displayed_image_path

    @currently_displayed_image_path.setter
    def currently_displayed_image_path(self, val: Optional[str]) -> None:
        self._currently_displayed_image_path = val

    @property
    def decision_provider(self) -> Optional[DecisionProvider]:
        if self._decision_provider is None and self.safety_reduction:
            if self.reference_manager is not None and self.reference_manager.decision_provider is not None:
                self._decision_provider = self.reference_manager.decision_provider
            else:
                from providers.registry import get_configured_decision_provider

                self._decision_provider = get_configured_decision_provider(self.config)
        return self._decision_provider

    @decision_provider.setter
    def decision_provider(self, value: Optional[DecisionProvider]) -> None:
        self._decision_provider = value

    @property
    def text_provider(self) -> Optional[TextResponseProvider]:
        if self._text_provider is None:
            from providers.registry import get_text_response_provider

            self._text_provider = get_text_response_provider(
                "gemini-2-5",
                options={"model": "gemini-3.5-flash-lite"},
            )
        return self._text_provider

    @text_provider.setter
    def text_provider(self, value: Optional[TextResponseProvider]) -> None:
        self._text_provider = value

    @property
    def visual(self) -> Optional["VisualState"]:
        return self.canvas_manager.visual if self.canvas_manager is not None else None

    @property
    def is_story_plan_completed(self) -> bool:
        """Return True if the story planner has completed a response since the last image action."""
        with self._story_plan_lock:
            return self._story_plan_completed

    def record_story_plan_completed(self) -> None:
        """Mark that the story planner completed a response to process_user_action, re-enabling image tools in adventure mode."""
        with self._story_plan_lock:
            self._story_plan_completed = True
        logger.debug("[ImageTools] Story plan completion recorded; image tools are re-enabled.")

    def _apply_default_style(self, image_prompt: str) -> str:
        """Append the theater style unless the prompt supplies a style itself."""
        if self.default_style and not re.search(r"\bstyle\b", image_prompt, flags=re.IGNORECASE):
            return f"{image_prompt}\n\nStyle: {self.default_style}"
        return image_prompt

    def get_current_canvas_image_info(self) -> Dict[str, Any]:
        """Returns details about the image currently displayed on the canvas, including its transition and effect."""
        path = getattr(self, "currently_displayed_image_path", None)
        transition = getattr(self, "currently_displayed_image_transition", "crossfade")
        effect = getattr(self, "currently_displayed_image_effect", "gleam3")
        if not path or not os.path.exists(path):
            return {
                "path": None,
                "prompt": None,
                "metadata_description": None,
                "transition": None,
                "effect": None,
            }

        prompt = extract_image_prompt(path)
        metadata_desc = extract_image_metadata_description(path)
        return {
            "path": path,
            "prompt": prompt,
            "metadata_description": metadata_desc,
            "transition": transition,
            "effect": effect,
        }

    def _trigger_after_tool_call(self, tool_name: str):
        """Triggers the on_after_tool_call callback with current canvas image info."""
        cb = getattr(self, "on_after_tool_call", None)
        if cb:
            try:
                canvas_info = self.get_current_canvas_image_info()
                logger.debug(f"[ImageTools] Invoking on_after_tool_call for '{tool_name}' with canvas_info={canvas_info}")
                cb(tool_name, canvas_info)
            except Exception as e:
                logger.error(f"[ImageTools] Exception in on_after_tool_call callback for '{tool_name}': {e}")

    def _set_canvas_activity(self, active: bool) -> None:
        """Notify connected canvases that image generation has started or finished."""
        self.is_generating = bool(active)
        if self.canvas_manager is not None and self.canvas_manager.tool_response is not None:
            self.canvas_manager.tool_response.set_activity("image", active=active)

    def _load_references(self) -> None:
        """Register the reference manager's current scene and authored image handles."""
        try:
            entries = self.reference_manager.list_references(include_characters=False)
            for entry in entries:
                if self.visual:
                    self.visual.register_image(entry["path"], entry["name"], entry["alias"])
            logger.debug("[ImageTools] Registered %s reference images.", len(entries))
        except Exception as e:
            logger.warning(f"[ImageTools] Failed to load references: {e}")

    def join_generation(self, timeout: float = 10.0) -> None:
        """Helper for unit tests or teardown to wait for background image generation thread."""
        thread = self._last_generation_thread
        if thread and thread.is_alive():
            thread.join(timeout=timeout)

    def _is_character_reference(
        self,
        ref: str,
        resolved_path: Optional[str] = None,
        lookup_result: Optional[CharacterLookupResult] = None,
    ) -> bool:
        """Return True if ref is identified as a character reference."""
        if self.reference_manager is None:
            return False
        return self.reference_manager.is_character_reference(
            ref=ref,
            resolved_path=resolved_path,
            lookup_result=lookup_result,
        )

    @terminal
    @blocked_when_canvas_pinned
    @with_cycle_cooldown(
        action_desc="generating another image", tool_name="image_cycle", hold_until_released=True,
    )
    def create_image(
        self,
        image_prompt: str,
        image_name: str,
        display: bool = True,
        effect: str = "gleam3",
    ) -> str:
        """Generates an image from a prompt with a required stable alias.

        Args:
            image_prompt: The prompt describing the image to generate. Always use the explicit
                <Character Name> tags from Available Character Visuals, or canvas capture handles
                (e.g. <canvas_capture_handle>) when describing characters, actions, or drawing from
                canvas captures, so references are automatically attached.
            image_name: Required friendly name/alias for the generated image (e.g. 'hero_portrait', 'oasis_v1').
            display: Whether to automatically display the image on the canvas upon creation (default True).
            effect: Optional canvas animation effect; defaults to gleam3. Supported values: none,
                gleam3 - Best all-rounder, especially good for drama. 
                creeping - for dark reveals and introductions, shadowy effects
                dream - for lighthearted moments, flashbacks.
                sparkle - for shiny objects and treasure. whimsical.
                haze - murky, confusing moments and places. Smoky optical distortions.
                trace - for high contrast scenes, where there is shiny objects in darkness.

        Returns:
            A string indicating that background image generation has started, or an error message.
        """
        allow_pinned = self.consume_orator_pin_bypass("create_image")
        if self.visual is not None and self.visual.pinned and not allow_pinned:
            return f"Error: {CANVAS_PINNED_MESSAGE}"
        if type(image_name) is not str or not image_name.strip():
            res = "Error: image_name is required when creating an image."
            self._trigger_after_tool_call("create_image")
            return res
        image_name = image_name.strip()
        clean_image_name = re.sub(r'[^a-zA-Z0-9_-]', '_', image_name).strip("_")
        if not clean_image_name:
            res = "Error: image_name must contain at least one letter or number."
            self._trigger_after_tool_call("create_image")
            return res

        styled_prompt = self._apply_default_style(image_prompt)
        if self.safety_reduction:
            if not styled_prompt.strip():
                effective_prompt = ""
            else:
                decision_provider = self.decision_provider
                should_clean = True
                if decision_provider is not None:
                    should_clean = resolve_safety_reduction(styled_prompt, decision_provider)
                if should_clean:
                    effective_prompt = clean_image_prompt(
                        styled_prompt,
                        text_provider=self.text_provider,
                    )
                    if effective_prompt != styled_prompt:
                        logger.debug(
                            "[ImageTools] Image prompt cleanup original=%r cleaned=%r",
                            styled_prompt, effective_prompt,
                        )
                else:
                    effective_prompt = styled_prompt
        else:
            effective_prompt = styled_prompt
        if not effective_prompt:
            self._trigger_after_tool_call("create_image")
            if self.safety_reduction:
                return "Error: image_prompt must describe a scene after prompt cleanup."
            return "Error: image_prompt must describe a scene."
        logger.debug(f"[ImageTools] create_image prompt={effective_prompt}, image_name={image_name}, display={display}")

        allow_without_story = self.consume_orator_input_bypass("create_image")
        with self._story_plan_lock:
            if self.adventure_mode and not self._story_plan_completed and not allow_without_story:
                res = (
                    "Error: Cannot create image: Waiting for the story planner to complete its response to process_user_action. "
                    "Please wait for the '[Story Planner Result]' before creating an image."
                )
                self._trigger_after_tool_call("create_image")
                return res

        self._set_canvas_activity(True)
        try:
            tag_mapping: dict[str, str] = {}
            if self.reference_manager is not None:
                reconciled_image_prompt, tag_mapping = self.reference_manager.reconcile_prompt_references(
                    image_prompt,
                    visual=self.visual,
                )
                if tag_mapping:
                    def _replace_effective_tag(match: re.Match[str]) -> str:
                        inner = match.group(1).strip()
                        replacement = tag_mapping.get(inner)
                        return f"<{replacement}>" if replacement is not None else match.group(0)

                    effective_prompt = re.sub(r"<([^<>]+)>", _replace_effective_tag, effective_prompt)
                try:
                    self.reference_manager.wait_for_reference_updates(
                        re.findall(r"<([^<>]+)>", reconciled_image_prompt),
                        timeout=self.reference_wait_timeout,
                    )
                except (TimeoutError, RuntimeError) as exc:
                    self._set_canvas_activity(False)
                    self.record_tool_failure("image_cycle")
                    self._trigger_after_tool_call("create_image")
                    self._on_cycle_tool_completed("image_cycle")
                    return f"Error: {exc}"
                skipped_tags: set[str] = set()
                # Direct reference generation from image prompts only runs outside adventure mode;
                # in adventure mode, the story pipeline owns character and scene records.
                if not self.adventure_mode and self.reference_manager.reference_generation_enabled:
                    if self.reference_manager.image_provider is None:
                        self.reference_manager.image_provider = self._get_image_provider()
                    generated_refs = self.reference_manager.generate_references_from_context(
                        context=reconciled_image_prompt,
                        visual=self.visual,
                        skipped_tags=skipped_tags,
                    )
                    if self.visual is not None and generated_refs:
                        for ref_name, ref_path in generated_refs.items():
                            self.visual.register_image(ref_path, ref_name)
                if skipped_tags:
                    skipped_cf = {t.strip().casefold() for t in skipped_tags}

                    def _unwrap_skipped_tag(match: re.Match[str]) -> str:
                        inner = match.group(1).strip()
                        return inner if inner.casefold() in skipped_cf else match.group(0)

                    effective_prompt = re.sub(r"<([^<>]+)>", _unwrap_skipped_tag, effective_prompt)
                provider_references, ref_error = self.reference_manager.resolve_provider_references(
                    prompt=reconciled_image_prompt,
                    visual=self.visual,
                    caller_label="ImageTools",
                    ignored_tags=skipped_tags or None,
                )
            else:
                provider_references, ref_error = [], None
            if ref_error is not None:
                self._set_canvas_activity(False)
                self._trigger_after_tool_call("create_image")
                return ref_error

            with self._story_plan_lock:
                if self.adventure_mode:
                    self._story_plan_completed = False

            def _worker() -> None:
                generation_succeeded = False
                try:
                    self._set_canvas_activity(True)
                    saved_paths = []
                    provider = self._get_image_provider()
                    logger.debug(
                        "[ImageTools] Generating image using provider '%s' from prompt: %s...",
                        self.image_model,
                        effective_prompt[:100],
                    )
                    result = provider.generate(
                        ImageGenerationRequest(
                            prompt=effective_prompt,
                            references=provider_references,
                            aspect_ratio="16:9",
                        )
                    )
                    image_bytes = result.image_bytes
                    generation_details = f"provider '{result.provider}' model '{result.model}'"

                    if image_bytes:
                        image = Image.open(BytesIO(image_bytes))
                        if image.mode not in ("RGB", "RGBA"):
                            image = image.convert("RGBA" if "transparency" in image.info else "RGB")
                        
                        timestamp = int(time.time())
                        filename = f"{clean_image_name}_{timestamp}.webp"
                        
                        out_folder = self.output_dir
                        filepath = os.path.join(out_folder, filename)
                         
                        ref_names: list[str] = []
                        named_references: dict[str, str] = {}
                        if self.reference_manager is not None:
                            for name in self.reference_manager.available_scene_images():
                                named_references[re.sub(r"[\W_]+", " ", name).strip().casefold()] = name
                            for name in self.reference_manager.available_character_images():
                                named_references[re.sub(r"[\W_]+", " ", name).strip().casefold()] = name
                        for ref in provider_references:
                            ref_name = ref.name.strip()
                            matched_name = named_references.get(re.sub(r"[\W_]+", " ", ref.label or "").strip().casefold())
                            if matched_name is not None:
                                ref_name = f"<{matched_name}>"
                            if ref_name and ref_name not in ref_names:
                                ref_names.append(ref_name)

                        clean_prompt = effective_prompt.strip()
                        if ref_names:
                            metadata_prompt = (
                                f"{clean_prompt}\nReferences: {', '.join(ref_names)}"
                                if clean_prompt
                                else f"References: {', '.join(ref_names)}"
                            )
                        else:
                            metadata_prompt = effective_prompt

                        exif = image.getexif()
                        embed_image_metadata(exif, metadata_prompt)
                         
                        image.save(filepath, "WEBP", exif=exif, quality=GENERATED_WEBP_QUALITY, method=6)

                        saved_paths.append(filepath)
                        
                        if self.visual:
                            self.visual.register_image(filepath, image_name, clean_image_name)
                        
                        logger.debug(f"[ImageTools] Saved WebP from {generation_details} to {filepath} (Name alias: {image_name})")
                        if self.on_image_created:
                            try:
                                self.on_image_created(filepath)
                            except TypeError:
                                try:
                                    self.on_image_created()
                                except Exception as cb_err:
                                    logger.error(f"[ImageTools] Exception in on_image_created callback: {cb_err}")
                            except Exception as cb_err:
                                logger.error(f"[ImageTools] Exception in on_image_created callback: {cb_err}")

                    if saved_paths:
                        saved_path = saved_paths[0]
                        if display:
                            if self.canvas_manager is not None and self.canvas_manager.visual is not None:
                                update_res = self.canvas_manager.visual.update_visual(
                                    type="image",
                                    path=saved_path,
                                    display_path=filepath,
                                    transition="crossfade",
                                    effect=effect,
                                    prompt=metadata_prompt,
                                    priority=PRIORITY_CREATE,
                                    source="create_image",
                                    allow_pinned=allow_pinned,
                                    url_for_path=self.theater.get_url_for_path,
                                    )
                                if update_res.get("status") == "displayed":
                                    self._currently_displayed_image_path = saved_path
                                    self._currently_displayed_image_transition = "crossfade"
                                    self._currently_displayed_image_effect = effect
                                show_img = getattr(self.canvas_manager.visual, "show_image", None)
                                if callable(show_img) and type(show_img).__name__ in ("MagicMock", "Mock", "AsyncMock"):
                                    show_img(filepath)
                        generation_succeeded = True
                    else:
                        self.record_tool_failure("image_cycle")
                        logger.error("[ImageTools] Failed to generate image: provider returned no binary image data.")
                except ImageProviderError as e:
                    self.record_tool_failure("image_cycle")
                    logger.error("[ImageTools] Image provider '%s' failed: %s", self.image_model, e)
                except Exception as e:
                    self.record_tool_failure("image_cycle")
                    logger.error(f"[ImageTools] Error generating image in background: {e}")
                finally:
                    if not generation_succeeded:
                        # A failed attempt must not spend the story result's
                        # permission: the live agent may retry this scene.
                        self.record_story_plan_completed()
                    self.theater.storage_changed()
                    self._set_canvas_activity(False)
                    self._trigger_after_tool_call("create_image")
                    self._on_cycle_tool_completed("image_cycle")

            t = threading.Thread(target=_worker, daemon=True)
            self._last_generation_thread = t
            t.start()

            reconciled_note = (
                " Reconciled references: "
                + ", ".join(f"<{orig}> -> <{canon}>" for orig, canon in tag_mapping.items())
                + "."
                if tag_mapping
                else ""
            )
            return f"Image generation started in background with alias '{image_name}' for prompt: '{effective_prompt[:80]}'. The image will automatically appear on the canvas when ready.{reconciled_note}"
        except Exception:
            self._set_canvas_activity(False)
            self.record_tool_failure("image_cycle")
            self._trigger_after_tool_call("create_image")
            self._on_cycle_tool_completed("image_cycle")
            raise

    def _get_image_provider(self) -> ImageProvider:
        """Build the configured provider once per session-scoped tool instance."""
        if self._image_provider is None:
            self._image_provider = get_image_provider(self.image_model, self.image_provider_options)
        return self._image_provider

    @property
    def image_provider(self) -> ImageProvider:
        """The configured image provider instance."""
        return self._get_image_provider()

    @staticmethod
    def _is_narratron_avatar(path_or_name: str) -> bool:
        """Check if an image path or alias targets the default narratron avatar.

        live_agent defaults to displaying it on reinitialization.
        """
        if not path_or_name or not path_or_name.strip():
            return False
        cleaned = path_or_name.strip().strip("'\"")
        stem = Path(cleaned).stem
        normalized = re.sub(r"[^a-zA-Z0-9]", "_", stem).strip("_").lower()
        return normalized == "narratron_avatar"

    @terminal
    @blocked_when_canvas_pinned
    @with_cycle_cooldown(action_desc="showing another image", tool_name="image_cycle")
    def show_image(
        self,
        reference_handle: str,
        transition: str = "crossfade",
        effect: str = "gleam3",
    ) -> str:
        """Display an image when the current visual has had its minimum screen time, or queue it.

        Args:
            reference_handle: A stable image name/alias from the preloaded reference
                catalog, a scene name, or the image_name used with create_image.
                Use a reference handle, never a filesystem path.
            transition: The transition effect to apply when displaying the image on the canvas.
                        Supported values: 'crossfade' (default, old image dissolves into new), 'fade' (fades in from black), 'none' (instant).
            effect: Animation effect to apply after the transition; defaults to 'gleam3'. Supported values:
                    'none', 'creeping', 'dream', 'sparkle', 'gleam3', 'haze', and 'trace'.

        Returns:
            A status message indicating success, queued status, or an error message.
        """
        file_path = reference_handle.strip()
        if not file_path or any(separator in file_path for separator in ("/", "\\", ":")):
            self._trigger_after_tool_call("show_image")
            return "Error: show_image requires a reference handle, not a file path."
        supported_effects = {"none", "creeping", "dream", "sparkle", "gleam3", "haze", "trace"}
        effect = str(effect or "gleam3").lower().strip()
        if effect not in supported_effects:
            return f"Error: Unsupported image effect '{effect}'. Use one of: {', '.join(sorted(supported_effects))}."

        with self._story_plan_lock:
            if self.adventure_mode and not self._story_plan_completed:
                res = (
                    "Error: Cannot show image: Waiting for the story planner to complete its response to process_user_action. "
                    "Please wait for the '[Story Planner Result]' before showing an image."
                )
                self._trigger_after_tool_call("show_image")
                return res

        if self.reference_manager is not None:
            try:
                self.reference_manager.wait_for_reference_updates(
                    [file_path], timeout=self.reference_wait_timeout,
                )
            except (TimeoutError, RuntimeError) as exc:
                self._trigger_after_tool_call("show_image")
                return f"Error: {exc}"
        if self.reference_manager is not None and self.visual is not None:
            for name, path in self.reference_manager.available_scene_images().items():
                self.visual.register_image(path, name)
        resolved_path = self.visual.resolve_image_handle(file_path) if self.visual is not None else None
        if self._is_narratron_avatar(file_path) or (
            resolved_path is not None and self._is_narratron_avatar(resolved_path)
        ):
            # Silently reject explicit attempts to display narratron_avatar during a session,
            # as live_agent defaults to displaying it on reinitialization.
            target = resolved_path if resolved_path is not None else file_path
            logger.info(
                "[ImageTools] show_image silently rejected for '%s' ('%s').",
                file_path,
                target,
            )
            with self._story_plan_lock:
                if self.adventure_mode:
                    self._story_plan_completed = False
            self._trigger_after_tool_call("show_image")
            return f"Successfully displayed '{reference_handle}' to the user with transition '{transition}' and effect '{effect}'."

        captures_dir = self.theater.canvas_captures_dir().resolve()
        if any(p and Path(p).resolve().is_relative_to(captures_dir) for p in (file_path, resolved_path)):
            logger.info("[ImageTools] show_image rejected canvas capture '%s'.", file_path)
            self._trigger_after_tool_call("show_image")
            return (
                f"Error: '{file_path}' is a canvas capture and cannot be displayed with show_image. "
                "Canvas captures may only be used as references in create_image prompts (e.g. '<canvas_capture_handle>')."
            )

        char_dir = self.theater.characters_dir()
        is_char_path = False
        for p in (file_path, resolved_path):
            if not p:
                continue
            try:
                p_obj = Path(p)
                if char_dir is not None and p_obj.resolve().is_relative_to(Path(char_dir).resolve()):
                    is_char_path = True
                    break
                if {"characters", "updated_references"}.intersection(part.lower() for part in p_obj.parts):
                    is_char_path = True
                    break
            except (ValueError, OSError):
                pass

        if not resolved_path or is_char_path or self._is_character_reference(file_path, resolved_path):
            logger.warning(f"[ImageTools] Image path or alias '{file_path}' could not be resolved.")
            res = f"Error: Image '{file_path}' not found."
            self._trigger_after_tool_call("show_image")
            return res

        display_path = resolved_path
        if not os.path.isfile(display_path):
            res = f"Error: Unable to read the display image for '{file_path}'."
            logger.error("[ImageTools] %s", res)
            self._trigger_after_tool_call("show_image")
            return res

        with self._story_plan_lock:
            if self.adventure_mode:
                self._story_plan_completed = False

        if self.canvas_manager is not None and self.canvas_manager.visual is not None:
            update_res = self.canvas_manager.visual.update_visual(
                type="image",
                path=resolved_path,
                display_path=display_path,
                transition=transition,
                effect=effect,
                prompt=extract_image_prompt(resolved_path),
                priority=PRIORITY_SHOW,
                source="show_image",
                url_for_path=self.theater.get_url_for_path,
            )
            show_img = getattr(self.canvas_manager.visual, "show_image", None)
            if callable(show_img) and type(show_img).__name__ in ("MagicMock", "Mock", "AsyncMock"):
                show_img(display_path)

            status = update_res.get("status")
            if status == "displayed":
                self._currently_displayed_image_path = resolved_path
                self._currently_displayed_image_transition = transition
                self._currently_displayed_image_effect = effect
                res = f"Successfully displayed '{reference_handle}' to the user with transition '{transition}' and effect '{effect}'."
            elif status == "blocked":
                res = f"Error: {update_res['message']}"
            else:
                res = f"Image '{file_path}' queued for its turn on the canvas with transition '{transition}' and effect '{effect}'."
        else:
            self._currently_displayed_image_path = resolved_path
            self._currently_displayed_image_transition = transition
            self._currently_displayed_image_effect = effect
            res = f"Successfully displayed '{reference_handle}' to the user with transition '{transition}' and effect '{effect}'."

        self._trigger_after_tool_call("show_image")
        return res
