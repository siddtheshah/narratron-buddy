from pathlib import Path
import tempfile
import threading
from unittest.mock import MagicMock, Mock, patch

import pytest

from components.canvas.story_state import (
    StoryState,
    speaker_key,
)
from providers.decision_provider import (
    ChoiceAnswer,
    DecisionProvider,
    DecisionRequest,
    DecisionResult,
    PredicateAnswer,
)
from providers.sound_effects_provider import (
    SoundEffectsGenerationRequest,
    SoundEffectsGenerationResult,
    SoundEffectsProvider,
)
from providers.speech_provider import SpeechProvider, SpeechProviderError, SpeechSynthesisResult
from services.sound_effects_catalog import SoundEffectsCatalog
from components.reference_manager import Character


def test_story_state_isolated_from_other_theaters() -> None:
    first, second = StoryState(), StoryState()
    first.narration_spans.append({"text": "glow"})
    assert second.narration_spans == []


def test_scene_without_beautifier_preserves_plain_text() -> None:
    state = StoryState()
    dialogue = [{"speaker": "Mara", "text": "Look!"}]
    state.set_scene("A new scene begins.", dialogue)
    assert state.narration == "A new scene begins."
    assert state.narration_spans == []
    assert state.scene_dialogue == dialogue


def test_enable_scene_speech_requires_an_injected_provider() -> None:
    state = StoryState()

    with pytest.raises(TypeError, match="requires a SpeechProvider"):
        state.enable_scene_speech(None)  # type: ignore[arg-type]

    state.enable_scene_speech(MagicMock(spec=SpeechProvider))
    with pytest.raises(TypeError, match="requires a SpeechProvider"):
        state.enable_scene_speech(None)  # type: ignore[arg-type]


def test_speaker_key_normalizes_equivalent_display_names() -> None:
    assert speaker_key("  Mara   Venn ") == "mara venn"
    assert speaker_key("") == "narrator"


def test_scene_waits_for_beautification_then_commits_once() -> None:
    persist, notify = Mock(), Mock()
    beautifier = Mock()
    state = StoryState(persist=persist, notify_changed=notify, text_beautifier=beautifier)
    state.narration = "Previous scene."
    state.scene_dialogue = [{"speaker": "Old", "text": "Previous dialogue."}]

    def beautify_scene(narration, dialogue):
        assert state.narration == "Previous scene."
        assert state.scene_dialogue == [{"speaker": "Old", "text": "Previous dialogue."}]
        assert persist.call_count == 0
        assert notify.call_count == 0
        return {
            "narration_spans": [{"text": narration, "effect": "glow"}],
            "dialogue": [{**dialogue[0], "spans": [{"text": dialogue[0]["text"], "effect": "vibrate"}]}],
        }

    beautifier.beautify_scene.side_effect = beautify_scene
    state.text_beautifier = beautifier

    state.set_scene("A new scene begins.", [{"speaker": "Mara", "text": "Look!"}])

    assert state.narration == "A new scene begins."
    assert state.narration_spans == [{"text": "A new scene begins.", "effect": "glow"}]
    assert state.scene_dialogue == [{"speaker": "Mara", "text": "Look!", "spans": [{"text": "Look!", "effect": "vibrate"}]}]
    persist.assert_called_once_with()
    notify.assert_called_once_with("latest")


def test_set_scene_preserves_long_narration_for_the_canvas() -> None:
    state = StoryState()
    beautifier = Mock()
    beautifier.beautify_scene.return_value = {
        "narration_spans": [],
        "dialogue": [],
    }
    state.text_beautifier = beautifier
    narration = " ".join(f"word{index}" for index in range(100))

    state.set_scene(narration, [])

    assert state.narration == narration
    assert state.serialize()["narration"] == narration


def test_waiting_scenes_do_not_cancel_visible_speech_or_run_beautification() -> None:
    state = StoryState(output_cycle_duration=60)
    state.enable_scene_speech(MagicMock(spec=SpeechProvider))
    state.text_beautifier = Mock()
    state.text_beautifier.beautify_scene.return_value = {"narration_spans": [], "dialogue": []}
    with patch("components.story.output_display_cycle.Timer"), patch.object(state, "dispatch", side_effect=[1, 2]) as dispatch:
        state.set_scene("first", [{"speaker": "Mara", "text": "First"}], sequence=1)
        state.set_scene("second", [{"speaker": "Mara", "text": "Second"}], sequence=2)
        state.set_scene("third", [{"speaker": "Mara", "text": "Third"}], sequence=3)
        assert state.narration == "first"
        assert state.committed_scene_speech_generation == 1
        assert dispatch.call_count == 1
        assert state.text_beautifier.beautify_scene.call_count == 1
        assert "story_output_state" not in state.payload()
        assert state.output_cycle.flush()
        assert state.narration == "third"
        assert state.committed_scene_speech_generation == 2
        assert dispatch.call_count == 2
        assert dispatch.call_args.args[0][0]["text"] == "Third"
        assert state.text_beautifier.beautify_scene.call_count == 2
    state.output_cycle.close()


def test_character_voice_assignment_is_normalized_and_serialized() -> None:
    persist = Mock()
    state = StoryState(persist=persist)

    state.assign_character_voice(" Mara   Venn ", "dacey_en")

    assert state.get_character_voice("mara venn") == "dacey_en"
    assert state.serialize()["character_voice_assignments"] == {"mara venn": "dacey_en"}
    persist.assert_called_once_with()


def test_story_state_serializes_character_models_at_the_persistence_boundary() -> None:
    state = StoryState()
    state.set_story_planning_state({
        "characters": [Character(name="Mara Venn", alias="mara_venn", gender="female")],
    })

    character = state.get_story_planning_state()["characters"][0]
    assert character["name"] == "Mara Venn"
    assert character["alias"] == "mara_venn"
    assert character["voice_tags"] == ["female"]
    assert state.get_character_description("Mara Venn") == "Mara Venn"


def test_character_voice_tags_and_description_from_planning_state() -> None:
    state = StoryState()
    state.load({
        "story_planning_state": {
            "characters": [
                {
                    "name": "Mara",
                    "voice_tags": ["female"],
                    "description": "A clever inventor",
                    "personality": "Curious",
                }
            ],
        }
    })

    assert state.get_character_voice_tags("Mara") == ["female"]
    assert "clever inventor" in state.get_character_description("Mara")
    assert state.get_character_description("Unknown Stranger") == "Unknown Stranger"


def test_voice_assignment_is_stable_and_uses_an_unused_preset() -> None:
    mock_provider = MagicMock(spec=SpeechProvider)
    mock_provider.select_voice.side_effect = lambda tags, exclude=(): (
        "preset_voice_2" if "preset_voice_1" in (exclude or ()) else "preset_voice_1"
    )

    persisted = []
    state = StoryState(persist=lambda: persisted.append(True))
    state.character_voice_assignments = {"existing": "preset_voice_1"}
    state.enable_scene_speech(mock_provider)

    voice = state._voice_for("Mara Venn")

    assert voice == "preset_voice_2"
    assert state.character_voice_assignments["mara venn"] == "preset_voice_2"
    assert state._voice_for("  mara   venn ") == "preset_voice_2"
    assert persisted == [True]


def test_story_state_delegates_to_provider_select_voice() -> None:
    mock_provider = MagicMock(spec=SpeechProvider)
    mock_provider.select_voice.return_value = "custom_voice_alpha"

    state = StoryState()
    state.enable_scene_speech(mock_provider)
    state.set_character_voice_tags("Arthur", ["male"])

    voice = state._voice_for("Arthur")
    assert voice == "custom_voice_alpha"
    assert state.character_voice_assignments["arthur"] == "custom_voice_alpha"
    mock_provider.select_voice.assert_called_once_with(
        {"voice_tags": ["male"], "description": "Arthur"},
        exclude=set(),
    )

    # Second call uses assigned voice without re-querying provider
    mock_provider.select_voice.reset_mock()
    voice2 = state._voice_for("Arthur")
    assert voice2 == "custom_voice_alpha"
    mock_provider.select_voice.assert_not_called()


def test_dispatch_synthesizes_and_publishes_audio_as_data_uri() -> None:
    mock_provider = MagicMock(spec=SpeechProvider)
    mock_provider.select_voice.return_value = "voice_alpha"
    mock_provider.synthesize.return_value = SpeechSynthesisResult(
        audio_bytes=b"fake_mp3_audio",
        mime_type="audio/mpeg",
        provider="mock-provider",
        model="mock-model",
    )

    published = []
    state = StoryState(publish_audio_fn=published.append)
    state.enable_scene_speech(mock_provider)

    state.dispatch([
        {"speaker": "Mara", "text": "Hello world", "kind": "speech"},
        {"speaker": "Mara", "text": "I think silently", "kind": "thought"},
    ])
    state._executor.shutdown(wait=True)

    mock_provider.synthesize.assert_called_once()
    assert len(published) == 1
    assert published[0]["type"] == "scene_speech_ready"
    assert published[0]["speaker"] == "Mara"
    assert published[0]["voice"] == "voice_alpha"
    assert published[0]["audio_url"].startswith("data:audio/mpeg;base64,")
    assert published[0]["speech_generation"] == 1


def test_dispatch_narration_voicing_synthesizes_narrator_line() -> None:
    mock_provider = MagicMock(spec=SpeechProvider)
    mock_provider.select_voice.return_value = "voice_narrator"
    mock_provider.synthesize.return_value = SpeechSynthesisResult(
        audio_bytes=b"narrator-audio",
        mime_type="audio/mpeg",
        provider="mock-provider",
        model="mock-model",
    )

    published: list[dict[str, str | int]] = []
    state = StoryState(publish_audio_fn=published.append)
    state.enable_scene_speech(mock_provider, character_voicing=False, narration_voicing=True)

    state.dispatch([], scene_narration="The night was dark and full of stars.")
    state._executor.shutdown(wait=True)

    mock_provider.synthesize.assert_called_once()
    assert len(published) == 1
    assert published[0]["type"] == "scene_speech_ready"
    assert published[0]["speaker"] == "Narrator"
    assert published[0]["voice"] == "voice_narrator"


def test_dispatch_separate_narration_and_character_speech_providers() -> None:
    char_provider = MagicMock(spec=SpeechProvider)
    char_provider.select_voice.return_value = "voice_gemini"
    char_provider.synthesize.return_value = SpeechSynthesisResult(
        audio_bytes=b"char-audio",
        mime_type="audio/mpeg",
        provider="gemini-flash-tts",
        model="gemini-3.1-flash-tts-preview",
    )

    chirp_provider = MagicMock(spec=SpeechProvider)
    chirp_provider.select_voice.return_value = "en-US-Chirp3-HD-Laomedeia"
    chirp_provider.synthesize.return_value = SpeechSynthesisResult(
        audio_bytes=b"chirp-audio",
        mime_type="audio/mpeg",
        provider="google-chirp-3-hd",
        model="en-US-Chirp3-HD-Laomedeia",
    )

    published: list[dict[str, str | int]] = []
    state = StoryState(publish_audio_fn=published.append)
    state.enable_scene_speech(
        char_provider,
        character_voicing=True,
        narration_voicing=True,
        narration_provider=chirp_provider,
    )

    state.dispatch(
        [{"speaker": "Alice", "text": "I see the gate ahead.", "kind": "speech"}],
        scene_narration="The wind howled across the plain.",
    )
    state._executor.shutdown(wait=True)

    chirp_provider.synthesize.assert_called_once()
    char_provider.synthesize.assert_called_once()
    assert len(published) == 2
    assert published[0]["speaker"] == "Narrator"
    assert published[0]["voice"] == "en-US-Chirp3-HD-Laomedeia"
    assert published[1]["speaker"] == "Alice"
    assert published[1]["voice"] == "voice_gemini"


@pytest.mark.parametrize("voice", ["en-US-Chirp3-HD-Kore", "Aoede"])
def test_configured_narration_voice_overrides_persisted_assignment(voice: str) -> None:
    provider = MagicMock(spec=SpeechProvider)
    state = StoryState()
    state.character_voice_assignments["narrator"] = "old-voice"
    state.enable_scene_speech(provider, narration_voicing=True, narration_voice=voice)

    assert state._voice_for("Narrator") == voice
    provider.select_voice.assert_not_called()


def test_reconfiguring_narration_replaces_provider_and_voice() -> None:
    first = MagicMock(spec=SpeechProvider)
    second = MagicMock(spec=SpeechProvider)
    second.select_voice.return_value = "new-voice"
    state = StoryState()
    state.enable_scene_speech(first, narration_voicing=True, narration_voice="configured")
    state.enable_scene_speech(second, narration_voicing=True)

    assert state.narration_speech_provider is second
    assert state._voice_for("Narrator") == "new-voice"


def test_dispatch_newer_scene_aborts_previous_scene_synthesis() -> None:
    mock_provider = MagicMock(spec=SpeechProvider)
    mock_provider.select_voice.return_value = "voice_alpha"

    published = []
    state = StoryState(publish_audio_fn=published.append)
    state.enable_scene_speech(mock_provider)

    scene1_started = threading.Event()
    scene2_dispatched = threading.Event()

    def slow_synthesize(req):
        if req.text == "Scene 1 line 1":
            scene1_started.set()
            scene2_dispatched.wait(timeout=2.0)
        return SpeechSynthesisResult(
            audio_bytes=b"audio",
            mime_type="audio/mpeg",
            provider="mock",
            model="mock",
        )

    mock_provider.synthesize.side_effect = slow_synthesize

    state.dispatch([
        {"speaker": "Alice", "text": "Scene 1 line 1", "kind": "speech"},
        {"speaker": "Alice", "text": "Scene 1 line 2", "kind": "speech"},
    ])
    assert scene1_started.wait(timeout=2.0)
    state.dispatch([{"speaker": "Bob", "text": "Scene 2 line 1", "kind": "speech"}])
    scene2_dispatched.set()

    state._executor.shutdown(wait=True)

    # Scene 1 was aborted, only Scene 2 was published
    assert len(published) == 1
    assert published[0]["speaker"] == "Bob"


def test_cancel_aborts_in_flight_synthesis() -> None:
    mock_provider = MagicMock(spec=SpeechProvider)
    mock_provider.select_voice.return_value = "voice_alpha"

    published = []
    state = StoryState(publish_audio_fn=published.append)
    state.enable_scene_speech(mock_provider)

    def cancelling_synthesize(req):
        state.cancel()
        return SpeechSynthesisResult(
            audio_bytes=b"audio",
            mime_type="audio/mpeg",
            provider="mock",
            model="mock",
        )

    mock_provider.synthesize.side_effect = cancelling_synthesize

    state.dispatch([{"speaker": "Alice", "text": "Scene 1", "kind": "speech"}])
    state._executor.shutdown(wait=True)

    assert len(published) == 0


def test_story_state_publish_audio_fn_delegates_to_connection_state_broadcast() -> None:
    from components.canvas.connection_state import ConnectionState
    conn = ConnectionState()
    received = []
    conn.broadcast = received.append

    mock_provider = MagicMock(spec=SpeechProvider)
    mock_provider.select_voice.return_value = "voice_alpha"
    mock_provider.synthesize.return_value = SpeechSynthesisResult(
        audio_bytes=b"audio",
        mime_type="audio/mpeg",
        provider="mock",
        model="mock",
    )

    state = StoryState(publish_audio_fn=conn.broadcast)
    state.enable_scene_speech(mock_provider)

    state.dispatch([{"speaker": "Alice", "text": "Speaking aloud", "kind": "speech"}])
    state._executor.shutdown(wait=True)

    assert len(received) == 1
    assert received[0]["type"] == "scene_speech_ready"
    assert received[0]["speaker"] == "Alice"



def test_load_and_serialize_round_trip() -> None:
    state = StoryState()
    data = {
        "story_planning_state": {"arc": "climax"},
        "scene_dialogue": [{"speaker": "Hero", "text": "Victory!"}],
        "narration": "The sun rises over the citadel.",
        "narration_spans": [{"text": "rises", "effect": "glow"}],
        "character_voice_assignments": {"hero": "voice_1"},
        "committed_scene_speech_generation": 4,
    }

    state.load(data)

    serialized = state.serialize()
    assert serialized["story_planning_state"] == {"arc": "climax"}
    assert serialized["scene_dialogue"] == [{"speaker": "Hero", "text": "Victory!"}]
    assert serialized["narration"] == "The sun rises over the citadel."
    assert serialized["narration_spans"] == [{"text": "rises", "effect": "glow"}]
    assert serialized["character_voice_assignments"] == {"hero": "voice_1"}
    assert serialized["committed_scene_speech_generation"] == 4
    assert state.payload() == {key: value for key, value in serialized.items() if key != "story_output_state"}


def test_get_character_voice_tags_filters_to_binary_gender_and_handles_single_string() -> None:
    state = StoryState()
    state.story_planning_state = {
        "characters": [
            {"name": "Elder", "voice_tags": ["elderly", "deep", "male", "wise"]},
            {"name": "Princess", "voice_tags": "female"},
            {"name": "Sprite", "voice_tags": ["playful", "nonbinary"]},
            {"name": "Rowan", "gender": "nonbinary"},
            {"name": "Robot", "voice_tags": ["robotic", "metallic"]},
        ]
    }

    # Only "male" is retained
    assert state.get_character_voice_tags("Elder") == ["male"]
    # Single string "female" handled
    assert state.get_character_voice_tags("Princess") == ["female"]
    assert state.get_character_voice_tags("Sprite") == ["nonbinary"]
    assert state.get_character_voice_tags("Rowan") == ["nonbinary"]
    assert state.get_character_voice_tags("Robot") == []


def test_character_voice_tags_preserve_typed_speech_filters() -> None:
    state = StoryState()
    state.update_character_voice_tags({"Mara": ["gender=female", "accent=British", "unsupported"]})

    assert state.get_character_voice_tags("Mara") == ["gender=female", "accent=british"]


def test_story_state_internal_voice_tags_update_and_lookup() -> None:
    state = StoryState()
    state.update_character_voice_tags({
        "Mara": ["female"],
        "Arthur": "male",
        "Rowan": ["nonbinary"],
    })
    assert state.get_character_voice_tags("Mara") == ["female"]
    assert state.get_character_voice_tags("Arthur") == ["male"]
    assert state.get_character_voice_tags("Rowan") == ["nonbinary"]
    assert state.get_character_voice_tags("Unknown") == []

    # Verify serialization and reloading
    serialized = state.serialize()
    assert serialized["character_voice_tags"]["mara"] == ["female"]
    assert serialized["character_voice_tags"]["arthur"] == ["male"]
    assert serialized["character_voice_tags"]["rowan"] == ["nonbinary"]

    reloaded = StoryState()
    reloaded.load(serialized)
    assert reloaded.get_character_voice_tags("Mara") == ["female"]


def test_load_handles_none_or_non_dict_gracefully() -> None:
    state = StoryState()
    state.narration = "Original"

    state.load(None)
    assert state.narration == "Original"

    state.load("not_a_dict")
    assert state.narration == "Original"


def test_get_and_set_story_planning_state_persists_and_notifies() -> None:
    persist, notify = Mock(), Mock()
    state = StoryState(persist=persist, notify_changed=notify)

    planning_data = {
        "arc": "climax",
        "characters": [{"name": "Hero"}],
    }
    state.set_story_planning_state(planning_data)

    expected = {
        "arc": "climax",
        "characters": [{"name": "Hero"}],
    }
    assert state.get_story_planning_state() == expected
    assert state.serialize()["story_planning_state"] == expected
    persist.assert_called_once_with()
    notify.assert_called_once_with("latest")


def test_dispatch_parallelizes_dialogue_line_synthesis() -> None:
    mock_provider = MagicMock(spec=SpeechProvider)
    mock_provider.select_voice.return_value = "voice_alpha"

    line1_started = threading.Event()
    line2_started = threading.Event()

    def concurrent_synthesize(req):
        if req.text == "Line 1":
            line1_started.set()
            assert line2_started.wait(timeout=2.0), "Line 2 did not start concurrently with Line 1"
        elif req.text == "Line 2":
            line2_started.set()
            assert line1_started.wait(timeout=2.0), "Line 1 did not start concurrently with Line 2"
        return SpeechSynthesisResult(
            audio_bytes=b"audio",
            mime_type="audio/mpeg",
            provider="mock",
            model="mock",
        )

    mock_provider.synthesize.side_effect = concurrent_synthesize

    published = []
    state = StoryState(publish_audio_fn=published.append)
    state.enable_scene_speech(mock_provider)

    state.dispatch([
        {"speaker": "Alice", "text": "Line 1", "kind": "speech"},
        {"speaker": "Bob", "text": "Line 2", "kind": "speech"},
    ])
    state._executor.shutdown(wait=True)

    assert len(published) == 2
    assert [p["speaker"] for p in published] == ["Alice", "Bob"]


def test_dispatch_forwards_line_voice_instruction_to_speech_provider() -> None:
    mock_provider = MagicMock(spec=SpeechProvider)
    mock_provider.select_voice.return_value = "voice_alpha"
    mock_provider.synthesize.return_value = SpeechSynthesisResult(
        audio_bytes=b"audio",
        mime_type="audio/wav",
        provider="mock",
        model="mock",
    )
    state = StoryState(publish_audio_fn=Mock())
    state.enable_scene_speech(mock_provider)

    state.dispatch([{
        "speaker": "Mara",
        "text": "The gate is opening.",
        "kind": "speech",
        "voice_instruction": "A hushed warning, growing urgent.",
    }])
    state._executor.shutdown(wait=True)

    request = mock_provider.synthesize.call_args.args[0]
    assert request.voice == "voice_alpha"
    assert request.voice_instruction == "A hushed warning, growing urgent."


def test_dispatch_preserves_dialogue_order_when_lines_complete_out_of_order() -> None:
    import time

    mock_provider = MagicMock(spec=SpeechProvider)
    mock_provider.select_voice.return_value = "voice_alpha"

    def out_of_order_synthesize(req):
        if req.text == "First line":
            time.sleep(0.08)
        elif req.text == "Second line":
            time.sleep(0.01)
        return SpeechSynthesisResult(
            audio_bytes=f"audio_{req.text}".encode(),
            mime_type="audio/mpeg",
            provider="mock",
            model="mock",
        )

    mock_provider.synthesize.side_effect = out_of_order_synthesize

    published = []
    state = StoryState(publish_audio_fn=published.append)
    state.enable_scene_speech(mock_provider)

    state.dispatch([
        {"speaker": "Alice", "text": "First line", "kind": "speech"},
        {"speaker": "Bob", "text": "Second line", "kind": "speech"},
    ])
    state._executor.shutdown(wait=True)

    assert len(published) == 2
    assert [p["speaker"] for p in published] == ["Alice", "Bob"]


def test_dispatch_handles_individual_line_synthesis_failure_gracefully() -> None:
    mock_provider = MagicMock(spec=SpeechProvider)
    mock_provider.select_voice.return_value = "voice_alpha"

    def fail_one_line(req):
        if req.text == "Failing line":
            raise SpeechProviderError("Provider unavailable")
        return SpeechSynthesisResult(
            audio_bytes=b"ok_audio",
            mime_type="audio/mpeg",
            provider="mock",
            model="mock",
        )

    mock_provider.synthesize.side_effect = fail_one_line

    published = []
    state = StoryState(publish_audio_fn=published.append)
    state.enable_scene_speech(mock_provider)

    state.dispatch([
        {"speaker": "Alice", "text": "Failing line", "kind": "speech"},
        {"speaker": "Bob", "text": "Succeeding line", "kind": "speech"},
    ])
    state._executor.shutdown(wait=True)

    assert len(published) == 1
    assert published[0]["speaker"] == "Bob"


def test_dispatch_cancel_aborts_multi_line_synthesis() -> None:
    mock_provider = MagicMock(spec=SpeechProvider)
    mock_provider.select_voice.return_value = "voice_alpha"

    synthesis_started = threading.Event()

    def cancelling_synthesize(req):
        synthesis_started.set()
        state.cancel()
        return SpeechSynthesisResult(
            audio_bytes=b"audio",
            mime_type="audio/mpeg",
            provider="mock",
            model="mock",
        )

    mock_provider.synthesize.side_effect = cancelling_synthesize

    published = []
    state = StoryState(publish_audio_fn=published.append)
    state.enable_scene_speech(mock_provider)

    state.dispatch([
        {"speaker": "Alice", "text": "Line 1", "kind": "speech"},
        {"speaker": "Bob", "text": "Line 2", "kind": "speech"},
    ])
    state._executor.shutdown(wait=True)

    assert len(published) == 0


def test_set_scene_parallelizes_text_beautification_with_speech_generation() -> None:
    mock_provider = MagicMock(spec=SpeechProvider)
    mock_provider.select_voice.return_value = "voice_alpha"

    speech_started = threading.Event()
    beautify_started = threading.Event()

    def concurrent_synthesize(req):
        speech_started.set()
        assert beautify_started.wait(timeout=2.0), "Beautification did not start"
        return SpeechSynthesisResult(
            audio_bytes=b"synth_audio",
            mime_type="audio/mpeg",
            provider="mock",
            model="mock",
        )

    mock_provider.synthesize.side_effect = concurrent_synthesize

    beautifier = Mock()

    def concurrent_beautify(narration, dialogue):
        beautify_started.set()
        assert speech_started.wait(timeout=2.0), "Speech synthesis was not dispatched concurrently with beautification"
        return {
            "narration_spans": [{"text": narration, "effect": "glow"}],
            "dialogue": [{**line, "spans": [{"text": line.get("text", ""), "effect": "vibrate"}]} for line in dialogue],
        }

    beautifier.beautify_scene.side_effect = concurrent_beautify

    published = []
    persist = Mock()
    notify = Mock()
    state = StoryState(persist=persist, notify_changed=notify, publish_audio_fn=published.append)
    state.text_beautifier = beautifier
    state.enable_scene_speech(mock_provider)

    state.set_scene("The hero steps forward.", [{"speaker": "Mara", "text": "Look ahead!", "kind": "speech"}])
    state._executor.shutdown(wait=True)

    assert state.narration == "The hero steps forward."
    assert state.narration_spans == [{"text": "The hero steps forward.", "effect": "glow"}]
    assert state.scene_dialogue == [
        {"speaker": "Mara", "text": "Look ahead!", "kind": "speech", "spans": [{"text": "Look ahead!", "effect": "vibrate"}]}
    ]
    assert persist.call_count >= 1
    notify.assert_called_once_with("latest")
    assert len(published) == 1
    assert published[0]["speaker"] == "Mara"
    assert published[0]["voice"] == "voice_alpha"
    assert published[0]["speech_generation"] == state.committed_scene_speech_generation


def test_set_scene_does_not_dispatch_speech_when_speech_disabled() -> None:
    beautifier = Mock()
    beautifier.beautify_scene.return_value = {
        "narration_spans": [],
        "dialogue": [{"speaker": "Mara", "text": "Hello", "spans": []}],
    }
    published = []
    state = StoryState(publish_audio_fn=published.append)
    state.text_beautifier = beautifier

    state.set_scene("The story starts.", [{"speaker": "Mara", "text": "Hello"}])

    assert state.narration == "The story starts."
    assert len(published) == 0
    assert state._active_speech_generation == 1
    assert state.committed_scene_speech_generation == 1


def test_dispatch_gathers_all_lines_before_publishing_all_at_once() -> None:
    mock_provider = MagicMock(spec=SpeechProvider)
    mock_provider.select_voice.return_value = "voice_alpha"

    line1_done = threading.Event()
    release_line2 = threading.Event()

    def staggered_synthesize(req):
        if req.text == "Line 1":
            line1_done.set()
        elif req.text == "Line 2":
            assert line1_done.wait(timeout=2.0)
            assert release_line2.wait(timeout=2.0)
        return SpeechSynthesisResult(
            audio_bytes=b"audio",
            mime_type="audio/mpeg",
            provider="mock",
            model="mock",
        )

    mock_provider.synthesize.side_effect = staggered_synthesize

    published = []
    state = StoryState(publish_audio_fn=published.append)
    state.enable_scene_speech(mock_provider)

    state.dispatch([
        {"speaker": "Alice", "text": "Line 1", "kind": "speech"},
        {"speaker": "Bob", "text": "Line 2", "kind": "speech"},
    ])

    assert line1_done.wait(timeout=2.0)
    # Line 1 is done synthesizing, but Line 2 is still in flight.
    # Lines must be gathered first: Line 1 must NOT be published yet!
    assert len(published) == 0

    release_line2.set()
    state._executor.shutdown(wait=True)

    assert len(published) == 2
    assert [p["speaker"] for p in published] == ["Alice", "Bob"]


def test_dispatch_cancellation_while_gathering_publishes_no_lines() -> None:
    mock_provider = MagicMock(spec=SpeechProvider)
    mock_provider.select_voice.return_value = "voice_alpha"

    line1_done = threading.Event()
    release_line2 = threading.Event()

    def staggered_synthesize(req):
        if req.text == "Line 1":
            line1_done.set()
        elif req.text == "Line 2":
            assert line1_done.wait(timeout=2.0)
            assert release_line2.wait(timeout=2.0)
        return SpeechSynthesisResult(
            audio_bytes=b"audio",
            mime_type="audio/mpeg",
            provider="mock",
            model="mock",
        )

    mock_provider.synthesize.side_effect = staggered_synthesize

    published = []
    state = StoryState(publish_audio_fn=published.append)
    state.enable_scene_speech(mock_provider)

    state.dispatch([
        {"speaker": "Alice", "text": "Line 1", "kind": "speech"},
        {"speaker": "Bob", "text": "Line 2", "kind": "speech"},
    ])

    assert line1_done.wait(timeout=2.0)
    assert len(published) == 0

    # Cancel while Line 2 is still in flight
    state.cancel()
    release_line2.set()
    state._executor.shutdown(wait=True)

    # Neither line should have been published
    assert len(published) == 0


def test_story_state_record_die_roll() -> None:
    notify = Mock()
    state = StoryState(notify_changed=notify)
    assert state.last_die_roll is None

    roll_data = {"notation": "1d20+3", "total": 17, "tier": "high"}
    state.record_die_roll(roll_data)
    assert state.last_die_roll == roll_data
    notify.assert_called_once_with("latest")


def test_dispatch_forwards_voice_tags_and_accent_augmentation() -> None:
    mock_provider = MagicMock(spec=SpeechProvider)
    mock_provider.select_voice.return_value = "voice_beta"
    mock_provider.synthesize.return_value = SpeechSynthesisResult(
        audio_bytes=b"audio",
        mime_type="audio/wav",
        provider="mock",
        model="mock",
    )
    state = StoryState(publish_audio_fn=Mock())
    state.set_character_voice_tags("Mara", ["gender=female", "accent=British"])
    state.enable_scene_speech(mock_provider, accent_augmentation=False)

    state.dispatch([{
        "speaker": "Mara",
        "text": "Quiet now.",
        "kind": "speech",
    }])
    state._executor.shutdown(wait=True)

    request = mock_provider.synthesize.call_args.args[0]
    assert request.voice_tags == ("gender=female", "accent=british")
    assert request.accent_augmentation is False
    assert request.gender_augmentation is True


def test_dispatch_forwards_gender_augmentation() -> None:
    mock_provider = MagicMock(spec=SpeechProvider)
    mock_provider.select_voice.return_value = "voice_beta"
    mock_provider.synthesize.return_value = SpeechSynthesisResult(
        audio_bytes=b"audio",
        mime_type="audio/wav",
        provider="mock",
        model="mock",
    )
    state = StoryState(publish_audio_fn=Mock())
    state.set_character_voice_tags("Mara", ["gender=female", "accent=British"])
    state.enable_scene_speech(mock_provider, gender_augmentation=False)

    state.dispatch([{
        "speaker": "Mara",
        "text": "Quiet now.",
        "kind": "speech",
    }])
    state._executor.shutdown(wait=True)

    request = mock_provider.synthesize.call_args.args[0]
    assert request.accent_augmentation is True
    assert request.gender_augmentation is False


def test_get_character_voice_tags_includes_gender_from_planning_state() -> None:
    state = StoryState()
    state.story_planning_state = {
        "characters": [
            {"name": "Mara", "gender": "female", "voice_tags": ["accent=British"]},
            {"name": "Arthur", "gender": "male"},
            {"name": "Rowan", "gender": "nonbinary", "voice_tags": ["nonbinary", "accent=Irish"]},
        ]
    }
    assert state.get_character_voice_tags("Mara") == ["female", "accent=british"]
    assert state.get_character_voice_tags("Arthur") == ["male"]
    assert state.get_character_voice_tags("Rowan") == ["nonbinary", "accent=irish"]


def test_enable_scene_sound_effects_validates_dependencies_and_duration() -> None:
    state = StoryState()
    sfx_provider = MagicMock(spec=SoundEffectsProvider)
    decision_provider = MagicMock(spec=DecisionProvider)

    with pytest.raises(ValueError, match="SoundEffectsProvider"):
        state.enable_scene_sound_effects(None, decision_provider)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="DecisionProvider"):
        state.enable_scene_sound_effects(sfx_provider, None)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="positive and finite"):
        state.enable_scene_sound_effects(sfx_provider, decision_provider, duration_seconds=0.0)
    with pytest.raises(ValueError, match="positive and finite"):
        state.enable_scene_sound_effects(sfx_provider, decision_provider, duration_seconds=float("nan"))

    state.enable_scene_sound_effects(sfx_provider, decision_provider, duration_seconds=2.5)
    assert state.scene_sound_effects_enabled is True


def test_scene_sound_effect_before_dialogue_runs_in_parallel_and_orders_narration_sfx_dialogue() -> None:
    published: list[dict[str, object]] = []
    used_cues: list[str] = []
    barrier = threading.Barrier(2, timeout=2.0)

    speech_provider = MagicMock(spec=SpeechProvider)
    speech_provider.select_voice.side_effect = ["narrator_v", "mara_v"]

    def fake_synthesize(request: object) -> SpeechSynthesisResult:
        if getattr(request, "voice", "") == "mara_v":
            barrier.wait()
        return SpeechSynthesisResult(
            audio_bytes=b"speech-" + str(getattr(request, "voice", "")).encode("ascii"),
            mime_type="audio/mpeg",
            provider="mock-tts",
            model="mock-tts",
        )

    speech_provider.synthesize.side_effect = fake_synthesize

    sfx_provider = MagicMock(spec=SoundEffectsProvider)

    def fake_sfx(request: SoundEffectsGenerationRequest) -> SoundEffectsGenerationResult:
        barrier.wait()
        return SoundEffectsGenerationResult(
            audio_bytes=b"sfx-boom",
            mime_type="audio/mpeg",
            provider="mock-sfx",
            model="mock-sfx",
        )

    sfx_provider.generate.side_effect = fake_sfx

    decision_provider = MagicMock(spec=DecisionProvider)
    decision_provider.decide.return_value = DecisionResult(
        provider="mock-decision",
        model="mock-decision",
        answers={
            "use_sound_effect": PredicateAnswer(name="use_sound_effect", probability=0.92),
            "sound_effect_placement": ChoiceAnswer(
                name="sound_effect_placement",
                choice="before_dialogue",
            ),
        },
    )

    state = StoryState(publish_audio_fn=published.append)
    state.on_sound_effect_used = used_cues.append
    state.enable_scene_speech(speech_provider, character_voicing=True, narration_voicing=True)
    state.enable_scene_sound_effects(sfx_provider, decision_provider, duration_seconds=2.0)

    state.set_scene(
        "The iron gate slams shut behind you.",
        [{"speaker": "Mara", "text": "We're trapped!", "kind": "speech"}],
        sound_effect="heavy iron gate slamming shut",
    )
    state._executor.shutdown(wait=True)

    assert [item["speaker"] for item in published] == ["Narrator", "Sound Effect", "Mara"]
    assert published[1]["kind"] == "sound_effect"
    assert published[1]["sound_effect"] == "heavy iron gate slamming shut"
    assert published[1]["speech_generation"] == published[0]["speech_generation"] == published[2]["speech_generation"]
    assert used_cues == ["heavy iron gate slamming shut"]


def test_scene_sound_effect_after_dialogue_orders_narration_dialogue_sfx() -> None:
    published: list[dict[str, object]] = []

    speech_provider = MagicMock(spec=SpeechProvider)
    speech_provider.select_voice.side_effect = ["narrator_v", "mara_v"]
    speech_provider.synthesize.return_value = SpeechSynthesisResult(
        audio_bytes=b"speech",
        mime_type="audio/mpeg",
        provider="mock-tts",
        model="mock-tts",
    )

    sfx_provider = MagicMock(spec=SoundEffectsProvider)
    sfx_provider.generate.return_value = SoundEffectsGenerationResult(
        audio_bytes=b"sfx-thunder",
        mime_type="audio/wav",
        provider="mock-sfx",
        model="mock-sfx",
    )

    decision_provider = MagicMock(spec=DecisionProvider)
    decision_provider.decide.return_value = DecisionResult(
        provider="mock-decision",
        model="mock-decision",
        answers={
            "use_sound_effect": PredicateAnswer(name="use_sound_effect", probability=0.85),
            "sound_effect_placement": ChoiceAnswer(
                name="sound_effect_placement",
                choice="after_dialogue",
            ),
        },
    )

    state = StoryState(publish_audio_fn=published.append)
    state.enable_scene_speech(speech_provider, character_voicing=True, narration_voicing=True)
    state.enable_scene_sound_effects(sfx_provider, decision_provider)

    state.set_scene(
        "Storm clouds gather over the spire.",
        [{"speaker": "Mara", "text": "Watch the sky.", "kind": "speech"}],
        sound_effect="distant thunder crack",
    )
    state._executor.shutdown(wait=True)

    assert [item["speaker"] for item in published] == ["Narrator", "Mara", "Sound Effect"]
    assert published[2]["mime_type"] == "audio/wav"


def test_scene_sound_effect_skipped_when_decision_provider_rejects() -> None:
    published: list[dict[str, object]] = []
    speech_provider = MagicMock(spec=SpeechProvider)
    speech_provider.select_voice.return_value = "mara_v"
    speech_provider.synthesize.return_value = SpeechSynthesisResult(
        audio_bytes=b"speech",
        mime_type="audio/mpeg",
        provider="mock-tts",
        model="mock-tts",
    )

    sfx_provider = MagicMock(spec=SoundEffectsProvider)
    decision_provider = MagicMock(spec=DecisionProvider)
    decision_provider.decide.return_value = DecisionResult(
        provider="mock-decision",
        model="mock-decision",
        answers={
            "use_sound_effect": PredicateAnswer(name="use_sound_effect", probability=0.2),
            "sound_effect_placement": ChoiceAnswer(
                name="sound_effect_placement",
                choice="before_dialogue",
            ),
        },
    )

    state = StoryState(publish_audio_fn=published.append)
    state.enable_scene_speech(speech_provider, character_voicing=True, narration_voicing=False)
    state.enable_scene_sound_effects(sfx_provider, decision_provider)

    state.set_scene(
        "She sets down the teacup.",
        [{"speaker": "Mara", "text": "Have a seat.", "kind": "speech"}],
        sound_effect="soft ceramic clink",
    )
    state._executor.shutdown(wait=True)

    sfx_provider.generate.assert_not_called()
    assert [item["speaker"] for item in published] == ["Mara"]


def test_scene_sound_effect_reuses_catalog_match_without_speech_enabled() -> None:
    published: list[dict[str, object]] = []
    sfx_provider = MagicMock(spec=SoundEffectsProvider)
    decision_provider = MagicMock(spec=DecisionProvider)
    decision_provider.decide.return_value = DecisionResult(
        provider="mock-decision",
        model="mock-decision",
        answers={
            "use_sound_effect": PredicateAnswer(name="use_sound_effect", probability=0.95),
        },
    )

    with tempfile.TemporaryDirectory() as tmpdir:
        clip_path = Path(tmpdir) / "thunder.mp3"
        clip_path.write_bytes(b"cached-thunder-bytes")
        catalog = MagicMock(spec=SoundEffectsCatalog)
        catalog.find_match.return_value = {
            "id": "clip-1",
            "filename": "thunder.mp3",
            "prompt": "thunder crack",
            "score": 0.95,
            "path": clip_path,
        }

        state = StoryState(publish_audio_fn=published.append)
        state.enable_scene_sound_effects(
            sfx_provider,
            decision_provider,
            sound_effects_catalog=catalog,
        )

        state.set_scene(
            "Lightning arcs across the sky.",
            [],
            sound_effect="thunder crack",
        )
        state._executor.shutdown(wait=True)

    sfx_provider.generate.assert_not_called()
    assert len(published) == 1
    assert published[0]["speaker"] == "Sound Effect"
    assert published[0]["kind"] == "sound_effect"
    assert str(published[0]["audio_url"]).startswith("data:audio/mpeg;base64,")
    # Without dialogue, only the use_sound_effect predicate question is asked.
    req: DecisionRequest = decision_provider.decide.call_args.args[0]
    assert [q.name for q in req.questions] == ["use_sound_effect"]




