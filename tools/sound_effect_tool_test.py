import asyncio
from collections.abc import Mapping, Sequence
from pathlib import Path
from threading import Event
from unittest.mock import Mock, patch

import pytest
from pydantic import JsonValue

from components.canvas.audio_state import AudioState
from components.canvas.canvas_state_manager import CanvasStateManager
from components.canvas.tool_response_state import ToolResponseState
from components.theater_manager import Theater
from providers.decision_provider import DecisionProvider, DecisionProviderError, PredicateAnswer
from providers.sound_effects_provider import (
    SoundEffectsGenerationRequest, SoundEffectsGenerationResult,
    SoundEffectsProvider, SoundEffectsProviderError,
)
from services.sound_effects_catalog import SoundEffectsCatalog, SoundEffectsCatalogCandidate
from tools.sound_effect_tool import SoundEffectTools


class FakeSoundEffectsCatalogDatabase:
    def __init__(self) -> None:
        self.clips: list[tuple[SoundEffectsCatalogCandidate, dict[str, int]]] = []

    def add_sound_effects_catalog_clip(
        self,
        clip_id: str,
        artifact_filename: str,
        prompt: str,
        provider: str,
        model: str,
        term_frequencies: Mapping[str, int],
    ) -> None:
        self.clips.append(
            (
                {"id": clip_id, "filename": artifact_filename, "prompt": prompt},
                dict(term_frequencies),
            )
        )

    def find_sound_effects_catalog_candidates(
        self,
        term_frequencies: Mapping[str, int],
        limit: int = 5,
    ) -> Sequence[SoundEffectsCatalogCandidate]:
        query_terms = set(term_frequencies)
        scored = [
            (sum(min(freq, term_frequencies[t]) for t, freq in clip_terms.items() if t in query_terms), clip)
            for clip, clip_terms in self.clips
        ]
        scored = [(score, clip) for score, clip in scored if score > 0]
        scored.sort(key=lambda item: item[0], reverse=True)
        return [clip for _score, clip in scored[:limit]]


def make_tools(
    tmp_path: Path,
    *,
    loop: bool = False,
    loopable: bool | None = None,
    catalog: SoundEffectsCatalog | Mock | None = None,
    config: dict[str, JsonValue] | None = None,
) -> tuple[SoundEffectTools, Mock, Mock, SoundEffectsCatalog | Mock]:
    theater = Mock(spec=Theater)
    theater.theater_id = "stage"
    theater.output_dir.return_value = tmp_path
    default_sound_config: dict[str, JsonValue] = {"duration_seconds": 2}
    if loopable is not None:
        default_sound_config["loopable"] = loopable
    theater.config.return_value = (
        {"sound_effects": default_sound_config} if config is None else config
    )
    canvas = Mock(spec=CanvasStateManager)
    canvas.audio = AudioState(Mock())
    canvas.tool_response = ToolResponseState(Mock())
    provider = Mock(spec=SoundEffectsProvider)
    provider.generate.return_value = SoundEffectsGenerationResult(b"clip", "audio/mpeg", "sonilo", "model")
    decisions = Mock(spec=DecisionProvider)
    decisions.check_predicate.return_value = PredicateAnswer("loop_sound_effect", 1 if loop else 0)
    if catalog is None:
        catalog = Mock(spec=SoundEffectsCatalog)
        catalog.find_match.return_value = None
    return SoundEffectTools(theater, canvas, provider, decisions, catalog), provider, decisions, catalog


@pytest.mark.asyncio
async def test_looping_is_disabled_by_default_and_skips_loop_decision(tmp_path: Path) -> None:
    tools, provider, decisions, catalog = make_tools(tmp_path, loop=True)
    assert tools.loopable is False
    assert "ready" in await tools.sound_effect_tool("Rain on the roof")
    decisions.check_predicate.assert_not_called()
    catalog.find_match.assert_called_once_with("Rain on the roof")
    request = provider.generate.call_args.args[0]
    assert request.loop is False
    files = list((tmp_path / "sound_effects").iterdir())
    assert len(files) == 1
    state = tools.canvas_manager.audio.sound_effects_payload()
    assert state["loop"] is None
    assert state["events"][0]["url"] == f"/theaters/stage/output/sound_effects/{files[0].name}"


@pytest.mark.asyncio
@pytest.mark.parametrize("loop", [False, True])
async def test_effect_is_decided_generated_saved_indexed_and_published(tmp_path: Path, loop: bool) -> None:
    tools, provider, decisions, catalog = make_tools(tmp_path, loop=loop, loopable=True)
    billed: list[str] = []
    tools.on_sound_effect_used = billed.append
    assert "ready" in await tools.sound_effect_tool("  Rain on the roof  ")
    catalog.find_match.assert_called_once_with("Rain on the roof")
    request = provider.generate.call_args.args[0]
    assert request.prompt == "Rain on the roof"
    assert request.duration_seconds == 2
    assert request.loop is loop
    assert decisions.check_predicate.call_args.kwargs["name"] == "loop_sound_effect"
    assert decisions.check_predicate.call_args.kwargs["input_text"] == request.prompt
    files = list((tmp_path / "sound_effects").iterdir())
    assert len(files) == 1 and files[0].read_bytes() == b"clip"
    catalog.add.assert_called_once_with(files[0], "Rain on the roof", "sonilo", "model")
    state = tools.canvas_manager.audio.sound_effects_payload()
    expected = f"/theaters/stage/output/sound_effects/{files[0].name}"
    if loop:
        assert state["loop"]["url"] == expected
        assert state["events"] == []
    else:
        assert state["events"][0]["url"] == expected
        assert state["loop"] is None
    assert tools.theater.storage_changed.call_count == 1
    assert billed == [expected]
    assert tools.canvas_manager.tool_response.activity_payload()["sound_effect_generating"] is False


@pytest.mark.asyncio
@pytest.mark.parametrize("loop", [False, True])
async def test_catalog_hit_reuses_clip_without_generating(tmp_path: Path, loop: bool) -> None:
    cached_clip = tmp_path / "catalog_thunder.wav"
    cached_clip.write_bytes(b"cached-thunder-audio")
    catalog = Mock(spec=SoundEffectsCatalog)
    catalog.find_match.return_value = {
        "id": "clip-1",
        "filename": "catalog_thunder.wav",
        "prompt": "distant rolling thunder",
        "score": 0.94,
        "path": cached_clip,
    }
    tools, provider, decisions, _ = make_tools(tmp_path, loop=loop, loopable=True, catalog=catalog)
    billed: list[str] = []
    tools.on_sound_effect_used = billed.append
    response = await tools.sound_effect_tool("  distant thunder rumble  ")
    assert "ready" in response
    assert "reused" in response
    catalog.find_match.assert_called_once_with("distant thunder rumble")
    provider.generate.assert_not_called()
    catalog.add.assert_not_called()
    files = list((tmp_path / "sound_effects").iterdir())
    assert len(files) == 1
    assert files[0].suffix == ".wav"
    assert files[0].read_bytes() == b"cached-thunder-audio"
    state = tools.canvas_manager.audio.sound_effects_payload()
    expected = f"/theaters/stage/output/sound_effects/{files[0].name}"
    if loop:
        assert state["loop"]["url"] == expected
        assert state["events"] == []
    else:
        assert state["events"][0]["url"] == expected
        assert state["loop"] is None
    assert tools.theater.storage_changed.call_count == 1
    assert billed == [expected]
    assert tools.canvas_manager.tool_response.activity_payload()["sound_effect_generating"] is False


@pytest.mark.asyncio
@patch("shutil.copy2", side_effect=PermissionError("Mounted storage rejects metadata writes"))
async def test_catalog_lookup_reuses_previously_generated_sound(
    copy_metadata: Mock, tmp_path: Path
) -> None:
    db = FakeSoundEffectsCatalogDatabase()
    catalog = SoundEffectsCatalog(
        database_manager=db,
        directory=tmp_path / "catalog_files",
        reranker=lambda _prompt, candidates: (candidates[0]["id"], 0.95),
    )
    tools, provider, _decisions, _ = make_tools(tmp_path / "theater_out", catalog=catalog)

    first = await tools.sound_effect_tool("heavy oak door slamming shut")
    assert "ready" in first
    assert "reused" not in first
    assert provider.generate.call_count == 1

    second = await tools.sound_effect_tool("heavy oak door slam")
    assert "ready" in second
    assert "reused" in second
    assert provider.generate.call_count == 1
    copy_metadata.assert_not_called()
    files = list((tmp_path / "theater_out" / "sound_effects").iterdir())
    assert len(files) == 2
    assert files[0].read_bytes() == b"clip"
    assert files[1].read_bytes() == b"clip"


@pytest.mark.asyncio
async def test_catalog_add_failure_still_publishes_generated_sound(tmp_path: Path) -> None:
    tools, _provider, _decisions, catalog = make_tools(tmp_path)
    catalog.add.side_effect = PermissionError("catalog storage error")
    billed: list[str] = []
    tools.on_sound_effect_used = billed.append

    response = await tools.sound_effect_tool("distant foghorn")

    assert "ready" in response
    files = list((tmp_path / "sound_effects").iterdir())
    assert len(files) == 1
    expected = f"/theaters/stage/output/sound_effects/{files[0].name}"
    state = tools.canvas_manager.audio.sound_effects_payload()
    assert state["events"][0]["url"] == expected
    assert billed == [expected]
    assert tools.canvas_manager.tool_response.activity_payload()["sound_effect_generating"] is False


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [DecisionProviderError("offline"), SoundEffectsProviderError("offline")])
async def test_failures_do_not_publish(tmp_path: Path, failure: RuntimeError) -> None:
    tools, provider, decisions, catalog = make_tools(tmp_path, loopable=True)
    billed: list[str] = []
    tools.on_sound_effect_used = billed.append
    decisions.check_predicate.side_effect = failure
    assert (await tools.sound_effect_tool("Bell")).startswith("Error:")
    provider.generate.assert_not_called()
    catalog.add.assert_not_called()
    assert tools.canvas_manager.audio.sound_effects_payload()["events"] == []
    assert tools.canvas_manager.tool_response.activity_payload()["sound_effect_generating"] is False
    decisions.check_predicate.side_effect = None
    provider.generate.side_effect = failure
    assert (await tools.sound_effect_tool("Bell")).startswith("Error:")
    catalog.add.assert_not_called()
    assert tools.canvas_manager.audio.sound_effects_payload()["events"] == []
    assert tools.canvas_manager.tool_response.activity_payload()["sound_effect_generating"] is False
    assert billed == []


@pytest.mark.asyncio
async def test_stop_cancels_pending_generation_and_duplicate_is_rejected(tmp_path: Path) -> None:
    tools, provider, decisions, catalog = make_tools(tmp_path)
    billed: list[str] = []
    tools.on_sound_effect_used = billed.append
    entered = Event()
    release = Event()

    def generate(request: SoundEffectsGenerationRequest) -> SoundEffectsGenerationResult:
        entered.set()
        assert release.wait(5)
        return SoundEffectsGenerationResult(b"clip", "audio/mpeg", "sonilo", "model")

    provider.generate.side_effect = generate
    task = asyncio.create_task(tools.sound_effect_tool("Bell"))
    assert await asyncio.to_thread(entered.wait, 5)
    assert tools.canvas_manager.tool_response.activity_payload()["sound_effect_generating"] is True
    assert "already generating" in await tools.sound_effect_tool("Bell")
    tools.stop_sound_effects()
    assert tools.canvas_manager.tool_response.activity_payload()["sound_effect_generating"] is False
    release.set()
    assert await task == "Sound effect cancelled."
    assert tools.canvas_manager.tool_response.activity_payload()["sound_effect_generating"] is False
    stopped = tools.canvas_manager.audio.sound_effects_payload()
    assert stopped["revision"] == 1
    assert stopped["events"] == [] and stopped["loop"] is None
    assert not (tmp_path / "sound_effects").exists()
    catalog.add.assert_not_called()
    assert billed == []


@pytest.mark.asyncio
async def test_stop_cancels_pending_catalog_lookup_without_generating(tmp_path: Path) -> None:
    catalog = Mock(spec=SoundEffectsCatalog)
    entered = Event()
    release = Event()

    def find_match(prompt: str) -> None:
        entered.set()
        assert release.wait(5)
        return None

    catalog.find_match.side_effect = find_match
    tools, provider, _decisions, _ = make_tools(tmp_path, catalog=catalog)
    task = asyncio.create_task(tools.sound_effect_tool("Bell"))
    assert await asyncio.to_thread(entered.wait, 5)
    tools.stop_sound_effects()
    release.set()
    assert await task == "Sound effect cancelled."
    provider.generate.assert_not_called()
    catalog.add.assert_not_called()


@pytest.mark.asyncio
async def test_empty_prompt_never_calls_providers_or_catalog(tmp_path: Path) -> None:
    tools, provider, decisions, catalog = make_tools(tmp_path)
    assert (await tools.sound_effect_tool(" ")).startswith("Error:")
    provider.generate.assert_not_called()
    decisions.check_predicate.assert_not_called()
    catalog.find_match.assert_not_called()


def test_duration_is_read_from_theater_config_with_default(tmp_path: Path) -> None:
    custom_tools, _, _, _ = make_tools(tmp_path, config={"sound_effects": {"duration_seconds": 3.5}})
    assert custom_tools.duration_seconds == 3.5

    default_tools, _, _, _ = make_tools(tmp_path, config={})
    assert default_tools.duration_seconds == 2.0


@pytest.mark.parametrize("bad_duration", [0, -1, float("inf"), float("nan")])
def test_invalid_configured_duration_raises(tmp_path: Path, bad_duration: float) -> None:
    with pytest.raises(ValueError, match="positive and finite"):
        make_tools(tmp_path, config={"sound_effects": {"duration_seconds": bad_duration}})


@pytest.mark.parametrize("bad_loopable", ["true", "false", 1, 0, None])
def test_invalid_configured_loopable_raises(tmp_path: Path, bad_loopable: JsonValue) -> None:
    with pytest.raises(ValueError, match="boolean"):
        make_tools(tmp_path, config={"sound_effects": {"loopable": bad_loopable}})
