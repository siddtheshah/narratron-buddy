from fastapi.testclient import TestClient

from testlab.benchmarks.animation_benchmark import animation_prompt_catalog, get_animation_prompt
from testlab.server import app


def test_animation_benchmark_catalog_has_default_prompts():
    assert {item["id"] for item in animation_prompt_catalog()} >= {"forest-path", "coastal-light", "mountain-bridge"}
    assert "forest" in get_animation_prompt("forest-path").prompt


def test_animation_benchmark_routes():
    client = TestClient(app)
    assert client.get("/animation-benchmark").status_code == 200
    catalog = client.get("/api/animation-benchmark/catalog")
    assert catalog.status_code == 200
    assert catalog.json()["prompts"][0]["id"] == "forest-path"
    assert [provider["id"] for provider in catalog.json()["decomposition_providers"]] == [
        "fal-qwen-image-layered", "gemini-nano-banana-3",
    ]


def test_animation_benchmark_validates_required_input():
    response = TestClient(app).post("/api/animation-benchmark/runs", json={})
    assert response.status_code == 400


def test_animation_benchmark_rejects_unknown_decomposition_provider() -> None:
    response = TestClient(app).post("/api/animation-benchmark/runs", json={
        "provider_id": "gemini",
        "prompt_id": "forest-path",
        "decomposition_provider_id": "unknown",
    })
    assert response.status_code == 400
    assert response.json()["detail"] == "Unknown decomposition provider."


def test_generic_websocket_fallback_accepts_connection():
    client = TestClient(app)
    with client.websocket_connect("/ws?clientId=fb83c52d027d457ab5c535e0067c2540") as websocket:
        assert websocket is not None

