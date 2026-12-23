"""Live narration effects, with catalog reuse, internal loop selection and browser-owned timing."""

import asyncio
from collections.abc import Callable
import logging
import math
import shutil
from pathlib import Path
from uuid import uuid4

from components.canvas.canvas_state_manager import CanvasStateManager
from components.theater_manager import Theater
from providers.decision_provider import DecisionProvider, DecisionProviderError
from providers.sound_effects_provider import (
    SoundEffectsGenerationRequest, SoundEffectsGenerationResult,
    SoundEffectsProvider, SoundEffectsProviderError,
)
from services.sound_effects_catalog import SoundEffectsCatalog, SoundEffectsCatalogMatch
from tools.tool_metadata import terminal

logger = logging.getLogger(__name__)

DEFAULT_DURATION_SECONDS = 2.0


class SoundEffectTools:
    def __init__(
        self,
        theater: Theater,
        canvas_manager: CanvasStateManager,
        provider: SoundEffectsProvider,
        decision_provider: DecisionProvider,
        sound_effects_catalog: SoundEffectsCatalog,
    ) -> None:
        config = theater.config() or {}
        sound_config = config.get("sound_effects") or {}
        duration_seconds = float(sound_config.get("duration_seconds", DEFAULT_DURATION_SECONDS))
        if not math.isfinite(duration_seconds) or duration_seconds <= 0:
            raise ValueError("Sound effects duration must be positive and finite.")
        loopable = sound_config.get("loopable", False)
        if type(loopable) is not bool:
            raise ValueError("Sound effects loopable setting must be a boolean.")
        self.theater = theater
        self.canvas_manager = canvas_manager
        self.provider = provider
        self.decision_provider = decision_provider
        self.sound_effects_catalog = sound_effects_catalog
        self.duration_seconds = duration_seconds
        self.loopable = loopable
        self.on_sound_effect_used: Callable[[str], None] | None = None
        self._generating = False
        self._generation = 0

    def _notify_sound_effect_used(self, url: str) -> None:
        if self.on_sound_effect_used is not None:
            self.on_sound_effect_used(url)

    def _decide_loop(self, prompt: str) -> bool:
        if not self.loopable:
            return False
        return self.decision_provider.check_predicate(
            input_text=prompt,
            instructions=(
                "Should this sound repeat continuously as background ambience until stopped? "
                "Return true for sustained environments such as rain, wind, machinery or crowds; "
                "false for discrete events such as an impact, bell strike, door slam or explosion. "
                "Honor explicit requests for continuous or one-time playback."
            ),
            name="loop_sound_effect",
        ).passed()

    def _resolve_or_generate(
        self,
        prompt: str,
        generation: int,
    ) -> tuple[SoundEffectsCatalogMatch | None, SoundEffectsGenerationResult | None, bool]:
        loop = self._decide_loop(prompt)
        if generation != self._generation:
            return None, None, loop
        match = self.sound_effects_catalog.find_match(prompt)
        if match is not None:
            return match, None, loop
        if generation != self._generation:
            return None, None, loop
        result = self.provider.generate(
            SoundEffectsGenerationRequest(
                prompt=prompt,
                duration_seconds=self.duration_seconds,
                loop=loop,
            )
        )
        return None, result, loop

    @terminal
    async def sound_effect_tool(self, prompt: str) -> str:
        """Reuse a matching catalog sound effect or generate and play a new one.

        Args:
            prompt: Describe the audible event or ambience, including its context.
                Looping is chosen internally when enabled in theater config.
                Use stop_sound_effects when ambience ends or to cancel playback.
        """
        clean_prompt = prompt.strip()
        if not clean_prompt:
            return "Error: Describe the sound effect to generate."
        if self._generating:
            return "Error: A sound effect is already generating."
        self._generating = True
        generation = self._generation
        self.canvas_manager.tool_response.set_activity("sound_effect", active=True)
        try:
            match, result, loop = await asyncio.to_thread(
                self._resolve_or_generate,
                clean_prompt,
                generation,
            )
            if generation != self._generation:
                return "Sound effect cancelled."

            directory = self.theater.output_dir() / "sound_effects"
            if match is not None:
                directory.mkdir(parents=True, exist_ok=True)
                extension = Path(match["filename"]).suffix.lower().lstrip(".") or "mp3"
                filename = f"{uuid4().hex}.{extension}"
                # GCS FUSE can reject metadata updates after the audio has been written.
                await asyncio.to_thread(shutil.copyfile, match["path"], directory / filename)
                if generation != self._generation:
                    return "Sound effect cancelled."
                self.theater.storage_changed()
                url = f"/theaters/{self.theater.theater_id}/output/sound_effects/{filename}"
                self.canvas_manager.audio.publish_sound_effect(url, loop=loop)
                self._notify_sound_effect_used(url)
                logger.debug(
                    "[SoundEffectTools] Reused catalog sound effect id=%s score=%.2f for theater=%s as %s",
                    match["id"],
                    match["score"],
                    self.theater.theater_id,
                    filename,
                )
                return (
                    f"Sound effect ready (reused matching catalog sound, similarity {match['score']:.2f}). "
                    "Each viewer will synchronize playback with their local music."
                )

            if result is None:
                return "Sound effect cancelled."
            extension = {
                "audio/mpeg": "mp3", "audio/mp3": "mp3", "audio/wav": "wav",
                "audio/x-wav": "wav", "audio/flac": "flac", "audio/ogg": "ogg",
                "audio/mp4": "m4a", "audio/aac": "aac", "audio/webm": "webm",
            }.get(result.mime_type.split(";")[0].strip().lower())
            if extension is None:
                raise SoundEffectsProviderError("Unsupported sound effects audio format.")
            directory.mkdir(parents=True, exist_ok=True)
            filename = f"{uuid4().hex}.{extension}"
            filepath = directory / filename
            filepath.write_bytes(result.audio_bytes)
            try:
                await asyncio.to_thread(
                    self.sound_effects_catalog.add,
                    filepath,
                    clean_prompt,
                    result.provider,
                    result.model,
                )
            except Exception as catalog_error:
                # Generation must still complete if the optional cost-saving
                # index cannot be written.
                logger.error(
                    "[SoundEffectTools] Could not add sound effect to private catalog: %s",
                    catalog_error,
                )
            if generation != self._generation:
                return "Sound effect cancelled."
            self.theater.storage_changed()
            url = f"/theaters/{self.theater.theater_id}/output/sound_effects/{filename}"
            self.canvas_manager.audio.publish_sound_effect(url, loop=loop)
            self._notify_sound_effect_used(url)
            return "Sound effect ready. Each viewer will synchronize playback with their local music."
        except (SoundEffectsProviderError, DecisionProviderError, OSError, ValueError):
            logger.exception("Sound effect generation failed for theater %s", self.theater.theater_id)
            return "Error: Could not generate the sound effect. Try again."
        finally:
            self._generating = False
            self.canvas_manager.tool_response.set_activity("sound_effect", active=False)

    @terminal
    def stop_sound_effects(self) -> str:
        """Stop ongoing effects and cancel any sound effect still being generated."""
        self._generation += 1
        if self._generating:
            self.canvas_manager.tool_response.set_activity("sound_effect", active=False)
        self.canvas_manager.audio.stop_sound_effects()
        return "Sound effects stopped."
