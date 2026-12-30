"""Gemini implementation of the shared text-response-provider contract."""

from __future__ import annotations

import hashlib
import logging
import os
import time
from copy import deepcopy
from dataclasses import dataclass
from threading import Lock
from typing import Any

from google import genai
from google.genai import types
from pydantic import TypeAdapter

from providers.text_response_provider import (
    TextResponseProvider,
    TextResponseProviderError,
    TextResponseRequest,
    TextResponseResult,
)

logger = logging.getLogger(__name__)

# Vertex AI explicit caching requires >= 4,096 tokens on gemini-3.5-flash-lite.
# Story prompts run up to ~4.8 characters per token, so leave headroom: a cache request
# below the token minimum is rejected and fails the turn.
DEFAULT_MIN_CACHE_CHARS = 24_000
DEFAULT_CACHE_REFRESH_DELTA_CHARS = 16_000
_CACHE_EXPIRY_MARGIN_SECONDS = 30.0
MODELS_WITHOUT_EXPLICIT_CACHING: frozenset[str] = frozenset({"gemini-4-helium"})
# Models served on the Gemini Developer API rather than Vertex AI.
GEMINI_API_ONLY_MODELS: frozenset[str] = frozenset({"gemini-4-helium"})


@dataclass(frozen=True)
class _CachedPrefixEntry:
    name: str
    model: str
    system_instruction_hash: str
    prefix: str
    expires_at_monotonic: float


class GeminiTextResponseProvider(TextResponseProvider):
    id = "gemini-2-5"
    display_name = "Gemini 2.5 Flash-Lite Text (Vertex AI)"

    def __init__(
        self,
        model: str = "gemini-2.5-flash-lite",
        client: Any = None,
        project: str | None = None,
        location: str | None = None,
        min_cache_chars: int = DEFAULT_MIN_CACHE_CHARS,
        cache_refresh_delta_chars: int = DEFAULT_CACHE_REFRESH_DELTA_CHARS,
        api_key_client: Any = None,
    ):
        self.model = model
        self._min_cache_chars = min_cache_chars
        self._cache_refresh_delta_chars = cache_refresh_delta_chars
        self._caches: dict[str, _CachedPrefixEntry] = {}
        self._cache_lock = Lock()
        self._api_key: str | None = os.getenv("GEMINI_API_KEY") or os.getenv("GOOGLE_API_KEY")
        self._api_key_client: Any = api_key_client
        self._client_injected: bool = client is not None
        self._using_vertex: bool = True
        if client is None:
            project_id = (
                project
                or os.getenv("GOOGLE_CLOUD_PROJECT")
                or os.getenv("GCP_PROJECT")
                or os.getenv("GOOGLE_PROJECT_ID")
            )
            loc = (
                location
                or os.getenv("GOOGLE_CLOUD_LOCATION")
                or os.getenv("VERTEX_LOCATION")
                or "us-central1"
            )
            has_creds = bool(os.getenv("GOOGLE_APPLICATION_CREDENTIALS"))

            if not project_id and not self._api_key and not has_creds:
                raise TextResponseProviderError(
                    "GOOGLE_CLOUD_PROJECT or Vertex AI credentials are not configured for Gemini Text Response."
                )

            if project_id:
                client_kwargs: dict[str, Any] = {"vertexai": True, "project": project_id}
                if loc:
                    client_kwargs["location"] = loc
                self._using_vertex = True
            elif self._api_key:
                client_kwargs = {"api_key": self._api_key}
                self._using_vertex = False
            else:
                client_kwargs = {"vertexai": True}
                if loc:
                    client_kwargs["location"] = loc
                self._using_vertex = True

            try:
                client = genai.Client(**client_kwargs)
            except Exception as exc:
                raise TextResponseProviderError(f"Failed to initialize Vertex AI client: {exc}") from exc
            if not self._using_vertex and self._api_key_client is None:
                self._api_key_client = client
        self.client = client

    def _resolve_client(self, model: str) -> tuple[Any, bool]:
        """Return ``(client, is_gemini_api)`` for ``model``."""
        if model in GEMINI_API_ONLY_MODELS:
            if self._api_key_client is not None:
                return self._api_key_client, True
            if self._client_injected:
                return self.client, True
            if not self._using_vertex:
                return self.client, True
            if not self._api_key:
                raise TextResponseProviderError(
                    f"GEMINI_API_KEY or GOOGLE_API_KEY is required for Gemini API model '{model}'."
                )
            try:
                self._api_key_client = genai.Client(api_key=self._api_key)
            except Exception as exc:
                raise TextResponseProviderError(
                    f"Failed to initialize Gemini API client for model '{model}': {exc}"
                ) from exc
            return self._api_key_client, True
        return self.client, not self._using_vertex



    @staticmethod
    def _hash_text(text: str) -> str:
        return hashlib.sha256(text.encode("utf-8")).hexdigest()

    def _delete_remote_cache(self, name: str) -> None:
        try:
            self.client.caches.delete(name=name)
        except Exception as exc:
            logger.warning("Failed to delete Gemini cached content %s: %s", name, exc)

    def delete_cache(self, cache_key: str) -> None:
        with self._cache_lock:
            entry = self._caches.pop(cache_key, None)
        if entry is not None:
            self._delete_remote_cache(entry.name)

    def close(self) -> None:
        with self._cache_lock:
            entries = list(self._caches.values())
            self._caches.clear()
        for entry in entries:
            self._delete_remote_cache(entry.name)

    def _resolve_cached_prompt(
        self, request: TextResponseRequest, model: str
    ) -> tuple[str | None, str]:
        """Return ``(cached_content_name, effective_prompt)`` for cache-enabled requests."""
        if not request.cache_key or not request.cache_prefix:
            return None, request.prompt
        if model in MODELS_WITHOUT_EXPLICIT_CACHING:
            return None, request.prompt

        prefix = request.cache_prefix
        sys_inst = request.system_instruction or ""
        sys_hash = self._hash_text(sys_inst)
        now = time.monotonic()

        with self._cache_lock:
            existing = self._caches.get(request.cache_key)
            if (
                existing is not None
                and existing.model == model
                and existing.system_instruction_hash == sys_hash
                and now < existing.expires_at_monotonic - _CACHE_EXPIRY_MARGIN_SECONDS
                and prefix.startswith(existing.prefix)
                and (len(prefix) - len(existing.prefix)) < self._cache_refresh_delta_chars
            ):
                tail = request.prompt[len(existing.prefix):].lstrip("\n")
                if tail.strip():
                    logger.debug(
                        "Reusing Gemini cache key=%s name=%s delta_chars=%d",
                        request.cache_key,
                        existing.name,
                        len(prefix) - len(existing.prefix),
                    )
                    return existing.name, tail
                return None, request.prompt

            stale = self._caches.pop(request.cache_key, None)

        if stale is not None:
            self._delete_remote_cache(stale.name)

        if len(sys_inst) + len(prefix) < self._min_cache_chars:
            return None, request.prompt

        tail = request.prompt[len(prefix):].lstrip("\n")
        if not tail.strip():
            return None, request.prompt

        cache_config_kwargs: dict[str, Any] = {
            "display_name": f"narratron-{request.cache_key[:48]}",
            "contents": [
                types.Content(role="user", parts=[types.Part.from_text(text=prefix)])
            ],
            "ttl": f"{request.cache_ttl_seconds}s",
        }
        if sys_inst:
            cache_config_kwargs["system_instruction"] = sys_inst

        try:
            created = self.client.caches.create(
                model=model,
                config=types.CreateCachedContentConfig(**cache_config_kwargs),
            )
        except Exception as exc:
            raise TextResponseProviderError(f"Gemini cache creation failed: {exc}") from exc

        if not created.name:
            raise TextResponseProviderError("Gemini cache creation returned no cache name.")

        entry = _CachedPrefixEntry(
            name=created.name,
            model=model,
            system_instruction_hash=sys_hash,
            prefix=prefix,
            expires_at_monotonic=time.monotonic() + float(request.cache_ttl_seconds),
        )
        with self._cache_lock:
            previous = self._caches.get(request.cache_key)
            self._caches[request.cache_key] = entry
        if previous is not None and previous.name != entry.name:
            self._delete_remote_cache(previous.name)

        logger.info(
            "Created Gemini cache key=%s name=%s prefix_chars=%d sys_chars=%d ttl=%ds",
            request.cache_key,
            entry.name,
            len(prefix),
            len(sys_inst),
            request.cache_ttl_seconds,
        )
        return entry.name, tail

    def generate(self, request: TextResponseRequest) -> TextResponseResult:
        model = request.model or self.model
        client, is_gemini_api = self._resolve_client(model)
        cached_content_name, effective_prompt = self._resolve_cached_prompt(request, model)

        config_kwargs: dict[str, Any] = {}
        if cached_content_name is not None:
            config_kwargs["cached_content"] = cached_content_name
        elif request.system_instruction:
            config_kwargs["system_instruction"] = request.system_instruction
        if request.temperature is not None:
            config_kwargs["temperature"] = request.temperature
        if request.max_output_tokens is not None:
            config_kwargs["max_output_tokens"] = request.max_output_tokens
        if request.stop_sequences:
            config_kwargs["stop_sequences"] = list(request.stop_sequences)

        schema = request.response_json_schema or request.response_schema
        if schema is not None:
            config_kwargs["response_mime_type"] = "application/json"
            if request.response_json_schema is not None:
                config_kwargs["response_json_schema"] = deepcopy(request.response_json_schema)
            elif is_gemini_api:
                # Gemini Developer API rejects additional_properties in response_schema.
                config_kwargs["response_json_schema"] = deepcopy(
                    TypeAdapter(request.response_schema).json_schema()
                )
            else:
                # google-genai normalizes a dict schema in place before sending it.
                # Keep the request's original JSON Schema for local validation.
                config_kwargs["response_schema"] = deepcopy(request.response_schema)


        config = types.GenerateContentConfig(**config_kwargs) if config_kwargs else None
        contents: Any = effective_prompt
        if request.attachments:
            contents = [effective_prompt]
            contents.extend(
                types.Part.from_bytes(data=attachment.data, mime_type=attachment.mime_type)
                for attachment in request.attachments
            )

        try:
            kwargs: dict[str, Any] = {
                "model": model,
                "contents": contents,
            }
            if config:
                kwargs["config"] = config
            response = client.models.generate_content(**kwargs)
        except Exception as exc:
            raise TextResponseProviderError(f"Gemini text request failed: {exc}") from exc

        text = self._extract_text(response)

        if not text:
            raise TextResponseProviderError(self._failure_message(response))

        parsed = None
        if schema is not None:
            parsed = self.validate_structured_response(schema, text)


        finish_reason = self._extract_finish_reason(response)
        usage = self._extract_usage(response)
        request_id = getattr(response, "response_id", None) or getattr(response, "request_id", None)

        return TextResponseResult(
            text=text,
            provider=self.id,
            model=request.model or self.model,
            request_id=request_id,
            finish_reason=finish_reason,
            usage=usage,
            parsed=parsed,
        )


    @classmethod
    def _extract_text(cls, response: Any) -> str | None:
        if response is None:
            return None

        # Handle streaming responses or iterables of chunks
        if hasattr(response, "__iter__") and not isinstance(response, (dict, str, bytes, tuple, list)):
            chunks: list[str] = []
            try:
                for chunk in response:
                    chunk_text = cls._extract_single_response_text(chunk)
                    if chunk_text:
                        chunks.append(chunk_text)
                if chunks:
                    return "".join(chunks)
            except Exception:
                pass

        return cls._extract_single_response_text(response)

    @classmethod
    def _extract_single_response_text(cls, response: Any) -> str | None:
        # Check candidates first to ensure we collect all parts across candidates
        candidates = getattr(response, "candidates", None) or []
        if isinstance(response, dict):
            candidates = response.get("candidates", [])

        collected_texts: list[str] = []
        for candidate in candidates:
            content = candidate.get("content") if isinstance(candidate, dict) else getattr(candidate, "content", None)
            parts = content.get("parts") if isinstance(content, dict) else getattr(content, "parts", None)
            for part in parts or []:
                part_text = part.get("text") if isinstance(part, dict) else getattr(part, "text", None)
                if part_text:
                    collected_texts.append(part_text)

        if collected_texts:
            return "".join(collected_texts)

        # Fallback to response.text if candidates list was empty or unstructured
        try:
            text = getattr(response, "text", None)
            if isinstance(text, str) and text.strip():
                return text
        except Exception:
            pass

        return None


    @staticmethod
    def _extract_finish_reason(response: Any) -> str | None:
        candidates = getattr(response, "candidates", None) or []
        if candidates:
            candidate = candidates[0]
            reason = candidate.get("finish_reason") if isinstance(candidate, dict) else getattr(candidate, "finish_reason", None)
            if reason:
                return str(reason)
        return None

    @staticmethod
    def _failure_message(response: Any) -> str:
        candidates = getattr(response, "candidates", None) or []
        if candidates:
            candidate = candidates[0]
            reason = candidate.get("finish_reason") if isinstance(candidate, dict) else getattr(candidate, "finish_reason", None)
            if reason:
                return f"Gemini returned no text response (finish reason: {reason})."
        return "Gemini returned no text response content."

    @staticmethod
    def _extract_usage(response: Any) -> dict[str, Any]:
        metadata = getattr(response, "usage_metadata", None)
        if metadata is None:
            return {}
        if hasattr(metadata, "model_dump"):
            return metadata.model_dump(exclude_none=True)
        if isinstance(metadata, dict):
            return dict(metadata)
        return {key: value for key, value in vars(metadata).items() if not key.startswith("_")}
