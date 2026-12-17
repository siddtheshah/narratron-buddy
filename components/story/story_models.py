"""Model configuration shared by independent story modules."""

from __future__ import annotations

from collections.abc import AsyncGenerator
import asyncio
import logging
from typing import Optional

import httpx
from google import genai
from google.genai.errors import ServerError
from google.genai import types
from google.adk.models.google_llm import Gemini
from google.adk.models.llm_request import LlmRequest
from google.adk.models.llm_response import LlmResponse
from pydantic import BaseModel, Field, PrivateAttr, ValidationError


logger = logging.getLogger(__name__)


STORY_REQUEST_TIMEOUT = 60.0
STORY_STAGE_TIMEOUT = 180.0
DEFAULT_COMPACTION_TRIGGER_TOKENS = 10_000
DEFAULT_COMPACTION_TARGET_TOKENS = 5_000
DEFAULT_STORY_PLANNING_STYLE = "balanced, consequence-driven, and player-agency-first"


class VertexGemini(Gemini):
    """Gemini model with a client cache isolated per event loop."""

    project_id: Optional[str] = None
    location: Optional[str] = None
    http_options: Optional[types.HttpOptions] = None
    enterprise: bool = False
    # Malformed responses and transient failures share one request budget.
    request_retries: int = 2
    request_timeout: float | None = None
    final_schema: type[BaseModel] | None = Field(default=None, exclude=True)
    _client_cache: dict[asyncio.AbstractEventLoop | None, genai.Client] = PrivateAttr(default_factory=dict)

    @property
    def api_client(self) -> genai.Client:
        try:
            loop: asyncio.AbstractEventLoop | None = asyncio.get_running_loop()
        except RuntimeError:
            loop = None
        if loop not in self._client_cache:
            kwargs: dict[str, str | bool | types.HttpOptions] = {}
            if self.project_id:
                kwargs["project"] = self.project_id
            if self.location:
                kwargs["location"] = self.location
            if self.http_options:
                kwargs["http_options"] = self.http_options
            if kwargs:
                # ``enterprise`` is the current SDK spelling for the Vertex
                # backend. Keep the legacy flag for existing story consumers
                # unless a caller explicitly opts in to Enterprise.
                kwargs["enterprise" if self.enterprise else "vertexai"] = True
            logger.debug(
                "[VertexGemini] Creating genai.Client for loop (model=%s, project=%s, location=%s, enterprise=%s)",
                self.model,
                self.project_id,
                self.location,
                self.enterprise,
            )
            self._client_cache[loop] = genai.Client(**kwargs)
        return self._client_cache[loop]

    async def generate_content_async(
        self, llm_request: LlmRequest, stream: bool = False,
    ) -> AsyncGenerator[LlmResponse, None]:
        if stream:
            async for response in super().generate_content_async(llm_request, stream=True):
                yield response
            return
        max_attempts = max(1, self.request_retries + 1)
        for attempt in range(max_attempts):
            responses: list[LlmResponse] = []
            # Buffer a complete non-streaming request before exposing tool
            # calls to ADK. Retrying here never replays earlier tool effects.
            try:
                async with asyncio.timeout(self.request_timeout):
                    async for response in super().generate_content_async(llm_request, stream=False):
                        responses.append(response)
            except (TimeoutError, httpx.TransportError, ServerError) as exc:
                if self.request_timeout is None or attempt + 1 >= max_attempts:
                    raise
                delay = 2 ** attempt
                logger.warning(
                    "[VertexGemini] %r on request %d/%d (model=%s), retrying in %ds",
                    exc, attempt + 1, max_attempts, self.model, delay,
                )
                await asyncio.sleep(delay)
                continue
            malformed = any(
                resp.error_code == "MALFORMED_FUNCTION_CALL"
                or resp.finish_reason == types.FinishReason.MALFORMED_FUNCTION_CALL
                for resp in responses
            )
            if self.final_schema is not None and not malformed:
                # ADK validates final text before the runner emits an event.
                # Catch text imitating a tool call here, while we can still
                # retry this continuation with the actual tool results intact.
                try:
                    for response in responses:
                        if response.error_code or response.content is None:
                            continue
                        parts = response.content.parts or []
                        if any(part.function_call is not None for part in parts):
                            continue
                        text = "".join(part.text or "" for part in parts if not part.thought)
                        self.final_schema.model_validate_json(text)
                except ValidationError:
                    if attempt + 1 >= max_attempts:
                        raise
                    logger.warning(
                        "[VertexGemini] Invalid %s on attempt %d/%d (model=%s), retrying",
                        self.final_schema.__name__, attempt + 1, max_attempts, self.model,
                    )
                    llm_request = llm_request.model_copy(update={"config": llm_request.config.model_copy()})
                    llm_request.append_instructions([
                        "Your previous answer failed schema validation. Use the native set_model_response "
                        "tool to finish. Never write a tool call as text. Keep already staged changes."
                    ])
                    continue
            if malformed and attempt + 1 < max_attempts:
                logger.warning(
                    "[VertexGemini] MALFORMED_FUNCTION_CALL on attempt %d/%d (model=%s); retrying",
                    attempt + 1,
                    max_attempts,
                    self.model,
                )
                continue
            if malformed:
                logger.warning(
                    "[VertexGemini] MALFORMED_FUNCTION_CALL persisted after %d attempt(s) (model=%s)",
                    max_attempts,
                    self.model,
                )
            for response in responses:
                yield response
            return
