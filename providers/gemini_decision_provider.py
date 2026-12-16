"""Gemini Decisions API (/v1beta/decisions) implementation of DecisionProvider."""

from __future__ import annotations

import base64
import os

import httpx
from pydantic import BaseModel, ConfigDict, Field, JsonValue, ValidationError

from providers.decision_provider import (
    DecisionAnswer,
    DecisionProvider,
    DecisionProviderError,
    DecisionQuestion,
    DecisionRequest,
    DecisionResult,
    DecisionWireAnswer,
)

DEFAULT_GEMINI_DECISION_MODEL = "gemini-decision-2"
DEFAULT_GEMINI_DECISIONS_BASE_URL = "https://generativelanguage.googleapis.com"
GEMINI_DECISIONS_PATH = "/v1beta/decisions"


class GeminiApiErrorDetail(BaseModel):
    """Error detail payload returned by Google Generative Language REST endpoints."""

    model_config = ConfigDict(extra="ignore")

    message: str | None = None
    status: str | None = None


class GeminiApiErrorEnvelope(BaseModel):
    """Top-level error envelope returned by Google Generative Language REST endpoints."""

    model_config = ConfigDict(extra="ignore")

    error: GeminiApiErrorDetail | None = None


class GeminiDecisionWireAnswer(BaseModel):
    """Single question answer returned by POST /v1beta/decisions."""

    model_config = ConfigDict(extra="ignore")

    noul: float | None = None
    choice: str | None = None
    score: float | None = None
    probabilities: dict[str, float] | None = None
    legend: dict[str, str] | None = None
    confidence: float | None = None

    def to_normalized_answer(self, question: DecisionQuestion) -> DecisionWireAnswer:
        normalized_probabilities = question.normalize_gemini_probabilities(
            self.probabilities or {}
        )
        return DecisionWireAnswer(
            type=question.question_type,
            name=question.name,
            probability=self.noul,
            choice=self.choice,
            score=self.score,
            probabilities=normalized_probabilities,
            confidence=self.confidence,
        )


class GeminiDecisionsWireResponse(BaseModel):
    """Wire schema returned by POST /v1beta/decisions."""

    model_config = ConfigDict(extra="ignore")

    id: str | None = None
    model: str | None = None
    answers: dict[str, GeminiDecisionWireAnswer] = Field(default_factory=dict)
    usage: dict[str, JsonValue] | None = None


class GeminiDecisionProvider(DecisionProvider):
    """Evaluates predicate, choice, and score questions via Gemini's /v1beta/decisions endpoint."""

    id = "gemini-decisions"
    display_name = f"Gemini Decisions ({DEFAULT_GEMINI_DECISION_MODEL})"

    def __init__(
        self,
        model: str = DEFAULT_GEMINI_DECISION_MODEL,
        client: httpx.Client | None = None,
        *,
        base_url: str = DEFAULT_GEMINI_DECISIONS_BASE_URL,
        timeout_seconds: float = 30.0,
    ) -> None:
        if not model or not model.strip():
            raise DecisionProviderError("Gemini decision model cannot be empty.")
        if not base_url or not base_url.strip():
            raise DecisionProviderError("Gemini decisions base_url cannot be empty.")
        if timeout_seconds <= 0.0:
            raise DecisionProviderError("Gemini decisions timeout_seconds must be positive.")

        self.model = model.strip()
        if client is None:
            api_key = os.getenv("GEMINI_API_KEY") or os.getenv("GOOGLE_API_KEY")
            if not api_key:
                raise DecisionProviderError(
                    "GEMINI_API_KEY is not configured for Gemini Decisions."
                )
            client = httpx.Client(
                base_url=base_url.rstrip("/"),
                headers={
                    "x-goog-api-key": api_key,
                    "Content-Type": "application/json",
                },
                timeout=timeout_seconds,
            )
        self.client = client

    def decide(self, request: DecisionRequest) -> DecisionResult:
        target_model = (request.model or self.model).strip()
        if not target_model:
            raise DecisionProviderError("Gemini decision model cannot be empty.")

        body = self.build_request_payload(request, target_model)

        try:
            http_response = self.client.post(GEMINI_DECISIONS_PATH, json=body)
        except httpx.HTTPError as exc:
            raise DecisionProviderError(f"Gemini decisions request failed: {exc}") from exc

        if http_response.is_error:
            detail = self._extract_error_detail(http_response)
            raise DecisionProviderError(
                f"Gemini decisions request failed ({http_response.status_code}): {detail}"
            )

        try:
            wire_response = GeminiDecisionsWireResponse.model_validate(http_response.json())
        except (ValueError, ValidationError) as exc:
            raise DecisionProviderError(
                f"Gemini decisions returned an invalid response payload: {exc}"
            ) from exc

        if not wire_response.answers:
            raise DecisionProviderError("Gemini returned no decision answers.")

        parsed_answers: dict[str, DecisionAnswer] = {}
        for question in request.questions:
            wire_answer = wire_response.answers.get(question.name)
            if wire_answer is None:
                raise DecisionProviderError(
                    f"Gemini decisions response omitted answer for question '{question.name}'."
                )
            normalized = wire_answer.to_normalized_answer(question)
            parsed_answers[question.name] = question.parse_wire_answer(normalized)

        usage: dict[str, JsonValue] = (
            dict(wire_response.usage) if wire_response.usage is not None else {}
        )
        if "input_tokens" not in usage and "total_input_tokens" in usage:
            usage["input_tokens"] = usage["total_input_tokens"]
        if "output_tokens" not in usage and "total_output_tokens" in usage:
            usage["output_tokens"] = usage["total_output_tokens"]

        request_id = (
            http_response.headers.get("x-request-id")
            or http_response.headers.get("x-goog-request-id")
            or wire_response.id
        )
        return DecisionResult(
            provider=self.id,
            model=wire_response.model or target_model,
            answers=parsed_answers,
            request_id=request_id,
            usage=usage,
        )

    @classmethod
    def build_request_payload(
        cls,
        request: DecisionRequest,
        model: str,
    ) -> dict[str, JsonValue]:
        """Serialize a DecisionRequest into the Gemini /v1beta/decisions JSON body."""
        return {
            "model": model,
            "input": cls._build_input_payload(request),
            "questions": {
                question.name: question.to_gemini_wire_dict()
                for question in request.questions
            },
        }

    @staticmethod
    def _build_input_payload(request: DecisionRequest) -> JsonValue:
        if not request.attachments:
            return request.input_text
        parts: list[JsonValue] = [
            {
                "type": "text",
                "text": request.input_text,
            }
        ]
        for attachment in request.attachments:
            encoded = base64.b64encode(attachment.data).decode("ascii")
            mime_prefix = attachment.mime_type.split("/", 1)[0].strip().lower()
            part_type = (
                mime_prefix
                if mime_prefix in ("image", "audio", "video")
                else "document"
            )
            parts.append(
                {
                    "type": part_type,
                    "data": encoded,
                    "mime_type": attachment.mime_type,
                }
            )
        return parts

    @staticmethod
    def _extract_error_detail(response: httpx.Response) -> str:
        try:
            envelope = GeminiApiErrorEnvelope.model_validate(response.json())
        except (ValueError, ValidationError):
            text = response.text.strip()
            return text or response.reason_phrase
        if envelope.error is not None and envelope.error.message:
            return envelope.error.message
        text = response.text.strip()
        return text or response.reason_phrase
