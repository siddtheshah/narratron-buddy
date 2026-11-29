import json
import threading
from pathlib import Path
import time
from typing import Any
from unittest.mock import Mock, patch
from PIL import Image
import pytest

from components.canvas.visual_state import VisualState
from components.theater_manager import Theater, TheaterManager


@pytest.mark.parametrize("extension", ["webp", "png", "jpg", "jpeg"])
def test_display_reuses_original_image_without_creating_live_copies(tmp_path: Path, extension: str) -> None:
    theater = TheaterManager(tmp_path).theater("original")
    reference = theater.references_dir() / f"harbor.{extension}"
    reference.parent.mkdir(parents=True)
    Image.new("RGB", (32, 24), "blue").save(reference)
    visual = VisualState(theater)
    visual.cycle_length = 0
    callback = Mock()
    visual.on_show_image = callback
    original_bytes = reference.read_bytes()
    existing_files = set(theater.directory().rglob("*"))
    result = visual.update_visual(type="image", path=str(reference))
    assert result["status"] == "displayed"
    assert visual.shown_image_path == str(reference)
    callback.assert_called_once_with(str(reference), transition="crossfade", effect="gleam3")
    assert set(theater.directory().rglob("*")) == existing_files
    assert reference.read_bytes() == original_bytes


def test_image_alias_prefers_webp_but_explicit_upload_paths_still_work(tmp_path: Path) -> None:
    theater = TheaterManager(tmp_path).theater("formats")
    folder = theater.references_dir()
    folder.mkdir(parents=True)
    for extension in ("webp", "png", "jpg", "jpeg"):
        (folder / f"harbor.{extension}").write_bytes(b"image")
    visual = VisualState(theater)
    assert visual.resolve_image_path("harbor") == str(folder / "harbor.webp")
    for extension in ("png", "jpg", "jpeg", "webp"):
        path = folder / f"harbor.{extension}"
        assert visual.resolve_image_path(str(path)) == str(path)


def make_theater(theater_id: Any = "th_test", config: dict | None = None) -> Mock:
    theater = Mock(spec=Theater)
    theater.theater_id = str(theater_id)
    theater.get_url_for_path.side_effect = lambda p: p
    theater.config.return_value = config if config is not None else {}
    return theater


# ---------------------------------------------------------------------------
# 1. Initial State & Defaults
# ---------------------------------------------------------------------------

def test_visual_state_requires_theater() -> None:
    with pytest.raises(TypeError):
        VisualState()  # type: ignore[call-arg]


def test_nested_character_portraits_are_not_scene_image_aliases(tmp_path: Path) -> None:
    theater = Mock(spec=Theater)
    theater.theater_id = "stage"
    theater.references_dir.return_value = tmp_path / "references"
    theater.characters_dir.return_value = tmp_path / "references" / "characters"
    theater.image_artifacts_dir.return_value = tmp_path / "output" / "artifacts" / "images"
    portrait = theater.characters_dir() / "Arthur" / "1.png"
    portrait.parent.mkdir(parents=True)
    portrait.write_bytes(b"portrait")
    scene = theater.references_dir() / "harbor.png"
    scene.write_bytes(b"scene")
    state = VisualState(theater)

    for alias in (str(portrait), "references/characters/Arthur/1.png", "characters/Arthur/1.png", "1.png"):
        assert state.resolve_image_path(alias) is None
    assert state.resolve_image_path("harbor") == str(scene)


def test_orator_image_bypasses_display_cycle_once() -> None:
    state = VisualState(make_theater())
    state.current_cycle_visual = {"type": "image", "path": "current.png"}
    state.request_immediate_image()
    with patch.object(state, "has_active_visual", return_value=True), \
            patch.object(state, "_apply_visual"), patch.object(state, "_schedule_next_cycle_tick"):
        assert state._enqueue_or_display({"type": "image", "source": "create_image", "path": "forced.png"})["status"] == "displayed"
        assert state._enqueue_or_display({"type": "image", "source": "create_image", "path": "later.png"})["status"] == "queued"


def test_visual_state_starts_with_a_crossfade_presentation() -> None:
    theater = make_theater("th_main")
    state = VisualState(theater)
    assert state.theater == theater
    assert state.theater_id == "th_main"
    assert state.shown_image_path is None
    assert (state.shown_image_transition, state.shown_image_effect) == ("crossfade", "gleam3")
    assert state.current_image_basename is None
    assert state.shown_image_time == 0.0
    assert state.shown_image_prompt == ""
    assert state.shown_images_history == []
    assert state.shown_animation_frames == []
    assert state.shown_layered_animation is None
    assert state.shown_video_animation is None
    assert state.image_revision == 0
    assert state.pinned is False


def test_pinned_visual_blocks_updates_and_discards_queued_replacement() -> None:
    notify_changed = Mock()
    state = VisualState(make_theater(), notify_changed_fn=notify_changed)
    state.current_cycle_visual = {"type": "image", "path": "current.png"}
    state.next_cycle_image = {"type": "image", "path": "queued.png"}

    assert state.set_pinned(True) is True
    assert state.next_cycle_image is None
    assert state.update_image("replacement.png")["status"] == "blocked"
    assert state.current_cycle_visual["path"] == "current.png"
    assert state.payload()["pinned"] is True
    assert state.serialize()["pinned"] is True
    notify_changed.assert_called_once_with("latest")

    restored = VisualState(make_theater())
    restored.load(state.serialize())
    assert restored.pinned is True
    assert restored.set_pinned(False) is True
    assert restored.update_image("replacement.png")["status"] == "displayed"


def test_visual_state_resolves_registered_image_aliases(tmp_path: Path) -> None:
    image_path = tmp_path / "hero portrait.png"
    image_path.write_bytes(b"image")
    state = VisualState(make_theater())

    state.register_image(str(image_path), "hero")

    assert state.resolve_image_path("hero") == str(image_path)
    assert state.resolve_image_path("hero_portrait") == str(image_path)


# ---------------------------------------------------------------------------
# 2. show_image Transitions, Revision & History
# ---------------------------------------------------------------------------

def test_show_image_sets_attributes_and_increments_revision() -> None:
    state = VisualState(make_theater())
    before = time.time()
    changed = state.show_image(
        "scenes/mountain.png",
        transition="fade",
        effect="zoom",
        prompt="Snowy mountain peaks",
    )
    after = time.time()

    assert changed is True
    assert state.shown_image_path == "scenes/mountain.png"
    assert state.shown_image_transition == "fade"
    assert state.shown_image_effect == "zoom"
    assert state.shown_image_prompt == "Snowy mountain peaks"
    assert before <= state.shown_image_time <= after
    assert state.image_revision == 1
    assert len(state.shown_images_history) == 1

    entry = state.shown_images_history[0]
    assert isinstance(entry, dict)
    assert entry["path"] == "scenes/mountain.png"
    assert entry["url"] == "scenes/mountain.png"
    assert entry["prompt"] == "Snowy mountain peaks"
    assert entry["transition"] == "fade"
    assert entry["effect"] == "zoom"
    assert entry["time"] == state.shown_image_time


def test_show_image_uses_url_for_path_callback() -> None:
    state = VisualState(make_theater())
    state.show_image(
        "images/hero.png",
        url_for_path=lambda path: f"https://cdn.example.com/{path}",
    )
    entry = state.shown_images_history[0]
    assert isinstance(entry, dict)
    assert entry["path"] == "images/hero.png"
    assert entry["url"] == "https://cdn.example.com/images/hero.png"


def test_show_image_falls_back_to_defaults_on_falsy_transition_or_effect() -> None:
    state = VisualState(make_theater())
    state.show_image("bg.png", transition="", effect="")
    assert state.shown_image_transition == "crossfade"
    assert state.shown_image_effect == "gleam3"


def test_show_image_stores_transition_and_effect() -> None:
    state = VisualState(make_theater())

    for index, (transition, effect) in enumerate(
        (("crossfade", "gleam3"), ("fade", "sparkle"), ("none", "none"))
    ):
        state.show_image(f"shown-{index}.jpg", transition=transition, effect=effect)
        assert state.shown_image_transition == transition
        assert state.shown_image_effect == effect

    state.show_image("shown2.jpg", transition=None, effect=None)
    assert state.shown_image_transition == "crossfade"
    assert state.shown_image_effect == "gleam3"


def test_payload_contains_transition_and_effect() -> None:
    theater = make_theater()
    state = VisualState(theater)

    for index, (transition, effect) in enumerate(
        (("crossfade", "gleam3"), ("fade", "sparkle"), ("none", "none"))
    ):
        state.show_image(f"shown-{index}.jpg", transition=transition, effect=effect)
        payload = state.payload()
        assert payload["transition"] == transition
        assert payload["effect"] == effect


def test_show_image_identical_call_returns_false_and_preserves_revision_and_time() -> None:
    state = VisualState(make_theater())
    changed1 = state.show_image("img1.png", transition="fade", effect="zoom")
    assert changed1 is True
    first_time = state.shown_image_time
    assert state.image_revision == 1

    changed2 = state.show_image("img1.png", transition="fade", effect="zoom")
    assert changed2 is False
    assert state.shown_image_time == first_time
    assert state.image_revision == 1


def test_show_image_updating_prompt_on_same_image_updates_history_in_place() -> None:
    state = VisualState(make_theater())
    state.show_image("scene.png", prompt="First draft prompt")
    assert len(state.shown_images_history) == 1
    assert state.shown_images_history[0]["prompt"] == "First draft prompt"

    changed = state.show_image("scene.png", prompt="Updated prompt")
    assert changed is False
    assert len(state.shown_images_history) == 1
    assert state.shown_images_history[0]["prompt"] == "Updated prompt"
    assert state.shown_image_prompt == "Updated prompt"


def test_show_image_changing_transition_or_effect_triggers_change() -> None:
    state = VisualState(make_theater())
    state.show_image("scene.png", transition="crossfade", effect="gleam3")
    assert state.image_revision == 1

    changed_effect = state.show_image("scene.png", transition="crossfade", effect="zoom")
    assert changed_effect is True
    assert state.image_revision == 2
    assert state.shown_image_effect == "zoom"
    assert state.shown_image_transition == "none"

    changed_transition = state.show_image("scene2.png", transition="cut", effect="zoom")
    assert changed_transition is True
    assert state.image_revision == 3
    assert state.shown_image_transition == "cut"


def test_show_image_same_image_with_effect_applied_does_not_apply_transition() -> None:
    theater = make_theater()
    state = VisualState(theater)

    # First presentation with default crossfade
    state.show_image("scenes/forest.png", effect="gleam3")
    assert state.shown_image_transition == "crossfade"
    assert state.shown_image_effect == "gleam3"

    # Presenting the same image with a new effect should NOT apply the transition
    changed = state.show_image("scenes/forest.png", effect="haze")
    assert changed is True
    assert state.shown_image_transition == "none"
    assert state.shown_image_effect == "haze"
    assert state.shown_images_history[-1]["transition"] == "none"
    assert state.shown_images_history[-1]["effect"] == "haze"

    payload = state.payload()
    assert payload["transition"] == "none"
    assert payload["effect"] == "haze"


def test_show_image_same_image_with_explicit_transition_suppresses_it_when_effect_applied() -> None:
    theater = make_theater()
    state = VisualState(theater)

    state.show_image("hero.png", transition="fade", effect="gleam3")
    assert state.shown_image_transition == "fade"

    # Even if transition="crossfade" or "fade" is passed, effect applied on same image forces transition to "none"
    state.show_image("hero.png", transition="crossfade", effect="sparkle")
    assert state.shown_image_transition == "none"
    assert state.shown_image_effect == "sparkle"


def test_show_image_different_image_applies_transition() -> None:
    theater = make_theater()
    state = VisualState(theater)

    state.show_image("scenes/forest.png", effect="gleam3")
    assert state.shown_image_transition == "crossfade"

    # Different image with effect should still use the transition
    state.show_image("scenes/castle.png", transition="fade", effect="zoom")
    assert state.shown_image_transition == "fade"
    assert state.shown_image_effect == "zoom"


def test_show_image_same_image_repeated_call_preserves_transition_none_and_returns_false() -> None:
    theater = make_theater()
    state = VisualState(theater)

    state.show_image("scene.png", effect="gleam3")
    assert len(state.shown_images_history) == 1

    state.show_image("scene.png", effect="zoom")
    assert state.shown_image_transition == "none"
    assert state.image_revision == 2
    assert len(state.shown_images_history) == 2

    # Repeating same call should remain unchanged, not reset transition to crossfade, and not add a history entry
    changed = state.show_image("scene.png", effect="zoom")
    assert changed is False
    assert state.shown_image_transition == "none"
    assert state.image_revision == 2
    assert len(state.shown_images_history) == 2


def test_show_image_no_effect_change_does_not_make_new_history_entry() -> None:
    theater = make_theater()
    state = VisualState(theater)

    # Initial image presentation
    state.show_image("scene.png", effect="gleam3", prompt="Initial prompt")
    assert len(state.shown_images_history) == 1
    assert state.shown_images_history[0]["prompt"] == "Initial prompt"

    # Same image, no change in effect -> should NOT make a new entry in image history
    state.show_image("scene.png", effect="gleam3", prompt="Updated prompt")
    assert len(state.shown_images_history) == 1
    assert state.shown_images_history[0]["prompt"] == "Updated prompt"

    # Same image, WITH change in effect -> DOES make a new entry in image history
    state.show_image("scene.png", effect="haze", prompt="Hazy scene")
    assert len(state.shown_images_history) == 2
    assert state.shown_images_history[0]["effect"] == "gleam3"
    assert state.shown_images_history[1]["effect"] == "haze"
    assert state.shown_images_history[1]["prompt"] == "Hazy scene"

    # Same image, same effect again -> should NOT make a new entry
    state.show_image("scene.png", effect="haze", prompt="Still hazy")
    assert len(state.shown_images_history) == 2
    assert state.shown_images_history[1]["prompt"] == "Still hazy"


def test_show_image_clears_active_animations_by_default() -> None:
    state = VisualState(make_theater())
    state.show_triframe(["f1.png", "f2.png", "f3.png"], prompt="Animating frames")
    assert len(state.shown_animation_frames) == 3

    state.show_image("static.png")
    assert state.shown_animation_frames == []
    assert state.shown_layered_animation is None
    assert state.shown_video_animation is None


def test_show_image_preserves_animation_when_clear_animation_is_false() -> None:
    state = VisualState(make_theater())
    custom_anim = {"type": "particle", "density": 50}
    state.show_image("space.png", clear_animation=False, animation=custom_anim)

    assert len(state.shown_images_history) == 1
    assert state.shown_images_history[0]["animation"] == custom_anim


def test_show_image_history_is_capped_at_100_entries() -> None:
    state = VisualState(make_theater())
    for i in range(105):
        state.show_image(f"img_{i}.png")

    assert len(state.shown_images_history) == 100
    assert state.shown_images_history[0]["path"] == "img_5.png"
    assert state.shown_images_history[-1]["path"] == "img_104.png"


def test_show_image_empty_path_does_not_append_to_history() -> None:
    state = VisualState(make_theater())
    state.show_image("")
    assert state.shown_images_history == []


# ---------------------------------------------------------------------------
# 3. show_triframe
# ---------------------------------------------------------------------------

def test_show_triframe_success() -> None:
    state = VisualState(make_theater())
    frames = ["f1.png", "f2.png", "f3.png"]
    changed = state.show_triframe(frames, prompt="Walking loop")

    assert changed is True
    assert state.shown_animation_frames == frames
    assert state.shown_layered_animation is None
    assert state.shown_video_animation is None
    assert state.shown_image_path == "f1.png"
    assert state.shown_image_transition == "crossfade"
    assert state.shown_image_effect == "none"
    assert state.shown_image_prompt == "Walking loop"

    entry = state.shown_images_history[-1]
    assert entry["animation"] == {
        "type": "triframe",
        "frames": frames,
        "frame_paths": frames,
        "frame_duration_ms": 1400,
        "crossfade_duration_ms": 500,
        "scene_prompt": "Walking loop",
    }


def test_show_triframe_with_url_for_path() -> None:
    state = VisualState(make_theater())
    frames = ["a.png", "b.png", "c.png"]
    state.show_triframe(frames, url_for_path=lambda p: f"/static/{p}")

    entry = state.shown_images_history[-1]
    anim = entry["animation"]
    assert anim["frames"] == ["/static/a.png", "/static/b.png", "/static/c.png"]
    assert anim["frame_paths"] == frames


@pytest.mark.parametrize(
    "invalid_frames",
    [
        [],
        ["f1.png", "f2.png"],
        ["f1.png", "f2.png", "f3.png", "f4.png"],
        ["f1.png", "", "f3.png"],
        ["", "f2.png", "f3.png"],
    ],
)
def test_show_triframe_requires_exactly_three_valid_paths(invalid_frames: list[str]) -> None:
    state = VisualState(make_theater())
    with pytest.raises(ValueError, match="A tri-frame animation requires exactly three image paths."):
        state.show_triframe(invalid_frames)


def test_show_triframe_repeated_call_creates_only_one_history_entry() -> None:
    state = VisualState(make_theater())
    frames = ["f1.png", "f2.png", "f3.png"]

    changed1 = state.show_triframe(frames, prompt="Walking loop")
    assert changed1 is True
    assert len(state.shown_images_history) == 1

    changed2 = state.show_triframe(frames, prompt="Walking loop")
    assert changed2 is False
    assert len(state.shown_images_history) == 1


# ---------------------------------------------------------------------------
# 4. show_layered_animation
# ---------------------------------------------------------------------------

def test_show_layered_animation_success() -> None:
    state = VisualState(make_theater())
    manifest = {
        "id": "anim_layer_1",
        "scene_prompt": "A deep dungeon",
        "base_image": "dungeon_bg.png",
        "layers": [
            {"path": "layers/bg.png", "name": "background", "description": "stone walls", "effect": "pan", "order": 0},
            {"path": "layers/fog.png", "name": "fog", "description": "creeping mist", "effect": "float", "order": 1},
        ],
    }

    changed = state.show_layered_animation(manifest)
    assert changed is True
    assert state.shown_animation_frames == []
    assert state.shown_video_animation is None
    assert state.shown_image_path == "dungeon_bg.png"
    assert state.shown_image_transition == "crossfade"
    assert state.shown_image_effect == "none"

    assert state.shown_layered_animation is not None
    assert state.shown_layered_animation["id"] == "anim_layer_1"
    assert state.shown_layered_animation["scene_prompt"] == "A deep dungeon"
    assert len(state.shown_layered_animation["layers"]) == 2
    assert state.shown_layered_animation["layers"][0] == {
        "name": "background",
        "description": "stone walls",
        "effect": "pan",
        "order": 0,
        "url": "layers/bg.png",
    }


def test_show_layered_animation_fallbacks_and_defaults() -> None:
    state = VisualState(make_theater())
    manifest = {
        "prompt": "Prompt fallback",
        "layers": [
            {"path": "first_layer.png"},
            {"path": "second_layer.png"},
        ],
    }

    state.show_layered_animation(manifest)
    assert state.shown_image_path == "first_layer.png"
    assert state.shown_layered_animation is not None
    assert state.shown_layered_animation["scene_prompt"] == "Prompt fallback"
    assert state.shown_layered_animation["layers"][0]["name"] == "layer_1"
    assert state.shown_layered_animation["layers"][0]["effect"] == "none"
    assert state.shown_layered_animation["layers"][0]["order"] == 0
    assert state.shown_layered_animation["layers"][1]["name"] == "layer_2"
    assert state.shown_layered_animation["layers"][1]["order"] == 1


def test_show_layered_animation_with_url_for_path() -> None:
    state = VisualState(make_theater())
    manifest = {
        "base_image": "base.png",
        "layers": [
            {"path": "l1.png"},
            {"path": "l2.png"},
        ],
    }
    state.show_layered_animation(manifest, url_for_path=lambda p: f"/assets/{p}")
    assert state.shown_layered_animation is not None
    assert state.shown_layered_animation["layers"][0]["url"] == "/assets/l1.png"
    assert state.shown_layered_animation["layers"][1]["url"] == "/assets/l2.png"


@pytest.mark.parametrize(
    "invalid_manifest",
    [
        {},
        {"layers": "not-a-list"},
        {"layers": []},
        {"layers": [{"path": "only_one.png"}]},
    ],
)
def test_show_layered_animation_requires_at_least_two_layers(invalid_manifest: dict) -> None:
    state = VisualState(make_theater())
    with pytest.raises(ValueError, match="A layered animation requires at least two layers."):
        state.show_layered_animation(invalid_manifest)


def test_show_layered_animation_requires_base_image() -> None:
    state = VisualState(make_theater())
    manifest = {
        "layers": [
            {"no_path": "x"},
            {"path": "l2.png"},
        ]
    }
    with pytest.raises(ValueError, match="A layered animation requires a base image path."):
        state.show_layered_animation(manifest)


def test_show_layered_animation_repeated_call_creates_only_one_history_entry() -> None:
    state = VisualState(make_theater())
    manifest = {
        "id": "anim_layer_1",
        "scene_prompt": "A deep dungeon",
        "base_image": "dungeon_bg.png",
        "layers": [
            {"path": "layers/bg.png", "name": "background", "effect": "pan", "order": 0},
            {"path": "layers/fog.png", "name": "fog", "effect": "float", "order": 1},
        ],
    }

    changed1 = state.show_layered_animation(manifest)
    assert changed1 is True
    assert len(state.shown_images_history) == 1

    changed2 = state.show_layered_animation(manifest)
    assert changed2 is False
    assert len(state.shown_images_history) == 1


# ---------------------------------------------------------------------------
# 5. show_video_animation
# ---------------------------------------------------------------------------

def test_show_video_animation_success() -> None:
    state = VisualState(make_theater())
    manifest = {
        "id": "vid_cutscene",
        "video_path": "cutscene.mp4",
        "poster_image": "cutscene_poster.png",
        "scene_prompt": "Dragon taking flight",
        "video_duration_seconds": 6.5,
        "loop": False,
        "muted": False,
    }

    changed = state.show_video_animation(manifest)
    assert changed is True
    assert state.shown_animation_frames == []
    assert state.shown_layered_animation is None
    assert state.shown_image_path == "cutscene_poster.png"
    assert state.shown_image_transition == "crossfade"
    assert state.shown_image_effect == "none"

    assert state.shown_video_animation is not None
    assert state.shown_video_animation["id"] == "vid_cutscene"
    assert state.shown_video_animation["video_url"] == "cutscene.mp4"
    assert state.shown_video_animation["local_video_url"] == "cutscene.mp4"
    assert state.shown_video_animation["fallback_url"] == "cutscene.mp4"
    assert state.shown_video_animation["poster_url"] == "cutscene_poster.png"
    assert state.shown_video_animation["video_duration_seconds"] == 6.5
    assert state.shown_video_animation["loop"] is False
    assert state.shown_video_animation["muted"] is False


def test_show_video_animation_display_target_and_duration_fallbacks() -> None:
    state = VisualState(make_theater())
    # Without poster, display target falls back to video_path
    manifest1 = {"video_path": "scene.mp4", "duration_seconds": 12}
    state.show_video_animation(manifest1)
    assert state.shown_image_path == "scene.mp4"
    assert state.shown_video_animation["video_duration_seconds"] == 12

    # Without video_path, falls back to path and duration
    manifest2 = {"path": "direct.mp4", "duration": 8}
    state.show_video_animation(manifest2)
    assert state.shown_image_path == "direct.mp4"
    assert state.shown_video_animation["video_duration_seconds"] == 8

    # Default duration is 5, default loop/muted are True
    manifest3 = {"video_url": "https://example.com/stream.mp4"}
    state.show_video_animation(manifest3)
    assert state.shown_image_path == "https://example.com/stream.mp4"
    assert state.shown_video_animation["video_duration_seconds"] == 5
    assert state.shown_video_animation["loop"] is True
    assert state.shown_video_animation["muted"] is True


def test_show_video_animation_with_url_for_path() -> None:
    state = VisualState(make_theater())
    manifest = {
        "video_path": "clip.mp4",
        "poster_image": "poster.png",
    }
    state.show_video_animation(manifest, url_for_path=lambda p: f"/media/{p}")
    assert state.shown_video_animation["video_url"] == "/media/clip.mp4"
    assert state.shown_video_animation["local_video_url"] == "/media/clip.mp4"
    assert state.shown_video_animation["poster_url"] == "/media/poster.png"


def test_show_video_animation_requires_video_path_or_url() -> None:
    state = VisualState(make_theater())
    with pytest.raises(ValueError, match="A video animation requires a video URL or valid video path."):
        state.show_video_animation({})


def test_show_video_animation_repeated_call_creates_only_one_history_entry() -> None:
    state = VisualState(make_theater())
    manifest = {
        "id": "vid_cutscene",
        "video_path": "cutscene.mp4",
        "poster_image": "cutscene_poster.png",
        "scene_prompt": "Dragon taking flight",
    }

    changed1 = state.show_video_animation(manifest)
    assert changed1 is True
    assert len(state.shown_images_history) == 1

    changed2 = state.show_video_animation(manifest)
    assert changed2 is False
    assert len(state.shown_images_history) == 1


# ---------------------------------------------------------------------------
# 6. serialize and load
# ---------------------------------------------------------------------------

def test_serialize_returns_all_expected_keys() -> None:
    state = VisualState(make_theater())
    state.current_image_basename = "base.png"
    state.show_image("current.png", transition="fade", effect="zoom", prompt="Prompt")

    data = state.serialize()
    expected_keys = {
        "current_image_basename",
        "shown_image_path",
        "shown_image_prompt",
        "shown_images_history",
        "shown_image_transition",
        "shown_image_effect",
        "shown_animation_frames",
        "shown_layered_animation",
        "shown_video_animation",
        "pinned",
        "orator_cursor",
    }
    assert set(data.keys()) == expected_keys
    assert data["current_image_basename"] == "base.png"
    assert data["shown_image_path"] == "current.png"
    assert data["shown_image_transition"] == "fade"
    assert data["shown_image_effect"] == "zoom"
    assert data["shown_image_prompt"] == "Prompt"
    assert data["orator_cursor"] == 0
    assert len(data["shown_images_history"]) == 1


def test_load_restores_complete_state() -> None:
    data = {
        "current_image_basename": "cover.png",
        "shown_image_path": "library.png",
        "shown_image_prompt": "Ancient library",
        "shown_image_transition": "cut",
        "shown_image_effect": "zoom",
        "shown_images_history": [{"path": "library.png", "prompt": "Ancient library"}],
        "shown_animation_frames": ["frame1.png", "frame2.png", "frame3.png"],
        "shown_layered_animation": {"id": "layer_1", "layers": []},
        "shown_video_animation": {"id": "vid_1", "video_url": "clip.mp4"},
    }

    state = VisualState(make_theater())
    state.load(data)

    assert state.current_image_basename == "cover.png"
    assert state.shown_image_path == "library.png"
    assert state.shown_image_prompt == "Ancient library"
    assert state.shown_image_transition == "cut"
    assert state.shown_image_effect == "zoom"
    assert state.shown_images_history[0]["path"] == "library.png"
    assert state.shown_images_history[0]["prompt"] == "Ancient library"
    assert state.shown_images_history[0]["page_id"]
    assert state.shown_animation_frames == ["frame1.png", "frame2.png", "frame3.png"]
    assert state.shown_layered_animation == {"id": "layer_1", "layers": []}
    assert state.shown_video_animation == {"id": "vid_1", "video_url": "clip.mp4"}


def test_load_handles_malformed_and_partial_data_gracefully() -> None:
    state = VisualState(make_theater())
    # Populate initial non-default values
    state.current_image_basename = "kept.png"
    state.shown_image_path = "kept_path.png"

    # Load with non-string and non-list / non-dict values
    malformed = {
        "current_image_basename": 12345,
        "shown_image_path": None,
        "shown_images_history": "invalid_history",
        "shown_animation_frames": [1, "valid_frame.png", None],
        "shown_layered_animation": "not_a_dict",
        "shown_video_animation": ["not", "a", "dict"],
    }
    state.load(malformed)

    # Non-strings did not overwrite existing values
    assert state.current_image_basename == "kept.png"
    assert state.shown_image_path == "kept_path.png"
    # Malformed collections became safe defaults
    assert state.shown_images_history == []
    assert state.shown_animation_frames == ["valid_frame.png"]
    assert state.shown_layered_animation is None
    assert state.shown_video_animation is None


def test_serialize_and_load_roundtrip() -> None:
    original = VisualState(make_theater())
    original.current_image_basename = "forest.png"
    original.show_triframe(["a.png", "b.png", "c.png"], prompt="Triframe test")

    serialized = original.serialize()
    restored = VisualState(make_theater())
    restored.load(serialized)

    assert restored.serialize() == serialized


# ---------------------------------------------------------------------------
# 7. payload Generation
# ---------------------------------------------------------------------------


def test_preview_matches_canvas_image_with_fallback_and_explicit_scene(tmp_path: Path) -> None:
    theater = TheaterManager(tmp_path).theater("preview")
    state = VisualState(theater)
    assert state.preview_image_url() is None
    reference = theater.references_dir() / "harbor.webp"
    reference.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", (32, 24), "blue").save(reference)
    assert state.preview_image_url() == state.payload()["latest"]
    assert state.preview_image_url() == theater.get_url_for_path(str(reference))
    state.shown_image_path = "https://example.test/storm.webp"
    assert state.preview_image_url() == "https://example.test/storm.webp"

def test_payload_empty_state() -> None:
    theater = Mock(spec=Theater)
    theater.theater_id = "th_1"
    theater.get_url_for_path.side_effect = lambda p: p
    state = VisualState(theater)
    p = state.payload()

    assert p["latest"] is None
    assert p["time"] == 0.0
    assert p["prompt"] == ""
    assert p["transition"] == "crossfade"
    assert p["effect"] == "gleam3"
    assert p["history"] == []
    assert "animation" not in p
    theater.get_url_for_path.assert_not_called()


def test_payload_resolves_local_path_via_theater() -> None:
    theater = Mock(spec=Theater)
    theater.theater_id = "1"
    theater.get_url_for_path.return_value = "/theaters/1/images/hero.png"
    state = VisualState(theater)
    theater.get_url_for_path.return_value = "/theaters/1/images/hero.png"

    state.show_image("local/hero.png", prompt="Hero")
    p = state.payload()

    assert p["latest"] == "/theaters/1/images/hero.png"
    theater.get_url_for_path.assert_called_once_with("local/hero.png")


@pytest.mark.parametrize(
    "url_path",
    [
        "http://example.com/image.png",
        "https://cdn.example.com/image.png",
        "/theaters/th_123/image.png",
    ],
)
def test_payload_bypasses_theater_lookup_for_external_or_theater_urls(url_path: str) -> None:
    theater = Mock(spec=Theater)
    state = VisualState(theater)
    state.show_image(url_path)

    p = state.payload()
    assert p["latest"] == url_path
    theater.get_url_for_path.assert_not_called()


def test_payload_includes_triframe_animation() -> None:
    theater = Mock(spec=Theater)
    theater.theater_id = "th_tri"
    theater.get_url_for_path.side_effect = lambda p: f"/url/{p}"
    state = VisualState(theater)
    theater.get_url_for_path.side_effect = lambda p: f"/url/{p}"

    frames = ["f1.png", "https://remote.com/f2.png", "/theaters/f3.png"]
    state.show_triframe(frames, prompt="Three frames")
    p = state.payload()

    anim = p["animation"]
    assert anim["type"] == "triframe"
    assert anim["frame_paths"] == frames
    assert anim["frames"] == ["/url/f1.png", "https://remote.com/f2.png", "/theaters/f3.png"]
    assert anim["frame_duration_ms"] == 1400
    assert anim["crossfade_duration_ms"] == 500
    assert anim["scene_prompt"] == "Three frames"


def test_payload_includes_layered_animation() -> None:
    theater = Mock(spec=Theater)
    theater.theater_id = "th_layer"
    theater.get_url_for_path.side_effect = lambda p: p
    state = VisualState(theater)
    state.show_layered_animation({
        "id": "layered_scene",
        "scene_prompt": "Layered Forest",
        "layers": [{"path": "l1.png"}, {"path": "l2.png"}],
    })
    p = state.payload()
    assert p["animation"]["type"] == "layered"
    assert p["animation"]["id"] == "layered_scene"


def test_payload_includes_video_animation() -> None:
    theater = Mock(spec=Theater)
    theater.theater_id = "th_video"
    theater.get_url_for_path.side_effect = lambda p: p
    state = VisualState(theater)
    state.show_video_animation({
        "id": "video_scene",
        "video_path": "clip.mp4",
        "video_duration_seconds": 10,
    })
    p = state.payload()
    assert p["animation"]["type"] == "video"
    assert p["animation"]["id"] == "video_scene"
    assert p["animation"]["video_duration_seconds"] == 10


# ---------------------------------------------------------------------------
# 8. Static Reference & Generation Checks
# ---------------------------------------------------------------------------

def test_has_generated_image(tmp_path: Path) -> None:
    theater = Mock()

    # Directory does not exist
    theater.image_artifacts_dir.return_value = tmp_path / "non_existent"
    assert VisualState._has_generated_image(theater) is False

    # Directory exists but only non-image files
    image_dir = tmp_path / "images"
    image_dir.mkdir()
    (image_dir / "notes.txt").write_text("hello", encoding="utf-8")
    theater.image_artifacts_dir.return_value = image_dir
    assert VisualState._has_generated_image(theater) is False

    # Directory contains an image file in a subdirectory
    nested = image_dir / "generated"
    nested.mkdir()
    (nested / "render.PNG").write_text("fake_png", encoding="utf-8")
    assert VisualState._has_generated_image(theater) is True


def test_find_starting_reference(tmp_path: Path) -> None:
    theater = Mock()

    # Directory does not exist
    theater.references_dir.return_value = tmp_path / "non_existent"
    assert VisualState._find_starting_reference(theater, "cover") is None

    # Directory populated
    ref_dir = tmp_path / "references"
    ref_dir.mkdir()
    cover_file = ref_dir / "Cover_Image.png"
    cover_file.write_text("data", encoding="utf-8")
    guard_file = ref_dir / "royal_guard_v2.webp"
    guard_file.write_text("data", encoding="utf-8")
    (ref_dir / "readme.txt").write_text("readme", encoding="utf-8")

    theater.references_dir.return_value = ref_dir

    # A case-insensitive filesystem can resolve the filename using the caller's spelling.
    match = VisualState._find_starting_reference(theater, "cover_image.png")
    assert match is not None
    assert match.samefile(cover_file)
    # Stem match (case-insensitive)
    assert VisualState._find_starting_reference(theater, "cover_image") == cover_file
    # Normalized stem match (spaces/punctuation to underscores)
    assert VisualState._find_starting_reference(theater, "royal guard v2") == guard_file
    # Non-image file match rejected
    assert VisualState._find_starting_reference(theater, "readme") is None
    # No match
    assert VisualState._find_starting_reference(theater, "missing_char") is None


# ---------------------------------------------------------------------------
# 9. initialize_starting_image
# ---------------------------------------------------------------------------

def test_initialize_starting_image_skips_when_image_already_shown() -> None:
    theater = make_theater()
    state = VisualState(theater)
    state.shown_image_path = "already_set.png"

    state.initialize_starting_image()
    theater.references_dir.assert_not_called()


def test_initialize_starting_image_skips_when_generated_image_exists(tmp_path: Path) -> None:
    theater = Mock(spec=Theater)
    theater.theater_id = "th_1"
    theater.config.return_value = {}
    img_dir = tmp_path / "artifacts"
    img_dir.mkdir()
    (img_dir / "gen.jpg").write_text("fake_jpg", encoding="utf-8")
    theater.image_artifacts_dir.return_value = img_dir

    state = VisualState(theater)
    state.initialize_starting_image()
    assert state.shown_image_path is None


def test_initialize_starting_image_skips_when_config_empty_or_whitespace() -> None:
    theater = Mock(spec=Theater)
    theater.theater_id = "th_1"
    theater.config.return_value = {}
    theater.image_artifacts_dir.return_value = Path("/nonexistent")
    state = VisualState(theater)

    # Empty config dictionary
    state.initialize_starting_image()
    assert state.shown_image_path is None

    # Config has whitespace starting_image
    theater.config.return_value = {"starting_image": "   "}
    state.initialize_starting_image()
    assert state.shown_image_path is None


def test_initialize_starting_image_success(tmp_path: Path) -> None:
    theater = Mock(spec=Theater)
    theater.theater_id = "th_1"
    theater.config.return_value = {"starting_image": "prologue"}
    theater.image_artifacts_dir.return_value = tmp_path / "artifacts"

    ref_dir = tmp_path / "references"
    ref_dir.mkdir()
    start_img = ref_dir / "prologue.png"
    start_img.write_text("fake_png", encoding="utf-8")
    theater.references_dir.return_value = ref_dir
    theater.get_url_for_path.return_value = "/theaters/th_1/references/prologue.png"

    state = VisualState(theater)
    state.initialize_starting_image()
    assert state.shown_image_path == str(start_img)
    assert state.shown_images_history[-1]["url"] == "/theaters/th_1/references/prologue.png"


# ---------------------------------------------------------------------------
# 10. Prompt and Reference Resolution Helpers
# ---------------------------------------------------------------------------

def test_resolve_prompt_for_file_with_fallback_prompt() -> None:
    state = VisualState(make_theater())
    assert state._resolve_prompt_for_file("missing.png", fallback_prompt="Explicit prompt") == "Explicit prompt"


def test_resolve_prompt_for_file_missing_or_empty_path() -> None:
    state = VisualState(make_theater())
    assert state._resolve_prompt_for_file(None) == ""
    assert state._resolve_prompt_for_file("") == ""
    assert state._resolve_prompt_for_file("non_existent_file_12345.png") == ""


@patch("components.canvas.visual_state.extract_image_prompt")
def test_resolve_prompt_for_file_from_image_metadata_prompt(mock_prompt: Mock, tmp_path: Path) -> None:
    img_file = tmp_path / "scene.png"
    img_file.write_text("data", encoding="utf-8")

    mock_prompt.return_value = "A neon cyberpunk cityscape"
    state = VisualState(make_theater())
    assert state._resolve_prompt_for_file(str(img_file)) == "A neon cyberpunk cityscape"


@patch("components.canvas.visual_state.extract_image_prompt", return_value="")
@patch("components.canvas.visual_state.extract_image_metadata_title")
def test_resolve_prompt_for_file_from_metadata_title(mock_title: Mock, _mock_prompt: Mock, tmp_path: Path) -> None:
    img_file = tmp_path / "scene.png"
    img_file.write_text("data", encoding="utf-8")

    mock_title.return_value = "The Enchanted Woods"
    state = VisualState(make_theater())
    assert state._resolve_prompt_for_file(str(img_file)) == "The Enchanted Woods"


@patch("components.canvas.visual_state.extract_image_prompt", return_value="")
@patch("components.canvas.visual_state.extract_image_metadata_title", return_value="")
@patch("components.canvas.visual_state.extract_image_metadata_description")
def test_resolve_prompt_for_file_from_metadata_description(
    mock_desc: Mock, _mock_title: Mock, _mock_prompt: Mock, tmp_path: Path
) -> None:
    img_file = tmp_path / "scene.png"
    img_file.write_text("data", encoding="utf-8")

    mock_desc.return_value = "Detailed scene description here"
    state = VisualState(make_theater())
    assert state._resolve_prompt_for_file(str(img_file)) == "Detailed scene description here"


@patch("components.canvas.visual_state.extract_image_prompt", return_value="")
@patch("components.canvas.visual_state.extract_image_metadata_title", return_value="")
@patch("components.canvas.visual_state.extract_image_metadata_description", return_value="")
def test_resolve_prompt_for_file_adventure_cover(
    _d: Mock, _t: Mock, _p: Mock, tmp_path: Path
) -> None:
    img_file = tmp_path / "cover.png"
    img_file.write_text("data", encoding="utf-8")

    theater = Mock(spec=Theater)
    th_dir = tmp_path / "theater"
    th_dir.mkdir()
    theater.directory.return_value = th_dir
    state = VisualState(theater)

    # Cover matches with title
    (th_dir / "metadata.json").write_text(
        json.dumps({"cover_image": "cover.png", "title": "Lost Kingdom"}),
        encoding="utf-8",
    )
    assert state._resolve_prompt_for_file(str(img_file)) == "Adventure Cover: Lost Kingdom"

    # Cover matches without title
    (th_dir / "metadata.json").write_text(
        json.dumps({"cover_image": "cover.png"}),
        encoding="utf-8",
    )
    assert state._resolve_prompt_for_file(str(img_file)) == "Adventure Cover: cover"


@patch("components.canvas.visual_state.extract_image_prompt", return_value="")
@patch("components.canvas.visual_state.extract_image_metadata_title", return_value="")
@patch("components.canvas.visual_state.extract_image_metadata_description", return_value="")
def test_resolve_prompt_for_file_adjacent_manifest(
    _d: Mock, _t: Mock, _p: Mock, tmp_path: Path
) -> None:
    img_dir = tmp_path / "anim"
    img_dir.mkdir()
    img_file = img_dir / "frame.png"
    img_file.write_text("data", encoding="utf-8")

    (img_dir / "video.json").write_text(
        json.dumps({"scene_prompt": "Storm rolling in over the ocean"}),
        encoding="utf-8",
    )
    state = VisualState(make_theater())
    assert state._resolve_prompt_for_file(str(img_file)) == "Storm rolling in over the ocean"


@patch("components.canvas.visual_state.extract_image_prompt", return_value="")
@patch("components.canvas.visual_state.extract_image_metadata_title", return_value="")
@patch("components.canvas.visual_state.extract_image_metadata_description", return_value="")
def test_resolve_prompt_for_file_fallback_stem(
    _d: Mock, _t: Mock, _p: Mock, tmp_path: Path
) -> None:
    state = VisualState(make_theater())

    ref_img = tmp_path / "reference_guard_captain.png"
    ref_img.write_text("data", encoding="utf-8")
    assert state._resolve_prompt_for_file(str(ref_img)) == "Reference Visual: Reference Guard Captain"

    normal_img = tmp_path / "ancient_temple_ruins.png"
    normal_img.write_text("data", encoding="utf-8")
    assert state._resolve_prompt_for_file(str(normal_img)) == "Image: Ancient Temple Ruins"


@patch("components.canvas.visual_state.extract_image_prompt", return_value="")
@patch("components.canvas.visual_state.extract_image_metadata_title", return_value="")
@patch("components.canvas.visual_state.extract_image_metadata_description", return_value="")
def test_resolve_prompt_for_foldered_reference_uses_display_name(
    _description: Mock, _title: Mock, _prompt: Mock, tmp_path: Path
) -> None:
    character_portrait = tmp_path / "references" / "characters" / "Mara Venn" / "2.png"
    scene_image = tmp_path / "references" / "scenes" / "Old Harbor" / "1.png"
    character_portrait.parent.mkdir(parents=True)
    scene_image.parent.mkdir(parents=True)
    character_portrait.write_text("data", encoding="utf-8")
    scene_image.write_text("data", encoding="utf-8")

    state = VisualState(make_theater())

    assert state._resolve_prompt_for_file(str(character_portrait)) == "Mara Venn"
    assert state._resolve_prompt_for_file(str(scene_image)) == "Old Harbor"


def test_resolve_reference_fallback(tmp_path: Path) -> None:
    theater = Mock(spec=Theater)
    theater.theater_id = None
    state = VisualState(theater)

    # theater_id not set
    state.theater_id = None
    assert state._resolve_reference_fallback() is None

    # references_dir does not exist
    state.theater_id = "th_1"
    theater = Mock(spec=Theater)
    theater.references_dir.return_value = tmp_path / "non_existent"
    state.theater = theater
    assert state._resolve_reference_fallback() is None

    # references_dir empty
    ref_dir = tmp_path / "refs"
    ref_dir.mkdir()
    theater.references_dir.return_value = ref_dir
    assert state._resolve_reference_fallback() is None

    # Populate references dir with cover image and another image
    bg_img = ref_dir / "village_bg.png"
    bg_img.write_text("data", encoding="utf-8")
    cover_img = ref_dir / "village_cover.jpg"
    cover_img.write_text("data", encoding="utf-8")

    chosen, prompt = state._resolve_reference_fallback()
    assert chosen == cover_img
    assert "village_cover" in prompt


# ---------------------------------------------------------------------------
# 11. Visual cycle and pacing
# ---------------------------------------------------------------------------

def test_ready_visual_after_minimum_screen_time_displays_without_waiting() -> None:
    state = VisualState(make_theater(config={"visuals": {"cycle_length": 8}}))
    with patch("components.canvas.visual_state.time.monotonic", return_value=100.0) as clock, \
            patch("components.canvas.visual_state.threading.Timer") as timer:
        assert state.update_image("opening.png")["status"] == "displayed"
        clock.return_value = 109.0
        assert state.update_animation("video", {"video_path": "clip.mp4"}, id="clip")["status"] == "displayed"
        assert state.current_cycle_visual["id"] == "clip"
        assert not state.pending_visuals
        timer.assert_not_called()


def test_queue_gives_three_sources_screen_time_and_keeps_newest_per_source() -> None:
    state = VisualState(make_theater(config={"visuals": {"cycle_length": 8}}))
    with patch("components.canvas.visual_state.time.monotonic", return_value=100.0) as clock, \
            patch("components.canvas.visual_state.threading.Timer") as timer:
        state.update_image("opening.png")
        clock.return_value = 102.0
        assert state.update_image("generated.png", source="create_image")["status"] == "queued"
        old_revision = state._queue_timer_revision
        assert timer.call_args.args[0] == 6.0
        clock.return_value = 103.0
        state.update_animation("video", {"video_path": "old.mp4"}, id="old")
        clock.return_value = 104.0
        state.update_image("latest.png", source="create_image")
        clock.return_value = 105.0
        state.update_image("saved.png", source="show_image")
        clock.return_value = 107.0
        state.update_animation("video", {"video_path": "latest.mp4"}, id="latest")
        assert [item["source"] for item in state.pending_visuals] == ["create_image", "play_animation", "show_image"]
        assert timer.call_args.args[0] == 1.0

        clock.return_value = 108.0
        state._on_cycle_tick(old_revision)
        assert state.current_cycle_visual["path"] == "opening.png"
        state._on_cycle_tick(state._queue_timer_revision)
        assert state.current_cycle_visual["path"] == "latest.png"
        assert timer.call_args.args[0] == 8.0
        clock.return_value = 115.0
        state._on_cycle_tick(state._queue_timer_revision)
        assert state.current_cycle_visual["source"] == "create_image"
        assert timer.call_args.args[0] == 1.0
        clock.return_value = 116.0
        state._on_cycle_tick(state._queue_timer_revision)
        assert state.current_cycle_visual["id"] == "latest"
        clock.return_value = 124.0
        state._on_cycle_tick(state._queue_timer_revision)
        assert state.current_cycle_visual["path"] == "saved.png"
        assert not state.pending_visuals
        assert state._cycle_timer is None
        assert not state._cycle_active


def test_pin_and_orator_override_clear_all_waiting_sources() -> None:
    state = VisualState(make_theater(config={"visuals": {"cycle_length": 8}}))
    with patch("components.canvas.visual_state.time.monotonic", return_value=100.0), \
            patch("components.canvas.visual_state.threading.Timer"):
        state.update_image("opening.png")
        state.update_image("generated.png", source="create_image")
        state.update_animation("video", {"video_path": "clip.mp4"}, id="clip")
        revision = state._queue_timer_revision
        assert len(state.pending_visuals) == 2
        state.set_pinned(True)
        assert not state.pending_visuals
        state._on_cycle_tick(revision)
        assert state.current_cycle_visual["path"] == "opening.png"
        state.set_pinned(False)
        state.update_image("generated.png", source="create_image")
        state.update_animation("video", {"video_path": "clip.mp4"}, id="clip")
        revision = state._queue_timer_revision
        state.request_immediate_image()
        assert state.update_image("requested.png", source="create_image")["status"] == "displayed"
        assert not state.pending_visuals
        assert state._cycle_timer is None
        state._on_cycle_tick(revision)
        assert state.current_cycle_visual["path"] == "requested.png"
        assert state.update_image("later.png")["status"] == "queued"


def test_queue_timer_promotes_visual_without_more_tool_calls() -> None:
    state = VisualState(make_theater(config={"visuals": {"cycle_length": 0.03}}))
    displayed = threading.Event()

    def on_changed(_changed: bool) -> None:
        if state.shown_video_animation is not None:
            displayed.set()

    state.on_visual_changed_fn = on_changed
    try:
        state.update_image("opening.png")
        state.update_animation("video", {"video_path": "clip.mp4"}, id="clip")
        assert displayed.wait(5)
        with state._cycle_lock:
            assert state.current_cycle_visual["id"] == "clip"
            assert not state.pending_visuals
            assert state._cycle_timer is None
    finally:
        state.stop_cycle()


def test_update_image_cold_start_displays_immediately(tmp_path: Path) -> None:
    theater = make_theater(tmp_path, config={"visuals": {"cycle_length": 0}})
    state = VisualState(theater)

    img1 = str(tmp_path / "scene1.png")
    (tmp_path / "scene1.png").write_text("fake_png", encoding="utf-8")

    res = state.update_image(img1, prompt="A snowy peak")
    assert res["status"] == "displayed"
    assert state.current_cycle_visual is not None
    assert state.current_cycle_visual["path"] == img1
    assert state.next_cycle_image is None
    assert state.shown_image_path is not None
    assert state.shown_image_prompt == "A snowy peak"


def test_update_image_subsequent_call_queues_for_next_cycle(tmp_path: Path) -> None:
    theater = make_theater(tmp_path, config={"visuals": {"cycle_length": 0}})
    state = VisualState(theater)

    img1 = str(tmp_path / "scene1.png")
    img2 = str(tmp_path / "scene2.png")
    (tmp_path / "scene1.png").write_text("fake_png", encoding="utf-8")
    (tmp_path / "scene2.png").write_text("fake_png", encoding="utf-8")

    res1 = state.update_image(img1)
    assert res1["status"] == "displayed"

    res2 = state.update_image(img2)
    assert res2["status"] == "queued"
    assert state.current_cycle_visual["path"] == img1
    assert state.next_cycle_image["path"] == img2


def test_advance_cycle_promotes_next_and_resets(tmp_path: Path) -> None:
    theater = make_theater(tmp_path, config={"visuals": {"cycle_length": 0}})
    state = VisualState(theater)

    img1 = str(tmp_path / "scene1.png")
    img2 = str(tmp_path / "scene2.png")
    (tmp_path / "scene1.png").write_text("fake_png", encoding="utf-8")
    (tmp_path / "scene2.png").write_text("fake_png", encoding="utf-8")

    state.update_image(img1)
    state.update_image(img2)

    promoted = state.advance_cycle()
    assert promoted is not None
    assert promoted["path"] == img2
    assert state.current_cycle_visual["path"] == img2
    assert state.next_cycle_image is None

    # Advance again with empty next retains current
    promoted2 = state.advance_cycle()
    assert promoted2["path"] == img2
    assert state.current_cycle_visual["path"] == img2


def test_visual_queue_preserves_sources_and_replaces_newest_per_source(tmp_path: Path) -> None:
    theater = make_theater(tmp_path, config={"visuals": {"cycle_length": 0}})
    state = VisualState(theater)

    img1 = str(tmp_path / "scene1.png")
    img2 = str(tmp_path / "scene2.png")
    img3 = str(tmp_path / "scene3.png")
    img4 = str(tmp_path / "scene4.png")
    for path_str in (img1, img2, img3, img4):
        Path(path_str).write_text("fake_png", encoding="utf-8")

    state.update_image(img1)
    res_show = state.update_image(img2, priority=VisualState.PRIORITY_SHOW, source="show_image")
    assert res_show["status"] == "queued"
    assert state.next_cycle_image["path"] == img2

    # Generation joins the queue without discarding a waiting saved image.
    res_create = state.update_image(img3, priority=VisualState.PRIORITY_CREATE, source="create_image")
    assert res_create["status"] == "queued"
    assert [item["path"] for item in state.pending_visuals] == [img2, img3]

    # A newer saved image keeps that source's position and leaves generation intact.
    res_updated = state.update_image(img4, priority=VisualState.PRIORITY_SHOW, source="show_image")
    assert res_updated["status"] == "queued"
    assert [item["path"] for item in state.pending_visuals] == [img4, img3]
    assert state.advance_cycle()["path"] == img4
    assert state.advance_cycle()["path"] == img3
    assert not state.pending_visuals


def test_update_animation_and_active_animation_overrides(tmp_path: Path) -> None:
    theater = make_theater(tmp_path, config={"visuals": {"cycle_length": 0}})
    state = VisualState(theater)

    manifest = {
        "id": "vid_test",
        "video_path": "clip.mp4",
        "scene_prompt": "Fast motion river",
    }
    res_anim = state.update_animation("video", manifest, id="vid_test")
    assert res_anim["status"] == "displayed"
    assert state.has_active_animation() is True
    assert state.shown_video_animation is not None
    assert state.current_cycle_visual["type"] == "video"
    assert state.current_cycle_visual["id"] == "vid_test"

    # Animations and images both occupy the visual cycle and CANNOT evict each other.
    # While animation is currently displayed, an incoming image is queued for next cycle.
    img1 = str(tmp_path / "still.png")
    Path(img1).write_text("fake_png", encoding="utf-8")
    res_img = state.update_image(img1)
    assert res_img["status"] == "queued"
    assert state.has_active_animation() is True
    assert state.shown_video_animation is not None
    assert state.current_cycle_visual["type"] == "video"
    assert state.next_cycle_image["path"] == img1

    # Cycle advancement promotes queued image and clears animation
    assert state.advance_cycle() is not None
    assert state.has_active_animation() is False
    assert state.shown_video_animation is None
    assert state.shown_image_path == img1
    assert state.current_cycle_visual["type"] == "image"
    assert state.current_cycle_visual["path"] == img1
    assert state.next_cycle_image is None

    # Reverse: while image is displayed, incoming animation is queued for next cycle
    manifest2 = {
        "id": "vid_test_2",
        "video_path": "clip2.mp4",
        "scene_prompt": "Mountain waterfall",
    }
    res_anim2 = state.update_animation("video", manifest2, id="vid_test_2")
    assert res_anim2["status"] == "queued"
    assert state.has_active_animation() is False
    assert state.shown_image_path == img1
    assert state.current_cycle_visual["path"] == img1
    assert state.next_cycle_image["type"] == "video"
    assert state.next_cycle_image["id"] == "vid_test_2"

    # Cycle advancement promotes queued animation and clears image
    assert state.advance_cycle() is not None
    assert state.has_active_animation() is True
    assert state.shown_video_animation is not None
    assert state.current_cycle_visual["type"] == "video"
    assert state.current_cycle_visual["id"] == "vid_test_2"
    assert state.next_cycle_image is None


def test_update_visual_dispatch(tmp_path: Path) -> None:
    theater = make_theater(tmp_path, config={"visuals": {"cycle_length": 0}})
    state = VisualState(theater)

    img = str(tmp_path / "dispatch.png")
    Path(img).write_text("fake_png", encoding="utf-8")

    res = state.update_visual(type="image", path=img, prompt="Dispatched image")
    assert res["status"] == "displayed"
    assert state.shown_image_prompt == "Dispatched image"
    assert state.current_cycle_visual["path"] == img

    res_anim = state.update_visual(
        type="layered",
        manifest={
            "id": "layered_1",
            "base_image": "base.png",
            "layers": [{"path": "layer1.png"}, {"path": "layer2.png"}],
        },
    )
    assert res_anim["status"] == "queued"
    assert state.shown_layered_animation is None
    assert state.shown_image_path == img
    assert state.next_cycle_image["type"] == "layered"

    assert state.advance_cycle() is not None
    assert state.has_active_animation() is True
    assert state.shown_layered_animation is not None
    assert state.current_cycle_visual["type"] == "layered"
    assert state.next_cycle_image is None


def test_callbacks_invoked_on_apply_visual(tmp_path: Path) -> None:
    theater = make_theater(tmp_path, config={"visuals": {"cycle_length": 0}})
    on_visual_changed = Mock()
    notify_changed = Mock()
    state = VisualState(
        theater,
        notify_changed_fn=notify_changed,
        on_visual_changed_fn=on_visual_changed,
    )

    img = str(tmp_path / "cb.png")
    Path(img).write_text("fake_png", encoding="utf-8")
    state.update_image(img)

    on_visual_changed.assert_called_once()
    notify_changed.assert_not_called()  # on_visual_changed_fn takes precedence


def test_visual_state_uses_theater_config_directly() -> None:
    theater = Mock(spec=Theater)
    theater.theater_id = "th_custom"
    theater.config.return_value = {"visuals": {"cycle_length": 42.0}}
    state = VisualState(theater)
    assert state.theater_config == {"visuals": {"cycle_length": 42.0}}
    assert state.cycle_length == 42.0
    theater.config.assert_called_once()


def test_payload_updates_shown_image_prompt_when_image_resolved(tmp_path: Path) -> None:
    theater = make_theater(tmp_path, config={"visuals": {"cycle_length": 0}})
    state = VisualState(theater)
    img = tmp_path / "scene.png"
    img.write_text("data", encoding="utf-8")

    with patch(
        "components.canvas.visual_state.extract_image_prompt",
        return_value="A dragon over mountains\nReferences: dragon.png",
    ):
        state.shown_image_path = str(img)
        state.shown_image_prompt = ""
        payload = state.payload()
        assert payload["prompt"] == "A dragon over mountains\nReferences: dragon.png"
        assert state.shown_image_prompt == "A dragon over mountains\nReferences: dragon.png"


def test_bookmark_history_selection_restores_media(tmp_path: Path) -> None:
    theater = make_theater(tmp_path, config={"visuals": {"cycle_length": 0}})
    state = VisualState(theater)
    assert state.select_history_image(0) is False
    state.show_image("forest.png", prompt="Forest")
    state.show_image("castle.png", prompt="Castle")
    state.show_image("sea.png", prompt="Sea")
    assert state.select_history_image(0) is True
    assert state.shown_image_path == "forest.png"
    assert state.shown_image_prompt == "Forest"
    assert state.orator_cursor == 0
    assert state.select_history_image(2) is True
    assert state.shown_image_path == "sea.png"
    assert state.select_history_image(-1) is False
    assert state.select_history_image(3) is False
    assert state.orator_cursor == 2


def test_previous_image_navigation(tmp_path: Path) -> None:
    theater = make_theater(tmp_path, config={"visuals": {"cycle_length": 0}})
    notifications: list[str] = []
    state = VisualState(theater, notify_changed_fn=notifications.append)

    # Empty history
    assert state.previous_image() is False

    # Single image in history
    state.show_image("img1.png", prompt="Prompt 1")
    assert state.previous_image() is False

    # Multiple images
    state.show_image("img2.png", prompt="Prompt 2")
    state.show_image("img3.png", prompt="Prompt 3")
    assert state.shown_image_path == "img3.png"
    assert state.orator_cursor == 2

    # Step back to img2
    assert state.previous_image() is True
    assert state.shown_image_path == "img2.png"
    assert state.shown_image_prompt == "Prompt 2"
    assert state.orator_cursor == 1

    # Step back to img1
    assert state.previous_image() is True
    assert state.shown_image_path == "img1.png"
    assert state.shown_image_prompt == "Prompt 1"
    assert state.orator_cursor == 0

    # Cannot step back beyond oldest
    assert state.previous_image() is False
    assert state.shown_image_path == "img1.png"
    assert state.orator_cursor == 0

    # Showing a new image resets navigation
    state.show_image("img4.png", prompt="Prompt 4")
    assert state.shown_image_path == "img4.png"
    assert state.orator_cursor == 3
    assert state.previous_image() is True
    assert state.shown_image_path == "img3.png"
    assert state.orator_cursor == 2


def test_next_image_navigation(tmp_path: Path) -> None:
    theater = make_theater(tmp_path, config={"visuals": {"cycle_length": 0}})
    notifications: list[str] = []
    state = VisualState(theater, notify_changed_fn=notifications.append)

    # Empty history
    assert state.next_image() is False

    # Single image in history
    state.show_image("img1.png", prompt="Prompt 1")
    assert state.next_image() is False

    # Multiple images, already at head
    state.show_image("img2.png", prompt="Prompt 2")
    state.show_image("img3.png", prompt="Prompt 3")
    assert state.shown_image_path == "img3.png"
    assert state.orator_cursor == 2
    assert state.next_image() is False

    # Step back
    assert state.previous_image() is True
    assert state.orator_cursor == 1
    assert state.previous_image() is True
    assert state.orator_cursor == 0

    # Step forward to img2
    assert state.next_image() is True
    assert state.shown_image_path == "img2.png"
    assert state.shown_image_prompt == "Prompt 2"
    assert state.orator_cursor == 1

    # Step forward to img3 (head)
    assert state.next_image() is True
    assert state.shown_image_path == "img3.png"
    assert state.shown_image_prompt == "Prompt 3"
    assert state.orator_cursor == 2

    # Cannot step forward beyond head
    assert state.next_image() is False
    assert state.shown_image_path == "img3.png"
    assert state.orator_cursor == 2


def test_resolve_image_path_rejects_arbitrary_files_and_traversal(tmp_path: Path) -> None:
    theater = TheaterManager(tmp_path / "theaters").theater("safe")
    theater.references_dir().mkdir(parents=True, exist_ok=True)
    outside = tmp_path / "outside.png"
    outside.write_bytes(b"secret")

    visual = VisualState(theater)
    assert visual.resolve_image_path(str(outside)) is None
    assert visual.resolve_image_path("../../outside.png") is None
    assert visual.resolve_image_path("../../../outside") is None


