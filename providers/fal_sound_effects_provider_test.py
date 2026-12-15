import json
from email.message import Message
from io import BytesIO
from unittest.mock import Mock
from urllib.error import HTTPError, URLError

import pytest

from providers import registry
from providers.fal_sound_effects_provider import (
    FalElevenLabsSoundEffectsProvider,
    FalMMAudioSoundEffectsProvider,
    FalSoniloSoundEffectsProvider,
    FalSoundEffectsProvider,
    FalSoundResponse,
    FalSoundTransport,
    FalStableAudioSoundEffectsProvider,
)
from providers.sound_effects_provider import SoundEffectsGenerationRequest, SoundEffectsProviderError


PROVIDERS = (
    FalSoniloSoundEffectsProvider,
    FalElevenLabsSoundEffectsProvider,
    FalStableAudioSoundEffectsProvider,
    FalMMAudioSoundEffectsProvider,
)


@pytest.mark.parametrize("provider_class", PROVIDERS)
def test_generation_maps_schema_and_downloads_audio(provider_class: type[FalSoundEffectsProvider]) -> None:
    post = Mock(return_value=FalSoundResponse.model_validate({
        "audio": {"url": "https://fal.media/clip", "content_type": "audio/wav"},
        "request_id": "request-1", "seed": 42,
    }))
    download = Mock(return_value=(b"clip", "application/octet-stream"))
    progress = Mock()
    provider = provider_class(post=post, download=download)
    result = provider.generate(SoundEffectsGenerationRequest(
        prompt="Steady rain", duration_seconds=3.5, loop=True, on_progress=progress,
    ))
    endpoint, payload = post.call_args.args
    assert endpoint == provider.model
    if provider.native_loop:
        assert payload == {
            "text": "Steady rain", "duration_seconds": 3.5,
            "loop": True, "output_format": "mp3_44100_128",
        }
    else:
        assert payload["duration"] == 3.5
        assert payload["prompt"].startswith("Steady rain")
        assert "seamless repeating loop" in payload["prompt"]
        assert "loop" not in payload
    download.assert_called_once_with("https://fal.media/clip")
    progress.assert_called_once_with("generating", {"provider": provider.id, "model": provider.model})
    assert result.audio_bytes == b"clip"
    assert result.mime_type == "audio/wav"
    assert result.request_id == "request-1"
    assert result.duration_seconds is None  # Requested duration isn't measured duration.
    assert result.usage["seed"] == 42


@pytest.mark.parametrize("provider_class", PROVIDERS)
def test_omitted_duration_and_mime_fallback(provider_class: type[FalSoundEffectsProvider]) -> None:
    post = Mock(return_value=FalSoundResponse(audio={"url": "https://fal.media/clip"}))
    provider = provider_class(post, Mock(return_value=(b"clip", "application/octet-stream")))
    result = provider.generate(SoundEffectsGenerationRequest(prompt="Bell"))
    payload = post.call_args.args[1]
    assert "duration" not in payload and "duration_seconds" not in payload
    assert payload.get("prompt", payload.get("text")) == "Bell"
    assert result.mime_type == provider.default_mime_type


@pytest.mark.parametrize("duration", [0.1, 30.1])
def test_elevenlabs_rejects_unsupported_duration_before_request(duration: float) -> None:
    post = Mock()
    provider = FalElevenLabsSoundEffectsProvider(post, Mock())
    with pytest.raises(SoundEffectsProviderError, match="0.5 and 30"):
        provider.generate(SoundEffectsGenerationRequest(prompt="Bell", duration_seconds=duration))
    post.assert_not_called()


def test_empty_download_is_provider_error() -> None:
    provider = FalMMAudioSoundEffectsProvider(
        Mock(return_value=FalSoundResponse(audio={"url": "https://fal.media/clip"})),
        Mock(return_value=(b"", "audio/flac")),
    )
    with pytest.raises(SoundEffectsProviderError, match="empty"):
        provider.generate(SoundEffectsGenerationRequest(prompt="Bell"))


@pytest.mark.parametrize("duration", [0.1, 180.1])
def test_sonilo_rejects_unsupported_duration_before_request(duration: float) -> None:
    post = Mock()
    provider = FalSoniloSoundEffectsProvider(post, Mock())
    with pytest.raises(SoundEffectsProviderError, match="0.5 and 180"):
        provider.generate(SoundEffectsGenerationRequest(prompt="Bell", duration_seconds=duration))
    post.assert_not_called()


@pytest.mark.parametrize("duration", [0.5, 180.0])
def test_sonilo_uses_documented_schema(duration: float) -> None:
    provider = FalSoniloSoundEffectsProvider(Mock(), Mock())
    assert provider.payload(SoundEffectsGenerationRequest(prompt="Bell", duration_seconds=duration)) == {
        "prompt": "Bell", "duration": duration, "audio_format": "mp3",
    }


@pytest.mark.parametrize("key_name", ["FAL_API_KEY", "FAL_KEY"])
def test_registry_credentials_and_factories(monkeypatch: pytest.MonkeyPatch, key_name: str) -> None:
    monkeypatch.delenv("FAL_API_KEY", raising=False)
    monkeypatch.delenv("FAL_KEY", raising=False)
    assert all(spec["status"] == "unconfigured" for spec in registry.list_sound_effects_provider_specs())
    for provider_class in PROVIDERS:
        with pytest.raises(SoundEffectsProviderError, match="FAL_API_KEY or FAL_KEY"):
            registry.get_sound_effects_provider(provider_class.id)
    monkeypatch.setenv(key_name, "test-key")
    assert all(spec["status"] == "available" for spec in registry.list_sound_effects_provider_specs())
    for provider_class in PROVIDERS:
        provider = registry.get_sound_effects_provider(provider_class.id)
        assert provider.model == provider_class.model
        with pytest.raises(SoundEffectsProviderError, match="do not accept"):
            registry.get_sound_effects_provider(provider_class.id, {"unknown": True})


def http_response(data: bytes, content_type: str = "audio/flac") -> Mock:
    headers = Message()
    headers["Content-Type"] = content_type
    headers["x-fal-request-id"] = "http-request"
    response = Mock()
    response.read.return_value = data
    response.headers = headers
    context = Mock()
    context.__enter__ = Mock(return_value=response)
    context.__exit__ = Mock(return_value=False)
    return context


def test_transport_auth_payload_and_download(monkeypatch: pytest.MonkeyPatch) -> None:
    opener = Mock(side_effect=[
        http_response(b'{"audio":{"url":"https://fal.media/clip"}}', "application/json"),
        http_response(b"clip"),
    ])
    monkeypatch.setattr("providers.fal_sound_effects_provider.urlopen", opener)
    transport = FalSoundTransport("private-key")
    result = transport.post("fal-ai/mmaudio-v2/text-to-audio", {"prompt": "Bell"})
    request = opener.call_args_list[0].args[0]
    assert request.full_url == "https://fal.run/fal-ai/mmaudio-v2/text-to-audio"
    assert request.get_header("Authorization") == "Key private-key"
    assert json.loads(request.data) == {"prompt": "Bell"}
    assert result.request_id == "http-request"
    assert transport.download(result.audio.url) == (b"clip", "audio/flac")


@pytest.mark.parametrize("body", [b"not json", b"{}", b'{"audio":{}}', b'{"audio":{"url":""}}'])
def test_transport_normalizes_invalid_responses(monkeypatch: pytest.MonkeyPatch, body: bytes) -> None:
    monkeypatch.setattr("providers.fal_sound_effects_provider.urlopen", Mock(return_value=http_response(body)))
    with pytest.raises(SoundEffectsProviderError, match="invalid audio metadata"):
        FalSoundTransport("key").post("model", {})


@pytest.mark.parametrize("error", [URLError("offline"), TimeoutError(), HTTPError(
    "https://fal.run/model", 422, "invalid", Message(), BytesIO(b"private response"),
)])
def test_transport_normalizes_network_errors(monkeypatch: pytest.MonkeyPatch, error: OSError) -> None:
    monkeypatch.setattr("providers.fal_sound_effects_provider.urlopen", Mock(side_effect=error))
    transport = FalSoundTransport("key")
    with pytest.raises(SoundEffectsProviderError):
        transport.post("model", {})
    with pytest.raises(SoundEffectsProviderError):
        transport.download("https://fal.media/clip")


def test_missing_transport_key_never_sends_request(monkeypatch: pytest.MonkeyPatch) -> None:
    opener = Mock()
    monkeypatch.setattr("providers.fal_sound_effects_provider.urlopen", opener)
    with pytest.raises(SoundEffectsProviderError, match="FAL_API_KEY or FAL_KEY"):
        FalSoundTransport("").post("model", {})
    opener.assert_not_called()
