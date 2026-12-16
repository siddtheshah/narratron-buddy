from __future__ import annotations

import json
from unittest.mock import patch

import httpx
import pytest

from providers.decision_provider import (
    ChoiceQuestion,
    DecisionAttachment,
    DecisionProviderError,
    DecisionRequest,
    PredicateQuestion,
    ScoreQuestion,
)
from providers.gemini_decision_provider import (
    DEFAULT_GEMINI_DECISION_MODEL,
    DEFAULT_GEMINI_DECISIONS_BASE_URL,
    GEMINI_DECISIONS_PATH,
    GeminiDecisionProvider,
)
from providers.registry import (
    DEFAULT_DECISION_PROVIDER_ID,
    get_configured_decision_provider,
    get_decision_provider,
    list_decision_provider_specs,
    resolve_decision_provider_config,
)


def test_gemini_decision_provider_requires_api_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("GOOGLE_API_KEY", raising=False)
    with pytest.raises(
        DecisionProviderError,
        match="GEMINI_API_KEY is not configured for Gemini Decisions",
    ):
        GeminiDecisionProvider()


def test_gemini_decision_provider_validates_constructor_args() -> None:
    with pytest.raises(DecisionProviderError, match="model cannot be empty"):
        GeminiDecisionProvider(model="   ")
    with pytest.raises(DecisionProviderError, match="base_url cannot be empty"):
        GeminiDecisionProvider(base_url=" ")
    with pytest.raises(DecisionProviderError, match="timeout_seconds must be positive"):
        GeminiDecisionProvider(timeout_seconds=0.0)


def test_gemini_decision_provider_batch_predicate_choice_and_score() -> None:
    def handle(request: httpx.Request) -> httpx.Response:
        assert request.method == "POST"
        assert request.url.path == GEMINI_DECISIONS_PATH
        body = json.loads(request.content)
        assert body["model"] == DEFAULT_GEMINI_DECISION_MODEL
        assert body["input"] == "A lantern sways gently above a mossy stone archway with carved runes."
        assert body["questions"] == {
            "has_readable_text": {
                "type": "noul",
                "instructions": "Does the prompt require rendering legible words or lettering?",
            },
            "animation_technique": {
                "type": "choice",
                "instructions": "Select the best animation technique for the scene.",
                "criteria": {
                    "triframe": "triframe",
                    "layered": "layered",
                    "video": "video",
                },
            },
            "music_fit": {
                "type": "score",
                "instructions": "Rate how well the candidate track matches the mood.",
                "criteria": [
                    "weak: Unrelated genre or instrumentation.",
                    "moderate: Compatible mood but imperfect pacing.",
                    "strong: Direct match in mood and instrumentation.",
                ],
            },
        }
        return httpx.Response(
            200,
            headers={"x-goog-request-id": "gem_dec_req_001"},
            json={
                "model": DEFAULT_GEMINI_DECISION_MODEL,
                "answers": {
                    "has_readable_text": {
                        "noul": 0.92,
                        "confidence": 0.95,
                    },
                    "animation_technique": {
                        "choice": "layered",
                        "probabilities": {
                            "triframe": 0.08,
                            "layered": 0.84,
                            "video": 0.08,
                        },
                        "confidence": 0.89,
                    },
                    "music_fit": {
                        "score": 1.65,
                        "legend": {
                            "0": "weak: Unrelated genre or instrumentation.",
                            "1": "moderate: Compatible mood but imperfect pacing.",
                            "2": "strong: Direct match in mood and instrumentation.",
                        },
                        "probabilities": {
                            "0": 0.05,
                            "1": 0.25,
                            "2": 0.70,
                        },
                        "confidence": 0.91,
                    },
                },
                "usage": {
                    "total_input_tokens": 128,
                    "total_output_tokens": 0,
                    "total_tokens": 128,
                },
            },
        )

    with httpx.Client(
        base_url=DEFAULT_GEMINI_DECISIONS_BASE_URL,
        transport=httpx.MockTransport(handle),
    ) as client:
        provider = GeminiDecisionProvider(client=client)
        result = provider.decide(
            DecisionRequest(
                input_text="A lantern sways gently above a mossy stone archway with carved runes.",
                questions=(
                    PredicateQuestion(
                        name="has_readable_text",
                        instructions="Does the prompt require rendering legible words or lettering?",
                    ),
                    ChoiceQuestion(
                        name="animation_technique",
                        instructions="Select the best animation technique for the scene.",
                        choices=("triframe", "layered", "video"),
                    ),
                    ScoreQuestion(
                        name="music_fit",
                        instructions="Rate how well the candidate track matches the mood.",
                        levels=("weak", "moderate", "strong"),
                        level_descriptions={
                            "weak": "Unrelated genre or instrumentation.",
                            "moderate": "Compatible mood but imperfect pacing.",
                            "strong": "Direct match in mood and instrumentation.",
                        },
                    ),
                ),
            )
        )

    assert result.provider == "gemini-decisions"
    assert result.model == DEFAULT_GEMINI_DECISION_MODEL
    assert result.request_id == "gem_dec_req_001"
    assert result.usage["total_input_tokens"] == 128
    assert result.usage["input_tokens"] == 128
    assert result.usage["output_tokens"] == 0

    pred = result.get_predicate("has_readable_text")
    assert pred.probability == pytest.approx(0.92)
    assert pred.passed(0.8) is True
    assert pred.passed(0.95) is False

    choice = result.get_choice("animation_technique")
    assert choice.choice == "layered"
    assert choice.confidence == pytest.approx(0.89)
    assert choice.probabilities == {"triframe": 0.08, "layered": 0.84, "video": 0.08}

    score = result.get_score("music_fit")
    assert score.score == pytest.approx(1.65)
    assert score.confidence == pytest.approx(0.91)
    assert score.probabilities == {"weak": 0.05, "moderate": 0.25, "strong": 0.70}


def test_gemini_decision_provider_multimodal_attachments() -> None:
    def handle(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        assert body["input"] == [
            {"type": "text", "text": "Sir Galahad draws his silver blade."},
            {"type": "image", "data": "iVBORw0K", "mime_type": "image/png"},
            {"type": "document", "data": "JVBERg==", "mime_type": "application/pdf"},
        ]
        return httpx.Response(
            200,
            json={
                "answers": {
                    "ref_kind": {
                        "choice": "character",
                        "probabilities": {"character": 0.96, "scene": 0.04},
                        "confidence": 0.96,
                    }
                },
                "usage": {"total_input_tokens": 300, "total_output_tokens": 0},
            },
        )

    with httpx.Client(
        base_url=DEFAULT_GEMINI_DECISIONS_BASE_URL,
        transport=httpx.MockTransport(handle),
    ) as client:
        provider = GeminiDecisionProvider(client=client)
        answer = provider.choose(
            "Sir Galahad draws his silver blade.",
            "Classify <SirGalahad> as a character or a scene.",
            ("character", "scene"),
            name="ref_kind",
            attachments=(
                DecisionAttachment(data=b"\x89PNG\r\n", mime_type="image/png"),
                DecisionAttachment(data=b"%PDF", mime_type="application/pdf"),
            ),
        )

    assert answer.choice == "character"
    assert answer.confidence == pytest.approx(0.96)


def test_gemini_decision_provider_error_handling() -> None:
    def handle_http_error(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            403,
            json={"error": {"message": "API key not valid.", "status": "PERMISSION_DENIED"}},
        )

    with httpx.Client(
        base_url=DEFAULT_GEMINI_DECISIONS_BASE_URL,
        transport=httpx.MockTransport(handle_http_error),
    ) as client:
        provider = GeminiDecisionProvider(client=client)
        with pytest.raises(
            DecisionProviderError,
            match=r"Gemini decisions request failed \(403\): API key not valid\.",
        ):
            provider.check_predicate("A forest.", "Is it quiet?", name="quiet")

    def handle_missing_answer(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "answers": {
                    "other_question": {"noul": 0.5, "confidence": 0.5},
                }
            },
        )

    with httpx.Client(
        base_url=DEFAULT_GEMINI_DECISIONS_BASE_URL,
        transport=httpx.MockTransport(handle_missing_answer),
    ) as client:
        provider = GeminiDecisionProvider(client=client)
        with pytest.raises(
            DecisionProviderError,
            match="Gemini decisions response omitted answer for question 'quiet'",
        ):
            provider.check_predicate("A forest.", "Is it quiet?", name="quiet")


def test_registry_resolves_gemini_decision_2() -> None:
    with patch.dict("os.environ", {"GEMINI_API_KEY": "test-gem-key"}, clear=True):
        specs = list_decision_provider_specs()
        gemini_spec = next(item for item in specs if item["id"] == "gemini-decisions")
        assert gemini_spec["status"] == "available"
        assert gemini_spec["model"] == DEFAULT_GEMINI_DECISION_MODEL
        assert gemini_spec["model_options"] == ["gemini-decision-2", "gemini-decision-1"]

        provider = get_decision_provider("gemini-decisions")
        assert provider.id == "gemini-decisions"
        assert provider.model == DEFAULT_GEMINI_DECISION_MODEL

        alias_v2 = get_decision_provider("gemini-decision-2")
        assert alias_v2.id == "gemini-decisions"
        assert alias_v2.model == "gemini-decision-2"

        alias_v1 = get_decision_provider("gemini-decision-1")
        assert alias_v1.id == "gemini-decisions"
        assert alias_v1.model == "gemini-decision-1"

        override = get_decision_provider("gemini-decisions", options={"model": "gemini-decision-1"})
        assert override.model == "gemini-decision-1"

    with patch.dict("os.environ", {}, clear=True):
        specs = list_decision_provider_specs()
        gemini_spec = next(item for item in specs if item["id"] == "gemini-decisions")
        assert gemini_spec["status"] == "unconfigured"


def test_configured_decision_provider_reads_central_decisions_section() -> None:
    assert resolve_decision_provider_config({}) == (DEFAULT_DECISION_PROVIDER_ID, {})
    assert resolve_decision_provider_config({"decisions": {"provider": "gemini-decisions", "model": ""}}) == (
        "gemini-decisions",
        {},
    )
    assert resolve_decision_provider_config(
        {"decisions": {"provider": "gemini-decisions", "model": "gemini-decision-1"}}
    ) == ("gemini-decisions", {"model": "gemini-decision-1"})

    with patch.dict("os.environ", {"GEMINI_API_KEY": "test-gem-key"}, clear=True):
        provider = get_configured_decision_provider(
            {"decisions": {"provider": "gemini-decisions", "model": "gemini-decision-1"}}
        )
        assert provider.id == "gemini-decisions"
        assert provider.model == "gemini-decision-1"

    with pytest.raises(DecisionProviderError, match="decisions config must be a mapping"):
        resolve_decision_provider_config({"decisions": "gemini-decisions"})

    with pytest.raises(DecisionProviderError, match="decisions.options config must be a mapping"):
        resolve_decision_provider_config({"decisions": {"provider": "gemini-decisions", "options": "bad"}})
