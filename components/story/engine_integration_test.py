"""Full-stack integration tests for ``StoryEngine`` across API failures and timings.

Every story subsystem is instantiated for real — ``Theater``, ``CanvasStateManager``,
``StoryState``, ``Notepad``, ``GameState``, ``LoreLibrary``, ``ReferenceManager``,
``StoryResponseModule``, ``PlayerGameModule``, ``NarratronGameModule``, ``StoryRecorderModule``,
``StoryPlanningModule``, ``StorySession`` (ADK ``Runner`` + SQLite session service +
``VertexGemini``), ``BackgroundPlanning``, ``StoryTurnJournal``, ``StoryRecordingJournal``,
``StoryInputGatheringCycle``, ``StoryOutputDisplayCycle``, and ``TextBeautifier``.

Only the actual AI API backends are mocked at their provider/SDK boundaries:
- ``TextResponseProvider`` (responder, game controller, and text beautifier)
- ``DecisionProvider`` (lore pre-selection and story-to-game gating)
- ``google.genai.Client`` used by ``VertexGemini`` (deep planner)
- ``SpeechProvider`` (canvas scene TTS synthesis)
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Iterator, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
import json
from pathlib import Path
from threading import Event, Lock
import time
from typing import Literal
from unittest.mock import patch

from google.genai import errors as genai_errors
from google.genai import types
from pydantic import JsonValue
import pytest
import yaml

from components.canvas.canvas_state_manager import CanvasStateManager
from components.lore_library import LoreLibrary
from components.reference_manager import ReferenceManager
from components.story.engine import StoryEngine
from components.story.planner_batch import PlannerDecision
from components.story.recorder_batch import FieldPatch, NotePatch, RecorderDecision
from components.story.story_handoffs import (
    CanonicalReferenceUpdate,
    GameControlDecision,
    NarrationRequest,
)
from components.story.story_response_module import SceneReaction
from components.theater_manager import Theater, TheaterManager
from game_engine.game_runtime import GameAction, GameDefinition
from providers.decision_provider import (
    ChoiceAnswer,
    DecisionAnswer,
    DecisionProvider,
    DecisionProviderError,
    DecisionRequest,
    DecisionResult,
    PredicateAnswer,
)
from providers.speech_provider import (
    SpeechProvider,
    SpeechProviderError,
    SpeechSynthesisRequest,
    SpeechSynthesisResult,
)
from providers.text_response_provider import (
    TextResponseProvider,
    TextResponseProviderError,
    TextResponseRequest,
    TextResponseResult,
)
from services.text_beautifier import TextBeautifier
from testing.game_fixtures import exchange_definition


RESPONDER_MODEL = "fake-responder-model"
GAME_MODEL = "fake-game-model"
RECORDER_MODEL = "fake-recorder-model"
PLANNER_MODEL = "fake-planner-model"
BEAUTIFIER_MODEL = "fake-beautifier-model"


# ---------------------------------------------------------------------------
# Helpers for constructing real google.genai responses
# ---------------------------------------------------------------------------


def make_genai_text_response(
    text: str,
    *,
    prompt_tokens: int = 80,
    candidates_tokens: int = 30,
    thoughts_tokens: int = 10,
) -> types.GenerateContentResponse:
    return types.GenerateContentResponse(
        candidates=[
            types.Candidate(
                content=types.Content(role="model", parts=[types.Part(text=text)]),
                finish_reason=types.FinishReason.STOP,
            )
        ],
        usage_metadata=types.GenerateContentResponseUsageMetadata(
            prompt_token_count=prompt_tokens,
            candidates_token_count=candidates_tokens,
            thoughts_token_count=thoughts_tokens,
            total_token_count=prompt_tokens + candidates_tokens + thoughts_tokens,
        ),
    )


def make_genai_tool_call_response(
    name: str,
    args: dict[str, JsonValue],
    call_id: str,
    *,
    prompt_tokens: int = 80,
    candidates_tokens: int = 30,
    thoughts_tokens: int = 10,
) -> types.GenerateContentResponse:
    return types.GenerateContentResponse(
        candidates=[
            types.Candidate(
                content=types.Content(
                    role="model",
                    parts=[
                        types.Part(
                            function_call=types.FunctionCall(
                                name=name,
                                args=args,
                                id=call_id,
                            )
                        )
                    ],
                ),
                finish_reason=types.FinishReason.STOP,
            )
        ],
        usage_metadata=types.GenerateContentResponseUsageMetadata(
            prompt_token_count=prompt_tokens,
            candidates_token_count=candidates_tokens,
            thoughts_token_count=thoughts_tokens,
            total_token_count=prompt_tokens + candidates_tokens + thoughts_tokens,
        ),
    )


def make_genai_malformed_response() -> types.GenerateContentResponse:
    return types.GenerateContentResponse(
        candidates=[
            types.Candidate(
                finish_reason=types.FinishReason.MALFORMED_FUNCTION_CALL,
                finish_message="Simulated malformed function call.",
            )
        ]
    )


def make_rate_limit_error(message: str = "Quota exceeded") -> genai_errors.ClientError:
    return genai_errors.ClientError(
        429,
        {"error": {"code": 429, "status": "RESOURCE_EXHAUSTED", "message": message}},
    )


def make_server_error(message: str = "Backend unavailable") -> genai_errors.ServerError:
    return genai_errors.ServerError(
        503,
        {"error": {"code": 503, "status": "UNAVAILABLE", "message": message}},
    )


def flatten_genai_contents(contents: Sequence[types.Content]) -> str:
    return json.dumps(
        [content.model_dump(mode="json") for content in contents],
        ensure_ascii=False,
    )


def recorder_response(
    *, factual_updates: dict[str, str] | None = None,
    reference_updates: Sequence[CanonicalReferenceUpdate] = (),
    structured: Sequence[NotePatch] = (),
) -> TextResponseResult:
    batch = RecorderDecision(
        updates=[*structured, *(NotePatch(topic=k, text=v) for k, v in (factual_updates or {}).items())],
        reference_updates=list(reference_updates),
    )
    return TextResponseResult(text=batch.model_dump_json(), provider="fake-text", model=RECORDER_MODEL)


# ---------------------------------------------------------------------------
# Fake AI API backends (strictly typed, zero mocks inside StoryEngine)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class CapturedTextCall:
    role: Literal["responder", "player_game", "narratron_game", "beautifier", "recorder", "planner"]
    request: TextResponseRequest
    timestamp: float


TextHandler = Callable[[TextResponseRequest], TextResponseResult]


class FakeTextResponseProvider(TextResponseProvider):
    """Programmable TextResponseProvider for responder, player/narratron game, recorder, planner, and beautifier APIs."""

    def __init__(self, default_model: str = RESPONDER_MODEL) -> None:
        self.id = "fake-text"
        self.display_name = "Fake Text Response Provider"
        self.model = default_model
        self._lock = Lock()
        self.calls: list[CapturedTextCall] = []
        self.responder_handler: TextHandler = self._default_responder
        self.recorder_handler: TextHandler = lambda request: recorder_response(factual_updates={"Inventory": "Brass key"})
        self.planner_handler: TextHandler = lambda request: TextResponseResult(text=PlannerDecision().model_dump_json(), provider=self.id, model=request.model or "test-planner")
        self.recorder_faults: Iterator[ModelFault] = iter(())
        self.recorder_delay_seconds = 0.0
        self.player_game_handler: TextHandler = self._default_player_game
        self.narratron_game_handler: TextHandler = self._default_narratron_game
        self.beautifier_handler: TextHandler = self._default_beautifier

    def _classify(
        self, request: TextResponseRequest,
    ) -> Literal["responder", "player_game", "narratron_game", "beautifier", "recorder", "planner"]:
        if request.response_schema is PlannerDecision:
            return "planner"
        if request.response_schema is RecorderDecision:
            assert request.model == RECORDER_MODEL
            return "recorder"
        if "# Player Game Work (" in request.prompt:
            return "player_game"
        if "# Narratron Game Work (" in request.prompt:
            return "narratron_game"
        if request.model == RESPONDER_MODEL or request.response_schema is SceneReaction:
            return "responder"
        if request.response_schema is GameControlDecision or request.model == GAME_MODEL:
            return "narratron_game"
        if request.response_json_schema is not None:
            props = request.response_json_schema.get("properties")
            if type(props) is dict and "game_actions" in props:
                return "narratron_game"
        return "beautifier"

    def _default_responder(self, request: TextResponseRequest) -> TextResponseResult:
        payload = {
            "narration": "The brass lock yields with a crisp click.",
            "dialogue": [],
            "proposed_factual_changes": [],
        }
        return TextResponseResult(
            text=json.dumps(payload),
            provider=self.id,
            model=request.model or RESPONDER_MODEL,
        )

    def _default_player_game(self, request: TextResponseRequest) -> TextResponseResult:
        decision = GameControlDecision(
            game_actions=(),
            narration_request=None,
            narrative_brief=None,
            reason="Routine player mechanical state.",
        )
        return TextResponseResult(
            text=decision.model_dump_json(),
            provider=self.id,
            model=request.model or GAME_MODEL,
        )

    def _default_narratron_game(self, request: TextResponseRequest) -> TextResponseResult:
        decision = GameControlDecision(
            game_actions=(),
            narration_request=None,
            reason="Routine Narratron mechanical state.",
        )
        return TextResponseResult(
            text=decision.model_dump_json(),
            provider=self.id,
            model=request.model or GAME_MODEL,
        )

    def _default_beautifier(self, request: TextResponseRequest) -> TextResponseResult:
        return TextResponseResult(
            text=json.dumps({
                "narration_spans": [
                    {"text": "Styled scene.", "effect": "glow", "font": "cinematic", "color": None}
                ],
                "dialogue": [],
            }),
            provider=self.id,
            model=BEAUTIFIER_MODEL,
        )

    def generate(self, request: TextResponseRequest) -> TextResponseResult:
        role = self._classify(request)
        with self._lock:
            self.calls.append(CapturedTextCall(role=role, request=request, timestamp=time.monotonic()))
            if role == "responder":
                handler = self.responder_handler
            elif role == "recorder":
                handler = self.recorder_handler
                fault = next(self.recorder_faults, ModelFault())
            elif role == "planner":
                handler = self.planner_handler
            elif role == "player_game":
                handler = self.player_game_handler
            elif role == "narratron_game":
                handler = self.narratron_game_handler
            else:
                handler = self.beautifier_handler
        if role == "recorder":
            time.sleep(fault.delay + self.recorder_delay_seconds)
            if fault.failure == "timeout":
                raise TimeoutError("Simulated model timeout")
            if fault.failure == "unavailable":
                raise TextResponseProviderError("503 unavailable")
            if fault.failure:
                return TextResponseResult(text="invalid", provider=self.id, model=RECORDER_MODEL)
        return handler(request)

    def calls_for(
        self, role: Literal["responder", "player_game", "narratron_game", "beautifier", "recorder", "planner"],
    ) -> list[CapturedTextCall]:
        with self._lock:
            return [call for call in self.calls if call.role == role]


DecisionHandler = Callable[[DecisionRequest], DecisionResult]


class FakeDecisionProvider(DecisionProvider):
    """Programmable DecisionProvider for lore pre-selection and game gating."""

    def __init__(self) -> None:
        self.id = "fake-decision"
        self.display_name = "Fake Decision Provider"
        self.model = "fake-decision-model"
        self._lock = Lock()
        self.requests: list[DecisionRequest] = []
        self.handler: DecisionHandler = self._default_decide

    def _default_decide(self, request: DecisionRequest) -> DecisionResult:
        answers: dict[str, DecisionAnswer] = {}
        for question in request.questions:
            if question.question_type == "predicate":
                answers[question.name] = PredicateAnswer(name=question.name, probability=0.10)
            else:
                if question.name.startswith("planner_context_"):
                    answers[question.name] = PredicateAnswer(name=question.name, probability=0.0)
                else:
                    answers[question.name] = ChoiceAnswer(name=question.name, choice="none")
        return DecisionResult(provider=self.id, model=self.model, answers=answers)

    def decide(self, request: DecisionRequest) -> DecisionResult:
        with self._lock:
            self.requests.append(request)
            handler = self.handler
        return handler(request)


@dataclass(frozen=True)
class CapturedGenAICall:
    role: Literal["planner"]
    model: str
    contents: list[types.Content]
    config: types.GenerateContentConfig | None
    timestamp: float


GenAIHandler = Callable[
    [str, list[types.Content], types.GenerateContentConfig | None],
    types.GenerateContentResponse,
]
AsyncGenAIHandler = Callable[
    [str, list[types.Content], types.GenerateContentConfig | None],
    asyncio.Future[types.GenerateContentResponse] | types.GenerateContentResponse,
]


class _FakeAsyncModels:
    def __init__(self, client: FakeGenAIClient) -> None:
        self._client = client

    async def generate_content(
        self,
        *,
        model: str,
        contents: list[types.Content],
        config: types.GenerateContentConfig | None = None,
    ) -> types.GenerateContentResponse:
        return await self._client._dispatch(model, contents, config)


class _FakeAioNamespace:
    def __init__(self, client: FakeGenAIClient) -> None:
        self.models = _FakeAsyncModels(client)


@dataclass(frozen=True)
class ModelFault:
    """A scripted SDK outcome. Delay runs on the event loop and can be cancelled."""

    delay: float = 0.0
    failure: Literal["timeout", "unavailable", "malformed", "invalid_text"] | None = None


class FakeGenAIClient:
    """Fake google.genai.Client injected into ``VertexGemini.api_client``."""

    def __init__(
        self, *, planner: Sequence[ModelFault] = (),
    ) -> None:
        self._scripts = {"planner": iter(planner)}
        self.vertexai: bool = True
        self.aio = _FakeAioNamespace(self)
        self._lock = Lock()
        self.calls: list[CapturedGenAICall] = []
        self.planner_handler: Callable[
            [list[types.Content], types.GenerateContentConfig | None],
            types.GenerateContentResponse,
        ] = self._default_planner
        self.planner_delay_seconds: float = 0.0

    def _default_planner(
        self,
        contents: list[types.Content],
        config: types.GenerateContentConfig | None,
    ) -> types.GenerateContentResponse:
        if "Scratchpad edit staged." not in flatten_genai_contents(contents):
            return make_genai_tool_call_response(
                "overwrite_scratchpad", {"text": ""}, f"pln-scratchpad-{len(self.calls)}",
            )
        return make_genai_text_response("Planning complete.")

    async def _dispatch(
        self,
        model: str,
        contents: list[types.Content],
        config: types.GenerateContentConfig | None,
    ) -> types.GenerateContentResponse:
        role: Literal["planner"] = "planner"
        copied_contents = [content.model_copy(deep=True) for content in contents]
        copied_config = config.model_copy(deep=True) if config is not None else None
        with self._lock:
            self.calls.append(
                CapturedGenAICall(
                    role=role,
                    model=model,
                    contents=copied_contents,
                    config=copied_config,
                    timestamp=time.monotonic(),
                )
            )
            delay = self.planner_delay_seconds
            handler = self.planner_handler
            fault = next(self._scripts[role], ModelFault())
        if fault.delay:
            await asyncio.sleep(fault.delay)
        if fault.failure == "timeout":
            raise TimeoutError("Simulated model timeout")
        if fault.failure == "unavailable":
            raise make_server_error()
        if fault.failure == "malformed":
            return make_genai_malformed_response()
        if fault.failure == "invalid_text":
            return make_genai_text_response("default_api:set_model_response{reason:Recorded}")
        if delay > 0.0:
            await asyncio.sleep(delay)
        # Run handler in a worker thread so blocking Event.wait() barriers in tests
        # never freeze the shared story-adk asyncio event loop for concurrent roles!
        return await asyncio.to_thread(handler, copied_contents, copied_config)

    def calls_for(self, role: Literal["planner"]) -> list[CapturedGenAICall]:
        with self._lock:
            return [call for call in self.calls if call.role == role]


SpeechHandler = Callable[[SpeechSynthesisRequest], SpeechSynthesisResult]


class FakeSpeechProvider(SpeechProvider):
    """Programmable SpeechProvider for canvas TTS synthesis."""

    def __init__(self) -> None:
        self.id = "fake-speech"
        self.display_name = "Fake Speech Provider"
        self.model = "fake-speech-model"
        self._lock = Lock()
        self.requests: list[SpeechSynthesisRequest] = []
        self.handler: SpeechHandler = self._default_synthesize

    def _default_synthesize(self, request: SpeechSynthesisRequest) -> SpeechSynthesisResult:
        return SpeechSynthesisResult(
            audio_bytes=f"AUDIO:{request.text}".encode("utf-8"),
            mime_type="audio/mpeg",
            provider=self.id,
            model=self.model,
        )

    def select_voice(
        self,
        voice_tags: Sequence[str] | str | Mapping[str, JsonValue] | None = None,
        *,
        exclude: Sequence[str] | set[str] | None = None,
    ) -> str:
        excluded = set(exclude or ())
        for candidate in ("voice-aria", "voice-bram", "voice-cora", "voice-dax"):
            if candidate not in excluded:
                return candidate
        return "voice-fallback"

    def synthesize(self, request: SpeechSynthesisRequest) -> SpeechSynthesisResult:
        with self._lock:
            self.requests.append(request)
            handler = self.handler
        return handler(request)


# ---------------------------------------------------------------------------
# Real-filesystem Theater + StoryEngine integration harness
# ---------------------------------------------------------------------------


@dataclass
class EngineBundle:
    theater: Theater
    canvas: CanvasStateManager
    lore_library: LoreLibrary
    reference_manager: ReferenceManager
    engine: StoryEngine
    audio_broadcasts: list[dict[str, JsonValue]] = field(default_factory=list)
    scene_reactions: list[dict[str, JsonValue]] = field(default_factory=list)


class StoryEngineIntegrationHarness:
    """Boots real StoryEngine instances backed by a real Theater on disk."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.manager = TheaterManager(root)
        self.text_provider = FakeTextResponseProvider(RESPONDER_MODEL)
        self.beautifier_decision_provider = FakeDecisionProvider()
        self.beautifier_decision_provider.model = BEAUTIFIER_MODEL
        self.decision_provider = FakeDecisionProvider()
        self.genai_client = FakeGenAIClient()
        self.speech_provider = FakeSpeechProvider()
        self.app_story_config: dict[str, JsonValue] = {}
        self.bundles: list[EngineBundle] = []

    def prepare_theater(
        self,
        theater_id: str = "vault",
        *,
        story_config: dict[str, JsonValue] | None = None,
        game_definition: GameDefinition | None = None,
        planning_schema: dict[str, JsonValue] | None = None,
    ) -> Theater:
        theater = self.manager.theater(theater_id)
        directory = theater.directory()
        directory.mkdir(parents=True, exist_ok=True)

        merged_story: dict[str, JsonValue] = {
            "adventure_mode": True,
            "enforce_structured": True,
            "require_user_input": False,
            "input_cycle_duration": 0,
            "output_cycle_duration": 0,
            "responder_model": RESPONDER_MODEL,
            "game_model": GAME_MODEL,
            "recorder_model": RECORDER_MODEL,
            "deep_planner_model": PLANNER_MODEL,
            "history_event_limit": 20,
            "enable_dice": True,
        }
        if story_config is not None:
            merged_story.update(story_config)

        # Keep operational app-level overrides aligned with what this test configured.
        self.app_story_config = {
            "responder_model": merged_story["responder_model"],
            "planner_model": merged_story["deep_planner_model"],
            "history_event_limit": merged_story["history_event_limit"],
        }
        if "history_chunk_size" in merged_story:
            self.app_story_config["history_chunk_size"] = merged_story["history_chunk_size"]
        if "deep_planning" in merged_story:
            self.app_story_config["deep_planning"] = merged_story["deep_planning"]

        config_doc: dict[str, JsonValue] = {
            "reference_generation_enabled": False,
            "story_planning": merged_story,
        }
        (directory / "theater.yaml").write_text(
            yaml.safe_dump(config_doc, sort_keys=False),
            encoding="utf-8",
        )

        schema = (
            planning_schema
            if planning_schema is not None
            else {
                "Inventory": {
                    "owner": "recorder",
                    "description": "Items currently carried by the player.",
                    "initial": "Rusty key",
                },
                "Location": {
                    "owner": "recorder",
                    "description": "Established room or area.",
                    "initial": "Outer Vault",
                },
                "Status": {
                    "owner": "recorder",
                    "description": "Structured condition of the player.",
                    "fields": {
                        "health": {"description": "Current physical condition", "initial": "100"},
                        "alert": {"description": "Current alertness level", "initial": "calm"},
                    },
                },
                "Ambush": {
                    "owner": "planner",
                    "description": "Conditional plans of the vault guardian.",
                    "initial": "Guardian watches from the upper gallery.",
                },
            }
        )
        (directory / "planning.yaml").write_text(
            yaml.safe_dump(schema, sort_keys=False),
            encoding="utf-8",
        )

        lore_dir = directory / "lore"
        lore_dir.mkdir(exist_ok=True)
        (lore_dir / "RESPONDER.md").write_text("RESPONDER_PRIVATE_GUIDE: Keep scenes crisp.", encoding="utf-8")
        (lore_dir / "RECORDER.md").write_text("RECORDER_PRIVATE_GUIDE: Record only verified facts.", encoding="utf-8")
        (lore_dir / "GAME.md").write_text("GAME_PRIVATE_GUIDE: Trade fairly under vault law.", encoding="utf-8")
        (lore_dir / "PLANNER.md").write_text("PLANNER_PRIVATE_GUIDE: Escalate tension off-screen.", encoding="utf-8")
        (lore_dir / "world.txt").write_text(
            "WORLD_LORE_FACT: The Obsidian Vault hums with lunar resonance.",
            encoding="utf-8",
        )
        (lore_dir / "vault_rules.txt").write_text(
            "VAULT_RULES_FACT: Every green relic offered must be logged in the ledger.",
            encoding="utf-8",
        )

        if game_definition is not None:
            game_dir = directory / "game"
            game_dir.mkdir(exist_ok=True)
            (game_dir / "game.json").write_text(
                game_definition.model_dump_json(),
                encoding="utf-8",
            )
            if game_definition.panel is not None:
                (game_dir / "panel.html").write_text('<p data-panel-text="trades"></p>', encoding="utf-8")

        return theater

    def start_engine(
        self,
        theater: Theater,
        *,
        with_beautifier: bool = False,
        with_speech: bool = False,
    ) -> EngineBundle:
        beautifier = (
            TextBeautifier(decision_provider=self.beautifier_decision_provider)
            if with_beautifier
            else None
        )
        canvas = CanvasStateManager(theater, text_beautifier=beautifier)
        audio_broadcasts: list[dict[str, JsonValue]] = []
        if with_speech:
            canvas.story.publish_audio_fn = audio_broadcasts.append
            canvas.story.enable_scene_speech(
                self.speech_provider,
                character_voicing=True,
                narration_voicing=False,
            )
        lore_library = LoreLibrary(theater)
        reference_manager = ReferenceManager(
            theater,
            text_response_provider=self.text_provider,
            canvas_manager=canvas,
            speech_provider=self.speech_provider if with_speech else None,
            decision_provider=self.decision_provider,
            story_state=canvas.story,
        )
        engine = StoryEngine(
            theater=theater,
            canvas_manager=canvas,
            text_response_provider=self.text_provider,
            reference_manager=reference_manager,
            decision_provider=self.decision_provider,
            lore_library=lore_library,
            speech_provider=self.speech_provider if with_speech else None,
        )
        scene_reactions: list[dict[str, JsonValue]] = []
        engine.on_scene_reaction = scene_reactions.append
        bundle = EngineBundle(
            theater=theater,
            canvas=canvas,
            lore_library=lore_library,
            reference_manager=reference_manager,
            engine=engine,
            audio_broadcasts=audio_broadcasts,
            scene_reactions=scene_reactions,
        )
        self.bundles.append(bundle)
        return bundle

    def close_bundle(self, bundle: EngineBundle) -> None:
        bundle.engine.close()
        if bundle.canvas.story._speech_executor is not None:
            bundle.canvas.story._speech_executor.shutdown(wait=True)
        if bundle in self.bundles:
            self.bundles.remove(bundle)

    def close_all(self) -> None:
        for bundle in list(self.bundles):
            self.close_bundle(bundle)


@pytest.fixture
def integration_harness(tmp_path: Path) -> Iterator[StoryEngineIntegrationHarness]:
    harness = StoryEngineIntegrationHarness(tmp_path)

    def make_fake_client(**kwargs: str | bool | types.HttpOptions) -> FakeGenAIClient:
        return harness.genai_client

    def fake_app_config(config_filename: str = "app.yaml") -> dict[str, JsonValue]:
        return {"story_planning": dict(harness.app_story_config)}

    with (
        patch("components.story.story_models.genai.Client", side_effect=make_fake_client),
        patch("utils.config_loader.get_app_config", side_effect=fake_app_config),
    ):
        try:
            yield harness
        finally:
            harness.close_all()


# ---------------------------------------------------------------------------
# 1. Full end-to-end pipelines across all backends & real tools
# ---------------------------------------------------------------------------


def _headless_dungeon_definition() -> GameDefinition:
    """3-level headless dungeon exercising ADR-004 bootstrap, player moves, locks, bedrock, and Narratron mutations."""
    return GameDefinition.model_validate({
        "version": 2,
        "headless": True,
        "bootstrap_action": "init_dungeon",
        "instructions": "3-level vertical dungeon (levels 0..2). Level 2 is solid bedrock with no downward exit.",
        "model_state": (
            '{"initialized": state.initialized, "level": state.level, "room": state.room, '
            '"features": state.features, "items": state.items, "down_open": state.down_open, '
            '"up_open": state.up_open, "hatch_locked": state.hatch_locked}'
        ),
        "initial": {
            "initialized": False,
            "level": 0,
            "room": "Sealed Threshold",
            "features": ["Iron exit gate"],
            "items": ["Oil Lantern"],
            "down_open": True,
            "up_open": False,
            "hatch_locked": True,
        },
        "state_schema": {
            "type": "object",
            "required": [
                "initialized", "level", "room", "features",
                "items", "down_open", "up_open", "hatch_locked",
            ],
            "additionalProperties": False,
            "properties": {
                "initialized": {"type": "boolean"},
                "level": {"type": "integer", "minimum": 0, "maximum": 2},
                "room": {"type": "string"},
                "features": {"type": "array", "items": {"type": "string"}},
                "items": {"type": "array", "items": {"type": "string"}},
                "down_open": {"type": "boolean"},
                "up_open": {"type": "boolean"},
                "hatch_locked": {"type": "boolean"},
            },
        },
        "transitions": {
            "init_dungeon": {
                "actor": "narratron",
                "description": "Initialize the 3-level dungeon layout before Turn 1.",
                "available": "!state.initialized",
                "parameters": {"type": "object", "additionalProperties": False},
                "guard": "!state.initialized",
                "result": (
                    '{"initialized": true, "level": 0, "room": "Sealed Threshold", '
                    '"features": ["Iron exit gate", "Drainage stair"], "items": state.items, '
                    '"down_open": true, "up_open": false, "hatch_locked": true}'
                ),
            },
            "move": {
                "actor": "player",
                "description": "Move up ('u') or down ('d') through an open, passable vertical exit.",
                "available": "state.initialized",
                "parameters": {
                    "type": "object",
                    "properties": {"direction": {"type": "string", "enum": ["u", "d"]}},
                    "required": ["direction"],
                    "additionalProperties": False,
                },
                "guard": (
                    'state.initialized && ('
                    '(action.direction == "d" && state.level == 0 && state.down_open) || '
                    '(action.direction == "d" && state.level == 1 && state.down_open && (!state.hatch_locked || "Brass Sluice Key" in state.items)) || '
                    '(action.direction == "u" && state.level > 0 && state.up_open)'
                    ')'
                ),
                "result": (
                    'action.direction == "d" && state.level == 0 ? '
                    '{"initialized": true, "level": 1, "room": "Cistern Vault", "features": ["Rusted sluice gate"], '
                    '"items": state.items, "down_open": true, "up_open": true, "hatch_locked": state.hatch_locked} : '
                    '(action.direction == "d" && state.level == 1 ? '
                    '{"initialized": true, "level": 2, "room": "Inquisitor Sanctum", "features": ["Scorched lectern", "Solid bedrock"], '
                    '"items": state.items, "down_open": false, "up_open": true, "hatch_locked": false} : '
                    '{"initialized": true, "level": state.level - 1, '
                    '"room": state.level == 2 ? "Cistern Vault" : "Sealed Threshold", '
                    '"features": state.level == 2 ? ["Rusted sluice gate"] : ["Iron exit gate"], '
                    '"items": state.items, "down_open": true, "up_open": state.level == 2, "hatch_locked": state.hatch_locked})'
                ),
            },
            "pick_up_key": {
                "actor": "player",
                "description": "Pick up the Brass Sluice Key in the Cistern Vault.",
                "available": 'state.initialized && state.level == 1 && !("Brass Sluice Key" in state.items)',
                "parameters": {"type": "object", "additionalProperties": False},
                "guard": 'state.initialized && state.level == 1 && !("Brass Sluice Key" in state.items)',
                "result": (
                    '{"initialized": true, "level": state.level, "room": state.room, '
                    '"features": state.features, "items": state.items + ["Brass Sluice Key"], '
                    '"down_open": state.down_open, "up_open": state.up_open, "hatch_locked": state.hatch_locked}'
                ),
            },
            "set_exit": {
                "actor": "narratron",
                "description": "Seal or open the upward stair or unlock the hatch due to narrative events.",
                "available": "state.initialized",
                "parameters": {
                    "type": "object",
                    "properties": {"up_open": {"type": "boolean"}},
                    "required": ["up_open"],
                    "additionalProperties": False,
                },
                "guard": "state.initialized",
                "result": (
                    '{"initialized": true, "level": state.level, "room": state.room, '
                    '"features": state.features, "items": state.items, '
                    '"down_open": state.down_open, "up_open": action.up_open, "hatch_locked": state.hatch_locked}'
                ),
            },
            "update_room": {
                "actor": "narratron",
                "description": "Update features of the current chamber after narrative fallout.",
                "available": "state.initialized",
                "parameters": {
                    "type": "object",
                    "properties": {"feature": {"type": "string"}},
                    "required": ["feature"],
                    "additionalProperties": False,
                },
                "guard": "state.initialized",
                "result": (
                    '{"initialized": true, "level": state.level, "room": state.room, '
                    '"features": state.features + [action.feature], "items": state.items, '
                    '"down_open": state.down_open, "up_open": state.up_open, "hatch_locked": state.hatch_locked}'
                ),
            },
        },
    })


def test_full_communicated_action_pipeline_exercises_all_backends_and_tools(
    integration_harness: StoryEngineIntegrationHarness,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level("WARNING")
    theater = integration_harness.prepare_theater(game_definition=exchange_definition())

    def decide(request: DecisionRequest) -> DecisionResult:
        answers: dict[str, DecisionAnswer] = {}
        for question in request.questions:
            if question.name == "should_take_narratron_game_action":
                answers[question.name] = PredicateAnswer(name=question.name, probability=0.95)
            elif question.name == "should_take_player_game_action":
                answers[question.name] = PredicateAnswer(name=question.name, probability=0.05)
            elif question.name == "recorder_context_0":
                answers[question.name] = ChoiceAnswer(name=question.name, choice="lore world.txt")
            elif question.name == "primary_lore_document":
                if "Committed Event" in request.input_text:
                    answers[question.name] = ChoiceAnswer(name=question.name, choice="vault_rules.txt")
                else:
                    answers[question.name] = ChoiceAnswer(name=question.name, choice="world.txt")
            else:
                if question.name.startswith("planner_context_"):
                    answers[question.name] = PredicateAnswer(name=question.name, probability=0.0)
                else:
                    answers[question.name] = ChoiceAnswer(name=question.name, choice="none")
        return DecisionResult(provider="fake-decision", model="fake-decision-model", answers=answers)

    integration_harness.decision_provider.handler = decide

    def responder(request: TextResponseRequest) -> TextResponseResult:
        assert "WORLD_LORE_FACT" in request.prompt
        assert "RESPONDER_PRIVATE_GUIDE" in (request.system_instruction or "")
        assert "RECORDER_PRIVATE_GUIDE" not in (request.system_instruction or "")
        assert "GAME_PRIVATE_GUIDE" not in (request.system_instruction or "")
        assert "PLANNER_PRIVATE_GUIDE" not in (request.system_instruction or "")
        assert "narratron_offer" not in request.prompt
        payload = {
            "narration": "The Vault Keeper slides a glowing emerald relic across the obsidian slab.",
            "dice_used": True,
            "dice_reason": "Gauge the Keeper's hidden terms",
            "dialogue": [
                {
                    "speaker": "Vault Keeper",
                    "text": "Inspect the green relic before we seal terms.",
                    "voice_instruction": "calm and resonant",
                    "voice_tags": ["nonbinary", "accent=british"],
                }
            ],
            "manifested_characters": ["Vault Keeper"],
            "proposed_factual_changes": [
                {
                    "topic": "Location",
                    "info": "Inner Exchange Chamber",
                    "evidence": "Player stepped up to the obsidian slab.",
                }
            ],
        }
        return TextResponseResult(
            text=json.dumps(payload),
            provider="fake-text",
            model=RESPONDER_MODEL,
        )

    def narratron_game_controller(request: TextResponseRequest) -> TextResponseResult:
        assert "VAULT_RULES_FACT" in request.prompt
        assert "GAME_PRIVATE_GUIDE" in (request.system_instruction or "")
        assert "player_place" not in request.prompt
        decision = GameControlDecision(
            game_actions=(
                GameAction(name="narratron_place", arguments={"item": "green"}, revision=0),
            ),
            narration_request=None,
            reason="Keeper placed green relic on the table to match the scene.",
        )
        return TextResponseResult(
            text=decision.model_dump_json(),
            provider="fake-text",
            model=GAME_MODEL,
        )

    def beautifier(request: DecisionRequest) -> DecisionResult:
        if "Vault Keeper" in request.input_text:
            return DecisionResult(
                provider="fake-decision",
                model=BEAUTIFIER_MODEL,
                answers={
                    "highlight_span": ChoiceAnswer(name="highlight_span", choice="span_1"),
                    "kinetic_effect": ChoiceAnswer(name="kinetic_effect", choice="glow"),
                    "display_font": ChoiceAnswer(name="display_font", choice="cinematic"),
                },
            )
        return DecisionResult(
            provider="fake-decision",
            model=BEAUTIFIER_MODEL,
            answers={
                "highlight_span": ChoiceAnswer(name="highlight_span", choice="none"),
                "kinetic_effect": ChoiceAnswer(name="kinetic_effect", choice="none"),
                "display_font": ChoiceAnswer(name="display_font", choice="default"),
            },
        )

    integration_harness.text_provider.responder_handler = responder
    integration_harness.text_provider.narratron_game_handler = narratron_game_controller
    integration_harness.beautifier_decision_provider.handler = beautifier

    def recorder_llm(request: TextResponseRequest) -> TextResponseResult:
        assert "health" in (request.system_instruction or "")
        assert "WORLD_LORE_FACT" in request.prompt
        return recorder_response(
            structured=[NotePatch(topic="Status", fields=[
                FieldPatch(name="health", value="95"), FieldPatch(name="alert", value="watchful"),
            ])],
            factual_updates={"Location": "Inner Exchange Chamber"},
            reference_updates=(
                CanonicalReferenceUpdate(
                    kind="character",
                    name="Vault Keeper",
                    description="Cloaked custodian of obsidian relics.",
                    personality="Measured and exacting",
                    motivation="Preserve vault balance",
                    quirk="Taps silver rings on stone",
                    gender="nonbinary",
                    voice_tags=["nonbinary", "accent=british"],
                ),
            ),
        )

    def planner_llm(
        contents: list[types.Content],
        config: types.GenerateContentConfig | None,
    ) -> types.GenerateContentResponse:
        # A stale snapshot restarts planning with no staged tool results.
        completed_tools = {
            part.function_response.name
            for content in contents
            for part in (content.parts or ())
            if part.function_response is not None
        }
        if "deep_read_lore" not in completed_tools:
            return make_genai_tool_call_response("deep_read_lore", {"document": "vault_rules.txt"}, "pln-1")
        if "roll_dice" not in completed_tools:
            return make_genai_tool_call_response(
                "roll_dice",
                {"sides": 20, "count": 1, "modifier": 0, "reason": "Guardian patience"},
                "pln-2",
            )
        if "update_sticky_note" not in completed_tools:
            return make_genai_tool_call_response(
                "update_sticky_note",
                {"topic": "Ambush", "info": "Keeper prepares a counter-demand if player stalls."},
                "pln-3",
            )
        return integration_harness.genai_client._default_planner(contents, config)

    def planner_text(request: TextResponseRequest) -> TextResponseResult:
        return TextResponseResult(
            text=PlannerDecision(
                updates=[NotePatch(topic="Ambush", text="Keeper prepares a counter-demand if player stalls.")],
            ).model_dump_json(),
            provider="fake-text",
            model=request.model or "test-planner",
        )

    integration_harness.text_provider.recorder_handler = recorder_llm
    integration_harness.text_provider.planner_handler = planner_text

    bundle = integration_harness.start_engine(theater, with_beautifier=True, with_speech=True)
    result = bundle.engine.resolve_action("Approach the slab and examine the Keeper's offer", drain=True)

    assert "error" not in result
    assert result["narration"] == "The Vault Keeper slides a glowing emerald relic across the obsidian slab."
    assert len(result["die_rolls"]) == 1

    # Canvas narration, beautifier spans, dialogue, and speech synthesis
    assert bundle.canvas.story.narration == result["narration"]
    assert bundle.canvas.story.narration_spans[0]["effect"] == "glow"
    assert bundle.canvas.story.scene_dialogue[0]["speaker"] == "Vault Keeper"
    assert bundle.canvas.story.last_die_roll is not None
    if bundle.canvas.story._speech_executor is not None:
        bundle.canvas.story._speech_executor.shutdown(wait=True)
        bundle.canvas.story._speech_executor = None
    assert len(bundle.audio_broadcasts) == 1
    assert bundle.audio_broadcasts[0]["speaker"] == "Vault Keeper"
    assert bundle.audio_broadcasts[0]["speech_generation"] == bundle.canvas.story.committed_scene_speech_generation
    assert len(integration_harness.speech_provider.requests) == 1
    assert integration_harness.speech_provider.requests[0].voice_tags == ("nonbinary", "accent=british")

    # Game runtime state & receipts
    assert bundle.canvas.game is not None
    assert bundle.canvas.game.revision == 1
    assert bundle.canvas.game.state["narratron_offer"] == ["green"]
    turns = bundle.engine.turn_journal.turns()
    assert len(turns) == 1 and turns[0].completed
    assert turns[0].player_game_completed is True
    assert turns[0].narratron_game_completed is True
    assert len(integration_harness.text_provider.calls_for("player_game")) == 0
    assert len(integration_harness.text_provider.calls_for("narratron_game")) == 1
    assert len(bundle.engine.recording_journal.narratron_receipts(f"{turns[0].turn_id}:recording")) == 1

    # Notepad reflects both recorder-owned (plain + structured) and planner-owned updates
    notes = bundle.engine.notepad.snapshot().notes
    assert notes["Location"] == "Inner Exchange Chamber"
    assert "95" in notes["Status"] and "watchful" in notes["Status"]
    assert notes["Ambush"] == "Keeper prepares a counter-demand if player stalls."

    # ReferenceManager created canonical NPC & synced responder/recorder voice tags
    characters = bundle.reference_manager.export_characters()
    assert [c.name for c in characters] == ["Vault Keeper"]
    assert characters[0].gender == "nonbinary"
    assert characters[0].voice_tags == ["nonbinary", "accent=british"]
    assert bundle.canvas.story.get_character_voice_tags("Vault Keeper") == ["nonbinary", "accent=british"]

    # Healthy turn with concurrent ADK tools produces zero false blocking/orphan warnings
    assert "BLOCKING subsequent cycles" not in caplog.text
    assert "Dropping function responses with no matching function call" not in caplog.text

    # History contains responder/game/recorder lore reads, player action, narratron game action, story output
    # but NOT planner's deep_read_lore.
    history_events = bundle.engine.recording_journal.recent_history(20)
    kinds = [ev.kind for ev in history_events]
    assert "player_action" in kinds
    assert "game_action" in kinds
    assert "story_output" in kinds
    lore_readers = [str(ev.payload["reader"]) for ev in history_events if ev.kind == "lore_read"]
    assert "planner" not in lore_readers
    assert "responder" in lore_readers
    assert "game" in lore_readers
    assert "recorder" in lore_readers


def test_unified_pipeline_routine_ui_move_skips_responder_and_runs_narratron_counter_move(
    integration_harness: StoryEngineIntegrationHarness,
) -> None:
    """ADR-004 Verification #1: UI player commit -> PlayerGameModule skips Responder -> NarratronGameModule counter-moves -> Recorder commits both."""
    theater = integration_harness.prepare_theater(game_definition=exchange_definition())

    def decide(request: DecisionRequest) -> DecisionResult:
        answers: dict[str, DecisionAnswer] = {}
        for q in request.questions:
            if q.name == "should_take_narratron_game_action":
                answers[q.name] = PredicateAnswer(name=q.name, probability=0.95)
            elif q.question_type == "predicate":
                answers[q.name] = PredicateAnswer(name=q.name, probability=0.05)
            else:
                answers[q.name] = ChoiceAnswer(name=q.name, choice="none")
        return DecisionResult(provider="fake-decision", model="fake-decision-model", answers=answers)

    integration_harness.decision_provider.handler = decide

    call_order: list[str] = []

    def player_game(request: TextResponseRequest) -> TextResponseResult:
        call_order.append("player_game")
        assert "# Player Game Work (ui_action)" in request.prompt
        assert "narratron_place" not in request.prompt
        assert request.response_json_schema is not None
        assert request.response_json_schema["properties"]["game_actions"]["maxItems"] == 0
        decision = GameControlDecision(
            game_actions=(),
            narration_request=None,
            reason="Routine opening placement needs no immediate narration.",
        )
        return TextResponseResult(text=decision.model_dump_json(), provider="fake-text", model=GAME_MODEL)

    def narratron_game(request: TextResponseRequest) -> TextResponseResult:
        call_order.append("narratron_game")
        assert "# Narratron Game Work (ui_followup)" in request.prompt
        assert "player_place" in request.prompt  # committed UI player receipt context
        assert request.response_json_schema is not None
        variants = request.response_json_schema["properties"]["game_actions"]["items"]["anyOf"]
        allowed_names = {v["properties"]["name"]["enum"][0] for v in variants}
        assert allowed_names == {"narratron_place", "narratron_finalize"}
        decision = GameControlDecision(
            game_actions=(
                GameAction(name="narratron_place", arguments={"item": "green"}, revision=1),
            ),
            narration_request=None,
            reason="Routine counter-placement without narration.",
        )
        return TextResponseResult(text=decision.model_dump_json(), provider="fake-text", model=GAME_MODEL)

    def responder(request: TextResponseRequest) -> TextResponseResult:
        call_order.append("responder")
        raise AssertionError("Routine UI move with routine Narratron counter-move must skip Responder.")

    def recorder_llm(request: TextResponseRequest) -> TextResponseResult:
        call_order.append("recorder")
        assert "player_place" in request.prompt
        assert "narratron_place" in request.prompt
        return recorder_response(factual_updates={"Inventory": "Blue relic (red on table)"})

    integration_harness.text_provider.player_game_handler = player_game
    integration_harness.text_provider.narratron_game_handler = narratron_game
    integration_harness.text_provider.responder_handler = responder
    integration_harness.text_provider.recorder_handler = recorder_llm

    bundle = integration_harness.start_engine(theater)
    assert bundle.canvas.game is not None

    bundle.canvas.game.act(GameAction(name="player_place", arguments={"item": "red"}, revision=0))
    assert bundle.engine.wait_for_pending_events(10.0)

    assert call_order == ["player_game", "narratron_game", "recorder"]
    assert bundle.canvas.game.revision == 2
    assert bundle.canvas.game.state["player_offer"] == ["red"]
    assert bundle.canvas.game.state["narratron_offer"] == ["green"]
    assert len(integration_harness.text_provider.calls_for("responder")) == 0
    assert bundle.canvas.story.narration == ""
    assert bundle.engine.notepad.snapshot().notes["Inventory"] == "Blue relic (red on table)"

    turn = bundle.engine.turn_journal.turns()[0]
    assert turn.player_game_completed is True
    assert turn.narratron_game_completed is True
    assert turn.responder_skipped is True
    assert turn.recorder_completed is True
    assert turn.completed is True
    event_id = f"{turn.turn_id}:recording"
    assert bundle.engine.recording_journal.game_control_decision(event_id, stage="player_game") is not None
    assert bundle.engine.recording_journal.game_control_decision(event_id, stage="narratron_game") is not None
    assert len(bundle.engine.recording_journal.narratron_receipts(event_id)) == 1


def test_unified_pipeline_dramatic_ui_move_triggers_responder_once_before_narratron(
    integration_harness: StoryEngineIntegrationHarness,
) -> None:
    """ADR-004 Verification #2a: Dramatic UI move triggers Responder once before NarratronGameModule; Narratron cannot re-enter Responder."""
    theater = integration_harness.prepare_theater(game_definition=exchange_definition())

    def decide(request: DecisionRequest) -> DecisionResult:
        answers: dict[str, DecisionAnswer] = {}
        for q in request.questions:
            if q.name == "should_take_narratron_game_action":
                answers[q.name] = PredicateAnswer(name=q.name, probability=0.95)
            elif q.question_type == "predicate":
                answers[q.name] = PredicateAnswer(name=q.name, probability=0.05)
            else:
                answers[q.name] = ChoiceAnswer(name=q.name, choice="none")
        return DecisionResult(provider="fake-decision", model="fake-decision-model", answers=answers)

    integration_harness.decision_provider.handler = decide
    call_order: list[str] = []

    def player_game(request: TextResponseRequest) -> TextResponseResult:
        call_order.append("player_game")
        decision = GameControlDecision(
            game_actions=(),
            narration_request=NarrationRequest(
                user_action="Player placed the red relic dramatically.",
                brief="The red relic lands with a metallic ring on the exchange slab.",
            ),
            reason="Dramatic opening gambit warrants narration.",
        )
        return TextResponseResult(text=decision.model_dump_json(), provider="fake-text", model=GAME_MODEL)

    def responder(request: TextResponseRequest) -> TextResponseResult:
        call_order.append("responder")
        assert "The red relic lands with a metallic ring" in request.prompt
        assert "player_inventory" not in request.prompt
        assert "narratron_place" not in request.prompt
        assert "Dice rolling is disabled." in (request.system_instruction or "")
        return TextResponseResult(
            text=json.dumps({"narration": "A crisp chime echoes as the red relic settles."}),
            provider="fake-text",
            model=RESPONDER_MODEL,
        )

    def narratron_game(request: TextResponseRequest) -> TextResponseResult:
        call_order.append("narratron_game")
        assert "# Narratron Game Work (post_response)" in request.prompt
        assert "A crisp chime echoes" in request.prompt
        # Even if model mistakenly emits a narration_request after Responder already ran, it MUST be ignored.
        decision = GameControlDecision(
            game_actions=(
                GameAction(name="narratron_place", arguments={"item": "green"}, revision=1),
            ),
            narration_request=NarrationRequest(
                user_action="Duplicate narration attempt",
                brief="Must never run Responder a second time.",
            ),
            reason="Keeper answers with the green relic after narration.",
        )
        return TextResponseResult(text=decision.model_dump_json(), provider="fake-text", model=GAME_MODEL)

    def recorder_llm(request: TextResponseRequest) -> TextResponseResult:
        call_order.append("recorder")
        assert "A crisp chime echoes" in request.prompt
        assert "narratron_place" in request.prompt
        return recorder_response(factual_updates={"Inventory": "Blue relic (red offered)"})

    integration_harness.text_provider.player_game_handler = player_game
    integration_harness.text_provider.responder_handler = responder
    integration_harness.text_provider.narratron_game_handler = narratron_game
    integration_harness.text_provider.recorder_handler = recorder_llm

    bundle = integration_harness.start_engine(theater)
    assert bundle.canvas.game is not None

    bundle.canvas.game.act(GameAction(name="player_place", arguments={"item": "red"}, revision=0))
    assert bundle.engine.wait_for_pending_events(10.0)

    assert call_order == ["player_game", "responder", "narratron_game", "recorder"]
    assert len(integration_harness.text_provider.calls_for("responder")) == 1
    assert bundle.canvas.game.revision == 2
    assert bundle.canvas.game.state["narratron_offer"] == ["green"]
    assert bundle.canvas.story.narration == "A crisp chime echoes as the red relic settles."
    turn = bundle.engine.turn_journal.turns()[0]
    assert turn.player_game_completed and turn.narratron_game_completed and turn.recorder_completed
    assert not turn.responder_skipped
    narr_dec = bundle.engine.recording_journal.game_control_decision(
        f"{turn.turn_id}:recording", stage="narratron_game",
    )
    assert narr_dec is not None and narr_dec.narration_request is None


def test_unified_pipeline_routine_ui_move_with_dramatic_narratron_counter_triggers_responder_once(
    integration_harness: StoryEngineIntegrationHarness,
) -> None:
    """ADR-004 Verification #2b: UI-skipped turn triggers Responder once (SM2) when Narratron counter-move warrants narration."""
    theater = integration_harness.prepare_theater(game_definition=exchange_definition())

    def decide(request: DecisionRequest) -> DecisionResult:
        answers: dict[str, DecisionAnswer] = {}
        for q in request.questions:
            if q.name == "should_take_narratron_game_action":
                answers[q.name] = PredicateAnswer(name=q.name, probability=0.95)
            elif q.question_type == "predicate":
                answers[q.name] = PredicateAnswer(name=q.name, probability=0.05)
            else:
                answers[q.name] = ChoiceAnswer(name=q.name, choice="none")
        return DecisionResult(provider="fake-decision", model="fake-decision-model", answers=answers)

    integration_harness.decision_provider.handler = decide
    call_order: list[str] = []

    def player_game(request: TextResponseRequest) -> TextResponseResult:
        call_order.append("player_game")
        decision = GameControlDecision(
            game_actions=(),
            narration_request=None,
            reason="Routine player move; proceed silently to Narratron.",
        )
        return TextResponseResult(text=decision.model_dump_json(), provider="fake-text", model=GAME_MODEL)

    def narratron_game(request: TextResponseRequest) -> TextResponseResult:
        call_order.append("narratron_game")
        assert "# Narratron Game Work (ui_followup)" in request.prompt
        decision = GameControlDecision(
            game_actions=(
                GameAction(name="narratron_place", arguments={"item": "green"}, revision=1),
                GameAction(name="narratron_finalize", arguments={}, revision=2),
            ),
            narration_request=NarrationRequest(
                user_action="Keeper locks in a decisive counter-offer.",
                brief="The Keeper sets down the green relic and slams the brass seal to lock the exchange.",
            ),
            reason="Keeper locked a decisive exchange offer.",
        )
        return TextResponseResult(text=decision.model_dump_json(), provider="fake-text", model=GAME_MODEL)

    def responder(request: TextResponseRequest) -> TextResponseResult:
        call_order.append("responder")
        assert "The Keeper sets down the green relic and slams the brass seal" in request.prompt
        assert "narratron_inventory" not in request.prompt
        assert "Dice rolling is disabled." in (request.system_instruction or "")
        return TextResponseResult(
            text=json.dumps({"narration": "The brass seal rings out as the Keeper locks the exchange."}),
            provider="fake-text",
            model=RESPONDER_MODEL,
        )

    def recorder_llm(request: TextResponseRequest) -> TextResponseResult:
        call_order.append("recorder")
        assert "The brass seal rings out" in request.prompt
        assert "narratron_finalize" in request.prompt
        return recorder_response(factual_updates={"Inventory": "Blue relic (exchange locked)"})

    integration_harness.text_provider.player_game_handler = player_game
    integration_harness.text_provider.narratron_game_handler = narratron_game
    integration_harness.text_provider.responder_handler = responder
    integration_harness.text_provider.recorder_handler = recorder_llm

    bundle = integration_harness.start_engine(theater)
    assert bundle.canvas.game is not None

    bundle.canvas.game.act(GameAction(name="player_place", arguments={"item": "red"}, revision=0))
    assert bundle.engine.wait_for_pending_events(10.0)

    assert call_order == ["player_game", "narratron_game", "responder", "recorder"]
    assert len(integration_harness.text_provider.calls_for("responder")) == 1
    assert bundle.canvas.game.revision == 3
    assert bundle.canvas.game.state["narratron_done"] is True
    assert bundle.canvas.story.narration == "The brass seal rings out as the Keeper locks the exchange."
    turn = bundle.engine.turn_journal.turns()[0]
    assert turn.player_game_completed and turn.narratron_game_completed and turn.recorder_completed
    assert not turn.responder_skipped


def test_unified_pipeline_spoken_headless_dungeon_bootstrap_moves_blocked_and_world_mutation(
    integration_harness: StoryEngineIntegrationHarness,
) -> None:
    """ADR-004 Verification #3: Bootstrap before Turn 1, spoken move before Responder, blocked move with zero mutations, post-response Narratron world mutation."""
    theater = integration_harness.prepare_theater(game_definition=_headless_dungeon_definition())

    gate_state = {"player": False, "narratron": False}

    def decide(request: DecisionRequest) -> DecisionResult:
        answers: dict[str, DecisionAnswer] = {}
        for q in request.questions:
            if q.name == "should_take_player_game_action":
                assert "set_exit" not in request.input_text
                assert "update_room" not in request.input_text
                answers[q.name] = PredicateAnswer(name=q.name, probability=0.95 if gate_state["player"] else 0.05)
            elif q.name == "should_take_narratron_game_action":
                assert "pick_up_key" not in request.input_text
                answers[q.name] = PredicateAnswer(name=q.name, probability=0.95 if gate_state["narratron"] else 0.05)
            elif q.question_type == "predicate":
                answers[q.name] = PredicateAnswer(name=q.name, probability=0.05)
            else:
                answers[q.name] = ChoiceAnswer(name=q.name, choice="none")
        return DecisionResult(provider="fake-decision", model="fake-decision-model", answers=answers)

    integration_harness.decision_provider.handler = decide

    call_order: list[str] = []
    player_attempts = 0

    def player_game(request: TextResponseRequest) -> TextResponseResult:
        nonlocal player_attempts
        player_attempts += 1
        call_order.append(f"player_game:{player_attempts}")
        assert "# Player Game Work (spoken_action)" in request.prompt
        # PlayerGameModule sees ONLY player-actor transitions.
        assert "set_exit" not in request.prompt
        assert "update_room" not in request.prompt
        assert "init_dungeon" not in request.prompt
        assert request.response_json_schema is not None
        ga_items = request.response_json_schema["properties"]["game_actions"]["items"]
        variants = ga_items["anyOf"] if "anyOf" in ga_items else [ga_items]
        allowed_names = {v["properties"]["name"]["enum"][0] for v in variants}
        assert allowed_names <= {"move", "pick_up_key"}
        assert "set_exit" not in allowed_names and "update_room" not in allowed_names

        if player_attempts == 1:
            # Turn 2: Valid spoken descent from Level 0 -> Level 1
            decision = GameControlDecision(
                game_actions=(GameAction(name="move", arguments={"direction": "d"}, revision=1),),
                narrative_brief=(
                    "The Inspector descended the drainage stair into the Cistern Vault (Level 1). "
                    "Features: rusted sluice gate. Open exits: Up to Sealed Threshold, Down through a locked iron hatch requiring the Brass Sluice Key."
                ),
                reason="Player descended from Sealed Threshold to Cistern Vault.",
            )
        elif player_attempts == 2:
            # Turn 3 attempt 1: Model tries illegal move through locked hatch -> runtime rejects!
            decision = GameControlDecision(
                game_actions=(GameAction(name="move", arguments={"direction": "d"}, revision=4),),
                narrative_brief="Attempted descent.",
                reason="Attempting downward passage.",
            )
        else:
            # Turn 3 attempt 2: After rejection feedback, emit grounded blocked brief and zero mutations!
            assert "Rejected Player game actions" in request.prompt
            decision = GameControlDecision(
                game_actions=(),
                narrative_brief=(
                    "Blocked: The iron hatch leading down to Level 2 is locked and requires the Brass Sluice Key. "
                    "The Inspector remains in the Cistern Vault."
                ),
                reason="Downward hatch is locked without Brass Sluice Key.",
            )
        return TextResponseResult(text=decision.model_dump_json(), provider="fake-text", model=GAME_MODEL)

    responder_prompts: list[str] = []

    def responder(request: TextResponseRequest) -> TextResponseResult:
        call_order.append(f"responder:{len(responder_prompts) + 1}")
        responder_prompts.append(request.prompt)
        # Responder NEVER sees raw game state, receipts, or action schemas.
        assert '"down_open"' not in request.prompt
        assert '"hatch_locked"' not in request.prompt
        assert "# Current Game State" not in request.prompt
        assert '"parameters"' not in request.prompt
        assert '"receipt"' not in request.prompt
        if len(responder_prompts) == 1:
            narration = "Dust motes hang in the stillness of the Sealed Threshold."
        elif len(responder_prompts) == 2:
            assert "# Authoritative Game Outcome Brief" in request.prompt
            assert "Cistern Vault" in request.prompt
            narration = "Cold water laps in the Cistern Vault; you wedge iron debris to barricade the upper stair."
        else:
            assert "# Authoritative Game Outcome Brief" in request.prompt
            assert "Brass Sluice Key" in request.prompt
            narration = "The riveted iron hatch resists every heave—its keyhole awaits the Brass Sluice Key."
        return TextResponseResult(
            text=json.dumps({"narration": narration}),
            provider="fake-text",
            model=RESPONDER_MODEL,
        )

    def narratron_game(request: TextResponseRequest) -> TextResponseResult:
        call_order.append("narratron_game")
        assert "# Narratron Game Work (post_response)" in request.prompt
        assert "barricade the upper stair" in request.prompt
        # NarratronGameModule sees ONLY narratron-actor transitions.
        assert request.response_json_schema is not None
        variants = request.response_json_schema["properties"]["game_actions"]["items"]["anyOf"]
        allowed_names = {v["properties"]["name"]["enum"][0] for v in variants}
        assert allowed_names == {"set_exit", "update_room"}
        assert "move" not in allowed_names and "pick_up_key" not in allowed_names
        decision = GameControlDecision(
            game_actions=(
                GameAction(name="set_exit", arguments={"up_open": False}, revision=2),
                GameAction(name="update_room", arguments={"feature": "Barricaded stair"}, revision=3),
            ),
            narration_request=None,
            reason="Barricaded upward stair and recorded room feature change.",
        )
        return TextResponseResult(text=decision.model_dump_json(), provider="fake-text", model=GAME_MODEL)

    recorder_prompts: list[str] = []

    def recorder_llm(request: TextResponseRequest) -> TextResponseResult:
        call_order.append(f"recorder:{len(recorder_prompts) + 1}")
        recorder_prompts.append(request.prompt)
        return recorder_response(factual_updates={"Location": f"Step {len(recorder_prompts)}"})

    integration_harness.text_provider.player_game_handler = player_game
    integration_harness.text_provider.narratron_game_handler = narratron_game
    integration_harness.text_provider.responder_handler = responder
    integration_harness.text_provider.recorder_handler = recorder_llm

    # Pre-Turn-1 session bootstrap runs init_dungeon automatically with zero LLM calls!
    bundle = integration_harness.start_engine(theater)
    assert bundle.canvas.game is not None
    assert bundle.canvas.game.state["initialized"] is True
    assert bundle.canvas.game.revision == 1
    assert len(integration_harness.text_provider.calls) == 0

    # Turn 1: Pure observation -> skips both PlayerGameModule and NarratronGameModule!
    gate_state["player"] = False
    gate_state["narratron"] = False
    res1 = bundle.engine.resolve_action("Listen carefully to the dripping darkness", drain=True)
    assert "error" not in res1
    assert call_order == ["responder:1", "recorder:1"]
    assert bundle.canvas.game.revision == 1

    # Turn 2: Spoken descent resolves in PlayerGameModule BEFORE Responder; world mutation resolves in NarratronGameModule AFTER Responder!
    gate_state["player"] = True
    gate_state["narratron"] = True
    res2 = bundle.engine.resolve_action("Descend the drainage stair and barricade it behind me", drain=True)
    assert "error" not in res2
    assert call_order == [
        "responder:1", "recorder:1",
        "player_game:1", "responder:2", "narratron_game", "recorder:2",
    ]
    assert bundle.canvas.game.revision == 4
    assert bundle.canvas.game.state["level"] == 1
    assert bundle.canvas.game.state["room"] == "Cistern Vault"
    assert bundle.canvas.game.state["up_open"] is False
    assert "Barricaded stair" in bundle.canvas.game.state["features"]
    # Recorder saw BOTH player move receipt AND narratron set_exit/update_room receipts!
    assert "# Committed Player Game Receipts" in recorder_prompts[1]
    assert '"move"' in recorder_prompts[1]
    assert "# Committed Narratron Game Receipts" in recorder_prompts[1]
    assert '"set_exit"' in recorder_prompts[1]
    assert '"update_room"' in recorder_prompts[1]
    # Both decisions persisted for the SAME event_id under separate stages!
    turn2 = bundle.engine.turn_journal.turns()[1]
    event2_id = f"{turn2.turn_id}:recording"
    assert bundle.engine.recording_journal.game_control_decision(event2_id, stage="player_game") is not None
    assert bundle.engine.recording_journal.game_control_decision(event2_id, stage="narratron_game") is not None
    assert len(bundle.engine.recording_journal.player_receipts(event2_id)) == 1
    assert len(bundle.engine.recording_journal.narratron_receipts(event2_id)) == 2
    assert bundle.engine.recording_journal.is_game_control_completed(event2_id) is True

    # Turn 3: Blocked spoken move -> zero invalid GameState mutations + grounded blocked brief to Responder!
    gate_state["player"] = True
    gate_state["narratron"] = False
    res3 = bundle.engine.resolve_action("Climb down through the iron hatch to Level 2", drain=True)
    assert "error" not in res3
    assert bundle.canvas.game.revision == 4  # zero invalid mutation!
    assert bundle.canvas.game.state["level"] == 1
    assert "Brass Sluice Key" in bundle.canvas.story.narration


def test_actor_isolation_prevents_cross_actor_schemas_and_commits(
    integration_harness: StoryEngineIntegrationHarness,
) -> None:
    """ADR-004 Verification: PlayerGameModule fails loudly on narratron actions; NarratronGameModule fails loudly on player actions."""
    theater = integration_harness.prepare_theater(game_definition=exchange_definition())

    gate_state = {"player": True, "narratron": False}

    def decide(request: DecisionRequest) -> DecisionResult:
        answers: dict[str, DecisionAnswer] = {}
        for q in request.questions:
            if q.name == "should_take_player_game_action":
                answers[q.name] = PredicateAnswer(name=q.name, probability=0.95 if gate_state["player"] else 0.05)
            elif q.name == "should_take_narratron_game_action":
                answers[q.name] = PredicateAnswer(name=q.name, probability=0.95 if gate_state["narratron"] else 0.05)
            elif q.question_type == "predicate":
                answers[q.name] = PredicateAnswer(name=q.name, probability=0.05)
            else:
                answers[q.name] = ChoiceAnswer(name=q.name, choice="none")
        return DecisionResult(provider="fake-decision", model="fake-decision-model", answers=answers)

    integration_harness.decision_provider.handler = decide

    # 1. PlayerGameModule tries to commit a narratron-actor action -> MUST fail loudly with zero mutations!
    def rogue_player_game(request: TextResponseRequest) -> TextResponseResult:
        assert request.response_json_schema is not None
        variants = request.response_json_schema["properties"]["game_actions"]["items"]["anyOf"]
        allowed = {v["properties"]["name"]["enum"][0] for v in variants}
        assert allowed == {"player_place", "player_finalize"}
        assert "narratron_place" not in allowed
        decision = GameControlDecision(
            game_actions=(GameAction(name="narratron_place", arguments={"item": "green"}, revision=0),),
            narrative_brief="Attempted cross-actor cheat.",
            reason="Cross-actor test.",
        )
        return TextResponseResult(text=decision.model_dump_json(), provider="fake-text", model=GAME_MODEL)

    integration_harness.text_provider.player_game_handler = rogue_player_game
    bundle = integration_harness.start_engine(theater)
    assert bundle.canvas.game is not None

    err_player = bundle.engine.resolve_action("Force the Keeper to place green")
    assert "error" in err_player
    assert "cannot take that game action" in str(err_player["error"]).lower()
    assert bundle.canvas.game.revision == 0
    assert bundle.canvas.game.state["narratron_offer"] == []
    assert len(integration_harness.text_provider.calls_for("responder")) == 0

    # Recover Turn 1 cleanly by making PlayerGameModule return no action, then test NarratronGameModule cross-actor violation!
    gate_state["narratron"] = True

    def safe_player_game(request: TextResponseRequest) -> TextResponseResult:
        return TextResponseResult(
            text=GameControlDecision(
                game_actions=(),
                narrative_brief="No player move made.",
                reason="Recovered cleanly.",
            ).model_dump_json(),
            provider="fake-text",
            model=GAME_MODEL,
        )

    def rogue_narratron_game(request: TextResponseRequest) -> TextResponseResult:
        assert request.response_json_schema is not None
        ga_items = request.response_json_schema["properties"]["game_actions"]["items"]
        variants = ga_items["anyOf"] if "anyOf" in ga_items else [ga_items]
        allowed = {v["properties"]["name"]["enum"][0] for v in variants}
        assert allowed == {"narratron_place"}
        assert "player_place" not in allowed
        decision = GameControlDecision(
            game_actions=(GameAction(name="player_place", arguments={"item": "red"}, revision=0),),
            narration_request=None,
            reason="Cross-actor test.",
        )
        return TextResponseResult(text=decision.model_dump_json(), provider="fake-text", model=GAME_MODEL)

    integration_harness.text_provider.player_game_handler = safe_player_game
    integration_harness.text_provider.narratron_game_handler = rogue_narratron_game

    bundle.engine.retry_pending_turns()
    assert not bundle.engine.wait_for_pending_events(10.0)
    assert bundle.canvas.game.revision == 0
    assert bundle.canvas.game.state["player_offer"] == []
    turn = bundle.engine.turn_journal.turns()[0]
    assert turn.player_game_completed is True
    assert turn.narratron_game_completed is False
    assert turn.recorder_completed is False


def test_crash_recovery_at_player_game_and_post_responder_boundaries(
    integration_harness: StoryEngineIntegrationHarness,
) -> None:
    """ADR-004 Verification #4: Crash/restart after player_game_completed and after Responder completion reuses receipts with zero duplicate actions."""
    theater = integration_harness.prepare_theater(game_definition=exchange_definition())

    def decide(request: DecisionRequest) -> DecisionResult:
        answers: dict[str, DecisionAnswer] = {}
        for q in request.questions:
            if q.name in ("should_take_player_game_action", "should_take_narratron_game_action"):
                answers[q.name] = PredicateAnswer(name=q.name, probability=0.95)
            elif q.question_type == "predicate":
                answers[q.name] = PredicateAnswer(name=q.name, probability=0.05)
            else:
                answers[q.name] = ChoiceAnswer(name=q.name, choice="none")
        return DecisionResult(provider="fake-decision", model="fake-decision-model", answers=answers)

    integration_harness.decision_provider.handler = decide

    fail_state = {"responder": True, "narratron": True}

    def player_game(request: TextResponseRequest) -> TextResponseResult:
        decision = GameControlDecision(
            game_actions=(GameAction(name="player_place", arguments={"item": "red"}, revision=0),),
            narrative_brief="Player placed the red relic on the exchange table.",
            reason="Spoken placement committed.",
        )
        return TextResponseResult(text=decision.model_dump_json(), provider="fake-text", model=GAME_MODEL)

    def responder(request: TextResponseRequest) -> TextResponseResult:
        if fail_state["responder"]:
            raise TextResponseProviderError("503 Responder crashed after PlayerGameModule")
        assert "Player placed the red relic on the exchange table." in request.prompt
        return TextResponseResult(
            text=json.dumps({"narration": "The red relic gleams on the obsidian table."}),
            provider="fake-text",
            model=RESPONDER_MODEL,
        )

    def narratron_game(request: TextResponseRequest) -> TextResponseResult:
        if fail_state["narratron"]:
            raise TextResponseProviderError("503 Narratron crashed after Responder")
        decision = GameControlDecision(
            game_actions=(GameAction(name="narratron_place", arguments={"item": "green"}, revision=1),),
            narration_request=None,
            reason="Keeper placed green relic after restart recovery.",
        )
        return TextResponseResult(text=decision.model_dump_json(), provider="fake-text", model=GAME_MODEL)

    integration_harness.text_provider.player_game_handler = player_game
    integration_harness.text_provider.responder_handler = responder
    integration_harness.text_provider.narratron_game_handler = narratron_game

    # Stage 1: PlayerGameModule commits player_place (rev 0 -> 1), then Responder crashes!
    first = integration_harness.start_engine(theater)
    err1 = first.engine.resolve_action("Place the red relic on the table")
    assert "error" in err1
    assert first.canvas.game is not None and first.canvas.game.revision == 1
    assert first.canvas.game.state["player_offer"] == ["red"]
    t1 = first.engine.turn_journal.turns()[0]
    assert t1.player_game_completed is True
    assert t1.response is None
    assert t1.narratron_game_completed is False
    assert t1.recorder_completed is False
    assert len(integration_harness.text_provider.calls_for("player_game")) == 1
    integration_harness.close_bundle(first)

    # Cold restart #1: Responder recovers, delivers, then NarratronGameModule crashes!
    fail_state["responder"] = False
    second = integration_harness.start_engine(theater)
    assert not second.engine.wait_for_pending_events(10.0)
    # PlayerGameModule was NOT re-invoked and player_place was NOT duplicated!
    assert len(integration_harness.text_provider.calls_for("player_game")) == 1
    assert second.canvas.game is not None and second.canvas.game.revision == 1
    assert second.canvas.story.narration == "The red relic gleams on the obsidian table."
    t2 = second.engine.turn_journal.turns()[0]
    assert t2.player_game_completed is True
    assert t2.response is not None and t2.delivered is True
    assert t2.narratron_game_completed is False
    assert t2.recorder_completed is False
    responder_calls_after_second = len(integration_harness.text_provider.calls_for("responder"))
    integration_harness.close_bundle(second)

    # Cold restart #2: NarratronGameModule recovers & commits narratron_place (rev 1 -> 2), Recorder finishes!
    fail_state["narratron"] = False
    third = integration_harness.start_engine(theater)
    assert third.engine.wait_for_pending_events(10.0)
    assert len(integration_harness.text_provider.calls_for("player_game")) == 1
    assert len(integration_harness.text_provider.calls_for("responder")) == responder_calls_after_second
    assert third.canvas.game is not None and third.canvas.game.revision == 2
    assert third.canvas.game.state["player_offer"] == ["red"]
    assert third.canvas.game.state["narratron_offer"] == ["green"]
    t3 = third.engine.turn_journal.turns()[0]
    assert t3.player_game_completed and t3.narratron_game_completed and t3.recorder_completed and t3.completed
    event_id = f"{t3.turn_id}:recording"
    assert len(third.engine.recording_journal.player_receipts(event_id)) == 1
    assert len(third.engine.recording_journal.narratron_receipts(event_id)) == 1
    assert third.engine.recording_journal.pending() == []


def test_crash_recovery_after_ui_narratron_requests_sm2_and_after_player_commit_before_journal(
    integration_harness: StoryEngineIntegrationHarness,
) -> None:
    """ADR-004 Verification #4: UI SM2 crash recovery and PlayerGameModule pre-journal receipt recovery."""
    # Part A: UI routine move skips SM -> NarratronGameModule commits counter-move & requests SM2 -> SM2 crashes -> restart runs only SM2 + Recorder.
    theater_ui = integration_harness.prepare_theater("vault-ui-sm2", game_definition=exchange_definition())

    def decide_ui(request: DecisionRequest) -> DecisionResult:
        answers: dict[str, DecisionAnswer] = {}
        for q in request.questions:
            if q.name == "should_take_narratron_game_action":
                answers[q.name] = PredicateAnswer(name=q.name, probability=0.95)
            elif q.question_type == "predicate":
                answers[q.name] = PredicateAnswer(name=q.name, probability=0.05)
            else:
                answers[q.name] = ChoiceAnswer(name=q.name, choice="none")
        return DecisionResult(provider="fake-decision", model="fake-decision-model", answers=answers)

    integration_harness.decision_provider.handler = decide_ui
    fail_sm2 = {"fail": True}

    def ui_player_game(request: TextResponseRequest) -> TextResponseResult:
        return TextResponseResult(
            text=GameControlDecision(narration_request=None, reason="Routine UI move.").model_dump_json(),
            provider="fake-text",
            model=GAME_MODEL,
        )

    def ui_narratron_game(request: TextResponseRequest) -> TextResponseResult:
        return TextResponseResult(
            text=GameControlDecision(
                game_actions=(GameAction(name="narratron_place", arguments={"item": "green"}, revision=1),),
                narration_request=NarrationRequest(
                    user_action="Keeper slams down the green relic.",
                    brief="The Keeper slams down the green relic in answer.",
                ),
                reason="Dramatic counter-move warrants SM2.",
            ).model_dump_json(),
            provider="fake-text",
            model=GAME_MODEL,
        )

    def sm2_responder(request: TextResponseRequest) -> TextResponseResult:
        if fail_sm2["fail"]:
            raise TextResponseProviderError("503 SM2 crashed")
        assert "The Keeper slams down the green relic in answer." in request.prompt
        return TextResponseResult(
            text=json.dumps({"narration": "Recovered SM2 narration of the Keeper's move."}),
            provider="fake-text",
            model=RESPONDER_MODEL,
        )

    integration_harness.text_provider.player_game_handler = ui_player_game
    integration_harness.text_provider.narratron_game_handler = ui_narratron_game
    integration_harness.text_provider.responder_handler = sm2_responder

    run1 = integration_harness.start_engine(theater_ui)
    assert run1.canvas.game is not None
    run1.canvas.game.act(GameAction(name="player_place", arguments={"item": "red"}, revision=0))
    assert not run1.engine.wait_for_pending_events(10.0)
    assert run1.canvas.game.revision == 2
    turn_ui = run1.engine.turn_journal.turns()[0]
    assert turn_ui.player_game_completed is True
    assert turn_ui.narratron_game_completed is True
    assert turn_ui.response is None
    assert turn_ui.responder_skipped is False
    pg_calls_before = len(integration_harness.text_provider.calls_for("player_game"))
    ng_calls_before = len(integration_harness.text_provider.calls_for("narratron_game"))
    integration_harness.close_bundle(run1)

    fail_sm2["fail"] = False
    run2 = integration_harness.start_engine(theater_ui)
    assert run2.engine.wait_for_pending_events(10.0)
    assert len(integration_harness.text_provider.calls_for("player_game")) == pg_calls_before
    assert len(integration_harness.text_provider.calls_for("narratron_game")) == ng_calls_before
    assert run2.canvas.game is not None and run2.canvas.game.revision == 2
    assert run2.canvas.story.narration == "Recovered SM2 narration of the Keeper's move."
    assert run2.engine.turn_journal.turns()[0].completed is True
    integration_harness.close_bundle(run2)

    # Part B: Spoken PlayerGameModule commits to GameState, then crashes before journal write -> retry recovers receipt without re-executing!
    theater_rec = integration_harness.prepare_theater("vault-player-receipt-rec", game_definition=exchange_definition())

    def decide_spoken(request: DecisionRequest) -> DecisionResult:
        answers: dict[str, DecisionAnswer] = {}
        for q in request.questions:
            if q.name == "should_take_player_game_action":
                answers[q.name] = PredicateAnswer(name=q.name, probability=0.95)
            elif q.question_type == "predicate":
                answers[q.name] = PredicateAnswer(name=q.name, probability=0.05)
            else:
                answers[q.name] = ChoiceAnswer(name=q.name, choice="none")
        return DecisionResult(provider="fake-decision", model="fake-decision-model", answers=answers)

    integration_harness.decision_provider.handler = decide_spoken
    spoken_attempts = 0

    def spoken_player_game(request: TextResponseRequest) -> TextResponseResult:
        nonlocal spoken_attempts
        spoken_attempts += 1
        if spoken_attempts == 1:
            decision = GameControlDecision(
                game_actions=(GameAction(name="player_place", arguments={"item": "red"}, revision=0),),
                narrative_brief="Red relic placed.",
                reason="First attempt before journal failure.",
            )
        else:
            assert "Already committed Player receipts" in request.prompt
            assert '"player_place"' in request.prompt
            decision = GameControlDecision(
                game_actions=(),
                narrative_brief="Red relic already placed on the table.",
                reason="Reused committed player receipt without repeating.",
            )
        return TextResponseResult(text=decision.model_dump_json(), provider="fake-text", model=GAME_MODEL)

    integration_harness.text_provider.player_game_handler = spoken_player_game
    integration_harness.text_provider.responder_handler = integration_harness.text_provider._default_responder

    bundle_rec = integration_harness.start_engine(theater_rec)
    assert bundle_rec.canvas.game is not None
    with patch.object(bundle_rec.engine.recording_journal, "record_game_receipt", side_effect=OSError("journal offline")):
        err = bundle_rec.engine.resolve_action("Place the red relic")
        assert "error" in err
    assert bundle_rec.canvas.game.revision == 1
    assert bundle_rec.canvas.game.state["player_offer"] == ["red"]

    bundle_rec.engine.retry_pending_turns()
    assert bundle_rec.engine.wait_for_pending_events(10.0)
    assert bundle_rec.canvas.game.revision == 1  # NOT re-executed!
    assert spoken_attempts == 2
    turn_rec = bundle_rec.engine.turn_journal.turns()[0]
    assert turn_rec.completed is True
    assert len(bundle_rec.engine.recording_journal.player_receipts(f"{turn_rec.turn_id}:recording")) == 1


# ---------------------------------------------------------------------------
# 2. API backend failures, timeouts, malformed responses, & recovery
# ---------------------------------------------------------------------------


def test_decision_provider_failure_at_responder_lore_and_game_gate_recovers_cleanly(
    integration_harness: StoryEngineIntegrationHarness,
) -> None:
    theater = integration_harness.prepare_theater(game_definition=exchange_definition())

    fail_mode: dict[str, str] = {"stage": "player_game_gate"}

    def decide(request: DecisionRequest) -> DecisionResult:
        names = {q.name for q in request.questions}
        if fail_mode["stage"] == "player_game_gate" and "should_take_player_game_action" in names:
            raise DecisionProviderError("Decision API 503 during player game gate")
        if fail_mode["stage"] == "responder_lore" and "primary_lore_document" in names:
            raise DecisionProviderError("Decision API 503 during lore selection")
        if fail_mode["stage"] == "narratron_game_gate" and "should_take_narratron_game_action" in names:
            raise DecisionProviderError("Decision API timeout during narratron game gate")
        answers: dict[str, DecisionAnswer] = {}
        for q in request.questions:
            if q.question_type == "predicate":
                answers[q.name] = PredicateAnswer(name=q.name, probability=0.05)
            else:
                if q.name.startswith("planner_context_"):
                    answers[q.name] = PredicateAnswer(name=q.name, probability=0.0)
                else:
                    answers[q.name] = ChoiceAnswer(name=q.name, choice="none")
        return DecisionResult(provider="fake-decision", model="fake-decision-model", answers=answers)

    integration_harness.decision_provider.handler = decide
    bundle = integration_harness.start_engine(theater)

    # Phase A0: Fail at pre-response player game gate
    res0 = bundle.engine.resolve_action("Check the vault inscription")
    assert "error" in res0
    assert "player game gate" in str(res0["error"])
    assert not bundle.engine.is_action_in_flight
    assert bundle.canvas.story.narration == ""
    assert len(integration_harness.text_provider.calls_for("responder")) == 0

    # Phase A: Recover player game gate, fail at responder lore pre-selection
    fail_mode["stage"] = "responder_lore"
    bundle.engine.retry_pending_turns()
    assert not bundle.engine.wait_for_pending_events(10.0)
    assert bundle.canvas.story.narration == ""
    assert len(integration_harness.text_provider.calls_for("responder")) == 0

    # Phase B: Recover lore selection, fail at background narratron game gate after responder succeeds
    fail_mode["stage"] = "narratron_game_gate"
    bundle.engine.retry_pending_turns()
    assert not bundle.engine.wait_for_pending_events(10.0)
    # Scene was already delivered to canvas even though background narratron game gate failed!
    assert bundle.canvas.story.narration == "The brass lock yields with a crisp click."
    assert len(integration_harness.text_provider.calls_for("responder")) == 1
    turn = bundle.engine.turn_journal.turns()[0]
    assert turn.player_game_completed is True
    assert turn.response is not None and turn.delivered and not turn.narratron_game_completed and not turn.recorder_completed

    # Phase C: Recover narratron game gate -> retries recording without re-calling responder
    fail_mode["stage"] = "healthy"
    bundle.engine.retry_pending_turns()
    assert bundle.engine.wait_for_pending_events(10.0)
    assert len(integration_harness.text_provider.calls_for("responder")) == 1
    assert bundle.engine.turn_journal.turns()[0].completed
    assert bundle.engine.notepad.snapshot().notes["Inventory"] == "Brass key"


def test_responder_text_api_failures_and_timeout_leave_engine_recoverable(
    integration_harness: StoryEngineIntegrationHarness,
) -> None:
    theater = integration_harness.prepare_theater()
    late_release = Event()
    late_entered = Event()
    attempt = 0

    def responder(request: TextResponseRequest) -> TextResponseResult:
        nonlocal attempt
        attempt += 1
        if attempt == 1:
            raise TextResponseProviderError("503 Responder API unavailable")
        if attempt == 2:
            return TextResponseResult(
                text="{not valid json",
                provider="fake-text",
                model=RESPONDER_MODEL,
            )
        if attempt == 3:
            late_entered.set()
            late_release.wait(5.0)
            return TextResponseResult(
                text=json.dumps({"narration": "LATE_STALE_OUTPUT_MUST_NOT_APPEAR"}),
                provider="fake-text",
                model=RESPONDER_MODEL,
            )
        return TextResponseResult(
            text=json.dumps({"narration": "Fresh recovered narration after transient failures."}),
            provider="fake-text",
            model=RESPONDER_MODEL,
        )

    integration_harness.text_provider.responder_handler = responder
    bundle = integration_harness.start_engine(theater)
    bundle.engine.response_module.user_action_timeout_seconds = 0.15

    try:
        # Attempt 1: 503 error
        err1 = bundle.engine.resolve_action("Push the heavy bronze door")
        assert "error" in err1
        assert "503" in str(err1["error"])
        assert bundle.canvas.story.narration == ""

        # Attempt 2: malformed JSON
        bundle.engine.retry_pending_turns()
        assert not bundle.engine.wait_for_pending_events(10.0)
        assert bundle.canvas.story.narration == ""

        # Attempt 3: timeout with late completion
        bundle.engine.retry_pending_turns()
        assert late_entered.wait(5.0)
        assert not bundle.engine.wait_for_pending_events(10.0)
        assert bundle.canvas.story.narration == ""
        late_release.set()
        time.sleep(0.05)
        assert "LATE_STALE_OUTPUT" not in bundle.canvas.story.narration
        assert bundle.engine.turn_journal.turns()[0].response is None

        # Attempt 4: healthy recovery
        bundle.engine.retry_pending_turns()
        assert bundle.engine.wait_for_pending_events(10.0)
        assert bundle.canvas.story.narration == "Fresh recovered narration after transient failures."
        assert bundle.engine.turn_journal.turns()[0].completed
        assert len(bundle.engine.turn_journal.turns()) == 1
    finally:
        late_release.set()


def test_game_module_invalid_action_corrective_retry_and_timeout_recovery(
    integration_harness: StoryEngineIntegrationHarness,
) -> None:
    theater = integration_harness.prepare_theater(game_definition=exchange_definition())

    def decide(request: DecisionRequest) -> DecisionResult:
        answers: dict[str, DecisionAnswer] = {}
        for q in request.questions:
            if q.name == "should_take_narratron_game_action":
                answers[q.name] = PredicateAnswer(name=q.name, probability=0.95)
            elif q.question_type == "predicate":
                answers[q.name] = PredicateAnswer(name=q.name, probability=0.05)
            else:
                answers[q.name] = ChoiceAnswer(name=q.name, choice="none")
        return DecisionResult(provider="fake-decision", model="fake-decision-model", answers=answers)

    integration_harness.decision_provider.handler = decide

    timeout_entered = Event()
    timeout_release = Event()
    game_attempt = 0
    keep_game_down = False

    def narratron_game_controller(request: TextResponseRequest) -> TextResponseResult:
        nonlocal game_attempt
        game_attempt += 1
        if game_attempt == 1:
            # Invalid action: wrong item not in narratron_inventory -> game runtime rejects!
            bad = GameControlDecision(
                game_actions=(
                    GameAction(name="narratron_place", arguments={"item": "nonexistent_ruby"}, revision=1),
                ),
                narration_request=None,
                reason="Attempted invalid ruby placement.",
            )
            return TextResponseResult(text=bad.model_dump_json(), provider="fake-text", model=GAME_MODEL)
        if game_attempt == 2:
            # Corrective retry must include rejection feedback in prompt!
            assert "Rejected Narratron game actions" in request.prompt
            assert "nonexistent_ruby" in request.prompt
            good = GameControlDecision(
                game_actions=(
                    GameAction(name="narratron_place", arguments={"item": "green"}, revision=1),
                ),
                narration_request=None,
                reason="Corrected to available green relic.",
            )
            return TextResponseResult(text=good.model_dump_json(), provider="fake-text", model=GAME_MODEL)
        if game_attempt == 3:
            timeout_entered.set()
            timeout_release.wait(5.0)
            return TextResponseResult(
                text=GameControlDecision(reason="Late game output").model_dump_json(),
                provider="fake-text",
                model=GAME_MODEL,
            )
        if keep_game_down:
            raise TextResponseProviderError("Game API still unavailable")
        recovered = GameControlDecision(
            game_actions=(GameAction(name="narratron_finalize", arguments={}, revision=3),),
            narration_request=None,
            reason="Recovered after timeout and finalized offer.",
        )
        return TextResponseResult(text=recovered.model_dump_json(), provider="fake-text", model=GAME_MODEL)

    integration_harness.text_provider.narratron_game_handler = narratron_game_controller
    bundle = integration_harness.start_engine(theater)
    bundle.engine.narratron_game_module.game_action_timeout_seconds = 0.15
    assert bundle.canvas.game is not None

    try:
        # Turn 1: Invalid action rejected on attempt 1, corrected automatically on attempt 2!
        bundle.canvas.game.act(GameAction(name="player_place", arguments={"item": "red"}, revision=0))
        assert bundle.engine.wait_for_pending_events(10.0)
        assert game_attempt == 2
        assert bundle.canvas.game.revision == 2
        assert bundle.canvas.game.state["narratron_offer"] == ["green"]

        # Turn 2: Narratron game API times out -> blocks subsequent spoken action while game API stays down
        keep_game_down = True
        bundle.canvas.game.act(GameAction(name="player_place", arguments={"item": "blue"}, revision=2))
        assert timeout_entered.wait(5.0)
        assert not bundle.engine.wait_for_pending_events(10.0)
        blocked = bundle.engine.resolve_action("Ask if the trade is final")
        assert blocked == {"error": "An earlier story cycle requires recovery."}
        timeout_release.set()

        # Retry recovers both Turn 2 (game) and Turn 3 (blocked spoken action) cleanly!
        keep_game_down = False
        bundle.engine.retry_pending_turns()
        assert bundle.engine.wait_for_pending_events(10.0)
        assert bundle.canvas.game.revision == 4
        assert bundle.canvas.game.state["narratron_done"] is True
        assert all(turn.completed for turn in bundle.engine.turn_journal.turns())
        assert len(bundle.engine.turn_journal.turns()) == 3
    finally:
        timeout_release.set()


def test_recorder_malformed_json_and_429_rate_limit_recovery(
    integration_harness: StoryEngineIntegrationHarness,
) -> None:
    theater = integration_harness.prepare_theater()

    recorder_phase: dict[str, int] = {"mode": 1, "calls_in_mode": 0}

    def recorder_llm(request: TextResponseRequest) -> TextResponseResult:
        recorder_phase["calls_in_mode"] += 1
        count = recorder_phase["calls_in_mode"]
        mode = recorder_phase["mode"]

        if mode == 1:
            if count == 1:
                return TextResponseResult(text="{", provider="fake", model=RECORDER_MODEL)
            return recorder_response(
                factual_updates={"Inventory": "Key recovered via JSON retry"},
            )
        if mode == 2:
            if count == 1:
                return TextResponseResult(text="{}", provider="fake", model=RECORDER_MODEL)
            return recorder_response(
                factual_updates={"Inventory": "Key recovered via schema retry"},
            )
        if mode == 3:
            raise make_rate_limit_error("Vertex AI 429 rate limit")
        return recorder_response(
            factual_updates={"Inventory": f"Recorded after 429 recovery #{count}"},
        )

    integration_harness.text_provider.recorder_handler = recorder_llm
    bundle = integration_harness.start_engine(theater)

    res1 = bundle.engine.resolve_action("Turn the first dial", drain=True)
    assert "error" not in res1
    assert bundle.engine.notepad.snapshot().notes["Inventory"] == "Key recovered via JSON retry"
    assert recorder_phase["calls_in_mode"] == 2

    recorder_phase["mode"] = 2
    recorder_phase["calls_in_mode"] = 0
    res2 = bundle.engine.resolve_action("Turn the second dial", drain=True)
    assert "error" not in res2
    assert bundle.engine.notepad.snapshot().notes["Inventory"] == "Key recovered via schema retry"
    assert recorder_phase["calls_in_mode"] == 2

    recorder_phase.update(mode=3, calls_in_mode=0)
    assert "error" not in bundle.engine.resolve_action("Turn the third dial", drain=True)
    assert recorder_phase["calls_in_mode"] == 2
    assert bundle.engine.notepad.snapshot().notes["Inventory"] == "Key recovered via schema retry"

    recorder_phase.update(mode=4, calls_in_mode=0)
    assert "error" not in bundle.engine.resolve_action("Pull the vault lever", drain=True)
    assert recorder_phase["calls_in_mode"] == 1
    assert bundle.engine.notepad.snapshot().notes["Inventory"] == "Recorded after 429 recovery #1"
    assert all(turn.completed for turn in bundle.engine.turn_journal.turns())
    assert bundle.engine.recording_journal.pending() == []


def test_recorder_unauthorized_write_repair_and_atomic_rejection(
    integration_harness: StoryEngineIntegrationHarness,
) -> None:
    theater = integration_harness.prepare_theater()

    phase: dict[str, int] = {"turn": 1, "step": 0}

    def recorder_llm(request: TextResponseRequest) -> TextResponseResult:
        phase["step"] += 1
        if phase["turn"] == 1:
            if phase["step"] == 1:
                return recorder_response(factual_updates={"Ambush": "Unauthorized recorder overwrite"})
            assert "cannot write" in request.prompt
            return recorder_response(factual_updates={"Inventory": "Verified lantern"})
        if phase["turn"] == 2:
            # Return unauthorized planner topic directly in structured output -> whole batch must fail atomically
            return recorder_response(
                factual_updates={"Inventory": "Atomic rollback test", "Ambush": "Illegal hijack"},
            )
        return recorder_response(
            factual_updates={"Inventory": "Clean recovered lantern"},
        )

    integration_harness.text_provider.recorder_handler = recorder_llm
    bundle = integration_harness.start_engine(theater)

    # Turn 1: Ownership rejection repaired in the same batch
    res1 = bundle.engine.resolve_action("Light the vault lantern", drain=True)
    assert "error" not in res1
    assert bundle.engine.notepad.snapshot().notes["Inventory"] == "Verified lantern"
    assert bundle.engine.notepad.snapshot().notes["Ambush"] == "Guardian watches from the upper gallery."

    # Turn 2: Structured-output ownership violation rolls back atomically (Inventory unchanged!)
    phase["turn"] = 2
    phase["step"] = 0
    assert "error" not in bundle.engine.resolve_action("Inspect the shadows", drain=True)
    assert phase["step"] == 2
    assert bundle.engine.notepad.snapshot().notes["Inventory"] == "Verified lantern"
    assert bundle.engine.notepad.snapshot().notes["Ambush"] == "Guardian watches from the upper gallery."

    # Recovery with valid recorder-only update
    phase.update(turn=3, step=0)
    assert "error" not in bundle.engine.resolve_action("Move forward", drain=True)
    assert phase["step"] == 1
    assert bundle.engine.notepad.snapshot().notes["Inventory"] == "Clean recovered lantern"
    assert all(turn.completed for turn in bundle.engine.turn_journal.turns())


def test_adk_planner_failures_never_block_foreground_and_coalesce_backlog(
    integration_harness: StoryEngineIntegrationHarness,
) -> None:
    theater = integration_harness.prepare_theater(
        story_config={"history_event_limit": 2, "history_chunk_size": 1},
    )

    planner_online = False
    planner_step = 0
    captured_planner_prompts: list[str] = []

    def planner_text(request: TextResponseRequest) -> TextResponseResult:
        nonlocal planner_step
        if not planner_online:
            raise TextResponseProviderError("503 Planner backend down")
        captured_planner_prompts.append(request.prompt)
        planner_step += 1
        return TextResponseResult(
            text=PlannerDecision(
                updates=[NotePatch(topic="Ambush", text="Coalesced plan from newest state.")],
            ).model_dump_json(),
            provider="fake-text",
            model=request.model or "test-planner",
        )

    integration_harness.text_provider.planner_handler = planner_text
    bundle = integration_harness.start_engine(theater)

    # Run 3 foreground turns while planner backend continuously fails with 503
    for action in ("ALPHA_OLDEST_ACTION", "BETA_MIDDLE_ACTION", "GAMMA_NEWEST_ACTION"):
        result = bundle.engine.resolve_action(action)
        assert "error" not in result
        assert bundle.engine.cycle.wait(5.0)
        assert not bundle.engine.wait_for_deep_planning(5.0)

    assert len(bundle.engine.turn_journal.turns()) == 3
    assert all(turn.completed for turn in bundle.engine.turn_journal.turns())
    responder_count = len(integration_harness.text_provider.calls_for("responder"))
    recorder_count = len(integration_harness.text_provider.calls_for("recorder"))

    # Bring planner back online and retry -> no foreground stage repeats, backlog is coalesced
    planner_online = True
    bundle.engine.retry_pending_turns()
    assert bundle.engine.wait_for_pending_events(10.0)

    assert len(integration_harness.text_provider.calls_for("responder")) == responder_count
    assert len(integration_harness.text_provider.calls_for("recorder")) == recorder_count
    assert bundle.engine.notepad.snapshot().notes["Ambush"] == "Coalesced plan from newest state."
    assert captured_planner_prompts
    assert "ALPHA_OLDEST_ACTION" not in captured_planner_prompts[0]
    assert "GAMMA_NEWEST_ACTION" in captured_planner_prompts[0]


def test_beautifier_and_speech_backend_failures_and_supersession_do_not_break_engine(
    integration_harness: StoryEngineIntegrationHarness,
) -> None:
    theater = integration_harness.prepare_theater()

    beautify_mode: dict[str, str] = {"mode": "fail"}
    speech_mode: dict[str, str] = {"mode": "fail"}
    slow_speech_started = Event()
    slow_speech_release = Event()

    def beautify(request: DecisionRequest) -> DecisionResult:
        if beautify_mode["mode"] == "fail":
            raise DecisionProviderError("Beautifier 500")
        return DecisionResult(
            provider="fake-decision",
            model=BEAUTIFIER_MODEL,
            answers={
                "highlight_span": ChoiceAnswer(name="highlight_span", choice="span_1"),
                "kinetic_effect": ChoiceAnswer(name="kinetic_effect", choice="pulse"),
                "display_font": ChoiceAnswer(name="display_font", choice="cinematic"),
            },
        )

    def synthesize(request: SpeechSynthesisRequest) -> SpeechSynthesisResult:
        if speech_mode["mode"] == "fail":
            raise SpeechProviderError("TTS quota exceeded")
        if "STALE_SPEECH_LINE" in request.text:
            slow_speech_started.set()
            slow_speech_release.wait(5.0)
        return SpeechSynthesisResult(
            audio_bytes=f"AUDIO:{request.text}".encode("utf-8"),
            mime_type="audio/mpeg",
            provider="fake-speech",
            model="fake-speech-model",
        )

    turn_num = 0

    def responder(request: TextResponseRequest) -> TextResponseResult:
        nonlocal turn_num
        turn_num += 1
        if turn_num == 1:
            payload = {
                "narration": "Plain fallback scene when beautifier and TTS fail.",
                "dialogue": [{"speaker": "Mira", "text": "Can you hear me?"}],
            }
        elif turn_num == 2:
            payload = {
                "narration": "Scene two starts slow TTS.",
                "dialogue": [{"speaker": "Mira", "text": "STALE_SPEECH_LINE"}],
            }
        else:
            payload = {
                "narration": "Scene three supersedes scene two speech.",
                "dialogue": [{"speaker": "Mira", "text": "FRESH_SPEECH_LINE"}],
            }
        return TextResponseResult(text=json.dumps(payload), provider="fake-text", model=RESPONDER_MODEL)

    integration_harness.text_provider.responder_handler = responder
    integration_harness.beautifier_decision_provider.handler = beautify
    integration_harness.speech_provider.handler = synthesize

    bundle = integration_harness.start_engine(theater, with_beautifier=True, with_speech=True)

    try:
        # Turn 1: Both beautifier & TTS fail -> scene still commits to canvas cleanly!
        res1 = bundle.engine.resolve_action("Call out into the hall", drain=True)
        assert "error" not in res1
        assert bundle.canvas.story.narration == "Plain fallback scene when beautifier and TTS fail."
        assert bundle.canvas.story.scene_dialogue[0]["text"] == "Can you hear me?"
        assert bundle.engine.turn_journal.turns()[0].completed

        # Turn 2 -> Turn 3: Scene 2 TTS is slow, Scene 3 supersedes it -> Scene 2 audio must be discarded!
        beautify_mode["mode"] = "ok"
        speech_mode["mode"] = "ok"
        res2 = bundle.engine.resolve_action("Whisper to Mira", drain=True)
        assert "error" not in res2
        assert slow_speech_started.wait(5.0)

        res3 = bundle.engine.resolve_action("Shout across the vault", drain=True)
        assert "error" not in res3
        slow_speech_release.set()

        if bundle.canvas.story._speech_executor is not None:
            bundle.canvas.story._speech_executor.shutdown(wait=True)
            bundle.canvas.story._speech_executor = None

        assert bundle.canvas.story.narration == "Scene three supersedes scene two speech."
        # Only FRESH_SPEECH_LINE audio should have been broadcast for the latest generation.
        broadcast_generations = [int(msg["speech_generation"]) for msg in bundle.audio_broadcasts]
        assert broadcast_generations == [bundle.canvas.story.committed_scene_speech_generation]
    finally:
        slow_speech_release.set()


# ---------------------------------------------------------------------------
# 3. Timing, concurrency, batching, dwell, budgets, and restart recovery
# ---------------------------------------------------------------------------


def test_slow_background_recorder_delivers_canvas_immediately_but_serializes_next_responder(
    integration_harness: StoryEngineIntegrationHarness,
) -> None:
    theater = integration_harness.prepare_theater()

    rec1_started = Event()
    rec1_release = Event()
    resp2_started = Event()
    resp2_prompts: list[str] = []

    resp_calls = 0

    def responder(request: TextResponseRequest) -> TextResponseResult:
        nonlocal resp_calls
        resp_calls += 1
        if resp_calls == 1:
            return TextResponseResult(
                text=json.dumps({"narration": "You forge the rusty key into a silver key."}),
                provider="fake-text",
                model=RESPONDER_MODEL,
            )
        resp2_prompts.append(request.prompt)
        resp2_started.set()
        return TextResponseResult(
            text=json.dumps({"narration": "The silver key unlocks the inner sanctum."}),
            provider="fake-text",
            model=RESPONDER_MODEL,
        )

    rec_calls = 0

    def recorder_llm(request: TextResponseRequest) -> TextResponseResult:
        nonlocal rec_calls
        rec_calls += 1
        if rec_calls == 1:
            rec1_started.set()
            assert rec1_release.wait(10.0)
            return recorder_response(
                factual_updates={"Inventory": "Silver Key"},
            )
        return recorder_response(
            factual_updates={"Location": "Inner Sanctum"},
        )

    integration_harness.text_provider.responder_handler = responder
    integration_harness.text_provider.recorder_handler = recorder_llm

    bundle = integration_harness.start_engine(theater)

    try:
        bundle.engine.process_user_action("Reforge the rusty key")
        assert rec1_started.wait(5.0)
        # Canvas already updated immediately before slow recorder finished!
        assert bundle.canvas.story.narration == "You forge the rusty key into a silver key."

        # Submit Turn 2 while Turn 1 recorder is still blocked
        first_recording = bundle.engine._recorder_future
        bundle.engine.process_user_action("Unlock the inner sanctum")
        assert not resp2_started.wait(0.15)
        assert bundle.engine._wait_for_previous_recorder(timeout=0.01) is not None
        assert bundle.engine._recorder_future is first_recording

        # Release Turn 1 recorder -> Turn 2 responder unblocks and MUST see "Silver Key"!
        rec1_release.set()
        assert resp2_started.wait(5.0)
        assert bundle.engine.wait_for_pending_events(10.0)

        assert resp2_prompts
        assert "Silver Key" in resp2_prompts[0]
        assert "Rusty key" not in resp2_prompts[0]
        assert bundle.engine.notepad.snapshot().notes["Location"] == "Inner Sanctum"
        assert rec_calls == 2
    finally:
        rec1_release.set()


def test_unreliable_story_backend_stress(integration_harness: StoryEngineIntegrationHarness) -> None:
    """Submit the next turn immediately after delivery, while recording is still pending."""
    client = integration_harness.text_provider
    client.recorder_faults = iter([
        ModelFault(delay=1), ModelFault(), ModelFault(failure="unavailable"),
        ModelFault(), ModelFault(failure="timeout"), ModelFault(failure="malformed"),
    ])
    client.recorder_delay_seconds = 0.01
    integration_harness.genai_client = FakeGenAIClient(
        planner=[ModelFault(failure="timeout"), ModelFault(delay=0.05)],
    )
    bundle = integration_harness.start_engine(integration_harness.prepare_theater())
    engine = bundle.engine
    engine.recorder_module.request_timeout = 0.5
    count = 25
    for index in range(count):
        _, delivered = engine.submit_action(f"Inspect lock {index}")
        assert "error" not in delivered.result(timeout=8)
    assert engine.wait_for_pending_events(10)
    turns = engine.turn_journal.turns()
    assert len(turns) == len(bundle.scene_reactions) == count
    assert all(turn.completed and turn.delivered for turn in turns)
    assert len(client.calls_for("recorder")) == count + 3
    assert len(integration_harness.text_provider.calls_for("responder")) == count
    assert engine.recording_journal.pending() == []


@pytest.mark.parametrize("failure", ["timeout", "invalid_text"])
def test_failed_repair_discards_staged_notes(
    integration_harness: StoryEngineIntegrationHarness, failure: Literal["timeout", "invalid_text"],
) -> None:
    client = integration_harness.text_provider
    client.recorder_faults = iter([ModelFault(), ModelFault(failure=failure)])

    def record(request: TextResponseRequest) -> TextResponseResult:
        if "Repair the rejected output" not in request.prompt:
            return recorder_response(factual_updates={"Inventory": "Lantern", "Status": "invalid"})
        assert "Inventory" in request.prompt
        return recorder_response(structured=[NotePatch(topic="Status", fields=[FieldPatch(name="health", value="95")])])

    client.recorder_handler = record
    bundle = integration_harness.start_engine(integration_harness.prepare_theater())
    assert "error" not in bundle.engine.resolve_action("Pick up the lantern", drain=True)
    first, interrupted = client.calls_for("recorder")
    assert first.request.prompt != interrupted.request.prompt
    assert "Repair the rejected output" in interrupted.request.prompt
    assert bundle.engine.notepad.snapshot().notes["Inventory"] == "Rusty key"
    assert len(bundle.scene_reactions) == 1


def test_growing_activity_log_does_not_block_later_turns(integration_harness: StoryEngineIntegrationHarness) -> None:
    topic = "Player Activity Log"
    theater = integration_harness.prepare_theater(planning_schema={
        topic: {"owner": "recorder", "fields": {
            "entries": {"description": "Chronological record of actions", "initial": "Session start"},
        }},
        "Inventory": {"owner": "recorder", "initial": "Empty"},
    })
    client = integration_harness.text_provider
    latest = 'Asked about the "golden chariot" 🐎'
    logs = iter(["Arrived | Gave a compliment", ("Older date.\n" * 45) + latest, latest + "; Left"])

    def record(request: TextResponseRequest) -> TextResponseResult:
        return recorder_response(
            structured=[NotePatch(topic=topic, fields=[FieldPatch(name="entries", value=next(logs))])],
            factual_updates={"Inventory": "Invitation"},
        )

    client.recorder_handler = record
    engine = integration_harness.start_engine(theater).engine
    assert "error" not in engine.resolve_action("Compliment her earrings", drain=True)
    assert engine.notepad.snapshot().structured_notes[topic] == {"entries": "Arrived ; Gave a compliment"}
    assert "error" not in engine.resolve_action("Is your golden chariot fast?", drain=True)
    snapshot = engine.notepad.snapshot()
    assert snapshot.notes[topic].startswith("entries: … Older date.\n")
    assert snapshot.notes[topic].endswith(latest)
    assert snapshot.notes["Inventory"] == "Invitation"
    assert "error" not in engine.resolve_action("Leave", drain=True)
    assert len(client.calls_for("recorder")) == len(client.calls_for("responder")) == 3
    assert engine.recording_journal.pending() == []
    assert all(turn.recorder_completed for turn in engine.turn_journal.turns())


def test_exhausted_recorder_retries_preserve_delivery(integration_harness: StoryEngineIntegrationHarness) -> None:
    client = integration_harness.text_provider
    client.recorder_faults = iter([ModelFault(failure="timeout")] * 2)
    bundle = integration_harness.start_engine(integration_harness.prepare_theater())
    engine = bundle.engine
    assert "error" not in engine.resolve_action("Light the torch", drain=True)
    assert len(client.calls_for("recorder")) == 2
    assert engine.turn_journal.turns()[0].recorder_completed
    assert engine.recording_journal.pending() == []
    assert "error" not in engine.resolve_action("Raise the torch", drain=True)
    assert len(client.calls_for("responder")) == len(bundle.scene_reactions) == 2
    assert len(client.calls_for("recorder")) == 3
    assert engine.notepad.snapshot().notes["Inventory"] == "Brass key"


def test_input_batching_and_output_dwell_supersession_under_real_timers(
    integration_harness: StoryEngineIntegrationHarness,
) -> None:
    # Real non-zero timers (short enough for fast deterministic integration runs)
    theater = integration_harness.prepare_theater(
        story_config={
            "input_cycle_duration": 0.25,
            "output_cycle_duration": 0.35,
        }
    )

    resp1_started = Event()
    resp1_release = Event()
    responder_prompts: list[str] = []

    def responder(request: TextResponseRequest) -> TextResponseResult:
        responder_prompts.append(request.prompt)
        index = len(responder_prompts)
        if index == 1:
            resp1_started.set()
            assert resp1_release.wait(5.0)
            narration = "SCENE_ONE_FIRST"
        elif index == 2:
            narration = "SCENE_TWO_COMBINED"
        else:
            narration = f"SCENE_{index}"
        return TextResponseResult(
            text=json.dumps({"narration": narration}),
            provider="fake-text",
            model=RESPONDER_MODEL,
        )

    integration_harness.text_provider.responder_handler = responder
    bundle = integration_harness.start_engine(theater)

    try:
        # Action 1 starts immediately and holds responder open briefly
        bundle.engine.process_user_action("STEP_ONE")
        assert resp1_started.wait(5.0)

        # Actions 2 & 3 arrive while Action 1 is active -> gathered into ONE batch!
        bundle.engine.process_user_action("STEP_TWO")
        bundle.engine.process_user_action("STEP_THREE")
        resp1_release.set()

        # Wait until scene 1 is displayed immediately, then wait for batch 2 to fire naturally via timer
        assert bundle.engine.wait_for_pending_events(10.0)

        assert len(responder_prompts) == 2
        assert "STEP_ONE" in responder_prompts[0]
        assert "STEP_TWO" in responder_prompts[1]
        assert "STEP_THREE" in responder_prompts[1]

        # Monotonic output display reached the latest scene
        assert bundle.canvas.story.narration == "SCENE_TWO_COMBINED"
        turns = bundle.engine.turn_journal.turns()
        assert len(turns) == 3
        assert turns[1].cycle_id == turns[2].cycle_id
        assert turns[0].delivered and turns[1].delivered
        assert turns[2].response_owner_id == turns[1].turn_id
        assert all(turn.completed and (turn.response is None or turn.delivered) for turn in turns)
    finally:
        resp1_release.set()


def test_output_dwell_supersedes_intermediate_scene_and_starts_after_beautification(
    integration_harness: StoryEngineIntegrationHarness,
) -> None:
    theater = integration_harness.prepare_theater(
        story_config={
            "input_cycle_duration": 0.0,
            "output_cycle_duration": 60.0,
        }
    )

    beautify_started = Event()
    beautify_release = Event()
    beautify_calls: list[str] = []

    def beautify(request: DecisionRequest) -> DecisionResult:
        beautify_calls.append(request.input_text)
        if len(beautify_calls) == 1:
            beautify_started.set()
            assert beautify_release.wait(5.0)
        return DecisionResult(
            provider="fake-decision",
            model=BEAUTIFIER_MODEL,
            answers={
                "highlight_span": ChoiceAnswer(name="highlight_span", choice="span_1"),
                "kinetic_effect": ChoiceAnswer(name="kinetic_effect", choice="glow"),
                "display_font": ChoiceAnswer(name="display_font", choice="cinematic"),
            },
        )

    seq = 0

    def responder(request: TextResponseRequest) -> TextResponseResult:
        nonlocal seq
        seq += 1
        return TextResponseResult(
            text=json.dumps({"narration": f"SCENE_OUTPUT_{seq}"}),
            provider="fake-text",
            model=RESPONDER_MODEL,
        )

    integration_harness.text_provider.responder_handler = responder
    integration_harness.beautifier_decision_provider.handler = beautify

    with patch("components.story.output_display_cycle.Timer"):
        bundle = integration_harness.start_engine(theater, with_beautifier=True)
        try:
            # Turn 1 blocks inside TextBeautifier before canvas state mutates
            bundle.engine.process_user_action("Action 1")
            assert beautify_started.wait(5.0)
            assert bundle.canvas.story.narration == ""
            beautify_release.set()
            assert bundle.engine.cycle.wait(5.0)
            assert bundle.canvas.story.narration == "SCENE_OUTPUT_1"

            # Turns 2 and 3 finish during Turn 1's output dwell: Turn 3 supersedes waiting Turn 2!
            assert bundle.engine.resolve_action("Action 2")["narration"] == "SCENE_OUTPUT_2"
            assert bundle.engine.resolve_action("Action 3")["narration"] == "SCENE_OUTPUT_3"
            # Beautifier was NOT called for waiting/superseded SCENE_OUTPUT_2!
            assert len(beautify_calls) == 1
            assert bundle.canvas.story.narration == "SCENE_OUTPUT_1"

            # Flushing output cycle promotes SCENE_OUTPUT_3 directly (skipping SCENE_OUTPUT_2)
            assert bundle.engine.wait_for_pending_events(10.0)
            assert bundle.canvas.story.narration == "SCENE_OUTPUT_3"
            assert len(beautify_calls) == 2
            assert "_OUTPUT_3" in beautify_calls[1]
            assert "_OUTPUT_2" not in beautify_calls[1]
            assert bundle.canvas.story.output_cycle.payload()["displayed_sequence"] == 3
        finally:
            beautify_release.set()


def test_private_planner_scratchpad_requires_a_write_and_survives_restart(
    integration_harness: StoryEngineIntegrationHarness,
) -> None:
    theater = integration_harness.prepare_theater(story_config={"deep_planning": {"scratchpad_character_limit": 30}})
    bundle = integration_harness.start_engine(theater)
    planning = bundle.engine.background_planning
    private_plan = "PRIVATE: watch the northern gate"
    saved_plan = "PRIVATE:\nwatch the north"
    consolidated = "PRIVATE: signal at dusk"

    def run_script(*responses: PlannerDecision) -> None:
        script = iter(responses)

        def plan(request: TextResponseRequest) -> TextResponseResult:
            return TextResponseResult(
                text=next(script).model_dump_json(),
                provider="fake-text",
                model=request.model or "test-planner",
            )

        integration_harness.text_provider.planner_handler = plan

    run_script(
        PlannerDecision(updates=[NotePatch(topic="Ambush", text="Uncommitted plan")], scratchpad=private_plan),
        PlannerDecision(updates=[], scratchpad=private_plan),
        PlannerDecision(updates=[], scratchpad=private_plan),
    )
    planning.enqueue("first", {"kind": "player_intention", "action": "Look north"})
    assert not planning.wait(5.0)
    requests = integration_harness.text_provider.calls_for("planner")
    assert len(requests) == 3
    assert "__scratchpad__" in requests[1].request.prompt
    assert "Uncommitted plan" not in bundle.engine.notepad.snapshot().notes.values()

    run_script(
        PlannerDecision(updates=[], scratchpad=saved_plan),
    )
    planning.retry()
    assert planning.wait(5.0)
    integration_harness.close_bundle(bundle)

    bundle = integration_harness.start_engine(theater)
    planning = bundle.engine.background_planning
    run_script(
        PlannerDecision(updates=[], scratchpad=consolidated),
    )
    planning.enqueue("second", {"kind": "player_intention", "action": "Wait"})
    assert planning.wait(5.0)
    assert saved_plan in integration_harness.text_provider.calls_for("planner")[-1].request.prompt
    assert all("PRIVATE:" not in value for value in bundle.engine.notepad.snapshot().notes.values())
    integration_harness.close_bundle(bundle)

    bundle = integration_harness.start_engine(theater)
    run_script(PlannerDecision(updates=[], scratchpad=None))
    start = len(integration_harness.text_provider.calls_for("planner"))
    assert "error" not in bundle.engine.resolve_action("Leave the gate", drain=True)
    assert consolidated in integration_harness.text_provider.calls_for("planner")[start].request.prompt
    assert all("PRIVATE:" not in call.request.prompt for call in integration_harness.text_provider.calls_for("recorder"))
    assert all("PRIVATE:" not in call.request.prompt for call in integration_harness.text_provider.calls_for("responder"))


def test_slow_planner_assimilates_mid_invocation_updates_and_retries_stale_snapshot(
    integration_harness: StoryEngineIntegrationHarness,
) -> None:
    theater = integration_harness.prepare_theater()

    planner_tool_returned = Event()
    planner_continue = Event()
    planner_contents_seen: list[str] = []
    planner_call_count = 0

    def planner_llm(
        contents: list[types.Content],
        config: types.GenerateContentConfig | None,
    ) -> types.GenerateContentResponse:
        nonlocal planner_call_count
        planner_call_count += 1
        serialized = flatten_genai_contents(contents)
        planner_contents_seen.append(serialized)
        if planner_call_count == 1:
            # First call triggers a real tool call so continuation re-enters _build_role_request
            return make_genai_tool_call_response(
                "deep_read_lore",
                {"document": "world.txt"},
                "pln-mid-1",
                candidates_tokens=200,
                thoughts_tokens=100,
            )
        if planner_call_count == 2:
            # Pause before continuation so Turn 2 executes while planner is mid-invocation!
            planner_tool_returned.set()
            assert planner_continue.wait(10.0)
            return make_genai_tool_call_response(
                "update_sticky_note",
                {"topic": "Ambush", "info": "Adapted to Turn 2 in flight."},
                "pln-mid-2",
            )
        # Retry pass after StaleNoteSnapshot refreshes the snapshot.
        if "Adapted to Turn 2 in flight." not in serialized and "staged." not in serialized:
            return make_genai_tool_call_response(
                "update_sticky_note",
                {"topic": "Ambush", "info": "Reconciled after stale snapshot retry."},
                "pln-retry-1",
            )
        return integration_harness.genai_client._default_planner(contents, config)

    rec_calls = 0

    def recorder_llm(request: TextResponseRequest) -> TextResponseResult:
        nonlocal rec_calls
        rec_calls += 1
        return recorder_response(
            factual_updates={"Inventory": f"Artifact stage {rec_calls}"},
        )

    slow_calls = 0

    def slow_planner(request: TextResponseRequest) -> TextResponseResult:
        nonlocal slow_calls
        slow_calls += 1
        planner_contents_seen.append(request.prompt)
        if slow_calls == 1:
            planner_tool_returned.set()
            assert planner_continue.wait(5.0)
            return TextResponseResult(
                text=PlannerDecision(
                    updates=[NotePatch(topic="Ambush", text="Adapted to Turn 2 in flight.")],
                ).model_dump_json(),
                provider="fake-text",
                model=request.model or "test-planner",
            )
        return TextResponseResult(
            text=PlannerDecision(
                updates=[NotePatch(topic="Ambush", text="Reconciled after stale snapshot retry.")],
            ).model_dump_json(),
            provider="fake-text",
            model=request.model or "test-planner",
        )

    integration_harness.text_provider.planner_handler = slow_planner
    integration_harness.text_provider.recorder_handler = recorder_llm

    bundle = integration_harness.start_engine(theater)

    try:
        # Turn 1 starts planner; wait until planner reaches call #2 (paused after tool execution)
        bundle.engine.process_user_action("TURN_ONE_TRIGGER")
        assert planner_tool_returned.wait(5.0)

        # Turn 2 executes completely while planner is paused mid-invocation!
        # This advances notepad.revision (recorder writes "Artifact stage 2") AND enqueues new planning updates.
        res2 = bundle.engine.resolve_action("TURN_TWO_MID_FLIGHT")
        assert "error" not in res2
        assert bundle.engine.cycle.wait(5.0)
        assert bundle.engine.notepad.snapshot().notes["Inventory"] == "Artifact stage 2"

        # Now release planner! On call #3 (next model continuation), StorySession._build_role_request
        # injects TURN_TWO_MID_FLIGHT via BackgroundPlanning._new_context() and replenishes budget.
        # Because factual Inventory changed since call #1's snapshot, publication either reconciles cleanly
        # or triggers StaleNoteSnapshot retry — either way, final state must preserve BOTH!
        planner_continue.set()
        assert bundle.engine.wait_for_pending_events(10.0)

        # Verify TURN_TWO_MID_FLIGHT was injected into planner requests!
        assert any("TURN_TWO_MID_FLIGHT" in seen for seen in planner_contents_seen[1:])
        final_notes = bundle.engine.notepad.snapshot().notes
        assert final_notes["Inventory"] == "Artifact stage 2"
        assert final_notes["Ambush"] in {
            "Adapted to Turn 2 in flight.",
            "Reconciled after stale snapshot retry.",
        }
    finally:
        planner_continue.set()


def test_planner_token_budget_caps_runaway_tool_loop_via_real_adk_callbacks(
    integration_harness: StoryEngineIntegrationHarness,
) -> None:
    theater = integration_harness.prepare_theater(
        story_config={
            "deep_planning": {"token_budget_per_event": 500},
        }
    )

    # Gate planner until Turn 1's input, output, and recorded events are ALL queued,
    # so the single planning pass receives one finite 500-token allowance without mid-run refills.
    planner_enabled = False
    planner_calls = 0

    def runaway_planner(request: TextResponseRequest) -> TextResponseResult:
        nonlocal planner_calls
        if not planner_enabled:
            raise TextResponseProviderError("Planner gated until foreground completes")
        planner_calls += 1
        return TextResponseResult(
            text=PlannerDecision(
                updates=[NotePatch(topic="Ambush", text="Staged before budget exhaustion.")],
                scratchpad="Retain upper gallery contingencies.",
            ).model_dump_json(),
            provider="fake-text",
            model=request.model or "test-planner",
            usage={"candidates_token_count": 200, "thoughts_token_count": 100},
        )

    integration_harness.text_provider.planner_handler = runaway_planner
    bundle = integration_harness.start_engine(theater)

    res = bundle.engine.resolve_action("Survey the upper gallery")
    assert "error" not in res
    assert bundle.engine.cycle.wait(5.0)
    assert not bundle.engine.wait_for_deep_planning(5.0)

    planner_enabled = True
    bundle.engine.retry_pending_turns()
    assert bundle.engine.wait_for_pending_events(10.0)

    # Budget was 500: call 1 used 300 (200 left), call 2 clamped max_output_tokens to 200 and used 300 (-100 left),
    # call 3 was short-circuited by _limit_story_budget without calling genai.Client again!
    assert planner_calls == 1
    assert bundle.engine.notepad.snapshot().notes["Ambush"] == "Staged before budget exhaustion."


def test_engine_restart_recovery_across_mid_flight_recorder_failure_with_real_persistence(
    integration_harness: StoryEngineIntegrationHarness,
) -> None:
    theater = integration_harness.prepare_theater(
        game_definition=exchange_definition(),
        story_config={"history_event_limit": 10},
    )

    should_act_in_game = False

    def decide(request: DecisionRequest) -> DecisionResult:
        answers: dict[str, DecisionAnswer] = {}
        for q in request.questions:
            if q.name == "should_take_narratron_game_action":
                answers[q.name] = PredicateAnswer(
                    name=q.name,
                    probability=0.95 if should_act_in_game else 0.05,
                )
            elif q.question_type == "predicate":
                answers[q.name] = PredicateAnswer(name=q.name, probability=0.05)
            else:
                if q.name.startswith("planner_context_"):
                    answers[q.name] = PredicateAnswer(name=q.name, probability=0.0)
                else:
                    answers[q.name] = ChoiceAnswer(name=q.name, choice="none")
        return DecisionResult(provider="fake-decision", model="fake-decision-model", answers=answers)

    integration_harness.decision_provider.handler = decide

    def narratron_game_controller(request: TextResponseRequest) -> TextResponseResult:
        decision = GameControlDecision(
            game_actions=(GameAction(name="narratron_place", arguments={"item": "green"}, revision=0),),
            narration_request=None,
            reason="Placed green relic during Turn 2.",
        )
        return TextResponseResult(text=decision.model_dump_json(), provider="fake-text", model=GAME_MODEL)

    integration_harness.text_provider.narratron_game_handler = narratron_game_controller

    turn_counter = 0

    def responder(request: TextResponseRequest) -> TextResponseResult:
        nonlocal turn_counter
        turn_counter += 1
        return TextResponseResult(
            text=json.dumps({"narration": f"RESTART_NARRATION_{turn_counter}"}),
            provider="fake-text",
            model=RESPONDER_MODEL,
        )

    integration_harness.text_provider.responder_handler = responder

    recorder_fail = False
    rec_step = 0

    def recorder_llm(request: TextResponseRequest) -> TextResponseResult:
        nonlocal rec_step
        if recorder_fail:
            raise make_server_error("503 Recorder crashed mid-flight")
        rec_step += 1
        return recorder_response(
            factual_updates={"Inventory": f"Recovered item v{rec_step}"},
        )

    planner_call_id = 0

    def planner_llm(
        contents: list[types.Content],
        config: types.GenerateContentConfig | None,
    ) -> types.GenerateContentResponse:
        nonlocal planner_call_id
        planner_call_id += 1
        serialized = flatten_genai_contents(contents)
        # Stage PERSISTED_PLANNER_NOTE_V1 if not already persisted or staged in this invocation
        # (handles StaleNoteSnapshot retries cleanly when concurrent recorder advances revision).
        if "PERSISTED_PLANNER_NOTE_V1" not in serialized and "staged." not in serialized:
            return make_genai_tool_call_response(
                "update_sticky_note",
                {"topic": "Ambush", "info": "PERSISTED_PLANNER_NOTE_V1"},
                f"pln-r-{planner_call_id}",
            )
        return integration_harness.genai_client._default_planner(contents, config)

    def planner_persist(request: TextResponseRequest) -> TextResponseResult:
        return TextResponseResult(
            text=PlannerDecision(
                updates=[NotePatch(topic="Ambush", text="PERSISTED_PLANNER_NOTE_V1")],
            ).model_dump_json(),
            provider="fake-text",
            model=request.model or "test-planner",
        )

    integration_harness.text_provider.recorder_handler = recorder_llm
    integration_harness.text_provider.planner_handler = planner_persist

    # --- Engine Run 1 ---
    first = integration_harness.start_engine(theater)

    # Turn 1 completes fully (including planner sticky note persisted to SQLite)
    res1 = first.engine.resolve_action("TURN_ONE_ACTION", drain=True)
    assert "error" not in res1
    assert first.engine.notepad.snapshot().notes["Inventory"] == "Recovered item v1"
    assert first.engine.notepad.snapshot().notes["Ambush"] == "PERSISTED_PLANNER_NOTE_V1"

    # Turn 2: Responder delivers & NarratronGameModule commits narratron_place (game rev -> 1),
    # then recorder crashes with 503!
    should_act_in_game = True
    recorder_fail = True
    res2 = first.engine.resolve_action("TURN_TWO_CRASHED_RECORDER", drain=True)
    assert "error" not in res2
    assert first.canvas.story.narration == "RESTART_NARRATION_2"
    assert first.canvas.game is not None and first.canvas.game.revision == 1
    assert first.engine.turn_journal.turns()[1].player_game_completed is True
    assert first.engine.turn_journal.turns()[1].narratron_game_completed is True
    assert first.engine.turn_journal.turns()[1].recorder_completed is True

    # Shut down Engine 1 completely
    integration_harness.close_bundle(first)

    # --- Engine Run 2 (cold restart from disk) ---
    recorder_fail = False
    should_act_in_game = False
    responder_calls_before_restart = len(integration_harness.text_provider.calls_for("responder"))
    game_calls_before_restart = len(integration_harness.text_provider.calls_for("narratron_game"))

    restarted = integration_harness.start_engine(theater)
    assert restarted.engine.wait_for_pending_events(10.0)

    # Turn 2's responder and narratron game controller were NOT re-invoked, and game revision stayed 1!
    assert len(integration_harness.text_provider.calls_for("responder")) == responder_calls_before_restart
    assert len(integration_harness.text_provider.calls_for("narratron_game")) == game_calls_before_restart
    assert restarted.canvas.game is not None and restarted.canvas.game.revision == 1

    assert len(integration_harness.text_provider.calls_for("recorder")) == 3
    notes = restarted.engine.notepad.snapshot().notes
    assert notes["Inventory"] == "Recovered item v1"
    assert notes["Ambush"] == "PERSISTED_PLANNER_NOTE_V1"
    assert all(turn.completed for turn in restarted.engine.turn_journal.turns())

    # Turn 3 after restart sees Turn 1 and Turn 2 in completion history
    res3 = restarted.engine.resolve_action("TURN_THREE_POST_RESTART", drain=True)
    assert "error" not in res3
    turn3_prompt = integration_harness.text_provider.calls_for("responder")[-1].request.prompt
    assert "RESTART_NARRATION_1" in turn3_prompt
    assert "RESTART_NARRATION_2" in turn3_prompt


def test_concurrent_spoken_and_game_ingress_under_variable_backend_latency(
    integration_harness: StoryEngineIntegrationHarness,
) -> None:
    theater = integration_harness.prepare_theater(
        game_definition=exchange_definition(),
        story_config={"input_cycle_duration": 0.05, "output_cycle_duration": 0.02},
    )

    state_lock = Lock()
    recorder_attempts = 0
    responder_count = 0

    def responder(request: TextResponseRequest) -> TextResponseResult:
        nonlocal responder_count
        time.sleep(0.03)
        with state_lock:
            responder_count += 1
            idx = responder_count
        return TextResponseResult(
            text=json.dumps({"narration": f"CONCURRENT_SCENE_{idx}"}),
            provider="fake-text",
            model=RESPONDER_MODEL,
        )

    def game_controller(request: TextResponseRequest) -> TextResponseResult:
        time.sleep(0.02)
        return TextResponseResult(
            text=GameControlDecision(
                game_actions=(),
                narration_request=None,
                reason="Concurrent game check.",
            ).model_dump_json(),
            provider="fake-text",
            model=GAME_MODEL,
        )

    def recorder_llm(request: TextResponseRequest) -> TextResponseResult:
        nonlocal recorder_attempts
        time.sleep(0.02)
        with state_lock:
            recorder_attempts += 1
            attempt_no = recorder_attempts
        if attempt_no == 1:
            # The recorder retries once within this cycle.
            raise make_server_error("Transient 503 during concurrent burst")
        return recorder_response(
            factual_updates={"Inventory": f"Concurrent state #{attempt_no}"},
        )

    integration_harness.text_provider.responder_handler = responder
    integration_harness.text_provider.player_game_handler = game_controller
    integration_harness.text_provider.narratron_game_handler = game_controller
    integration_harness.text_provider.recorder_handler = recorder_llm
    integration_harness.genai_client.planner_delay_seconds = 0.03

    bundle = integration_harness.start_engine(theater)
    assert bundle.canvas.game is not None

    def submit_spoken(text: str) -> dict[str, JsonValue]:
        return bundle.engine.process_user_action(text)

    # Fire concurrent spoken actions + real player game moves from multiple threads
    with ThreadPoolExecutor(max_workers=4) as pool:
        f1 = pool.submit(submit_spoken, "Check the northern archway")
        f2 = pool.submit(submit_spoken, "Listen at the iron grate")
        g1 = pool.submit(
            bundle.canvas.game.act,
            GameAction(name="player_place", arguments={"item": "red"}, revision=0),
        )
        assert f1.result(timeout=5.0)["status"] == "processing"
        assert f2.result(timeout=5.0)["status"] == "processing"
        # Game commit returns immediately without waiting for slow LLM calls!
        assert g1.result(timeout=2.0)["revision"] == 1

        # Second game move + another spoken action while earlier batch is running
        g2 = pool.submit(
            bundle.canvas.game.act,
            GameAction(name="player_place", arguments={"item": "blue"}, revision=1),
        )
        f3 = pool.submit(submit_spoken, "Step back from the table")
        assert g2.result(timeout=2.0)["revision"] == 2
        assert f3.result(timeout=5.0)["status"] == "processing"

    # Wait for initial burst, then ensure any transiently failed batch recovers cleanly
    if not bundle.engine.wait_for_pending_events(10.0):
        bundle.engine.retry_pending_turns()
        assert bundle.engine.wait_for_pending_events(10.0)

    turns = bundle.engine.turn_journal.turns()
    assert len(turns) == 5
    assert all(turn.completed for turn in turns)
    assert bundle.engine.recording_journal.pending() == []
    assert bundle.canvas.game.revision == 2
    assert bundle.canvas.game.pending_story_actions() == []
    assert bundle.engine.notepad.snapshot().notes["Inventory"].startswith("Concurrent state #")


def test_game_module_partial_chain_commit_preserves_receipt_across_corrective_retry(
    integration_harness: StoryEngineIntegrationHarness,
) -> None:
    theater = integration_harness.prepare_theater(game_definition=exchange_definition())

    def decide(request: DecisionRequest) -> DecisionResult:
        answers: dict[str, DecisionAnswer] = {}
        for q in request.questions:
            if q.name == "should_take_narratron_game_action":
                answers[q.name] = PredicateAnswer(name=q.name, probability=0.95)
            elif q.question_type == "predicate":
                answers[q.name] = PredicateAnswer(name=q.name, probability=0.05)
            else:
                answers[q.name] = ChoiceAnswer(name=q.name, choice="none")
        return DecisionResult(provider="fake-decision", model="fake-decision-model", answers=answers)

    integration_harness.decision_provider.handler = decide

    game_attempt = 0

    def narratron_game_controller(request: TextResponseRequest) -> TextResponseResult:
        nonlocal game_attempt
        game_attempt += 1
        if game_attempt == 1:
            # Chain: step 1 is valid (commits rev 1 -> 2), step 2 is invalid (rejected at rev 2!)
            chain = GameControlDecision(
                game_actions=(
                    GameAction(name="narratron_place", arguments={"item": "green"}, revision=1),
                    GameAction(name="narratron_place", arguments={"item": "missing_sapphire"}, revision=2),
                ),
                narration_request=None,
                reason="Attempted 2-step chain where second step is invalid.",
            )
            return TextResponseResult(text=chain.model_dump_json(), provider="fake-text", model=GAME_MODEL)
        # Attempt 2 must see step 1 already committed AND step 2 rejected!
        assert "Already committed Narratron receipts" in request.prompt
        assert '"narratron_place"' in request.prompt
        assert "Rejected Narratron game actions" in request.prompt
        assert "missing_sapphire" in request.prompt
        corrected = GameControlDecision(
            game_actions=(GameAction(name="narratron_finalize", arguments={}, revision=2),),
            narration_request=NarrationRequest(
                user_action="Keeper offers green relic and locks in terms.",
                brief="The Keeper places the green relic and seals the offer.",
            ),
            reason="Completed chain without repeating step 1.",
        )
        return TextResponseResult(text=corrected.model_dump_json(), provider="fake-text", model=GAME_MODEL)

    integration_harness.text_provider.narratron_game_handler = narratron_game_controller
    bundle = integration_harness.start_engine(theater)
    assert bundle.canvas.game is not None

    bundle.canvas.game.act(GameAction(name="player_place", arguments={"item": "red"}, revision=0))
    assert bundle.engine.wait_for_pending_events(10.0)

    assert game_attempt == 2
    assert bundle.canvas.game.revision == 3
    assert bundle.canvas.game.state["narratron_offer"] == ["green"]
    assert bundle.canvas.game.state["narratron_done"] is True
    turn = bundle.engine.turn_journal.turns()[0]
    assert turn.player_game_completed and turn.narratron_game_completed and turn.completed
    receipts = bundle.engine.recording_journal.narratron_receipts(f"{turn.turn_id}:recording")
    assert [r.action.name for r in receipts] == ["narratron_place", "narratron_finalize"]


def test_adk_planner_timeout_leaves_foreground_unblocked_and_recovers_on_retry(
    integration_harness: StoryEngineIntegrationHarness,
) -> None:
    theater = integration_harness.prepare_theater()

    planner_timeout_started = Event()
    planner_timeout_release = Event()
    fail_with_timeout = True
    planner_calls = 0

    def planner_timeout(request: TextResponseRequest) -> TextResponseResult:
        nonlocal planner_calls
        planner_calls += 1
        if fail_with_timeout:
            planner_timeout_started.set()
            planner_timeout_release.wait(5.0)
            return TextResponseResult(
                text=PlannerDecision().model_dump_json(), provider="fake-text", model=request.model or "test-planner",
            )
        return TextResponseResult(
            text=PlannerDecision(
                updates=[NotePatch(topic="Ambush", text="PLANNER_AFTER_TIMEOUT")],
            ).model_dump_json(),
            provider="fake-text",
            model=request.model or "test-planner",
        )

    integration_harness.text_provider.planner_handler = planner_timeout
    bundle = integration_harness.start_engine(theater)
    bundle.engine.planning_module.deep_planner_timeout_seconds = 0.2

    try:
        res1 = bundle.engine.resolve_action("Check the vault perimeter")
        assert "error" not in res1
        assert planner_timeout_started.wait(5.0)
        # Foreground completes cleanly even while planner hits its timeout!
        assert bundle.engine.cycle.wait(5.0)
        assert not bundle.engine.wait_for_deep_planning(5.0)
        assert bundle.engine.turn_journal.turns()[0].completed

        # Subsequent foreground turn still runs completely unblocked!
        res2 = bundle.engine.resolve_action("Inspect the iron hinges")
        assert "error" not in res2
        assert bundle.engine.cycle.wait(5.0)
        assert not bundle.engine.wait_for_deep_planning(5.0)

        # Recover planner backend and retry pending planning updates
        fail_with_timeout = False
        planner_timeout_release.set()
        bundle.engine.planning_module.deep_planner_timeout_seconds = 10.0
        bundle.engine.retry_pending_turns()
        assert bundle.engine.wait_for_pending_events(10.0)
        assert bundle.engine.notepad.snapshot().notes["Ambush"] == "PLANNER_AFTER_TIMEOUT"
    finally:
        planner_timeout_release.set()


def test_output_presentation_disk_failure_retries_without_rerunning_responder(
    integration_harness: StoryEngineIntegrationHarness,
) -> None:
    theater = integration_harness.prepare_theater()
    bundle = integration_harness.start_engine(theater)

    original_persist = bundle.canvas.persist
    fail_persist = True

    def flaky_persist() -> None:
        if fail_persist:
            raise OSError("Simulated disk full during scene commit")
        original_persist()

    bundle.canvas.story._persist = flaky_persist

    # Turn 1: Responder succeeds and saves response, then output commit fails on disk persist
    res1 = bundle.engine.resolve_action("Open the sealed chest")
    assert "error" in res1
    assert "disk full" in str(res1["error"])
    assert len(integration_harness.text_provider.calls_for("responder")) == 1
    turn = bundle.engine.turn_journal.turns()[0]
    assert turn.response is not None
    assert not turn.delivered
    assert not turn.recorder_completed

    # Recover disk and retry -> delivers saved response & records without re-calling responder!
    fail_persist = False
    bundle.engine.retry_pending_turns()
    assert bundle.engine.wait_for_pending_events(10.0)
    assert len(integration_harness.text_provider.calls_for("responder")) == 1
    assert bundle.canvas.story.narration == "The brass lock yields with a crisp click."
    assert bundle.engine.turn_journal.turns()[0].delivered
    assert bundle.engine.turn_journal.turns()[0].completed


def test_engine_close_drains_in_flight_work_and_rejects_subsequent_ingress(
    integration_harness: StoryEngineIntegrationHarness,
) -> None:
    theater = integration_harness.prepare_theater(game_definition=exchange_definition())

    responder_started = Event()
    responder_release = Event()

    def slow_responder(request: TextResponseRequest) -> TextResponseResult:
        responder_started.set()
        assert responder_release.wait(5.0)
        return TextResponseResult(
            text=json.dumps({"narration": "Drained cleanly before shutdown."}),
            provider="fake-text",
            model=RESPONDER_MODEL,
        )

    integration_harness.text_provider.responder_handler = slow_responder
    bundle = integration_harness.start_engine(theater)
    assert bundle.canvas.game is not None

    try:
        accepted = bundle.engine.process_user_action("Final action before shutdown")
        assert accepted["status"] == "processing"
        assert responder_started.wait(5.0)

        with ThreadPoolExecutor(max_workers=1) as pool:
            closing = pool.submit(integration_harness.close_bundle, bundle)
            # Release in-flight responder after close() has started draining
            time.sleep(0.05)
            responder_release.set()
            closing.result(timeout=10.0)

        # Post-close spoken ingress raises ValueError and process_user_action returns error
        with pytest.raises(ValueError, match="closed"):
            bundle.engine.submit_action("After shutdown", require_input=False)
        err = bundle.engine.process_user_action("After shutdown", require_input=False)
        assert "error" in err

        # Late player game action callback after close is safely ignored without crashing
        bundle.engine._handle_player_game_action(
            GameAction(name="player_place", arguments={"item": "red"}, revision=0),
            {"revision": 1},
        )
    finally:
        responder_release.set()


def test_responder_voice_tags_inherited_by_recorder_and_explicit_recorder_gender_not_clobbered(
    integration_harness: StoryEngineIntegrationHarness,
) -> None:
    theater = integration_harness.prepare_theater()

    resp_turn = 0

    def responder(request: TextResponseRequest) -> TextResponseResult:
        nonlocal resp_turn
        resp_turn += 1
        if resp_turn == 1:
            payload = {
                "narration": "Captain Soren leans over the harbor rail.",
                "dialogue": [
                    {
                        "speaker": "Captain Soren",
                        "text": "The tide turns before dawn.",
                        "voice_tags": ["male", "accent=scottish"],
                    }
                ],
                "manifested_characters": ["Captain Soren"],
            }
        else:
            payload = {
                "narration": "Oracle Vex emerges from the fog.",
                "dialogue": [
                    {
                        "speaker": "Oracle Vex",
                        "text": "Three seals remain unbroken.",
                    }
                ],
                "manifested_characters": ["Oracle Vex"],
            }
        return TextResponseResult(text=json.dumps(payload), provider="fake-text", model=RESPONDER_MODEL)

    rec_turn = 0

    def recorder_llm(request: TextResponseRequest) -> TextResponseResult:
        nonlocal rec_turn
        rec_turn += 1
        if rec_turn == 1:
            # Recorder omits gender & voice_tags -> accepts responder's dialogue voice_tags!
            assert "accent=scottish" in request.prompt
            return recorder_response(
                reference_updates=(
                    CanonicalReferenceUpdate(
                        kind="character",
                        name="Captain Soren",
                        description="Weathered harbor captain.",
                        personality="Gruff and loyal",
                        motivation="Keep the harbor safe",
                        quirk="Taps compass glass",
                    ),
                ),
            )
        # Responder omitted voice_tags so TTS only assigned voice_id; recorder explicitly sets nonbinary + low pitch!
        return recorder_response(
            reference_updates=(
                CanonicalReferenceUpdate(
                    kind="character",
                    name="Oracle Vex",
                    description="Veiled seer of the obsidian vault.",
                    personality="Cryptic and serene",
                    motivation="Guard the three seals",
                    quirk="Speaks in measured pauses",
                    gender="nonbinary",
                    voice_tags=["nonbinary", "pitch=low"],
                ),
            ),
        )

    integration_harness.text_provider.responder_handler = responder
    integration_harness.text_provider.recorder_handler = recorder_llm
    bundle = integration_harness.start_engine(theater, with_speech=True)

    # Turn 1: Responder supplies voice_tags -> TTS uses them immediately AND recorder inherits them
    res1 = bundle.engine.resolve_action("Hail the captain on the pier", drain=True)
    assert "error" not in res1

    # Turn 2: Responder omits voice_tags -> TTS assigns voice_id -> recorder sets explicit nonbinary tags cleanly
    res2 = bundle.engine.resolve_action("Approach the figure in the mist", drain=True)
    assert "error" not in res2

    if bundle.canvas.story._speech_executor is not None:
        bundle.canvas.story._speech_executor.shutdown(wait=True)
        bundle.canvas.story._speech_executor = None

    # TTS for Turn 1 received responder's voice tags immediately
    assert integration_harness.speech_provider.requests[0].voice_tags == ("male", "accent=scottish")

    chars = {c.name: c for c in bundle.reference_manager.export_characters()}
    assert chars["Captain Soren"].gender == "male"
    assert chars["Captain Soren"].voice_tags == ["male", "accent=scottish"]
    assert bundle.canvas.story.get_character_voice_tags("Captain Soren") == ["male", "accent=scottish"]

    assert chars["Oracle Vex"].gender == "nonbinary"
    assert chars["Oracle Vex"].voice_tags == ["nonbinary", "pitch=low"]
    assert bundle.canvas.story.get_character_voice_tags("Oracle Vex") == ["nonbinary", "pitch=low"]


def test_planner_updates_character_impressions_and_planned_appearance(
    integration_harness: StoryEngineIntegrationHarness,
) -> None:
    """Planner updates NPC impressions, motivations, and planned appearance in ReferenceManager."""
    theater = integration_harness.prepare_theater()

    def responder(request: TextResponseRequest) -> TextResponseResult:
        payload = {
            "narration": "You question the Vault Keeper about the missing seal while keeping your hand on your blade.",
            "dialogue": [
                {
                    "speaker": "Vault Keeper",
                    "text": "Bold of you to ask that in my hall.",
                    "voice_tags": ["nonbinary", "accent=british"],
                }
            ],
            "manifested_characters": ["Vault Keeper"],
        }
        return TextResponseResult(text=json.dumps(payload), provider="fake-text", model=RESPONDER_MODEL)

    def recorder_llm(request: TextResponseRequest) -> TextResponseResult:
        return recorder_response(
            reference_updates=(
                CanonicalReferenceUpdate(
                    kind="character",
                    name="Vault Keeper",
                    personality="Composed and formal",
                    motivation="Guard the vault",
                    gender="nonbinary",
                    voice_tags=["nonbinary", "accent=british"],
                ),
            ),
        )

    def planner_llm(request: TextResponseRequest) -> TextResponseResult:
        return TextResponseResult(
            text=PlannerDecision(
                updates=[NotePatch(topic="Ambush", text="Vault Keeper prepares armored wards before the next meeting.")],
                reference_updates=[
                    CanonicalReferenceUpdate(
                        kind="character",
                        name="Vault Keeper",
                        personality="Suspicious and quietly offended by the player's veiled threat",
                        motivation="Test the player's loyalty while preparing a contingency ward",
                        description="Wears an obsidian mantle clasped with a silver ward-sigil",
                    ),
                    CanonicalReferenceUpdate(
                        kind="scene",
                        name="Vault Hall",
                        description="Silver ward-runes now glow faintly along the obsidian pillars",
                    ),
                ],
                scratchpad="Keeper now views the player as a potential threat to the third seal.",
            ).model_dump_json(),
            provider="fake-text",
            model=request.model or "test-planner",
        )

    integration_harness.text_provider.responder_handler = responder
    integration_harness.text_provider.recorder_handler = recorder_llm
    integration_harness.text_provider.planner_handler = planner_llm

    bundle = integration_harness.start_engine(theater, with_speech=True)
    result = bundle.engine.resolve_action("Question the Vault Keeper with a hand on my blade", drain=True)
    assert "error" not in result

    chars = {c.name: c for c in bundle.reference_manager.export_characters()}
    keeper = chars["Vault Keeper"]
    assert keeper.personality == "Suspicious and quietly offended by the player's veiled threat"
    assert keeper.motivation == "Test the player's loyalty while preparing a contingency ward"
    assert keeper.description == "Wears an obsidian mantle clasped with a silver ward-sigil"
    assert keeper.gender == "nonbinary"
    assert keeper.voice_tags == ["nonbinary", "accent=british"]
    assert bundle.canvas.story.get_character_voice_tags("Vault Keeper") == ["nonbinary", "accent=british"]
    assert bundle.reference_manager.get_reference_description("Vault Hall") == (
        "Silver ward-runes now glow faintly along the obsidian pillars"
    )
