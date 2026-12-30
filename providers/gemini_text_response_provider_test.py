import pytest
from pydantic import BaseModel, Field
from unittest.mock import patch

from providers.gemini_text_response_provider import GeminiTextResponseProvider
from providers.text_response_provider import (
    TextResponseAttachment,
    TextResponseProviderError,
    TextResponseRequest,
)
from providers.registry import (
    get_text_response_provider,
    list_text_response_provider_specs,
)


class DummyCandidate:
    def __init__(self, text="The adventure begins...", finish_reason="STOP"):
        self.content = {"parts": [{"text": text}]}
        self.finish_reason = finish_reason


class DummyTextResponse:
    def __init__(self, text="The adventure begins...", finish_reason="STOP"):
        self.text = text
        self.response_id = "gemini_txt_123"
        self.candidates = [DummyCandidate(text=text, finish_reason=finish_reason)]
        self.usage_metadata = {"prompt_token_count": 10, "candidates_token_count": 20}


class DummyModels:
    def __init__(self, should_fail=False, return_empty=False):
        self.should_fail = should_fail
        self.return_empty = return_empty
        self.last_kwargs = None

    def generate_content(self, **kwargs):
        if self.should_fail:
            raise Exception("API rate limit exceeded")
        self.last_kwargs = kwargs
        if self.return_empty:
            return DummyTextResponse(text=None, finish_reason="SAFETY")
        return DummyTextResponse()


class DummyCreatedCache:
    def __init__(self, name: str):
        self.name = name


class DummyCaches:
    def __init__(self):
        self.created: list[dict[str, object]] = []
        self.deleted: list[str] = []
        self._counter = 0

    def create(self, **kwargs):
        self._counter += 1
        self.created.append(kwargs)
        return DummyCreatedCache(name=f"projects/test/locations/global/cachedContents/{self._counter}")

    def delete(self, *, name: str):
        self.deleted.append(name)


class DummyClient:
    def __init__(self, should_fail=False, return_empty=False):
        self.models = DummyModels(should_fail=should_fail, return_empty=return_empty)
        self.caches = DummyCaches()


def test_text_response_request_validation():
    with pytest.raises(ValueError, match="Text response prompt cannot be empty"):
        TextResponseRequest(prompt="")

    with pytest.raises(ValueError, match="Temperature must be between 0.0 and 2.0"):
        TextResponseRequest(prompt="Hello", temperature=3.0)

    with pytest.raises(ValueError, match="max_output_tokens must be positive"):
        TextResponseRequest(prompt="Hello", max_output_tokens=0)


def test_gemini_text_provider_requires_credentials(monkeypatch):
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("GOOGLE_API_KEY", raising=False)
    monkeypatch.delenv("GOOGLE_CLOUD_PROJECT", raising=False)
    monkeypatch.delenv("GCP_PROJECT", raising=False)
    monkeypatch.delenv("GOOGLE_PROJECT_ID", raising=False)
    monkeypatch.delenv("GOOGLE_APPLICATION_CREDENTIALS", raising=False)
    with pytest.raises(TextResponseProviderError, match="are not configured for Gemini Text Response"):
        GeminiTextResponseProvider()


def test_gemini_text_provider_uses_vertexai_client(monkeypatch):
    monkeypatch.setenv("GOOGLE_CLOUD_PROJECT", "test-vertex-project")
    monkeypatch.setenv("GOOGLE_CLOUD_LOCATION", "us-central1")
    with patch("providers.gemini_text_response_provider.genai.Client") as mock_client:
        GeminiTextResponseProvider()
    mock_client.assert_called_once_with(vertexai=True, location="us-central1", project="test-vertex-project")



def test_gemini_text_provider_generates_text_with_mock_client():
    client = DummyClient()
    provider = GeminiTextResponseProvider(client=client)
    req = TextResponseRequest(
        prompt="Describe the dark forest",
        system_instruction="You are a dungeon master",
        temperature=0.7,
        max_output_tokens=100,
    )

    result = provider.generate(req)

    assert client.models.last_kwargs["model"] == "gemini-2.5-flash-lite"
    assert client.models.last_kwargs["contents"] == "Describe the dark forest"
    config = client.models.last_kwargs["config"]
    assert config.system_instruction == "You are a dungeon master"
    assert config.temperature == 0.7
    assert config.max_output_tokens == 100

    assert result.text == "The adventure begins..."
    assert result.provider == "gemini-2-5"
    assert result.model == "gemini-2.5-flash-lite"
    assert result.request_id == "gemini_txt_123"
    assert result.finish_reason == "STOP"
    assert result.usage["prompt_token_count"] == 10


def test_gemini_text_provider_handles_client_exception():
    client = DummyClient(should_fail=True)
    provider = GeminiTextResponseProvider(client=client)
    req = TextResponseRequest(prompt="Hello")

    with pytest.raises(TextResponseProviderError, match="Gemini text request failed: API rate limit exceeded"):
        provider.generate(req)


def test_gemini_text_provider_handles_empty_response():
    client = DummyClient(return_empty=True)
    provider = GeminiTextResponseProvider(client=client)
    req = TextResponseRequest(prompt="Hello")

    with pytest.raises(TextResponseProviderError, match="Gemini returned no text response"):
        provider.generate(req)


def test_text_response_provider_registry(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "test-key")
    specs = list_text_response_provider_specs()
    assert any(spec["id"] == "gemini-2-5" and spec["status"] == "available" for spec in specs)
    assert any(spec["id"] == "gemini-3" and spec["status"] == "available" for spec in specs)
    assert any(spec["id"] == "gemini-4-helium" and spec["status"] == "available" for spec in specs)

    provider = get_text_response_provider("gemini-2-5", options={"model": "gemini-2.5-pro"})
    assert provider.model == "gemini-2.5-pro"
    assert provider.id == "gemini-2-5"

    provider_3 = get_text_response_provider("gemini-3")
    assert provider_3.model == "gemini-3.8-flash"
    assert provider_3.id == "gemini-3"

    provider_4 = get_text_response_provider("gemini-4-helium")
    assert provider_4.model == "gemini-4-helium"
    assert provider_4.id == "gemini-4-helium"
    assert provider_4.display_name == "Gemini 4 Helium Text"


    with pytest.raises(TextResponseProviderError, match="Unknown text response provider: invalid_id"):
        get_text_response_provider("invalid_id")


class AdventureSummary(BaseModel):
    title: str
    danger_level: int = 1
    tags: list[str] = Field(default_factory=list)


def test_gemini_text_provider_structured_schema_success():
    client = DummyClient()

    def _generate_content(**kwargs):
        client.models.last_kwargs = kwargs
        return DummyTextResponse(
            text='{"title": "Dragon Cave", "danger_level": 5, "tags": ["dragon", "fire"]}'
        )

    client.models.generate_content = _generate_content
    provider = GeminiTextResponseProvider(client=client)

    req = TextResponseRequest(
        prompt="Generate an adventure summary",
        response_schema=AdventureSummary,
    )
    result = provider.generate(req)

    config = client.models.last_kwargs["config"]
    assert config.response_mime_type == "application/json"
    assert config.response_schema == AdventureSummary

    assert isinstance(result.parsed, AdventureSummary)
    assert result.parsed.title == "Dragon Cave"
    assert result.parsed.danger_level == 5
    assert result.parsed.tags == ["dragon", "fire"]


def test_gemini_text_provider_supports_catalog_json_schema_attachments_and_model_override():
    client = DummyClient()
    client.models.generate_content = lambda **kwargs: (
        setattr(client.models, "last_kwargs", kwargs)
        or DummyTextResponse(text='{"answer": "look at the image"}')
    )
    provider = GeminiTextResponseProvider(client=client)
    schema = {
        "type": "object",
        "properties": {"answer": {"type": "string"}},
        "required": ["answer"],
        "additionalProperties": False,
    }

    result = provider.generate(TextResponseRequest(
        prompt="Describe this image",
        model="gemini-3.8-flash",
        response_json_schema=schema,
        attachments=(TextResponseAttachment(data=b"image-bytes", mime_type="image/png"),),
    ))

    kwargs = client.models.last_kwargs
    assert kwargs["model"] == "gemini-3.8-flash"
    assert kwargs["contents"][0] == "Describe this image"
    assert kwargs["contents"][1].inline_data.mime_type == "image/png"
    assert kwargs["contents"][1].inline_data.data == b"image-bytes"
    config = kwargs["config"]
    assert config.response_json_schema == schema
    assert config.response_schema is None
    assert result.model == "gemini-3.8-flash"
    assert result.parsed == {"answer": "look at the image"}



def test_gemini_text_provider_structured_schema_validation_error():
    client = DummyClient()
    client.models.generate_content = lambda **kwargs: DummyTextResponse(
        text='{"invalid_json": true, "missing_title": 123}'
    )
    provider = GeminiTextResponseProvider(client=client)

    req = TextResponseRequest(
        prompt="Generate an adventure summary",
        response_schema=AdventureSummary,
    )
    with pytest.raises(TextResponseProviderError, match="Response failed schema validation for AdventureSummary"):
        provider.generate(req)


def test_gemini_text_provider_structured_schema_invalid_json():
    client = DummyClient()
    client.models.generate_content = lambda **kwargs: DummyTextResponse(
        text="Not valid JSON at all!"
    )
    provider = GeminiTextResponseProvider(client=client)

    req = TextResponseRequest(
        prompt="Generate an adventure summary",
        response_schema=AdventureSummary,
    )
    with pytest.raises(TextResponseProviderError, match="Response is not valid JSON for structured schema"):
        provider.generate(req)


def test_text_response_request_cache_validation():
    with pytest.raises(ValueError, match="cache_key is required when cache_prefix is specified"):
        TextResponseRequest(prompt="prefix body", cache_prefix="prefix")

    with pytest.raises(ValueError, match="Text response prompt must start with cache_prefix"):
        TextResponseRequest(prompt="other body", cache_key="k1", cache_prefix="prefix")

    with pytest.raises(ValueError, match="cache_ttl_seconds must be positive"):
        TextResponseRequest(prompt="prefix body", cache_key="k1", cache_prefix="prefix", cache_ttl_seconds=0)


def test_gemini_text_provider_skips_cache_below_min_chars():
    client = DummyClient()
    provider = GeminiTextResponseProvider(client=client, min_cache_chars=200)
    req = TextResponseRequest(
        prompt="short prefix\n\nturn 1",
        system_instruction="sys",
        cache_key="responder:t1",
        cache_prefix="short prefix",
    )

    provider.generate(req)

    assert client.caches.created == []
    assert client.models.last_kwargs["contents"] == "short prefix\n\nturn 1"
    assert client.models.last_kwargs["config"].system_instruction == "sys"
    assert client.models.last_kwargs["config"].cached_content is None


def test_default_min_cache_chars_skips_prompt_below_gemini_token_minimum():
    # Gemini counted 18,802 characters of story prompt as 3,935 tokens and rejected the cache.
    client = DummyClient()
    provider = GeminiTextResponseProvider(client=client)
    prefix = "p" * 474
    request = TextResponseRequest(
        prompt=f"{prefix}\n\nturn 1",
        system_instruction="s" * 18_328,
        cache_key="responder:t1",
        cache_prefix=prefix,
    )

    provider.generate(request)

    assert client.caches.created == []


def test_gemini_text_provider_skips_explicit_cache_for_helium():
    client = DummyClient()
    provider = GeminiTextResponseProvider(client=client, min_cache_chars=10)
    prefix = "shared history prefix. "
    prompt = f"{prefix}\n\nturn 1"
    req = TextResponseRequest(
        prompt=prompt,
        model="gemini-4-helium",
        system_instruction="system guide",
        cache_key="responder:t1",
        cache_prefix=prefix,
    )

    provider.generate(req)

    assert client.caches.created == []
    assert client.models.last_kwargs["model"] == "gemini-4-helium"
    assert client.models.last_kwargs["contents"] == prompt
    assert client.models.last_kwargs["config"].system_instruction == "system guide"
    assert client.models.last_kwargs["config"].cached_content is None


def test_gemini_text_provider_routes_helium_to_api_key_client_and_json_schema():
    vertex_client = DummyClient()
    api_key_client = DummyClient()
    api_key_client.models.generate_content = lambda **kwargs: (
        setattr(api_key_client.models, "last_kwargs", kwargs)
        or DummyTextResponse(text='{"title": "Crystal Vault", "danger_level": 2, "tags": []}')
    )
    provider = GeminiTextResponseProvider(
        model="gemini-3.5-flash-lite",
        client=vertex_client,
        api_key_client=api_key_client,
    )

    result = provider.generate(TextResponseRequest(
        prompt="Summarize",
        model="gemini-4-helium",
        response_schema=AdventureSummary,
    ))

    assert vertex_client.models.last_kwargs is None
    kwargs = api_key_client.models.last_kwargs
    assert kwargs["model"] == "gemini-4-helium"
    assert kwargs["config"].response_schema is None
    assert kwargs["config"].response_json_schema == AdventureSummary.model_json_schema()
    assert result.parsed == AdventureSummary(title="Crystal Vault", danger_level=2, tags=[])

    provider.generate(TextResponseRequest(prompt="Planner call", model="gemini-3.5-flash-lite"))
    assert vertex_client.models.last_kwargs["model"] == "gemini-3.5-flash-lite"


def test_gemini_text_provider_requires_api_key_for_helium_on_vertex(monkeypatch):
    monkeypatch.setenv("GOOGLE_CLOUD_PROJECT", "test-vertex-project")
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("GOOGLE_API_KEY", raising=False)
    with patch("providers.gemini_text_response_provider.genai.Client") as mock_client:
        mock_client.return_value = DummyClient()
        provider = GeminiTextResponseProvider(model="gemini-3.5-flash-lite")

    with pytest.raises(TextResponseProviderError, match="GEMINI_API_KEY or GOOGLE_API_KEY is required"):
        provider.generate(TextResponseRequest(prompt="Hello", model="gemini-4-helium"))


def test_gemini_text_provider_creates_reuses_refreshes_and_deletes_explicit_cache():
    client = DummyClient()
    provider = GeminiTextResponseProvider(
        client=client,
        min_cache_chars=20,
        cache_refresh_delta_chars=15,
    )

    # 1. Initial call creates cache and omits system_instruction from generate_content.
    p1 = "history line one. "
    req1 = TextResponseRequest(
        prompt=f"{p1}\n\nturn 1",
        system_instruction="system guide",
        cache_key="responder:t1",
        cache_prefix=p1,
        cache_ttl_seconds=600,
    )
    provider.generate(req1)

    assert len(client.caches.created) == 1
    assert client.caches.created[0]["config"].system_instruction == "system guide"
    assert client.caches.created[0]["config"].ttl == "600s"
    assert client.models.last_kwargs["config"].cached_content == "projects/test/locations/global/cachedContents/1"
    assert client.models.last_kwargs["config"].system_instruction is None
    assert client.models.last_kwargs["contents"] == "turn 1"

    # 2. Small append reuses existing cache and sends delta + new turn prompt.
    p2 = f"{p1}ev2. "
    req2 = TextResponseRequest(
        prompt=f"{p2}\n\nturn 2",
        system_instruction="system guide",
        cache_key="responder:t1",
        cache_prefix=p2,
    )
    provider.generate(req2)

    assert len(client.caches.created) == 1
    assert client.caches.deleted == []
    assert client.models.last_kwargs["config"].cached_content == "projects/test/locations/global/cachedContents/1"
    assert client.models.last_kwargs["contents"] == "ev2. \n\nturn 2"

    # 3. Growth >= refresh threshold deletes old cache and creates a new one.
    p3 = f"{p2}this grows well past the delta limit!"
    req3 = TextResponseRequest(
        prompt=f"{p3}\n\nturn 3",
        system_instruction="system guide",
        cache_key="responder:t1",
        cache_prefix=p3,
    )
    provider.generate(req3)

    assert len(client.caches.created) == 2
    assert client.caches.deleted == ["projects/test/locations/global/cachedContents/1"]
    assert client.models.last_kwargs["config"].cached_content == "projects/test/locations/global/cachedContents/2"
    assert client.models.last_kwargs["contents"] == "turn 3"

    # 4. Rollover (non-prefix) replaces cache.
    p4 = "rolled over history prefix"
    req4 = TextResponseRequest(
        prompt=f"{p4}\n\nturn 4",
        system_instruction="system guide",
        cache_key="responder:t1",
        cache_prefix=p4,
    )
    provider.generate(req4)

    assert len(client.caches.created) == 3
    assert client.caches.deleted == [
        "projects/test/locations/global/cachedContents/1",
        "projects/test/locations/global/cachedContents/2",
    ]
    assert client.models.last_kwargs["config"].cached_content == "projects/test/locations/global/cachedContents/3"

    # 5. delete_cache / close cleans up active remote cache.
    provider.close()
    assert client.caches.deleted[-1] == "projects/test/locations/global/cachedContents/3"




