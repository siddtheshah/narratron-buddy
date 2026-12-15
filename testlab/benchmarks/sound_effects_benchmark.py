"""Repeatable sound effect comparisons for Testlab."""

from collections.abc import Callable
import logging
import time
from pathlib import Path
from threading import Lock
from uuid import uuid4

from pydantic import BaseModel, Field, PositiveFloat

from providers import (
    SoundEffectsGenerationRequest,
    SoundEffectsProviderError,
    SoundEffectsProvider,
)


class EffectPrompt(BaseModel):
    id: str
    title: str
    prompt: str
    duration_seconds: PositiveFloat = Field(allow_inf_nan=False)
    loop: bool = False


PROMPTS = (
    EffectPrompt(
        id="bell",
        title="Decay",
        prompt="One clear brass bell strike fading naturally into silence.",
        duration_seconds=4,
    ),
    EffectPrompt(
        id="steps",
        title="Timing",
        prompt="Three evenly spaced footsteps crunching on gravel, then silence.",
        duration_seconds=3,
    ),
    EffectPrompt(
        id="door",
        title="Sequence",
        prompt="A latch clicks, wooden door creaks open, then slams shut.",
        duration_seconds=5,
    ),
    EffectPrompt(
        id="rain",
        title="Seamless ambience",
        prompt="Steady soft rainfall on a canvas tent, no thunder or voices.",
        duration_seconds=8,
        loop=True,
    ),
    EffectPrompt(
        id="portal",
        title="Pitch",
        prompt="A magical shimmer rising rapidly in pitch and ending with a pop.",
        duration_seconds=2,
    ),
    EffectPrompt(
        id="train",
        title="Movement",
        prompt="A distant train approaches, rushes past and recedes.",
        duration_seconds=8,
    ),
)


class RunRequest(BaseModel):
    provider_ids: list[str] = Field(min_length=1)
    prompt_ids: list[str] = Field(default_factory=list)
    custom_prompt: str = ""
    duration_seconds: PositiveFloat = Field(default=2, allow_inf_nan=False)
    loop: bool = False
    repetitions: int = Field(default=1, ge=1, le=5)

    def prompts(self) -> list[EffectPrompt]:
        catalog = {p.id: p for p in PROMPTS}
        prompts = [catalog[key] for key in dict.fromkeys(self.prompt_ids)]
        if self.custom_prompt.strip():
            prompts.append(
                EffectPrompt(
                    id="custom",
                    title="Custom",
                    prompt=self.custom_prompt.strip(),
                    duration_seconds=self.duration_seconds,
                    loop=self.loop,
                )
            )
        return prompts


class Clip(BaseModel):
    provider_id: str
    prompt: EffectPrompt
    repetition: int
    latency_ms: float
    model: str | None = None
    audio_url: str | None = None
    error: str | None = None


ProviderFactory = Callable[[str], SoundEffectsProvider]


class EffectRun:
    """Publish completed clips without holding the snapshot lock during generation."""

    def __init__(
        self,
        providers: list[str],
        prompts: list[EffectPrompt],
        repetitions: int,
        provider_factory: ProviderFactory,
    ) -> None:
        self.provider_factory = provider_factory
        self.id = uuid4().hex
        self.jobs = [
            (provider, prompt, repeat)
            for prompt in prompts
            for repeat in range(1, repetitions + 1)
            for provider in dict.fromkeys(providers)
        ]
        self.items: list[Clip] = []
        self.lock = Lock()

    def snapshot(self) -> dict[str, str | int | list[Clip]]:
        with self.lock:
            return {
                "id": self.id,
                "total": len(self.jobs),
                "status": "completed"
                if len(self.items) == len(self.jobs)
                else "running",
                "items": self.items.copy(),
            }

    def execute(self, output: Path) -> None:
        for provider_id, prompt, repetition in self.jobs:
            clip = benchmark_clip(
                provider_id, prompt, repetition, output, self.provider_factory
            )
            with self.lock:
                self.items.append(clip)


def benchmark_clip(
    provider_id: str,
    prompt: EffectPrompt,
    repetition: int,
    output: Path,
    provider_factory: ProviderFactory,
) -> Clip:
    request = SoundEffectsGenerationRequest(
        prompt=prompt.prompt,
        duration_seconds=prompt.duration_seconds,
        loop=prompt.loop,
    )
    started = time.perf_counter()
    try:
        result = provider_factory(provider_id).generate(request)
        elapsed = time.perf_counter() - started
        extension = {
            "audio/mpeg": "mp3",
            "audio/mp3": "mp3",
            "audio/wav": "wav",
            "audio/x-wav": "wav",
            "audio/ogg": "ogg",
            "audio/mp4": "m4a",
            "audio/flac": "flac",
            "audio/webm": "webm",
        }.get(result.mime_type.split(";")[0].strip().lower())
        if not extension:
            raise ValueError(f"Unsupported audio format {result.mime_type}")
        filename = f"{uuid4().hex}.{extension}"
        (output / filename).write_bytes(result.audio_bytes)
        return Clip(
            provider_id=provider_id,
            prompt=prompt,
            repetition=repetition,
            latency_ms=round(elapsed * 1000, 2),
            model=result.model,
            audio_url=f"/benchmark-sound-effects/{filename}",
        )
    except (SoundEffectsProviderError, OSError, ValueError) as exc:
        error = str(exc)
    except Exception:
        # Keep polling clients informed if an adapter violates its error contract.
        logging.exception(
            "Unexpected failure generating sound effect with %s", provider_id
        )
        error = "Unexpected generation failure. See the Testlab server log."
    return Clip(
        provider_id=provider_id,
        prompt=prompt,
        repetition=repetition,
        latency_ms=round((time.perf_counter() - started) * 1000, 2),
        error=error,
    )
