"""Small, provider-neutral contract for text generation and benchmarking."""

from __future__ import annotations

import json
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any, Mapping, Sequence

from pydantic import BaseModel, TypeAdapter


class TextResponseProviderError(RuntimeError):
    """A provider-normalized text response failure safe to show in diagnostics."""


@dataclass(frozen=True)
class TextResponseAttachment:
    """Binary input supplied alongside a text-generation prompt."""

    data: bytes
    mime_type: str


def parse_and_validate_structured_response(schema: Any, text: str) -> Any:
    """Parse JSON text and validate against the supplied structured schema."""
    if schema is None:
        return None

    clean_text = text.strip() if text else ""
    if clean_text.startswith("```"):
        lines = clean_text.splitlines()
        if lines and lines[0].startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].startswith("```"):
            lines = lines[:-1]
        clean_text = "\n".join(lines).strip()

    if not clean_text:
        raise TextResponseProviderError("Response text is empty; cannot validate against structured schema.")

    try:
        data = json.loads(clean_text)
    except Exception as exc:
        raise TextResponseProviderError(f"Response is not valid JSON for structured schema: {exc}") from exc

    if isinstance(schema, type) and issubclass(schema, BaseModel):
        try:
            return schema.model_validate(data)
        except Exception as exc:
            raise TextResponseProviderError(f"Response failed schema validation for {schema.__name__}: {exc}") from exc

    if isinstance(schema, type):
        try:
            adapter = TypeAdapter(schema)
            return adapter.validate_python(data)
        except Exception as exc:
            raise TextResponseProviderError(f"Response failed schema validation for {schema}: {exc}") from exc

    if isinstance(schema, dict):
        try:
            import jsonschema

            jsonschema.validate(instance=data, schema=schema)
            return data
        except ImportError:
            required = schema.get("required", [])
            if isinstance(data, dict) and isinstance(required, (list, tuple)):
                for req_key in required:
                    if req_key not in data:
                        raise TextResponseProviderError(f"Response missing required schema field: '{req_key}'")
            return data
        except Exception as exc:
            raise TextResponseProviderError(f"Response failed JSON schema validation: {exc}") from exc

    if callable(schema):
        try:
            return schema(data)
        except Exception as exc:
            raise TextResponseProviderError(f"Response failed custom schema validation: {exc}") from exc

    return data


@dataclass(frozen=True)
class TextResponseRequest:
    prompt: str
    model: str | None = None
    system_instruction: str | None = None
    temperature: float | None = None
    max_output_tokens: int | None = None
    stop_sequences: Sequence[str] = ()
    response_schema: type[BaseModel] | Any | None = None
    response_json_schema: Mapping[str, Any] | None = None
    attachments: Sequence[TextResponseAttachment] = ()
    cache_key: str | None = None
    cache_prefix: str | None = None
    cache_ttl_seconds: int = 900

    def __post_init__(self) -> None:
        if not self.prompt or not self.prompt.strip():
            raise ValueError("Text response prompt cannot be empty.")
        if self.temperature is not None and (self.temperature < 0.0 or self.temperature > 2.0):
            raise ValueError("Temperature must be between 0.0 and 2.0.")
        if self.max_output_tokens is not None and self.max_output_tokens <= 0:
            raise ValueError("max_output_tokens must be positive.")
        if self.response_schema is not None and self.response_json_schema is not None:
            raise ValueError("Specify either response_schema or response_json_schema, not both.")
        if self.cache_ttl_seconds <= 0:
            raise ValueError("cache_ttl_seconds must be positive.")
        if self.cache_prefix is not None and not self.cache_key:
            raise ValueError("cache_key is required when cache_prefix is specified.")
        if self.cache_prefix is not None and not self.prompt.startswith(self.cache_prefix):
            raise ValueError("Text response prompt must start with cache_prefix.")
        for attachment in self.attachments:
            if not isinstance(attachment, TextResponseAttachment):
                raise ValueError("Text response attachments must be TextResponseAttachment instances.")
            if not attachment.data or not attachment.mime_type.strip():
                raise ValueError("Text response attachments require data and mime_type.")



@dataclass(frozen=True)
class TextResponseResult:
    text: str
    provider: str
    model: str
    request_id: str | None = None
    finish_reason: str | None = None
    usage: Mapping[str, Any] = field(default_factory=dict)
    parsed: Any | None = None


class TextResponseProvider(ABC):
    """An adapter that turns one request into a generated text response."""

    id: str
    display_name: str
    model: str

    @abstractmethod
    def generate(self, request: TextResponseRequest) -> TextResponseResult:
        """Generate text or raise :class:`TextResponseProviderError`."""

    def validate_structured_response(self, schema: Any, text: str) -> Any:
        """Helper to parse and validate text against a structured schema."""
        return parse_and_validate_structured_response(schema, text)

    def delete_cache(self, cache_key: str) -> None:
        """Release any provider-managed prompt cache associated with ``cache_key``."""
        return None

    def close(self) -> None:
        """Release any provider-managed resources, including active prompt caches."""
        return None
