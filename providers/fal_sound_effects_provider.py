"""FAL text-to-sound adapters. Schemas verified against fal.ai API docs."""

from __future__ import annotations

import json
from abc import abstractmethod
from collections.abc import Callable
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from pydantic import BaseModel, Field, JsonValue, ValidationError

from providers.sound_effects_provider import (
    SoundEffectsGenerationRequest,
    SoundEffectsGenerationResult,
    SoundEffectsProvider,
    SoundEffectsProviderError,
)


class FalAudioFile(BaseModel):
    url: str = Field(min_length=1)
    content_type: str | None = None


class FalSoundResponse(BaseModel):
    audio: FalAudioFile
    request_id: str | None = None
    seed: int | None = None
    duration: float | None = Field(default=None, gt=0, allow_inf_nan=False)


PostSound = Callable[[str, dict[str, JsonValue]], FalSoundResponse]
DownloadSound = Callable[[str], tuple[bytes, str]]


class FalSoundTransport:
    def __init__(self, api_key: str) -> None:
        self.api_key = api_key

    def post(self, endpoint: str, payload: dict[str, JsonValue]) -> FalSoundResponse:
        if not self.api_key:
            raise SoundEffectsProviderError("Set FAL_API_KEY or FAL_KEY to generate sound effects.")
        request = Request(
            f"https://fal.run/{endpoint}",
            data=json.dumps(payload).encode("utf-8"),
            headers={"Authorization": f"Key {self.api_key}", "Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urlopen(request, timeout=180) as response:
                result = FalSoundResponse.model_validate_json(response.read())
                if result.request_id is None:
                    result.request_id = response.headers.get("x-fal-request-id")
                return result
        except HTTPError as exc:
            raise SoundEffectsProviderError(f"FAL sound effects request failed (HTTP {exc.code}).") from exc
        except (URLError, TimeoutError, OSError, ValidationError) as exc:
            raise SoundEffectsProviderError("FAL sound effects request failed or returned invalid audio metadata.") from exc

    @staticmethod
    def download(url: str) -> tuple[bytes, str]:
        try:
            with urlopen(url, timeout=180) as response:
                return response.read(), response.headers.get_content_type()
        except (HTTPError, URLError, TimeoutError, OSError) as exc:
            raise SoundEffectsProviderError("Unable to download FAL sound effects audio.") from exc


class FalSoundEffectsProvider(SoundEffectsProvider):
    """Required transports are injected by the provider registry."""

    default_mime_type = "audio/mpeg"
    native_loop = False

    def __init__(self, post: PostSound, download: DownloadSound) -> None:
        self._post = post
        self._download = download

    @abstractmethod
    def payload(self, request: SoundEffectsGenerationRequest) -> dict[str, JsonValue]:
        """Translate the neutral request to a model's documented input schema."""

    def generate(self, request: SoundEffectsGenerationRequest) -> SoundEffectsGenerationResult:
        payload = self.payload(request)
        if request.on_progress is not None:
            request.on_progress("generating", {"provider": self.id, "model": self.model})
        response = self._post(self.model, payload)
        audio_bytes, downloaded_type = self._download(response.audio.url)
        if not audio_bytes:
            raise SoundEffectsProviderError("FAL returned an empty sound effects file.")
        mime_type = self.default_mime_type
        for candidate in (response.audio.content_type, downloaded_type):
            if candidate and candidate.lower().startswith("audio/"):
                mime_type = candidate.split(";")[0].strip().lower()
                break
        return SoundEffectsGenerationResult(
            audio_bytes=audio_bytes,
            mime_type=mime_type,
            provider=self.id,
            model=self.model,
            request_id=response.request_id,
            duration_seconds=response.duration,
            usage={
                "seed": response.seed,
                "requested_duration_seconds": request.duration_seconds,
                "loop_mode": "native" if self.native_loop else "prompt",
            },
        )

    @staticmethod
    def loop_prompt(request: SoundEffectsGenerationRequest) -> str:
        if request.loop:
            return request.prompt + " Create a seamless repeating loop with matching beginning and ending, no fade in or fade out."
        return request.prompt


class FalSoniloSoundEffectsProvider(FalSoundEffectsProvider):
    id = "fal-sonilo-v1-1-sfx"
    display_name = "Sonilo v1.1 (FAL)"
    model = "sonilo/v1.1/text-to-sound-effects"

    def payload(self, request: SoundEffectsGenerationRequest) -> dict[str, JsonValue]:
        if request.duration_seconds is not None and not 0.5 <= request.duration_seconds <= 180:
            raise SoundEffectsProviderError("Sonilo v1.1 duration must be between 0.5 and 180 seconds.")
        payload: dict[str, JsonValue] = {
            "prompt": self.loop_prompt(request), "audio_format": "mp3",
        }
        if request.duration_seconds is not None:
            payload["duration"] = request.duration_seconds
        return payload


class FalElevenLabsSoundEffectsProvider(FalSoundEffectsProvider):
    id = "fal-elevenlabs-sfx-v3"
    display_name = "ElevenLabs Sound Effects v3 (FAL)"
    model = "elevenlabs/sound-effects/v3"
    native_loop = True

    def payload(self, request: SoundEffectsGenerationRequest) -> dict[str, JsonValue]:
        if request.duration_seconds is not None and not 0.5 <= request.duration_seconds <= 30:
            raise SoundEffectsProviderError("ElevenLabs SFX v3 duration must be between 0.5 and 30 seconds.")
        payload: dict[str, JsonValue] = {
            "text": request.prompt, "loop": request.loop, "output_format": "mp3_44100_128",
        }
        if request.duration_seconds is not None:
            payload["duration_seconds"] = request.duration_seconds
        return payload


class FalStableAudioSoundEffectsProvider(FalSoundEffectsProvider):
    id = "fal-stable-audio-3-sfx"
    display_name = "Stable Audio 3 Small SFX (FAL)"
    model = "fal-ai/stable-audio-3/small/sfx/text-to-audio"

    def payload(self, request: SoundEffectsGenerationRequest) -> dict[str, JsonValue]:
        payload: dict[str, JsonValue] = {
            "prompt": self.loop_prompt(request), "output_format": "mp3",
            "enable_prompt_expansion": False,
        }
        if request.duration_seconds is not None:
            payload["duration"] = request.duration_seconds
        return payload


class FalMMAudioSoundEffectsProvider(FalSoundEffectsProvider):
    id = "fal-mmaudio-v2-sfx"
    display_name = "MMAudio v2 (FAL)"
    model = "fal-ai/mmaudio-v2/text-to-audio"
    default_mime_type = "audio/flac"

    def payload(self, request: SoundEffectsGenerationRequest) -> dict[str, JsonValue]:
        payload: dict[str, JsonValue] = {"prompt": self.loop_prompt(request)}
        if request.duration_seconds is not None:
            payload["duration"] = request.duration_seconds
        return payload
