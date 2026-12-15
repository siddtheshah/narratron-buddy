from pathlib import Path
from unittest.mock import Mock

import pytest
from fastapi.testclient import TestClient

from providers import (
    SoundEffectsGenerationResult,
    SoundEffectsProvider,
    SoundEffectsProviderError,
)
from testlab import server
from testlab.benchmarks import sound_effects_benchmark as effects
from providers.fal_sound_effects_provider import FalSoundResponse


@pytest.fixture
def client(monkeypatch: pytest.MonkeyPatch) -> TestClient:
    monkeypatch.setattr(server, "_effect_runs", {})
    monkeypatch.setattr(
        server,
        "list_sound_effects_provider_specs",
        lambda: [
            {"id": "demo", "name": "Demo", "status": "available"},
            {"id": "missing", "name": "Missing", "status": "unconfigured"},
        ],
    )
    return TestClient(server.app)


def test_comparison_continues_after_failure(tmp_path: Path) -> None:
    provider = Mock(spec=SoundEffectsProvider)
    provider.generate.side_effect = [
        SoundEffectsProviderError("offline"),
        RuntimeError("private"),
        SoundEffectsGenerationResult(b"clip", "audio/wav", "a", "model"),
        SoundEffectsGenerationResult(b"clip", "audio/wav", "b", "model"),
    ]
    run = effects.EffectRun(
        ["a", "b"], [effects.PROMPTS[0]], 2, Mock(return_value=provider)
    )
    before = run.snapshot()
    run.execute(tmp_path)
    assert before["items"] == []
    assert run.snapshot()["status"] == "completed"
    assert [item.provider_id for item in run.items] == ["a", "b", "a", "b"]
    assert run.items[0].error == "offline"
    assert run.items[1].error and "private" not in run.items[1].error
    assert len(list(tmp_path.glob("*.wav"))) == 2


API = "/api/sound-effects-benchmark"


def test_fal_catalog_and_comparison(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("FAL_KEY", "test-key")
    monkeypatch.delenv("FAL_API_KEY", raising=False)
    monkeypatch.setattr(server, "_effect_runs", {})
    monkeypatch.setattr(server, "EFFECT_OUTPUT", tmp_path)
    post = Mock(return_value=FalSoundResponse(audio={"url": "https://fal.media/clip"}))
    monkeypatch.setattr("providers.fal_sound_effects_provider.FalSoundTransport.post", post)
    monkeypatch.setattr(
        "providers.fal_sound_effects_provider.FalSoundTransport.download",
        Mock(return_value=(b"clip", "application/octet-stream")),
    )
    with TestClient(server.app) as fal_client:
        catalog = fal_client.get(API + "/catalog").json()
        assert len(catalog["providers"]) == 4
        selected = [p for p in catalog["providers"] if p["default_selected"]]
        assert [p["model"] for p in selected] == ["sonilo/v1.1/text-to-sound-effects"]
        assert all(p["status"] == "available" for p in catalog["providers"])
        response = fal_client.post(API + "/runs", json={
            "provider_ids": [p["id"] for p in catalog["providers"]], "prompt_ids": ["rain"],
        })
        assert response.status_code == 200
        run = fal_client.get(API + "/runs/" + response.json()["run_id"]).json()
        assert run["status"] == "completed"
        assert all(item["audio_url"] and item["error"] is None for item in run["items"])
        assert {p.suffix for p in tmp_path.iterdir()} == {".mp3", ".flac"}
        assert post.call_count == 4


def test_catalog_and_validation(client: TestClient) -> None:
    assert "/sound-effects-benchmark" in client.get("/").text
    assert "Sound Effects Bench" in client.get("/sound-effects-benchmark").text
    catalog = client.get(API + "/catalog").json()
    assert catalog["providers"][0]["id"] == "demo"
    assert any(p["loop"] for p in catalog["prompts"])
    assert client.get(API + "/runs/missing").status_code == 404
    for body in [
        {"provider_ids": ["missing"], "prompt_ids": ["rain"]},
        {"provider_ids": ["demo"], "prompt_ids": ["unknown"]},
        {"provider_ids": ["demo"], "custom_prompt": " "},
    ]:
        assert client.post(API + "/runs", json=body).status_code == 400
    assert (
        client.post(
            API + "/runs", json={"provider_ids": ["demo"], "duration_seconds": 0}
        ).status_code
        == 422
    )


def test_run_and_playback(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    provider = Mock(spec=SoundEffectsProvider)
    provider.generate.return_value = SoundEffectsGenerationResult(
        b"clip", "audio/mpeg", "demo", "v1"
    )
    monkeypatch.setattr(
        server, "get_sound_effects_provider", Mock(return_value=provider)
    )
    response = client.post(
        API + "/runs",
        json={
            "provider_ids": ["demo"],
            "prompt_ids": ["rain"],
            "custom_prompt": " Click ",
            "duration_seconds": 1.5,
        },
    )
    run_id = response.json()["run_id"]
    run = client.get(f"{API}/runs/{run_id}").json()
    assert run["status"] == "completed"
    assert run["total"] == 2
    requests = [call.args[0] for call in provider.generate.call_args_list]
    assert requests[0].loop
    assert requests[1].prompt == "Click"
    assert requests[1].duration_seconds == 1.5
    for item in run["items"]:
        url = item["audio_url"]
        try:
            audio = client.get(url)
            assert audio.content == b"clip"
            assert audio.headers["content-type"] == "audio/mpeg"
            assert item["latency_ms"] >= 0
        finally:
            (server.EFFECT_OUTPUT / Path(url).name).unlink()
