import asyncio
from pathlib import Path
from threading import Event
from unittest.mock import Mock

import pytest

from components.canvas.audio_state import AudioState
from components.canvas.canvas_state_manager import CanvasStateManager
from components.theater_manager import Theater
from providers.decision_provider import DecisionProvider, DecisionProviderError, PredicateAnswer
from providers.sound_effects_provider import (
    SoundEffectsGenerationRequest, SoundEffectsGenerationResult,
    SoundEffectsProvider, SoundEffectsProviderError,
)
from tools.sound_effect_tool import SoundEffectTools


def make_tools(tmp_path: Path, *, loop: bool = False) -> tuple[SoundEffectTools, Mock, Mock]:
    theater = Mock(spec=Theater)
    theater.theater_id = "stage"
    theater.output_dir.return_value = tmp_path
    canvas = Mock(spec=CanvasStateManager)
    canvas.audio = AudioState(Mock())
    provider = Mock(spec=SoundEffectsProvider)
    provider.generate.return_value = SoundEffectsGenerationResult(b"clip", "audio/mpeg", "sonilo", "model")
    decisions = Mock(spec=DecisionProvider)
    decisions.check_predicate.return_value = PredicateAnswer("loop_sound_effect", 1 if loop else 0)
    return SoundEffectTools(theater, canvas, provider, decisions, 2), provider, decisions


@pytest.mark.asyncio
@pytest.mark.parametrize("loop", [False, True])
async def test_effect_is_decided_generated_saved_and_published(tmp_path: Path, loop: bool) -> None:
    tools, provider, decisions = make_tools(tmp_path, loop=loop)
    assert "ready" in await tools.sound_effect_tool("  Rain on the roof  ")
    request = provider.generate.call_args.args[0]
    assert request.prompt == "Rain on the roof"
    assert request.duration_seconds == 2
    assert request.loop is loop
    assert decisions.check_predicate.call_args.kwargs["name"] == "loop_sound_effect"
    assert decisions.check_predicate.call_args.kwargs["input_text"] == request.prompt
    files = list((tmp_path / "sound_effects").iterdir())
    assert len(files) == 1 and files[0].read_bytes() == b"clip"
    state = tools.canvas_manager.audio.sound_effects_payload()
    expected = f"/theaters/stage/output/sound_effects/{files[0].name}"
    if loop:
        assert state["loop"]["url"] == expected
        assert state["events"] == []
    else:
        assert state["events"][0]["url"] == expected
        assert state["loop"] is None
    assert tools.theater.storage_changed.call_count == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [DecisionProviderError("offline"), SoundEffectsProviderError("offline")])
async def test_failures_do_not_publish(tmp_path: Path, failure: RuntimeError) -> None:
    tools, provider, decisions = make_tools(tmp_path)
    decisions.check_predicate.side_effect = failure
    assert (await tools.sound_effect_tool("Bell")).startswith("Error:")
    provider.generate.assert_not_called()
    assert tools.canvas_manager.audio.sound_effects_payload()["events"] == []
    decisions.check_predicate.side_effect = None
    provider.generate.side_effect = failure
    assert (await tools.sound_effect_tool("Bell")).startswith("Error:")
    assert tools.canvas_manager.audio.sound_effects_payload()["events"] == []


@pytest.mark.asyncio
async def test_stop_cancels_pending_generation_and_duplicate_is_rejected(tmp_path: Path) -> None:
    tools, provider, decisions = make_tools(tmp_path)
    entered = Event()
    release = Event()

    def generate(request: SoundEffectsGenerationRequest) -> SoundEffectsGenerationResult:
        entered.set()
        assert release.wait(5)
        return SoundEffectsGenerationResult(b"clip", "audio/mpeg", "sonilo", "model")

    provider.generate.side_effect = generate
    task = asyncio.create_task(tools.sound_effect_tool("Bell"))
    assert await asyncio.to_thread(entered.wait, 5)
    assert "already generating" in await tools.sound_effect_tool("Bell")
    tools.stop_sound_effects()
    release.set()
    assert await task == "Sound effect cancelled."
    stopped = tools.canvas_manager.audio.sound_effects_payload()
    assert stopped["revision"] == 1
    assert stopped["events"] == [] and stopped["loop"] is None
    assert not (tmp_path / "sound_effects").exists()


@pytest.mark.asyncio
async def test_empty_prompt_never_calls_providers(tmp_path: Path) -> None:
    tools, provider, decisions = make_tools(tmp_path)
    assert (await tools.sound_effect_tool(" ")).startswith("Error:")
    provider.generate.assert_not_called()
    decisions.check_predicate.assert_not_called()
