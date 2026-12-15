"""Live narration effects, with internal loop selection and browser-owned timing."""

import asyncio
import logging
import math
from uuid import uuid4

from components.canvas.canvas_state_manager import CanvasStateManager
from components.theater_manager import Theater
from providers.decision_provider import DecisionProvider, DecisionProviderError
from providers.sound_effects_provider import (
    SoundEffectsGenerationRequest, SoundEffectsGenerationResult,
    SoundEffectsProvider, SoundEffectsProviderError,
)
from tools.tool_metadata import terminal

logger = logging.getLogger(__name__)


class SoundEffectTools:
    def __init__(
        self, theater: Theater, canvas_manager: CanvasStateManager,
        provider: SoundEffectsProvider, decision_provider: DecisionProvider,
        duration_seconds: float,
    ) -> None:
        if not math.isfinite(duration_seconds) or duration_seconds <= 0:
            raise ValueError("Sound effects duration must be positive and finite.")
        self.theater = theater
        self.canvas_manager = canvas_manager
        self.provider = provider
        self.decision_provider = decision_provider
        self.duration_seconds = duration_seconds
        self._generating = False
        self._generation = 0

    def _generate(self, prompt: str) -> tuple[SoundEffectsGenerationResult, bool]:
        loop = self.decision_provider.check_predicate(
            input_text=prompt,
            instructions=(
                "Should this sound repeat continuously as background ambience until stopped? "
                "Return true for sustained environments such as rain, wind, machinery or crowds; "
                "false for discrete events such as an impact, bell strike, door slam or explosion. "
                "Honor explicit requests for continuous or one-time playback."
            ),
            name="loop_sound_effect",
        ).passed()
        return self.provider.generate(SoundEffectsGenerationRequest(
            prompt=prompt, duration_seconds=self.duration_seconds, loop=loop,
        )), loop

    @terminal
    async def sound_effect_tool(self, prompt: str) -> str:
        """Generate and play a sound effect supporting the current live narration.

        Args:
            prompt: Describe the audible event or ambience, including its context.
                Looping is chosen internally. Use stop_sound_effects when ambience ends.
        """
        if not prompt.strip():
            return "Error: Describe the sound effect to generate."
        if self._generating:
            return "Error: A sound effect is already generating."
        self._generating = True
        generation = self._generation
        try:
            result, loop = await asyncio.to_thread(self._generate, prompt.strip())
            if generation != self._generation:
                return "Sound effect cancelled."
            extension = {
                "audio/mpeg": "mp3", "audio/mp3": "mp3", "audio/wav": "wav",
                "audio/x-wav": "wav", "audio/flac": "flac", "audio/ogg": "ogg",
                "audio/mp4": "m4a", "audio/aac": "aac", "audio/webm": "webm",
            }.get(result.mime_type.split(";")[0].strip().lower())
            if extension is None:
                raise SoundEffectsProviderError("Unsupported sound effects audio format.")
            directory = self.theater.output_dir() / "sound_effects"
            directory.mkdir(parents=True, exist_ok=True)
            filename = f"{uuid4().hex}.{extension}"
            (directory / filename).write_bytes(result.audio_bytes)
            self.theater.storage_changed()
            url = f"/theaters/{self.theater.theater_id}/output/sound_effects/{filename}"
            self.canvas_manager.audio.publish_sound_effect(url, loop=loop)
            return "Sound effect ready. Each viewer will synchronize playback with their local music."
        except (SoundEffectsProviderError, DecisionProviderError, OSError, ValueError):
            logger.exception("Sound effect generation failed for theater %s", self.theater.theater_id)
            return "Error: Could not generate the sound effect. Try again."
        finally:
            self._generating = False

    @terminal
    def stop_sound_effects(self) -> str:
        """Stop ongoing effects and cancel any sound effect still being generated."""
        self._generation += 1
        self.canvas_manager.audio.stop_sound_effects()
        return "Sound effects stopped."
