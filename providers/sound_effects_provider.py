"""Small, provider-neutral contract for sound effects generation and benchmarking."""

from __future__ import annotations

import math
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Callable, Mapping

from pydantic import JsonValue


class SoundEffectsProviderError(RuntimeError):
    """A provider-normalized sound effects generation failure safe to show in diagnostics."""


@dataclass(frozen=True)
class SoundEffectsGenerationRequest:
    prompt: str
    duration_seconds: float | None = None
    loop: bool = False
    count: int = 1
    on_progress: Callable[[str, Mapping[str, JsonValue]], None] | None = field(
        default=None,
        compare=False,
        repr=False,
    )

    def __post_init__(self) -> None:
        if not self.prompt.strip():
            raise ValueError("Sound effects prompt cannot be empty.")
        if self.count != 1:
            raise ValueError(
                "Narratron sound effects requests must request exactly one output clip."
            )
        if self.duration_seconds is not None and (
            not math.isfinite(self.duration_seconds) or self.duration_seconds <= 0
        ):
            raise ValueError("Duration must be a positive finite number of seconds.")


@dataclass(frozen=True)
class SoundEffectsGenerationResult:
    audio_bytes: bytes
    mime_type: str
    provider: str
    model: str
    request_id: str | None = None
    duration_seconds: float | None = None
    usage: Mapping[str, JsonValue] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not self.audio_bytes:
            raise ValueError("Sound effects generation result requires non-empty audio_bytes.")
        if not self.mime_type.strip():
            raise ValueError("Sound effects generation result requires a non-empty mime_type.")
        if not self.provider.strip():
            raise ValueError("Sound effects generation result requires a non-empty provider.")
        if not self.model.strip():
            raise ValueError("Sound effects generation result requires a non-empty model.")
        if self.duration_seconds is not None and (
            not math.isfinite(self.duration_seconds) or self.duration_seconds <= 0
        ):
            raise ValueError("Result duration must be a positive finite number of seconds.")


class SoundEffectsProvider(ABC):
    """An adapter that turns one request into exactly one generated sound effect clip."""

    id: str
    display_name: str
    model: str

    @abstractmethod
    def generate(self, request: SoundEffectsGenerationRequest) -> SoundEffectsGenerationResult:
        """Generate a single sound effect clip or raise :class:`SoundEffectsProviderError`."""
