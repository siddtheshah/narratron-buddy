from __future__ import annotations

import math
from typing import Mapping

import pytest
from pydantic import JsonValue

import providers
from providers import registry
from providers.sound_effects_provider import (
    SoundEffectsGenerationRequest,
    SoundEffectsGenerationResult,
    SoundEffectsProvider,
    SoundEffectsProviderError,
)


class _StubSoundEffectsProvider(SoundEffectsProvider):
    id = "stub-sfx"
    display_name = "Stub SFX"
    model = "stub-sfx-v1"

    def __init__(self, options: dict[str, JsonValue] | None = None) -> None:
        self.options: dict[str, JsonValue] = dict(options) if options is not None else {}

    def generate(self, request: SoundEffectsGenerationRequest) -> SoundEffectsGenerationResult:
        if request.prompt == "FAIL":
            raise SoundEffectsProviderError("Synthetic provider failure")
        return SoundEffectsGenerationResult(
            audio_bytes=b"RIFF\x00\x00\x00\x00WAVE",
            mime_type="audio/wav",
            provider=self.id,
            model=self.model,
            request_id="req-stub-1",
            duration_seconds=request.duration_seconds,
            usage={"prompt_chars": len(request.prompt)},
        )


def test_sound_effects_generation_request_defaults_and_fields() -> None:
    events: list[tuple[str, Mapping[str, JsonValue]]] = []

    def on_progress(stage: str, payload: Mapping[str, JsonValue]) -> None:
        events.append((stage, payload))

    default_req = SoundEffectsGenerationRequest(prompt="Heavy wooden door creaking open")
    assert default_req.prompt == "Heavy wooden door creaking open"
    assert default_req.duration_seconds is None
    assert default_req.loop is False
    assert default_req.count == 1
    assert default_req.on_progress is None

    explicit_req = SoundEffectsGenerationRequest(
        prompt="Gentle rain on cobblestone",
        duration_seconds=4.5,
        loop=True,
        count=1,
        on_progress=on_progress,
    )
    assert explicit_req.duration_seconds == 4.5
    assert explicit_req.loop is True
    assert explicit_req.on_progress is on_progress
    explicit_req.on_progress("queued", {"position": 1})
    assert events == [("queued", {"position": 1})]

    # on_progress is excluded from equality and repr
    same_without_cb = SoundEffectsGenerationRequest(
        prompt="Gentle rain on cobblestone",
        duration_seconds=4.5,
        loop=True,
        count=1,
    )
    assert explicit_req == same_without_cb
    assert "on_progress" not in repr(explicit_req)


@pytest.mark.parametrize("bad_prompt", ["", "   ", "\n\t"])
def test_sound_effects_generation_request_rejects_empty_prompt(bad_prompt: str) -> None:
    with pytest.raises(ValueError, match="Sound effects prompt cannot be empty."):
        SoundEffectsGenerationRequest(prompt=bad_prompt)


@pytest.mark.parametrize("bad_count", [0, -1, 2])
def test_sound_effects_generation_request_rejects_invalid_count(bad_count: int) -> None:
    with pytest.raises(
        ValueError,
        match="Narratron sound effects requests must request exactly one output clip.",
    ):
        SoundEffectsGenerationRequest(prompt="Thunderclap", count=bad_count)


@pytest.mark.parametrize(
    "bad_duration",
    [0.0, -2.5, math.nan, math.inf, -math.inf],
)
def test_sound_effects_generation_request_rejects_invalid_duration(
    bad_duration: float,
) -> None:
    with pytest.raises(ValueError, match="Duration must be a positive finite number of seconds."):
        SoundEffectsGenerationRequest(prompt="Thunderclap", duration_seconds=bad_duration)


def test_sound_effects_generation_result_valid() -> None:
    res = SoundEffectsGenerationResult(
        audio_bytes=b"dummy_sfx_bytes",
        mime_type="audio/mpeg",
        provider="stub-sfx",
        model="stub-sfx-v1",
        request_id="req_456",
        duration_seconds=2.25,
        usage={"cost_usd": 0.005},
    )
    assert res.audio_bytes == b"dummy_sfx_bytes"
    assert res.mime_type == "audio/mpeg"
    assert res.provider == "stub-sfx"
    assert res.model == "stub-sfx-v1"
    assert res.request_id == "req_456"
    assert res.duration_seconds == 2.25
    assert res.usage == {"cost_usd": 0.005}


def test_sound_effects_generation_result_validation() -> None:
    with pytest.raises(ValueError, match="non-empty audio_bytes"):
        SoundEffectsGenerationResult(
            audio_bytes=b"",
            mime_type="audio/wav",
            provider="stub",
            model="v1",
        )
    with pytest.raises(ValueError, match="non-empty mime_type"):
        SoundEffectsGenerationResult(
            audio_bytes=b"abc",
            mime_type="   ",
            provider="stub",
            model="v1",
        )
    with pytest.raises(ValueError, match="non-empty provider"):
        SoundEffectsGenerationResult(
            audio_bytes=b"abc",
            mime_type="audio/wav",
            provider="",
            model="v1",
        )
    with pytest.raises(ValueError, match="non-empty model"):
        SoundEffectsGenerationResult(
            audio_bytes=b"abc",
            mime_type="audio/wav",
            provider="stub",
            model="  ",
        )
    for bad_duration in (0.0, -1.0, math.nan, math.inf):
        with pytest.raises(
            ValueError, match="Result duration must be a positive finite number of seconds."
        ):
            SoundEffectsGenerationResult(
                audio_bytes=b"abc",
                mime_type="audio/wav",
                provider="stub",
                model="v1",
                duration_seconds=bad_duration,
            )


def test_sound_effects_provider_abc_and_error_handling() -> None:
    with pytest.raises(TypeError):
        SoundEffectsProvider()  # type: ignore[abstract]

    provider = _StubSoundEffectsProvider()
    result = provider.generate(
        SoundEffectsGenerationRequest(prompt="Sword unsheathing", duration_seconds=1.5)
    )
    assert result.provider == "stub-sfx"
    assert result.model == "stub-sfx-v1"
    assert result.duration_seconds == 1.5
    assert result.usage == {"prompt_chars": len("Sword unsheathing")}

    with pytest.raises(RuntimeError, match="Synthetic provider failure") as exc_info:
        provider.generate(SoundEffectsGenerationRequest(prompt="FAIL"))
    assert type(exc_info.value) is SoundEffectsProviderError


def test_registry_list_sound_effects_provider_specs_default_and_copy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert len(registry.list_sound_effects_provider_specs()) == 4

    sample_specs: tuple[dict[str, JsonValue], ...] = (
        {
            "id": "planned-sfx",
            "name": "Planned SFX Model",
            "model": "planned/sfx-v1",
            "status": "planned",
        },
    )
    monkeypatch.setattr(registry, "_SOUND_EFFECTS_SPECS", sample_specs)

    listed = registry.list_sound_effects_provider_specs()
    assert listed == [
        {
            "id": "planned-sfx",
            "name": "Planned SFX Model",
            "model": "planned/sfx-v1",
            "status": "planned",
        }
    ]
    listed[0]["status"] = "mutated"
    assert registry.list_sound_effects_provider_specs()[0]["status"] == "planned"


def test_registry_get_sound_effects_provider_errors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with pytest.raises(SoundEffectsProviderError, match="Sound effects provider ID cannot be empty."):
        registry.get_sound_effects_provider("   ")

    with pytest.raises(SoundEffectsProviderError, match="Unknown sound effects provider: nonexistent"):
        registry.get_sound_effects_provider("nonexistent")

    sample_specs: tuple[dict[str, JsonValue], ...] = (
        {
            "id": "planned-sfx",
            "name": "Planned SFX Model",
            "model": "planned/sfx-v1",
            "status": "planned",
        },
    )
    monkeypatch.setattr(registry, "_SOUND_EFFECTS_SPECS", sample_specs)
    with pytest.raises(
        SoundEffectsProviderError,
        match="Planned SFX Model is listed for comparison but its adapter is not configured yet.",
    ):
        registry.get_sound_effects_provider("planned-sfx")


def test_registry_get_sound_effects_provider_resolves_factory(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def make_stub(options: dict[str, JsonValue]) -> SoundEffectsProvider:
        return _StubSoundEffectsProvider(options=options)

    monkeypatch.setitem(registry._SOUND_EFFECTS_PROVIDER_FACTORIES, "stub-sfx", make_stub)

    default_provider = registry.get_sound_effects_provider("  stub-sfx  ")
    assert default_provider.id == "stub-sfx"
    assert default_provider.display_name == "Stub SFX"
    assert default_provider.model == "stub-sfx-v1"

    caller_options: dict[str, JsonValue] = {"output_format": "mp3", "guidance_scale": 5.0}
    configured_provider = registry.get_sound_effects_provider("stub-sfx", options=caller_options)
    caller_options["output_format"] = "wav"
    assert type(configured_provider) is _StubSoundEffectsProvider
    assert configured_provider.options == {"output_format": "mp3", "guidance_scale": 5.0}


def test_providers_package_exports_sound_effects_contract() -> None:
    assert providers.SoundEffectsGenerationRequest is SoundEffectsGenerationRequest
    assert providers.SoundEffectsGenerationResult is SoundEffectsGenerationResult
    assert providers.SoundEffectsProvider is SoundEffectsProvider
    assert providers.SoundEffectsProviderError is SoundEffectsProviderError
    assert providers.get_sound_effects_provider is registry.get_sound_effects_provider
    assert providers.list_sound_effects_provider_specs is registry.list_sound_effects_provider_specs
