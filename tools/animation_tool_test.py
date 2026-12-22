from components.canvas.story_state import StoryState
import io
import json
import os
from pathlib import Path
import shutil
import tempfile
import re
import threading
from unittest.mock import MagicMock, patch

from PIL import Image
import pytest

from components.theater_manager import TheaterManager
from components.canvas.canvas_state_manager import CanvasStateManager
from components.canvas.canvas_state_service import CanvasStateService
from providers import DecisionProvider, DecisionResult, ImageGenerationResult, ImageReference, PredicateAnswer
from providers.video_provider import VideoGenerationResult
from providers.fal_qwen_layered_provider import LayeredImageResult
from testing.base import BaseTestCase
from testing.reference_manager_fixture import make_reference_manager
from tools.animation_tool import AnimationTools
from providers.animation_provider import AnimationProvider
from providers import ImageProvider, TextResponseProvider, VideoProvider
from providers.fal_qwen_layered_provider import FalQwenLayeredProvider
from tools.image import ImageTools
from tools.base_tool import CANVAS_PINNED_MESSAGE
from components.reference_manager import Character, CharacterLookupResult, ReferenceManager


def fake_image_bytes() -> bytes:
    image = Image.new("RGB", (10, 10), color="blue")
    output = io.BytesIO()
    image.save(output, format="JPEG")
    return output.getvalue()


def fake_video_bytes() -> bytes:
    return b"\x00\x00\x00 ftypisom\x00\x00\x02\x00isomiso2mp41\x00\x00\x00\x08free"


BASE_FRAME = "A lantern hangs in a quiet tavern."
SECOND_FRAME_CHANGE = "The lantern swings slightly to the left."
THIRD_FRAME_CHANGE = "The lantern swings back toward center."


def test_animations_under_output_folder_are_ignored(tmp_path: Path) -> None:
    manager = TheaterManager(tmp_path)
    theater = manager.theater("preloaded")
    folder = theater.output_dir() / "animations" / "rain"
    folder.mkdir(parents=True)
    (folder / "video.mp4").write_bytes(b"video")
    canvas = MagicMock()
    canvas.visual.pinned = False
    with patch.object(manager, "get_theater_config", return_value={"animation": {"cooldown_duration": 0}}):
        tools = AnimationTools(theater, canvas, MagicMock(), MagicMock(), image_provider=MagicMock(), reference_manager=MagicMock())
    assert tools.browse_animations() == []
    assert tools.play_animation("rain") == "Error: Animation 'rain' was not found."
    canvas.visual.update_animation.assert_not_called()


@pytest.mark.parametrize("technique", ["video", "layered", "triframe"])
def test_prepopulated_animations_can_be_browsed_and_played(tmp_path: Path, technique: str) -> None:
    manager = TheaterManager(tmp_path)
    theater = manager.theater("preloaded")
    folder = theater.animations_dir() / "rain"
    folder.mkdir(parents=True)
    if technique == "video":
        (folder / "video.mp4").write_bytes(b"video")
        (folder / "video.json").write_text('{"scene_prompt":"Rain", "video_path":"video.mp4"}', encoding="utf-8")
    elif technique == "layered":
        for name in ("base.webp", "foreground.webp"):
            (folder / name).write_bytes(b"image")
        (folder / "layered.json").write_text(json.dumps({
            "scene_prompt": "Rain", "base_image": "base.webp",
            "layers": [{"path": "base.webp", "effect": "none"}, {"path": "foreground.webp", "effect": "sway"}],
        }), encoding="utf-8")
    else:
        for number in range(1, 4):
            (folder / f"frame_{number}.webp").write_bytes(b"frame")
        (folder / "triframe.json").write_text(json.dumps({
            "scene_prompt": "Rain", "frames": [f"frame_{number}.webp" for number in range(1, 4)],
        }), encoding="utf-8")
    canvas = MagicMock()
    canvas.visual.pinned = False
    canvas.visual.update_animation.return_value = {"status": "displayed"}
    with patch.object(manager, "get_theater_config", return_value={"animation": {"cooldown_duration": 0}}):
        tools = AnimationTools(theater, canvas, MagicMock(), MagicMock(), image_provider=MagicMock(), reference_manager=MagicMock())
    assert Path(tools.animations_dir) == theater.animations_dir()
    assert tools.browse_animations() == [{"id": "rain", "type": technique, "scene_prompt": "Rain"}]
    with patch.object(AnimationTools, "_schedule_cooldown_timer"):
        result = tools.play_animation("rain")
    assert "Playing" in result
    assert canvas.visual.update_animation.call_args.args[0] == technique
    if technique == "video":
        assert Path(canvas.visual.update_animation.call_args.args[1]["video_path"]) == folder / "video.mp4"
    elif technique == "layered":
        assert Path(canvas.visual.update_animation.call_args.args[1]["layers"][1]["path"]) == folder / "foreground.webp"
    else:
        assert [Path(path) for path in canvas.visual.update_animation.call_args.args[1]] == [folder / f"frame_{n}.webp" for n in range(1, 4)]


class TestAnimationTools(BaseTestCase):
    def setUp(self):
        super().setUp()
        self.temp_dir = tempfile.mkdtemp()
        self.manager = TheaterManager(base_theaters_dir=self.temp_dir)
        self.config = {
            "visuals": {"model": "gemini", "cycle_length": 0},
            "image_generation": {"cooldown_duration": 0},
        }

    def tearDown(self):
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def make_image_tools(
        self, config: dict, theater_id: str, theater_manager: TheaterManager,
        canvas_state_service: CanvasStateService | None = None, *,
        canvas_manager: CanvasStateManager | None = None,
        reference_manager: ReferenceManager | None = None,
        adventure_mode: bool = False,
        decision_provider: DecisionProvider | None = None,
        text_provider: TextResponseProvider | None = None,
    ) -> ImageTools:
        if canvas_manager is None:
            canvas_service = canvas_state_service or CanvasStateService(theater_manager)
            canvas_manager = canvas_service.get(theater_id)
        theater = theater_manager.theater(theater_id)
        if config:
            theater_manager.get_theater_config = MagicMock(return_value=config)
        references = reference_manager if reference_manager is not None else ReferenceManager(
            theater, story_state=canvas_manager.story,
        )
        return ImageTools(
            theater, canvas_manager, reference_manager=references, adventure_mode=adventure_mode,
            decision_provider=decision_provider, text_provider=text_provider,
        )

    def make_animation_tools(
        self, image_tools: ImageTools, image_provider: ImageProvider,
        text_provider: TextResponseProvider, layered_provider: FalQwenLayeredProvider,
        animation_config: dict | None = None, *,
        reference_manager: ReferenceManager | None = None,
        video_provider: VideoProvider | None = None,
        decision_provider: DecisionProvider | None = None,
    ) -> AnimationTools:
        theater = image_tools.theater
        theater.manager.get_theater_config = MagicMock(return_value={
            "visuals": dict(image_tools.visuals_config),
            "animation": dict(animation_config or {}),
        })
        return AnimationTools(
            theater, image_tools.canvas_manager, text_provider, layered_provider,
            image_provider=image_provider, video_provider=video_provider,
            decision_provider=decision_provider,
            reference_manager=reference_manager if reference_manager is not None else image_tools.reference_manager,
        )

    @patch("tools.image.image_tool.get_image_provider")
    def test_pinned_canvas_blocks_animation_generation_and_playback(self, mock_get_provider):
        image_tools = self.make_image_tools(self.config, "pinned_animation", self.manager)
        tools = self.make_animation_tools(image_tools, MagicMock(), MagicMock(), MagicMock())
        tools.visual.set_pinned(True)

        self.assertEqual(tools.create_animation("A moving scene", "moving_scene"), CANVAS_PINNED_MESSAGE)
        self.assertEqual(tools.play_animation("anything"), CANVAS_PINNED_MESSAGE)
        self.assertFalse(tools.is_in_flight("create_animation"))

    @patch("providers.registry.get_image_provider")
    def test_uses_image_provider_configured_by_visuals(self, mock_get_provider):
        theater = self.manager.theater("visual_provider")
        theater.manager.get_theater_config = MagicMock(return_value={
            "visuals": {
                "model": "hybrid-flux-gemini",
                "model_options": {"classifier_model": "gemini-2.5-flash-lite"},
                "style": "ink wash",
            },
            "animation": {"cooldown_duration": 0},
        })

        tools = AnimationTools(
            theater,
            MagicMock(),
            MagicMock(),
            MagicMock(),
            video_provider=MagicMock(),
            reference_manager=make_reference_manager(theater, story_state=StoryState()),
        )

        _ = tools.animation_provider.image_provider
        mock_get_provider.assert_called_once_with(
            "hybrid-flux-gemini", {"classifier_model": "gemini-2.5-flash-lite"}
        )
        self.assertEqual(tools.default_style, "ink wash")

    @patch("tools.image.image_tool.get_image_provider")
    def test_create_animation_uses_triframe_technique(self, mock_get_provider):
        image_provider = MagicMock()
        image_provider.generate.return_value = ImageGenerationResult(
            image_bytes=fake_image_bytes(), mime_type="image/jpeg", provider="fake", model="fake-model"
        )
        text_provider = MagicMock()
        technique_resp = MagicMock()
        technique_resp.parsed = {"technique": "triframe", "reasoning": "complex motion"}
        technique_resp.provider = "planner"
        technique_resp.model = "planner-model"
        technique_resp.request_id = "p-0"
        technique_resp.usage = {"tokens": 5}

        triframe_resp = MagicMock()
        triframe_resp.parsed = {
            "base_frame": BASE_FRAME,
            "second_frame_change": SECOND_FRAME_CHANGE,
            "third_frame_change": THIRD_FRAME_CHANGE,
        }
        triframe_resp.provider = "planner"
        triframe_resp.model = "planner-model"
        triframe_resp.request_id = "p-1"
        triframe_resp.usage = {"tokens": 10}

        text_provider.generate.side_effect = [technique_resp, triframe_resp]

        image_tools = self.make_image_tools(self.config, "tri_frame", self.manager)
        animation_tools = self.make_animation_tools(image_tools, image_provider, text_provider, MagicMock())

        result = animation_tools.create_animation("A hero running across a bridge.", "hero_run")
        animation_tools.join_generation()

        self.assertIn("started", result)
        animation_id = re.search(r"Animation ID: '([^']+)'", result).group(1)
        self.assertEqual(image_provider.generate.call_count, 3)
        self.assertEqual(text_provider.generate.call_count, 2)
        for frame_number in range(1, 4):
            frame_path = animation_tools.visual.resolve_image_path(f"{animation_id}_frame_{frame_number}")
            self.assertIsNotNone(frame_path)
            self.assertTrue(os.path.exists(frame_path))

    @patch("tools.image.image_tool.get_image_provider")
    def test_play_animation_publishes_saved_triframe_to_canvas_state(self, mock_get_provider):
        image_provider = MagicMock()
        image_provider.generate.return_value = ImageGenerationResult(
            image_bytes=fake_image_bytes(), mime_type="image/jpeg", provider="fake", model="fake-model"
        )
        text_provider = MagicMock()
        technique_resp = MagicMock(parsed={"technique": "triframe", "reasoning": "motion"}, provider="p", model="m", request_id="1", usage={})
        triframe_resp = MagicMock(
            parsed={
                "base_frame": "A candle burns in a still room.",
                "second_frame_change": "The flame leans right.",
                "third_frame_change": "The flame returns upright.",
            },
            provider="p", model="m", request_id="2", usage={}
        )
        text_provider.generate.side_effect = [technique_resp, triframe_resp]

        canvas_state_service = CanvasStateService(self.manager)
        image_tools = self.make_image_tools(
            self.config, "tri_frame_canvas", self.manager, canvas_state_service=canvas_state_service
        )
        animation_tools = self.make_animation_tools(image_tools, image_provider, text_provider, MagicMock())

        result = animation_tools.create_animation("A candle burns in a still room.", "candle")
        animation_tools.join_generation()
        animation_id = re.search(r"Animation ID: '([^']+)'", result).group(1)

        self.assertNotIn("animation", canvas_state_service.get("tri_frame_canvas").get_latest_state())
        self.assertIn("Playing animation", animation_tools.play_animation(animation_id))

        animation = canvas_state_service.get("tri_frame_canvas").get_latest_state()["animation"]
        self.assertEqual(animation["type"], "triframe")
        self.assertEqual(len(animation["frames"]), 3)
        self.assertIn(f"/animations/{animation_id}/frame_1.webp", animation["frames"][0])

    @patch("tools.image.image_tool.get_image_provider")
    def test_create_animation_passes_references_to_each_frame(self, mock_get_provider):
        image_provider = MagicMock()
        image_provider.generate.return_value = ImageGenerationResult(
            image_bytes=fake_image_bytes(), mime_type="image/jpeg", provider="fake", model="fake-model"
        )
        text_provider = MagicMock()
        technique_resp = MagicMock(parsed={"technique": "triframe", "reasoning": "motion"}, provider="p", model="m", request_id="1", usage={})
        triframe_resp = MagicMock(
            parsed={
                "base_frame": "A hero stands in a courtyard.",
                "second_frame_change": "The hero lifts a hand.",
                "third_frame_change": "The hero lowers the hand.",
            },
            provider="p", model="m", request_id="2", usage={}
        )
        text_provider.generate.side_effect = [technique_resp, triframe_resp]

        image_tools = self.make_image_tools(self.config, "tri_frame_references", self.manager)
        reference_path = os.path.join(image_tools.reference_dir, "hero.png")
        Image.new("RGB", (10, 10), color="red").save(reference_path)
        image_tools._load_references()
        animation_tools = self.make_animation_tools(image_tools, image_provider, text_provider, MagicMock())

        animation_tools.create_animation("A hero stands in a courtyard.", "hero_stand", reference_images="hero")
        animation_tools.join_generation()

        requests = [call.args[0] for call in image_provider.generate.call_args_list]
        self.assertEqual(requests[0].references[0].name, "hero.png")
        self.assertEqual(len(requests[1].references), 2)

    @patch("tools.image.image_tool.get_image_provider")
    def test_create_animation_rejects_unknown_reference(self, mock_get_provider):
        image_tools = self.make_image_tools(self.config, "tri_frame_missing_reference", self.manager)
        animation_tools = self.make_animation_tools(image_tools, MagicMock(), MagicMock(), MagicMock())

        result = animation_tools.create_animation("A hero stands in a courtyard.", "hero_stand", reference_images="missing")

        self.assertIn("Reference image 'missing' not found", result)

    @patch("tools.image.image_tool.get_image_provider")
    def test_create_animation_requires_animation_name(self, mock_get_provider):
        image_tools = self.make_image_tools(self.config, "missing_anim_name", self.manager)
        animation_tools = self.make_animation_tools(image_tools, MagicMock(), MagicMock(), MagicMock())

        result = animation_tools.create_animation("A hero stands in a courtyard.", "")
        self.assertIn("animation_name is required", result)

    @patch("tools.image.image_tool.get_image_provider")
    def test_animation_cooldown_uses_animation_configuration(self, mock_get_provider):
        image_tools = self.make_image_tools(self.config, "tri_frame_cooldown", self.manager)
        animation_tools = self.make_animation_tools(
            image_tools, MagicMock(), MagicMock(), MagicMock(), {"enabled": True, "cooldown_duration": 27}
        )

        self.assertEqual(animation_tools.cooldown_duration, 27)

    @patch("tools.image.image_tool.get_image_provider")
    def test_create_animation_uses_layered_technique(self, mock_get_provider):
        image_provider = MagicMock()
        image_provider.generate.return_value = ImageGenerationResult(
            image_bytes=fake_image_bytes(), mime_type="image/jpeg", provider="base", model="base-model"
        )
        layered_provider = MagicMock()
        layered_provider.model = "fal-ai/qwen-image-layered"
        layered_provider.decompose.return_value = LayeredImageResult(
            images=[(fake_image_bytes(), "image/png")] * 3, request_id="qwen-1", usage={"seed": 8}
        )
        planning_provider = MagicMock()
        technique_resp = MagicMock(parsed={"technique": "layered", "reasoning": "scenic backdrop"}, provider="p", model="m", request_id="1", usage={})
        layered_resp = MagicMock(
            parsed={
                "background": {"description": "distant sky and cliff", "effect": "none"},
                "subject": {"description": "the hero on the cliff", "effect": "pulse"},
                "foreground": {"description": "foreground leaves", "effect": "sway"},
            },
            provider="planner", model="planner-model", request_id="planner-1", usage={"tokens": 42}
        )
        planning_provider.generate.side_effect = [technique_resp, layered_resp]

        canvas_state_service = CanvasStateService(self.manager)
        image_tools = self.make_image_tools(self.config, "layered_canvas", self.manager, canvas_state_service=canvas_state_service)
        tools = self.make_animation_tools(image_tools, image_provider, planning_provider, layered_provider, {"cooldown_duration": 0})

        result = tools.create_animation("A hero on a scenic cliff with foreground leaves.", "cliff")
        tools.join_generation()
        animation_id = re.search(r"Animation ID: '([^']+)'", result).group(1)
        manifest_path = os.path.join(tools.animations_dir, animation_id, "layered.json")
        with open(manifest_path, encoding="utf-8") as stream:
            manifest = __import__("json").load(stream)
        self.assertEqual(len(manifest["layers"]), 3)
        self.assertEqual(manifest["layers"][-1]["effect"], "sway")
        self.assertFalse(os.path.isabs(manifest["base_image"]))
        self.assertFalse(os.path.isabs(manifest["layers"][0]["path"]))

        self.assertIn("Playing layered animation", tools.play_animation(animation_id))
        animation = canvas_state_service.get("layered_canvas").get_latest_state()["animation"]
        self.assertEqual(animation["type"], "layered")
        self.assertEqual(animation["layers"][-1]["effect"], "sway")

    @patch("tools.image.image_tool.get_image_provider")
    def test_create_animation_uses_halo_effects(self, mock_get_provider):
        image_provider = MagicMock()
        image_provider.generate.return_value = ImageGenerationResult(
            image_bytes=fake_image_bytes(), mime_type="image/jpeg", provider="base", model="base-model"
        )
        layered_provider = MagicMock()
        layered_provider.model = "fal-ai/qwen-image-layered"
        layered_provider.decompose.return_value = LayeredImageResult(
            images=[(fake_image_bytes(), "image/png")] * 3, request_id="qwen-2", usage={"seed": 12}
        )
        planning_provider = MagicMock()
        technique_resp = MagicMock(parsed={"technique": "layered", "reasoning": "energetic aura"}, provider="p", model="m", request_id="1", usage={})
        layered_resp = MagicMock(
            parsed={
                "background": {"description": "dark obsidian cave", "effect": "none"},
                "subject": {"description": "glowing magic staff", "effect": "light_halo"},
                "foreground": {"description": "shadowy mist", "effect": "dark_halo"},
            },
            provider="planner", model="planner-model", request_id="planner-2", usage={"tokens": 30}
        )
        planning_provider.generate.side_effect = [technique_resp, layered_resp]

        canvas_state_service = CanvasStateService(self.manager)
        image_tools = self.make_image_tools(self.config, "halo_canvas", self.manager, canvas_state_service=canvas_state_service)
        tools = self.make_animation_tools(image_tools, image_provider, planning_provider, layered_provider, {"cooldown_duration": 0})

        result = tools.create_animation("A magic staff glowing inside an obsidian cave.", "halo_staff")
        tools.join_generation()
        animation_id = re.search(r"Animation ID: '([^']+)'", result).group(1)

        self.assertIn("Playing layered animation", tools.play_animation(animation_id))
        animation = canvas_state_service.get("halo_canvas").get_latest_state()["animation"]
        self.assertEqual(animation["type"], "layered")
        self.assertEqual(animation["layers"][1]["effect"], "light_halo")
        self.assertEqual(animation["layers"][2]["effect"], "dark_halo")

    @patch("tools.image.image_tool.get_image_provider")
    def test_create_animation_uses_ghostly_effect(self, mock_get_provider):
        image_provider = MagicMock()
        image_provider.generate.return_value = ImageGenerationResult(
            image_bytes=fake_image_bytes(), mime_type="image/jpeg", provider="base", model="base-model"
        )
        layered_provider = MagicMock()
        layered_provider.model = "fal-ai/qwen-image-layered"
        layered_provider.decompose.return_value = LayeredImageResult(
            images=[(fake_image_bytes(), "image/png")] * 3, request_id="qwen-3", usage={"seed": 15}
        )
        planning_provider = MagicMock()
        technique_resp = MagicMock(parsed={"technique": "layered", "reasoning": "ethereal apparition"}, provider="p", model="m", request_id="1", usage={})
        layered_resp = MagicMock(
            parsed={
                "background": {"description": "haunted graveyard", "effect": "none"},
                "subject": {"description": "phantom phantom apparition", "effect": "ghostly"},
            },
            provider="planner", model="planner-model", request_id="planner-3", usage={"tokens": 25}
        )
        planning_provider.generate.side_effect = [technique_resp, layered_resp]

        canvas_state_service = CanvasStateService(self.manager)
        image_tools = self.make_image_tools(self.config, "ghostly_canvas", self.manager, canvas_state_service=canvas_state_service)
        tools = self.make_animation_tools(image_tools, image_provider, planning_provider, layered_provider, {"cooldown_duration": 0})

        result = tools.create_animation("A phantom apparition in a haunted graveyard.", "ghost_scene")
        tools.join_generation()
        animation_id = re.search(r"Animation ID: '([^']+)'", result).group(1)

        self.assertIn("Playing layered animation", tools.play_animation(animation_id))
        animation = canvas_state_service.get("ghostly_canvas").get_latest_state()["animation"]
        self.assertEqual(animation["type"], "layered")
        self.assertEqual(animation["layers"][1]["effect"], "ghostly")

    @patch("tools.image.image_tool.get_image_provider")
    def test_create_animation_uses_reflective_effect(self, mock_get_provider):
        image_provider = MagicMock()
        image_provider.generate.return_value = ImageGenerationResult(
            image_bytes=fake_image_bytes(), mime_type="image/jpeg", provider="base", model="base-model"
        )
        layered_provider = MagicMock()
        layered_provider.model = "fal-ai/qwen-image-layered"
        layered_provider.decompose.return_value = LayeredImageResult(
            images=[(fake_image_bytes(), "image/png")] * 3, request_id="qwen-4", usage={"seed": 20}
        )
        planning_provider = MagicMock()
        technique_resp = MagicMock(parsed={"technique": "layered", "reasoning": "shiny metallic surface"}, provider="p", model="m", request_id="1", usage={})
        layered_resp = MagicMock(
            parsed={
                "background": {"description": "armory wall", "effect": "none"},
                "subject": {"description": "polished steel shield", "effect": "reflective"},
            },
            provider="planner", model="planner-model", request_id="planner-4", usage={"tokens": 20}
        )
        planning_provider.generate.side_effect = [technique_resp, layered_resp]

        canvas_state_service = CanvasStateService(self.manager)
        image_tools = self.make_image_tools(self.config, "reflective_canvas", self.manager, canvas_state_service=canvas_state_service)
        tools = self.make_animation_tools(image_tools, image_provider, planning_provider, layered_provider, {"cooldown_duration": 0})

        result = tools.create_animation("A polished steel shield hanging on an armory wall.", "shiny_shield")
        tools.join_generation()
        animation_id = re.search(r"Animation ID: '([^']+)'", result).group(1)

        self.assertIn("Playing layered animation", tools.play_animation(animation_id))
        animation = canvas_state_service.get("reflective_canvas").get_latest_state()["animation"]
        self.assertEqual(animation["type"], "layered")
        self.assertEqual(animation["layers"][1]["effect"], "reflective")

    @patch("tools.image.image_tool.get_image_provider")
    def test_create_animation_uses_energy_blast_effect(self, mock_get_provider):
        image_provider = MagicMock()
        image_provider.generate.return_value = ImageGenerationResult(
            image_bytes=fake_image_bytes(), mime_type="image/jpeg", provider="base", model="base-model"
        )
        layered_provider = MagicMock()
        layered_provider.model = "fal-ai/qwen-image-layered"
        layered_provider.decompose.return_value = LayeredImageResult(
            images=[(fake_image_bytes(), "image/png")] * 3, request_id="qwen-5", usage={"seed": 25}
        )
        planning_provider = MagicMock()
        technique_resp = MagicMock(parsed={"technique": "layered", "reasoning": "laser beam energy blast"}, provider="p", model="m", request_id="1", usage={})
        layered_resp = MagicMock(
            parsed={
                "background": {"description": "deep space", "effect": "none"},
                "subject": {"description": "blazing laser blast beam", "effect": "energy_blast"},
            },
            provider="planner", model="planner-model", request_id="planner-5", usage={"tokens": 20}
        )
        planning_provider.generate.side_effect = [technique_resp, layered_resp]

        canvas_state_service = CanvasStateService(self.manager)
        image_tools = self.make_image_tools(self.config, "energy_blast_canvas", self.manager, canvas_state_service=canvas_state_service)
        tools = self.make_animation_tools(image_tools, image_provider, planning_provider, layered_provider, {"cooldown_duration": 0})

        result = tools.create_animation("A glowing laser beam firing across deep space.", "laser_beam")
        tools.join_generation()
        animation_id = re.search(r"Animation ID: '([^']+)'", result).group(1)

        self.assertIn("Playing layered animation", tools.play_animation(animation_id))
        animation = canvas_state_service.get("energy_blast_canvas").get_latest_state()["animation"]
        self.assertEqual(animation["type"], "layered")
        self.assertEqual(animation["layers"][1]["effect"], "energy_blast")

    @patch("tools.image.image_tool.get_image_provider")
    def test_create_triframe_animation_outputs_triframe_json(self, mock_get_provider):
        image_provider = MagicMock()
        image_provider.generate.return_value = ImageGenerationResult(
            image_bytes=fake_image_bytes(), mime_type="image/jpeg", provider="fake", model="fake-model"
        )
        text_provider = MagicMock()
        technique_resp = MagicMock(parsed={"technique": "triframe", "reasoning": "complex motion"}, provider="p", model="m", request_id="1", usage={})
        triframe_resp = MagicMock(
            parsed={
                "base_frame": BASE_FRAME,
                "second_frame_change": SECOND_FRAME_CHANGE,
                "third_frame_change": THIRD_FRAME_CHANGE,
            },
            provider="p", model="m", request_id="2", usage={}
        )
        text_provider.generate.side_effect = [technique_resp, triframe_resp]

        image_tools = self.make_image_tools(self.config, "tri_json_test", self.manager)
        animation_tools = self.make_animation_tools(image_tools, image_provider, text_provider, MagicMock())

        result = animation_tools.create_animation("A hero running across a bridge.", "hero_run")
        animation_tools.join_generation()

        animation_id = re.search(r"Animation ID: '([^']+)'", result).group(1)
        manifest_path = os.path.join(animation_tools.animations_dir, animation_id, "triframe.json")
        self.assertTrue(os.path.exists(manifest_path))

        with open(manifest_path, encoding="utf-8") as stream:
            manifest = __import__("json").load(stream)
        self.assertEqual(manifest["type"], "triframe")
        self.assertEqual(len(manifest["frames"]), 3)
        self.assertEqual(manifest["scene_prompt"], "A hero running across a bridge.")

    @patch("tools.image.image_tool.get_image_provider")
    def test_browse_animations_returns_saved_animations(self, mock_get_provider):
        image_provider = MagicMock()
        image_provider.generate.return_value = ImageGenerationResult(
            image_bytes=fake_image_bytes(), mime_type="image/jpeg", provider="fake", model="fake-model"
        )
        text_provider = MagicMock()
        technique_resp = MagicMock(parsed={"technique": "triframe", "reasoning": "complex motion"}, provider="p", model="m", request_id="1", usage={})
        triframe_resp = MagicMock(
            parsed={
                "base_frame": BASE_FRAME,
                "second_frame_change": SECOND_FRAME_CHANGE,
                "third_frame_change": THIRD_FRAME_CHANGE,
            },
            provider="p", model="m", request_id="2", usage={}
        )
        text_provider.generate.side_effect = [technique_resp, triframe_resp]

        image_tools = self.make_image_tools(self.config, "browse_test", self.manager)
        animation_tools = self.make_animation_tools(image_tools, image_provider, text_provider, MagicMock())

        animation_tools.create_animation("A hero running across a bridge.", "hero_run")
        animation_tools.join_generation()

        animations = animation_tools.browse_animations()
        self.assertEqual(len(animations), 1)
        self.assertEqual(animations[0]["type"], "triframe")
        self.assertEqual(animations[0]["scene_prompt"], "A hero running across a bridge.")
        self.assertEqual(set(animations[0]), {"id", "type", "scene_prompt"})

    @patch("tools.image.image_tool.get_image_provider")
    def test_create_animation_cycle_cooldown_replaces_single_flight(self, mock_get_provider):
        started = threading.Event()
        release = threading.Event()
        planner = MagicMock()
        technique_resp = MagicMock(
            parsed={"technique": "layered", "reasoning": "backdrop"},
            provider="p",
            model="m",
            request_id="1",
            usage={},
        )
        layer_resp = MagicMock(
            parsed={
                "background": "A traveler under stars.",
                "layers": [
                    {"description": "A silhouette traveler walking", "effect": "pan_left"},
                    {"description": "Gently twinkling stars", "effect": "halo"},
                ],
            },
            provider="p",
            model="m",
            request_id="2",
            usage={},
        )
        call_count = 0

        def plan(_request):
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                started.set()
                release.wait(timeout=2)
                return technique_resp
            return layer_resp

        planner.generate.side_effect = plan
        image_provider = MagicMock()
        image_provider.generate.return_value = ImageGenerationResult(
            image_bytes=fake_image_bytes(),
            mime_type="image/jpeg",
            provider="mock-image",
            model="mock-v1",
        )
        layered_provider = MagicMock(model="fal-ai/qwen-image-layered")
        layered_provider.decompose.return_value = MagicMock(
            images=[
                (fake_image_bytes(), "image/png"),
                (fake_image_bytes(), "image/png"),
            ],
            request_id="req-layered",
            usage={},
        )
        image_tools = self.make_image_tools(self.config, "single_flight", self.manager)
        tools = self.make_animation_tools(image_tools, image_provider, planner, layered_provider, {"cooldown_duration": 10.0})
        first_result = []
        first = threading.Thread(target=lambda: first_result.append(tools.create_animation("A traveler under stars.", "traveler")))
        first.start()
        self.assertTrue(started.wait(timeout=1))

        second_result = tools.create_animation("A second scene.", "second_scene")
        self.assertEqual(second_result, "Tool 'create_animation' scheduled for next cycle when cooldown expires.")
        release.set()
        first.join(timeout=2)
        tools.join_generation(timeout=2)
        self.assertIn("generation started", first_result[0])
        tools.cancel_pending_cycle_call("create_animation")


    def test_animation_layer_accepts_twist_and_bend_effects(self):
        from tools.animation_tool import AnimationLayer
        layer_twist = AnimationLayer(description="a spinning magic portal", effect="twist")
        self.assertEqual(layer_twist.effect, "twist")
        layer_bend = AnimationLayer(description="a flexing reed", effect="bend")
        self.assertEqual(layer_bend.effect, "bend")
        layer_mirage = AnimationLayer(description="a fiery campfire flame and smoky atmosphere", effect="mirage")
        self.assertEqual(layer_mirage.effect, "mirage")
        layer_eb = AnimationLayer(description="laser blast beam", effect="energy_blast")
        self.assertEqual(layer_eb.effect, "energy_blast")

    def test_plan_animation_technique_with_provider_guidance(self):
        text_provider = MagicMock()
        text_provider.generate.return_value.parsed = {
            "technique": "triframe",
            "reasoning": "complex character walk sequence",
        }
        text_provider.generate.return_value.provider = "test-provider"
        text_provider.generate.return_value.model = "test-model"
        text_provider.generate.return_value.request_id = "req-1"
        text_provider.generate.return_value.usage = {"prompt_tokens": 15}

        technique, debug = AnimationTools.plan_animation_technique_with_provider(
            text_provider, "A wizard walking and casting a spell."
        )

        self.assertEqual(technique, "triframe")
        self.assertEqual(debug["reasoning"], "complex character walk sequence")
        request = text_provider.generate.call_args.args[0]
        self.assertIn("motions and transitions", request.prompt)
        self.assertIn("scenic backdrops", request.prompt)
        self.assertIn("high energy single moment climaxes", request.prompt)

    def test_decomposition_prompt_format(self):
        plan = [
            {"name": "background", "description": "distant sky"},
            {"name": "subject", "description": "hero on cliff"},
            {"name": "foreground", "description": "swaying leaves"},
        ]
        prompt = AnimationTools._decomposition_prompt("A hero on a cliff.", plan)
        self.assertEqual(prompt, "background: distant sky\nsubject: hero on cliff\nforeground: swaying leaves")
        self.assertNotIn("RGBA", prompt)
        self.assertNotIn("ordered", prompt)
        self.assertNotIn("back to front", prompt)

    @patch("tools.image.image_tool.get_image_provider")
    def test_on_animation_ready_notifies_callback_for_triframe(self, mock_get_provider):
        image_provider = MagicMock()
        image_provider.generate.return_value = ImageGenerationResult(
            image_bytes=fake_image_bytes(), mime_type="image/jpeg", provider="fake", model="fake-model"
        )
        text_provider = MagicMock()
        technique_resp = MagicMock(parsed={"technique": "triframe", "reasoning": "motion"}, provider="p", model="m", request_id="1", usage={})
        triframe_resp = MagicMock(
            parsed={
                "base_frame": BASE_FRAME,
                "second_frame_change": SECOND_FRAME_CHANGE,
                "third_frame_change": THIRD_FRAME_CHANGE,
            },
            provider="p", model="m", request_id="2", usage={}
        )
        text_provider.generate.side_effect = [technique_resp, triframe_resp]

        image_tools = self.make_image_tools(self.config, "tri_callback", self.manager)
        animation_tools = self.make_animation_tools(image_tools, image_provider, text_provider, MagicMock())

        ready_notifications = []
        animation_tools.on_animation_ready = lambda anim_id, technique: ready_notifications.append((anim_id, technique))
        completed_animations = []
        animation_tools.on_animation_created = completed_animations.append

        result = animation_tools.create_animation("A hero running across a bridge.", "hero_run")
        animation_tools.join_generation()

        animation_id = re.search(r"Animation ID: '([^']+)'", result).group(1)
        self.assertEqual(len(ready_notifications), 1)
        self.assertEqual(ready_notifications[0], (animation_id, "triframe"))
        self.assertEqual(completed_animations, [animation_id])

    @patch("tools.image.image_tool.get_image_provider")
    def test_on_animation_ready_notifies_callback_for_layered(self, mock_get_provider):
        image_provider = MagicMock()
        image_provider.generate.return_value = ImageGenerationResult(
            image_bytes=fake_image_bytes(), mime_type="image/jpeg", provider="base", model="base-model"
        )
        layered_provider = MagicMock()
        layered_provider.model = "fal-ai/qwen-image-layered"
        layered_provider.decompose.return_value = LayeredImageResult(
            images=[(fake_image_bytes(), "image/png")] * 3, request_id="qwen-1", usage={"seed": 8}
        )
        planning_provider = MagicMock()
        technique_resp = MagicMock(parsed={"technique": "layered", "reasoning": "scenic backdrop"}, provider="p", model="m", request_id="1", usage={})
        layered_resp = MagicMock(
            parsed={
                "background": {"description": "distant sky and cliff", "effect": "none"},
                "subject": {"description": "the hero on the cliff", "effect": "pulse"},
                "foreground": {"description": "foreground leaves", "effect": "sway"},
            },
            provider="planner", model="planner-model", request_id="planner-1", usage={"tokens": 42}
        )
        planning_provider.generate.side_effect = [technique_resp, layered_resp]

        image_tools = self.make_image_tools(self.config, "layered_callback", self.manager)
        tools = self.make_animation_tools(image_tools, image_provider, planning_provider, layered_provider, {"cooldown_duration": 0})

        ready_notifications = []
        tools.on_animation_ready = lambda anim_id, technique: ready_notifications.append((anim_id, technique))
        completed_animations = []
        tools.on_animation_created = completed_animations.append

        result = tools.create_animation("A hero on a scenic cliff.", "cliff")
        tools.join_generation()

        animation_id = re.search(r"Animation ID: '([^']+)'", result).group(1)
        self.assertEqual(len(ready_notifications), 1)
        self.assertEqual(ready_notifications[0], (animation_id, "layered"))
        self.assertEqual(completed_animations, [animation_id])

    @patch("tools.image.image_tool.get_image_provider")
    def test_create_animation_uses_video_technique(self, mock_get_provider):
        image_provider = MagicMock()
        video_provider = MagicMock()
        video_provider.generate.return_value = VideoGenerationResult(
            video_bytes=fake_video_bytes(),
            mime_type="video/mp4",
            provider="fal-minimax-h3-turbo",
            model="fal-ai/minimax-h3-turbo/text-to-video",
            request_id="vid-req-1",
            usage={"inference": 1.2},
            video_url="https://fal.media/dragon_flight.mp4",
        )
        planning_provider = MagicMock()
        technique_resp = MagicMock(
            parsed={"technique": "video", "reasoning": "cinematic action and fluid continuous motion"},
            provider="p", model="m", request_id="1", usage={},
        )
        planning_provider.generate.return_value = technique_resp

        canvas_state_service = CanvasStateService(self.manager)
        image_tools = self.make_image_tools(self.config, "video_test_theater", self.manager, canvas_state_service=canvas_state_service)
        tools = self.make_animation_tools(
            image_tools, image_provider, planning_provider, MagicMock(),
            {"cooldown_duration": 0}, video_provider=video_provider,
        )

        result = tools.create_animation("A dragon soaring through stormy clouds.", "dragon_storm")
        tools.join_generation()

        animation_id = re.search(r"Animation ID: '([^']+)'", result).group(1)
        self.assertEqual(video_provider.generate.call_count, 1)
        request = video_provider.generate.call_args[0][0]
        self.assertIn("dragon soaring", request.prompt.lower())
        self.assertEqual(request.prompt, "A dragon soaring through stormy clouds.\n\nStyle: loopable")
        self.assertEqual(request.video_duration_seconds, 5)

        # Verify folder structure under animations directory
        anim_folder = os.path.join(tools.animations_dir, animation_id)
        self.assertTrue(os.path.isdir(anim_folder))
        video_file = os.path.join(anim_folder, "video.mp4")
        self.assertTrue(os.path.isfile(video_file))
        with open(video_file, "rb") as f:
            self.assertEqual(f.read(), fake_video_bytes())

        manifest_file = os.path.join(anim_folder, "video.json")
        self.assertTrue(os.path.isfile(manifest_file))
        with open(manifest_file, "r", encoding="utf-8") as f:
            manifest = __import__("json").load(f)
        self.assertEqual(manifest["type"], "video")
        self.assertEqual(manifest["id"], animation_id)
        self.assertEqual(manifest["video_url"], "https://fal.media/dragon_flight.mp4")
        self.assertEqual(manifest["video_duration_seconds"], 5)
        self.assertNotIn("duration", manifest)
        self.assertNotIn("duration_seconds", manifest)
        self.assertTrue(manifest["loop"])
        self.assertTrue(manifest["muted"])
        video_path = tools.visual.resolve_image_path(f"{animation_id}_video")
        self.assertIsNotNone(video_path)
        self.assertTrue(os.path.exists(video_path))

    @patch("tools.image.image_tool.get_image_provider")
    def test_play_video_animation_publishes_to_canvas_state(self, mock_get_provider):
        image_provider = MagicMock()
        video_provider = MagicMock()
        video_provider.generate.return_value = VideoGenerationResult(
            video_bytes=fake_video_bytes(),
            mime_type="video/mp4",
            provider="fal-minimax-h3-turbo",
            model="fal-ai/minimax-h3-turbo/text-to-video",
            request_id="vid-req-2",
            usage={},
            video_url="https://fal.media/ocean.mp4",
        )
        planning_provider = MagicMock()
        planning_provider.generate.return_value = MagicMock(
            parsed={"technique": "video", "reasoning": "continuous waves"},
            provider="p", model="m", request_id="1", usage={},
        )

        canvas_state_service = CanvasStateService(self.manager)
        image_tools = self.make_image_tools(self.config, "video_canvas_theater", self.manager, canvas_state_service=canvas_state_service)
        tools = self.make_animation_tools(
            image_tools, image_provider, planning_provider, MagicMock(),
            {"cooldown_duration": 0}, video_provider=video_provider,
        )

        result = tools.create_animation("Ocean waves crashing on rocks.", "ocean_waves")
        tools.join_generation()
        animation_id = re.search(r"Animation ID: '([^']+)'", result).group(1)

        play_msg = tools.play_animation(animation_id)
        self.assertIn("Playing video animation", play_msg)

        state = canvas_state_service.get("video_canvas_theater").get_latest_state()
        self.assertIn("animation", state)
        self.assertEqual(state["animation"]["type"], "video")
        self.assertEqual(state["animation"]["id"], animation_id)
        self.assertEqual(state["animation"]["video_url"], "https://fal.media/ocean.mp4")

    @patch("tools.image.image_tool.get_image_provider")
    def test_on_animation_ready_notifies_callback_for_video(self, mock_get_provider):
        image_provider = MagicMock()
        video_provider = MagicMock()
        video_provider.generate.return_value = VideoGenerationResult(
            video_bytes=fake_video_bytes(),
            mime_type="video/mp4",
            provider="fal-minimax-h3-turbo",
            model="fal-ai/minimax-h3-turbo/text-to-video",
            request_id="vid-req-3",
            usage={},
            video_url="https://fal.media/video3.mp4",
        )
        planning_provider = MagicMock()
        planning_provider.generate.return_value = MagicMock(
            parsed={"technique": "video", "reasoning": "continuous video"},
            provider="p", model="m", request_id="1", usage={},
        )

        image_tools = self.make_image_tools(self.config, "video_callback_theater", self.manager)
        tools = self.make_animation_tools(
            image_tools, image_provider, planning_provider, MagicMock(),
            {"cooldown_duration": 0}, video_provider=video_provider,
        )

        ready_notifications = []
        tools.on_animation_ready = lambda anim_id, technique: ready_notifications.append((anim_id, technique))
        completed_animations = []
        tools.on_animation_created = completed_animations.append

        result = tools.create_animation("Fast sports car racing.", "race_car")
        tools.join_generation()

        animation_id = re.search(r"Animation ID: '([^']+)'", result).group(1)
        self.assertEqual(len(ready_notifications), 1)
        self.assertEqual(ready_notifications[0], (animation_id, "video"))
        self.assertEqual(completed_animations, [animation_id])

    @patch("tools.image.image_tool.get_image_provider")
    def test_failed_animation_does_not_notify_completion_callback(self, mock_get_provider):
        image_tools = self.make_image_tools(self.config, "failed_video_callback", self.manager)
        video_provider = MagicMock()
        video_provider.generate.side_effect = RuntimeError("provider unavailable")
        tools = self.make_animation_tools(
            image_tools,
            MagicMock(),
            MagicMock(),
            MagicMock(),
            {"forced_technique": "video", "cooldown_duration": 0},
            video_provider=video_provider,
        )
        completed_animations = MagicMock()
        tools.on_animation_created = completed_animations

        tools.create_animation("A storm over the sea.", "storm")
        tools.join_generation()

        completed_animations.assert_not_called()

    @patch("tools.image.image_tool.get_image_provider")
    def test_browse_animations_returns_video_animations(self, mock_get_provider):
        image_provider = MagicMock()
        video_provider = MagicMock()
        video_provider.generate.return_value = VideoGenerationResult(
            video_bytes=fake_video_bytes(),
            mime_type="video/mp4",
            provider="fal-minimax-h3-turbo",
            model="fal-ai/minimax-h3-turbo/text-to-video",
            request_id="vid-req-4",
            usage={},
            video_url="https://fal.media/browse.mp4",
        )
        planning_provider = MagicMock()
        planning_provider.generate.return_value = MagicMock(
            parsed={"technique": "video", "reasoning": "video action"},
            provider="p", model="m", request_id="1", usage={},
        )

        image_tools = self.make_image_tools(self.config, "video_browse_theater", self.manager)
        tools = self.make_animation_tools(
            image_tools, image_provider, planning_provider, MagicMock(),
            {"cooldown_duration": 0}, video_provider=video_provider,
        )

        tools.create_animation("A spaceship entering hyperdrive.", "hyperspace")
        tools.join_generation()

        animations = tools.browse_animations()
        video_anims = [a for a in animations if a["type"] == "video"]
        self.assertEqual(len(video_anims), 1)
        self.assertEqual(video_anims[0]["scene_prompt"], "A spaceship entering hyperdrive.")
        self.assertEqual(set(video_anims[0]), {"id", "type", "scene_prompt"})

    @patch("tools.image.image_tool.get_image_provider")
    def test_create_animation_forced_technique_video_bypasses_classification(self, mock_get_provider):
        image_provider = MagicMock()
        video_provider = MagicMock()
        video_provider.generate.return_value = VideoGenerationResult(
            video_bytes=fake_video_bytes(),
            mime_type="video/mp4",
            provider="fal-minimax-h3-turbo",
            model="fal-ai/minimax-h3-turbo/text-to-video",
            request_id="vid-req-forced",
            usage={},
            video_url="https://fal.media/forced.mp4",
        )
        planning_provider = MagicMock()

        image_tools = self.make_image_tools(self.config, "video_forced_theater", self.manager)
        tools = self.make_animation_tools(
            image_tools,
            image_provider,
            planning_provider,
            MagicMock(),
            {"forced_technique": "video", "cooldown_duration": 0},
            video_provider=video_provider,
        )

        result = tools.create_animation("A dynamic dragon flying.", "dragon_fly")
        tools.join_generation()

        self.assertIn("started", result)
        # Verify classification was completely bypassed (planning_provider.generate was never called)
        planning_provider.generate.assert_not_called()
        video_provider.generate.assert_called_once()

    @patch("tools.image.image_tool.get_image_provider")
    def test_create_animation_forced_technique_triframe_bypasses_classification(self, mock_get_provider):
        image_provider = MagicMock()
        image_provider.generate.return_value = ImageGenerationResult(
            image_bytes=fake_image_bytes(), mime_type="image/jpeg", provider="fake", model="fake-model"
        )
        planning_provider = MagicMock()
        triframe_resp = MagicMock()
        triframe_resp.parsed = {
            "base_frame": BASE_FRAME,
            "second_frame_change": SECOND_FRAME_CHANGE,
            "third_frame_change": THIRD_FRAME_CHANGE,
        }
        triframe_resp.provider = "planner"
        triframe_resp.model = "planner-model"
        triframe_resp.request_id = "p-1"
        triframe_resp.usage = {"tokens": 10}
        planning_provider.generate.return_value = triframe_resp

        video_provider = MagicMock()
        image_tools = self.make_image_tools(self.config, "triframe_forced_theater", self.manager)
        tools = self.make_animation_tools(
            image_tools,
            image_provider,
            planning_provider,
            MagicMock(),
            {"forced_technique": "triframe", "cooldown_duration": 0},
            video_provider=video_provider,
        )

        result = tools.create_animation("A runner on a track.", "runner")
        tools.join_generation()

        self.assertIn("started", result)
        # Technique planning was bypassed: planning_provider was called only once (for triframe frame planning)
        self.assertEqual(planning_provider.generate.call_count, 1)
        req = planning_provider.generate.call_args.args[0]
        self.assertIn("Plan a 3-frame looping animation", req.prompt)
        self.assertEqual(image_provider.generate.call_count, 3)
        video_provider.generate.assert_not_called()

    @patch("tools.image.image_tool.get_image_provider")
    def test_create_animation_forced_technique_config(self, mock_get_provider):
        image_provider = MagicMock()
        video_provider = MagicMock()
        video_provider.generate.return_value = VideoGenerationResult(
            video_bytes=fake_video_bytes(),
            mime_type="video/mp4",
            provider="fal-minimax-h3-turbo",
            model="fal-ai/minimax-h3-turbo/text-to-video",
            request_id="vid-req-nested",
            usage={},
            video_url="https://fal.media/nested.mp4",
        )
        planning_provider = MagicMock()

        image_tools = self.make_image_tools(self.config, "nested_forced_theater", self.manager)
        tools = self.make_animation_tools(
            image_tools,
            image_provider,
            planning_provider,
            MagicMock(),
            {"forced_technique": "video", "cooldown_duration": 0},
            video_provider=video_provider,
        )

        result = tools.create_animation("A comet streaks through space.", "comet")
        tools.join_generation()

        self.assertIn("started", result)
        planning_provider.generate.assert_not_called()
        video_provider.generate.assert_called_once()

    def test_apply_video_style_with_shared_visual_style(self):
        config = {
            "visuals": {
                "model": "gemini",
                "style": "watercolor impressionist",
            },
            "image_generation": {
                "cooldown_duration": 0,
            }
        }
        image_tools = self.make_image_tools(config, "video_style_test", self.manager)
        tools = self.make_animation_tools(image_tools, MagicMock(), MagicMock(), MagicMock(), {"cooldown_duration": 0})
        prompt = tools._apply_video_style("A lone castle on a cliff.")
        self.assertEqual(prompt, "A lone castle on a cliff.\n\nStyle: watercolor impressionist, loopable")

    def test_apply_video_style_without_style(self):
        config = {
            "visuals": {"model": "gemini"},
            "image_generation": {
                "cooldown_duration": 0,
            }
        }
        image_tools = self.make_image_tools(config, "video_style_none_test", self.manager)
        tools = self.make_animation_tools(image_tools, MagicMock(), MagicMock(), MagicMock(), {"cooldown_duration": 0})
        prompt = tools._apply_video_style("A lone castle on a cliff.")
        self.assertEqual(prompt, "A lone castle on a cliff.\n\nStyle: loopable")

    def test_apply_video_style_when_config_style_already_contains_loopable(self):
        config = {
            "visuals": {
                "model": "gemini",
                "style": "watercolor impressionist, loopable",
            },
            "image_generation": {
                "cooldown_duration": 0,
            }
        }
        image_tools = self.make_image_tools(config, "video_style_loopable_test", self.manager)
        tools = self.make_animation_tools(image_tools, MagicMock(), MagicMock(), MagicMock(), {"cooldown_duration": 0})
        prompt = tools._apply_video_style("A lone castle on a cliff.")
        self.assertEqual(prompt, "A lone castle on a cliff.\n\nStyle: watercolor impressionist, loopable")

    def test_apply_video_style_when_prompt_already_has_style(self):
        config = {
            "visuals": {
                "model": "gemini",
                "style": "watercolor impressionist",
            },
            "image_generation": {
                "cooldown_duration": 0,
            }
        }
        image_tools = self.make_image_tools(config, "video_style_override_test", self.manager)
        tools = self.make_animation_tools(image_tools, MagicMock(), MagicMock(), MagicMock(), {"cooldown_duration": 0})
        prompt = tools._apply_video_style("A lone castle on a cliff. Style: oil painting")
        self.assertEqual(prompt, "A lone castle on a cliff. Style: oil painting, loopable")

    def test_apply_video_style_when_prompt_already_has_style_and_loopable(self):
        config = {
            "visuals": {
                "model": "gemini",
                "style": "watercolor impressionist",
            },
            "image_generation": {
                "cooldown_duration": 0,
            }
        }
        image_tools = self.make_image_tools(config, "video_style_dup_test", self.manager)
        tools = self.make_animation_tools(image_tools, MagicMock(), MagicMock(), MagicMock(), {"cooldown_duration": 0})
        prompt = tools._apply_video_style("A lone castle on a cliff. Style: oil painting, loopable")
        self.assertEqual(prompt, "A lone castle on a cliff. Style: oil painting, loopable")

    @patch("tools.image.image_tool.get_image_provider")
    def test_create_animation_video_passes_shared_visual_style_and_loopable(self, mock_get_provider):
        image_provider = MagicMock()
        video_provider = MagicMock()
        video_provider.generate.return_value = VideoGenerationResult(
            video_bytes=fake_video_bytes(),
            mime_type="video/mp4",
            provider="fal-minimax-h3-turbo",
            model="fal-ai/minimax-h3-turbo/text-to-video",
            request_id="vid-styled",
            usage={},
            video_url="https://fal.media/styled.mp4",
        )
        planning_provider = MagicMock()

        config = {
            "visuals": {
                "model": "gemini",
                "style": "wistful and bygone glories",
            },
            "image_generation": {
                "cooldown_duration": 0,
            }
        }
        image_tools = self.make_image_tools(config, "video_style_flow_theater", self.manager)
        tools = self.make_animation_tools(
            image_tools,
            image_provider,
            planning_provider,
            MagicMock(),
            {"forced_technique": "video", "cooldown_duration": 0},
            video_provider=video_provider,
        )

        result = tools.create_animation("Ancient ruins under twin moons.", "ruins")
        tools.join_generation()

        self.assertIn("started", result)
        video_provider.generate.assert_called_once()
        request = video_provider.generate.call_args[0][0]
        self.assertEqual(
            request.prompt,
            "Ancient ruins under twin moons.\n\nStyle: wistful and bygone glories, loopable",
        )

    def test_create_animation_toggles_activity_without_an_image_tool(self):
        video_provider = MagicMock()
        video_provider.generate.return_value = VideoGenerationResult(
            video_bytes=b"fake-video-bytes",
            mime_type="video/mp4",
            provider="fal-minimax-h3-turbo",
            model="fal-ai/minimax-h3-turbo/text-to-video",
            request_id="vid-activity",
            usage={},
            video_url="https://fal.media/act.mp4",
        )
        canvas_state_service = MagicMock()
        canvas_state_service.visual.pinned = False
        theater = self.manager.theater("test_theater")
        theater.manager.get_theater_config = MagicMock(return_value={
            "visuals": {"model": "gemini"},
            "animation": {"forced_technique": "video", "cooldown_duration": 0},
        })
        tools = AnimationTools(
            theater,
            canvas_state_service,
            MagicMock(),
            MagicMock(),
            image_provider=MagicMock(),
            video_provider=video_provider,
            reference_manager=ReferenceManager(theater, story_state=canvas_state_service.story),
        )

        observed_activity = []
        original_set_activity = tools._set_canvas_activity

        def tracking_set_activity(active: bool) -> None:
            original_set_activity(active)
            observed_activity.append((active, tools.is_generating))

        tools._set_canvas_activity = tracking_set_activity

        tools.create_animation("A dragon over a castle.", "dragon")
        tools.join_generation()

        self.assertFalse(tools.is_generating)
        # Verify activity was turned on then off
        self.assertIn((True, True), observed_activity)
        self.assertIn((False, False), observed_activity)
        # Verify canvas_state_service received "animation" tool activity
        canvas_state_service.tool_response.set_activity.assert_any_call("animation", active=True)
        canvas_state_service.tool_response.set_activity.assert_any_call("animation", active=False)

    @patch("tools.image.image_tool.get_image_provider")
    def test_create_animation_video_duration_defaults_to_5s(self, mock_get_provider):
        image_provider = MagicMock()
        video_provider = MagicMock()
        video_provider.generate.return_value = VideoGenerationResult(
            video_bytes=fake_video_bytes(),
            mime_type="video/mp4",
            provider="fal-minimax-h3-turbo",
            model="fal-ai/minimax-h3-turbo/text-to-video",
            request_id="vid-dur-1",
            video_url="https://fal.media/5s_clip.mp4",
        )
        canvas_state_service = CanvasStateService(self.manager)
        image_tools = self.make_image_tools(self.config, "video_duration_theater", self.manager, canvas_state_service=canvas_state_service)
        tools = self.make_animation_tools(
            image_tools,
            image_provider,
            MagicMock(),
            MagicMock(),
            {"forced_technique": "video", "cooldown_duration": 0},
            video_provider=video_provider,
        )

        result = tools.create_animation("Aurora borealis shimmering across the night sky.", "aurora")
        tools.join_generation()

        animation_id = re.search(r"Animation ID: '([^']+)'", result).group(1)
        self.assertEqual(video_provider.generate.call_count, 1)
        request = video_provider.generate.call_args[0][0]
        self.assertEqual(request.video_duration_seconds, 5)

        manifest = tools._find_video_animation(animation_id)
        self.assertIsNotNone(manifest)
        self.assertEqual(manifest["video_duration_seconds"], 5)
        self.assertNotIn("duration", manifest)
        self.assertNotIn("duration_seconds", manifest)

        # Also verify playing the animation exposes duration in canvas state
        tools.play_animation(animation_id)
        state = canvas_state_service.get("video_duration_theater").get_latest_state()
        self.assertEqual(state["animation"]["type"], "video")
        self.assertEqual(state["animation"]["video_duration_seconds"], 5)
        self.assertNotIn("duration", state["animation"])
        self.assertNotIn("duration_seconds", state["animation"])

    @patch("tools.image.image_tool.get_image_provider")
    def test_create_animation_video_duration_configurable(self, mock_get_provider):
        image_provider = MagicMock()
        video_provider = MagicMock()
        video_provider.generate.return_value = VideoGenerationResult(
            video_bytes=fake_video_bytes(),
            mime_type="video/mp4",
            provider="fal-minimax-h3-turbo",
            model="fal-ai/minimax-h3-turbo/text-to-video",
            request_id="vid-dur-2",
            video_url="https://fal.media/10s_clip.mp4",
        )
        canvas_state_service = CanvasStateService(self.manager)
        image_tools = self.make_image_tools(self.config, "video_custom_dur_theater", self.manager, canvas_state_service=canvas_state_service)
        tools = self.make_animation_tools(
            image_tools,
            image_provider,
            MagicMock(),
            MagicMock(),
            {"forced_technique": "video", "video_duration_seconds": 10, "cooldown_duration": 0},
            video_provider=video_provider,
        )

        result = tools.create_animation("A slow-motion waterfall cascading over mossy rocks.", "waterfall")
        tools.join_generation()

        animation_id = re.search(r"Animation ID: '([^']+)'", result).group(1)
        self.assertEqual(video_provider.generate.call_count, 1)
        request = video_provider.generate.call_args[0][0]
        self.assertEqual(request.video_duration_seconds, 10)

        manifest = tools._find_video_animation(animation_id)
        self.assertIsNotNone(manifest)
        self.assertEqual(manifest["video_duration_seconds"], 10)
        self.assertNotIn("duration", manifest)
        self.assertNotIn("duration_seconds", manifest)

    @patch("tools.image.image_tool.get_image_provider")
    def test_create_animation_video_duration_from_nested_config(self, mock_get_provider):
        image_provider = MagicMock()
        video_provider = MagicMock()
        video_provider.generate.return_value = VideoGenerationResult(
            video_bytes=fake_video_bytes(),
            mime_type="video/mp4",
            provider="fal-minimax-h3-turbo",
            model="fal-ai/minimax-h3-turbo/text-to-video",
            request_id="vid-dur-3",
            video_url="https://fal.media/7s_clip.mp4",
        )
        image_tools = self.make_image_tools(self.config, "video_nested_dur_theater", self.manager)
        tools = self.make_animation_tools(
            image_tools,
            image_provider,
            MagicMock(),
            MagicMock(),
            {"forced_technique": "video", "video_duration_seconds": 7, "cooldown_duration": 0},
            video_provider=video_provider,
        )

        result = tools.create_animation("A shooting star blazing across the night.", "star")
        tools.join_generation()

        re.search(r"Animation ID: '([^']+)'", result).group(1)
        self.assertEqual(video_provider.generate.call_count, 1)
        request = video_provider.generate.call_args[0][0]
        self.assertEqual(request.video_duration_seconds, 7)

    @patch("tools.image.image_tool.get_image_provider")
    def test_play_animation_cycle_cooldown_schedules_and_updates(self, mock_get_provider):
        image_tools = self.make_image_tools(self.config, "cooldown_anim_play", self.manager)
        tools = self.make_animation_tools(
            image_tools, MagicMock(), MagicMock(), MagicMock(), {"cooldown_duration": 10.0}
        )
        tools._animations["anim_1"] = ["f1.jpg", "f2.jpg", "f3.jpg"]
        tools._animations["anim_2"] = ["f4.jpg", "f5.jpg", "f6.jpg"]
        tools._animations["anim_3"] = ["f7.jpg", "f8.jpg", "f9.jpg"]

        res1 = tools.play_animation("anim_1")
        self.assertIn("Playing animation", res1)

        res2 = tools.play_animation("anim_2")
        self.assertEqual(res2, "Tool 'play_animation' scheduled for next cycle when cooldown expires.")

        res3 = tools.play_animation("anim_3")
        self.assertEqual(res3, "Tool 'play_animation' parameters updated for next cycle.")

        pending = tools.get_pending_cycle_call("play_animation")
        self.assertIsNotNone(pending)
        self.assertEqual(pending["args"], ("anim_3",))

    @patch("tools.image.image_tool.get_image_provider")
    def test_create_animation_cycle_cooldown_schedules_and_updates(self, mock_get_provider):
        video_provider = MagicMock()
        video_provider.generate.return_value = VideoGenerationResult(
            video_bytes=b"video data",
            mime_type="video/mp4",
            provider="fal",
            model="fal-ai/minimax-video",
        )
        image_tools = self.make_image_tools(self.config, "cooldown_anim_create", self.manager)
        tools = self.make_animation_tools(
            image_tools,
            MagicMock(),
            MagicMock(),
            MagicMock(),
            {"forced_technique": "video", "cooldown_duration": 10.0},
            video_provider=video_provider,
        )

        res1 = tools.create_animation("first animation", "anim_first")
        self.assertIn("Animation generation started", res1)

        res2 = tools.create_animation("second animation", "anim_second")
        self.assertEqual(res2, "Tool 'create_animation' scheduled for next cycle when cooldown expires.")

        res3 = tools.create_animation("third animation", "anim_third")
        self.assertEqual(res3, "Tool 'create_animation' parameters updated for next cycle.")

        pending = tools.get_pending_cycle_call("create_animation")
        self.assertIsNotNone(pending)
        self.assertEqual(pending["args"], ("third animation", "anim_third"))
        tools.join_generation()
        tools.cancel_pending_cycle_call("create_animation")

    @patch("tools.image.image_tool.get_image_provider")
    def test_create_animation_auto_adds_reference_manager_references(self, mock_get_provider) -> None:
        image_provider = MagicMock()
        image_provider.generate.return_value = ImageGenerationResult(
            image_bytes=fake_image_bytes(),
            mime_type="image/jpeg",
            provider="mock-image",
            model="mock-v1",
        )
        text_provider = MagicMock()
        technique_resp = MagicMock(parsed={"technique": "triframe", "reasoning": "motion"}, provider="p", model="m", request_id="1", usage={})
        triframe_resp = MagicMock(
            parsed={
                "base_frame": "A hero stands in a courtyard.",
                "second_frame_change": "The hero lifts a hand.",
                "third_frame_change": "The hero lowers the hand.",
            },
            provider="p", model="m", request_id="2", usage={}
        )
        text_provider.generate.side_effect = [technique_resp, triframe_resp]

        reference_manager = make_reference_manager(self.manager.theater("reference_resolution"), story_state=StoryState())
        reference_manager.lookup_character.return_value = CharacterLookupResult(
            characters=[Character(name="hero", gender="nonbinary", image_reference="hero")]
        )

        image_tools = self.make_image_tools(self.config, "tri_frame_cm_auto", self.manager)
        reference_path = os.path.join(image_tools.reference_dir, "hero.png")
        Image.new("RGB", (10, 10), color="red").save(reference_path)
        image_tools._load_references()

        animation_tools = self.make_animation_tools(
            image_tools,
            image_provider,
            text_provider,
            MagicMock(),
            reference_manager=reference_manager,
        )

        # Caller provides no reference_images; ReferenceManager provides 'hero'
        animation_tools.create_animation("A hero stands in a courtyard.", "hero_stand")
        animation_tools.join_generation()

        requests = [call.args[0] for call in image_provider.generate.call_args_list]
        self.assertEqual(requests[0].references[0].name, "hero.png")

    @patch("tools.image.image_tool.get_image_provider")
    def test_create_animation_deduplicates_reference_manager_references(self, mock_get_provider) -> None:
        image_provider = MagicMock()
        image_provider.generate.return_value = ImageGenerationResult(
            image_bytes=fake_image_bytes(),
            mime_type="image/jpeg",
            provider="mock-image",
            model="mock-v1",
        )
        text_provider = MagicMock()
        technique_resp1 = MagicMock(parsed={"technique": "triframe", "reasoning": "motion"}, provider="p", model="m", request_id="1", usage={})
        triframe_resp1 = MagicMock(
            parsed={
                "base_frame": "A hero stands in a courtyard.",
                "second_frame_change": "The hero lifts a hand.",
                "third_frame_change": "The hero lowers the hand.",
            },
            provider="p", model="m", request_id="2", usage={}
        )
        technique_resp2 = MagicMock(parsed={"technique": "triframe", "reasoning": "motion"}, provider="p", model="m", request_id="3", usage={})
        triframe_resp2 = MagicMock(
            parsed={
                "base_frame": "A hero stands in a courtyard.",
                "second_frame_change": "The hero lifts a hand.",
                "third_frame_change": "The hero lowers the hand.",
            },
            provider="p", model="m", request_id="4", usage={}
        )
        text_provider.generate.side_effect = [technique_resp1, triframe_resp1, technique_resp2, triframe_resp2]

        reference_manager = make_reference_manager(self.manager.theater("reference_resolution"), story_state=StoryState())
        reference_manager.lookup_character.return_value = CharacterLookupResult(
            characters=[Character(name="hero", gender="nonbinary", image_reference="hero")]
        )

        image_tools = self.make_image_tools(self.config, "tri_frame_cm_dedup", self.manager)
        reference_path = os.path.join(image_tools.reference_dir, "hero.png")
        Image.new("RGB", (10, 10), color="red").save(reference_path)
        image_tools._load_references()

        animation_tools = self.make_animation_tools(
            image_tools,
            image_provider,
            text_provider,
            MagicMock(),
            reference_manager=reference_manager,
        )

        # 1. Caller provides 'hero' by alias -> should deduplicate
        animation_tools.create_animation("A hero stands in a courtyard.", "hero_stand1", reference_images="hero")
        animation_tools.join_generation()

        requests1 = [call.args[0] for call in image_provider.generate.call_args_list]
        # Frame 1 has no previous frame, only the deduplicated provider references
        self.assertEqual(len(requests1[0].references), 1)
        self.assertEqual(requests1[0].references[0].name, "hero.png")

        image_provider.generate.reset_mock()

        # 2. Caller provides direct path -> should deduplicate by resolved path
        animation_tools.create_animation("A hero stands in a courtyard.", "hero_stand2", reference_images=reference_path)
        animation_tools.join_generation()

        requests2 = [call.args[0] for call in image_provider.generate.call_args_list]
        self.assertEqual(len(requests2[0].references), 1)
        self.assertEqual(requests2[0].references[0].name, "hero.png")

    @patch("tools.image.image_tool.get_image_provider")
    def test_create_animation_reference_manager_reference_overrides_caller_reference(self, mock_get_provider) -> None:
        image_provider = MagicMock()
        image_provider.generate.return_value = ImageGenerationResult(
            image_bytes=fake_image_bytes(),
            mime_type="image/jpeg",
            provider="mock-image",
            model="mock-v1",
        )
        text_provider = MagicMock()
        technique_resp = MagicMock(parsed={"technique": "triframe", "reasoning": "motion"}, provider="p", model="m", request_id="1", usage={})
        triframe_resp = MagicMock(
            parsed={
                "base_frame": "A hero stands in a courtyard.",
                "second_frame_change": "The hero lifts a hand.",
                "third_frame_change": "The hero lowers the hand.",
            },
            provider="p", model="m", request_id="2", usage={}
        )
        text_provider.generate.side_effect = [technique_resp, triframe_resp]

        reference_manager = make_reference_manager(self.manager.theater("reference_resolution"), story_state=StoryState())
        reference_manager.lookup_character.return_value = CharacterLookupResult(
            characters=[Character(name="hero", gender="nonbinary", image_reference="hero")]
        )
        reference_manager.get_character_references.return_value = ["hero", "villain"]

        image_tools = self.make_image_tools(self.config, "tri_frame_cm_override", self.manager)
        hero_path = os.path.join(image_tools.reference_dir, "hero.png")
        villain_path = os.path.join(image_tools.reference_dir, "villain.png")
        Image.new("RGB", (10, 10), color="green").save(hero_path)
        Image.new("RGB", (10, 10), color="purple").save(villain_path)
        image_tools._load_references()

        animation_tools = self.make_animation_tools(
            image_tools,
            image_provider,
            text_provider,
            MagicMock(),
            reference_manager=reference_manager,
        )

        # Caller provides 'villain'; ReferenceManager matches 'hero' from prompt -> 'hero' overrides 'villain'
        animation_tools.create_animation("A hero stands in a courtyard.", "hero_stand3", reference_images="villain")
        animation_tools.join_generation()

        requests = [call.args[0] for call in image_provider.generate.call_args_list]
        self.assertEqual(len(requests[0].references), 1)
        self.assertEqual(requests[0].references[0].name, "hero.png")

    @patch("tools.image.image_tool.get_image_provider")
    def test_create_animation_preserves_location_reference_when_character_acquired(self, mock_get_provider) -> None:
        image_provider = MagicMock()
        image_provider.generate.return_value = ImageGenerationResult(
            image_bytes=fake_image_bytes(),
            mime_type="image/jpeg",
            provider="mock-image",
            model="mock-v1",
        )
        text_provider = MagicMock()
        technique_resp = MagicMock(parsed={"technique": "triframe", "reasoning": "motion"}, provider="p", model="m", request_id="1", usage={})
        triframe_resp = MagicMock(
            parsed={
                "base_frame": "A hero stands in a courtyard.",
                "second_frame_change": "The hero lifts a hand.",
                "third_frame_change": "The hero lowers the hand.",
            },
            provider="p", model="m", request_id="2", usage={}
        )
        text_provider.generate.side_effect = [technique_resp, triframe_resp]

        reference_manager = make_reference_manager(self.manager.theater("reference_resolution"), story_state=StoryState())
        reference_manager.lookup_character.return_value = CharacterLookupResult(
            characters=[Character(name="hero", gender="nonbinary", image_reference="hero")]
        )
        reference_manager.get_character_references.return_value = ["hero"]

        image_tools = self.make_image_tools(self.config, "tri_frame_cm_loc_preserve", self.manager)
        hero_path = os.path.join(image_tools.reference_dir, "hero.png")
        courtyard_path = os.path.join(image_tools.reference_dir, "castle_courtyard.png")
        Image.new("RGB", (10, 10), color="green").save(hero_path)
        Image.new("RGB", (10, 10), color="blue").save(courtyard_path)
        image_tools._load_references()

        animation_tools = self.make_animation_tools(
            image_tools,
            image_provider,
            text_provider,
            MagicMock(),
            reference_manager=reference_manager,
        )

        # Prompt acquires 'hero'; caller supplies 'hero' (char ref) AND 'castle_courtyard' (location ref)
        # -> 'hero' overridden/deduplicated, 'castle_courtyard' preserved!
        animation_tools.create_animation("A hero stands in a courtyard.", "hero_stand4", reference_images=["hero", "castle_courtyard"])
        animation_tools.join_generation()

        requests = [call.args[0] for call in image_provider.generate.call_args_list]
        self.assertEqual(len(requests[0].references), 2)
        ref_names = [r.name for r in requests[0].references]
        self.assertIn("hero.png", ref_names)
        self.assertIn("castle_courtyard.png", ref_names)


    @patch("tools.image.image_tool.get_image_provider")
    def test_create_animation_no_character_match_in_prompt_does_not_pull_references(self, mock_get_provider) -> None:
        image_provider = MagicMock()
        image_provider.generate.return_value = ImageGenerationResult(
            image_bytes=fake_image_bytes(),
            mime_type="image/jpeg",
            provider="mock-image",
            model="mock-v1",
        )
        text_provider = MagicMock()
        technique_resp = MagicMock(parsed={"technique": "triframe", "reasoning": "motion"}, provider="p", model="m", request_id="1", usage={})
        triframe_resp = MagicMock(
            parsed={
                "base_frame": "A waterfall flows over rocks.",
                "second_frame_change": "The water rushes faster.",
                "third_frame_change": "Mist rises from the base.",
            },
            provider="p", model="m", request_id="2", usage={}
        )
        text_provider.generate.side_effect = [technique_resp, triframe_resp]

        reference_manager = make_reference_manager(self.manager.theater("reference_resolution"), story_state=StoryState())
        reference_manager.lookup_character.return_value = CharacterLookupResult(characters=[], player=None)

        image_tools = self.make_image_tools(self.config, "tri_frame_cm_no_match", self.manager)
        animation_tools = self.make_animation_tools(
            image_tools,
            image_provider,
            text_provider,
            MagicMock(),
            reference_manager=reference_manager,
        )

        animation_tools.create_animation("A waterfall flows over rocks.", "waterfall_anim")
        animation_tools.join_generation()

        reference_manager.lookup_character.assert_called_with("A waterfall flows over rocks.", name_only=True)
        requests = [call.args[0] for call in image_provider.generate.call_args_list]
        self.assertEqual(len(requests[0].references), 0)

    @patch("tools.image.image_tool.get_image_provider")
    def test_create_animation_video_with_references_creates_scene_image_for_starting_frame(self, mock_get_provider):
        image_tools = self.make_image_tools(self.config, "video_references_theater", self.manager)
        knight_path = os.path.join(image_tools.reference_dir, "knight.png")
        Image.new("RGB", (32, 32), color="purple").save(knight_path)
        image_tools._load_references()

        raw_scene_image = io.BytesIO()
        Image.new("RGB", (64, 64), color="cyan").save(raw_scene_image, format="PNG")
        raw_scene_bytes = raw_scene_image.getvalue()

        image_provider = MagicMock()
        image_provider.generate.return_value = ImageGenerationResult(
            image_bytes=raw_scene_bytes,
            mime_type="image/png",
            provider="mock-image-prov",
            model="mock-image-model",
        )

        video_provider = MagicMock()
        video_provider.generate.return_value = VideoGenerationResult(
            video_bytes=fake_video_bytes(),
            mime_type="video/mp4",
            provider="fal-minimax-h3-image-to-video",
            model="minimax/h3-max-turbo/image-to-video",
            request_id="vid-req-1",
            video_url="https://fal.media/knight_scene.mp4",
        )
        video_provider.model = "minimax/h3-max-turbo/image-to-video"

        created_images: list[str] = []
        ready_notifications: list[tuple[str, str]] = []

        animation_tools = self.make_animation_tools(
            image_tools,
            image_provider,
            MagicMock(),
            MagicMock(),
            {"forced_technique": "video", "cooldown_duration": 0},
            video_provider=video_provider,
        )
        animation_tools.on_image_created = lambda path: created_images.append(path)
        animation_tools.on_animation_ready = lambda anim_id, tech: ready_notifications.append((anim_id, tech))

        result = animation_tools.create_animation(
            "A brave knight standing on a cliff at sunset.",
            "knight_cliff",
            reference_images="knight",
        )
        animation_tools.join_generation()

        animation_id = re.search(r"Animation ID: '([^']+)'", result).group(1)

        # 1. Image provider should generate the scene image with the reference supplied
        image_provider.generate.assert_called_once()
        img_req = image_provider.generate.call_args[0][0]
        self.assertEqual(len(img_req.references), 1)
        self.assertEqual(img_req.references[0].name, "knight.png")
        self.assertIn("knight standing on a cliff", img_req.prompt.lower())

        # 2. Video provider should receive the newly created scene image as start frame
        video_provider.generate.assert_called_once()
        vid_req = video_provider.generate.call_args[0][0]
        self.assertEqual(vid_req.image_bytes, raw_scene_bytes)
        self.assertIn("knight standing on a cliff", vid_req.prompt.lower())

        # 3. Canvas visual state should have both video and start_frame aliases registered
        self.assertIsNotNone(animation_tools.visual.resolve_image_path(f"{animation_id}_video"))
        self.assertIsNotNone(animation_tools.visual.resolve_image_path(f"{animation_id}_start_frame"))

        # 4. Callbacks triggered
        self.assertTrue(any(animation_id in path for path in created_images))
        self.assertIn((animation_id, "video"), ready_notifications)

        # 5. Manifest contains start_image and video files
        anim_folder = os.path.join(animation_tools.animations_dir, animation_id)
        self.assertTrue(os.path.isfile(os.path.join(anim_folder, "start_frame.webp")))
        self.assertTrue(os.path.isfile(os.path.join(anim_folder, "video.mp4")))

        manifest_file = os.path.join(anim_folder, "video.json")
        with open(manifest_file, "r", encoding="utf-8") as f:
            manifest = json.load(f)
        self.assertEqual(manifest["type"], "video")
        self.assertEqual(manifest["start_image"], f"animations/{animation_id}/start_frame.webp")
        self.assertEqual(manifest["start_frame"], f"animations/{animation_id}/start_frame.webp")
        self.assertEqual(manifest["provider"]["start_image_provider"], "mock-image-prov")

    @patch("tools.image.image_tool.get_image_provider")
    def test_create_animation_video_with_decision_provider_skips_generation_when_unnecessary(self, mock_get_provider):
        raw_scene_bytes = fake_image_bytes()
        image_provider = MagicMock()
        video_provider = MagicMock()
        video_provider.generate.return_value = VideoGenerationResult(
            video_bytes=fake_video_bytes(),
            mime_type="video/mp4",
            provider="fal-minimax-h3-turbo",
            model="minimax/h3-max-turbo/image-to-video",
            request_id="vid-dp-1",
            video_url="https://fal.media/dp1.mp4",
        )
        video_provider.model = "minimax/h3-max-turbo/image-to-video"
        video_provider.is_image_to_video = True

        mock_decision_provider = MagicMock(spec=DecisionProvider)
        mock_decision_provider.decide.return_value = DecisionResult(
            provider="test-decisions",
            model="test-model",
            answers={
                "new_base_image_necessary": PredicateAnswer(
                    name="new_base_image_necessary", probability=0.1
                ),
            },
        )

        canvas_state_service = CanvasStateService(self.manager)
        image_tools = self.make_image_tools(self.config, "dp_video_theater", self.manager, canvas_state_service=canvas_state_service)
        reference_manager = MagicMock()
        ref = ImageReference(
            name="castle.png",
            data=raw_scene_bytes,
            mime_type="image/png",
            label="Castle",
            description="Ancient stone castle under a starry night sky",
        )
        reference_manager.reconcile_prompt_references.side_effect = lambda prompt, visual=None: (prompt, {})
        reference_manager.resolve_provider_references.return_value = ([ref], None)
        reference_manager.decision_provider = mock_decision_provider

        animation_tools = self.make_animation_tools(
            image_tools,
            image_provider,
            MagicMock(),
            MagicMock(),
            {"forced_technique": "video", "cooldown_duration": 0},
            video_provider=video_provider,
            reference_manager=reference_manager,
            decision_provider=mock_decision_provider,
        )

        result = animation_tools.create_animation(
            "Ancient stone castle under star-filled sky.",
            "castle_stars",
            reference_images="castle",
        )
        animation_tools.join_generation()

        animation_id = re.search(r"Animation ID: '([^']+)'", result).group(1)

        # Decision provider should have been asked if loop and if new base image is necessary
        self.assertEqual(mock_decision_provider.decide.call_count, 2)
        loop_req = mock_decision_provider.decide.call_args_list[0][0][0]
        self.assertEqual(loop_req.questions[0].name, "loop_animation")
        req = mock_decision_provider.decide.call_args_list[1][0][0]
        self.assertIn("Ancient stone castle under star-filled sky", req.input_text)
        self.assertIn("Ancient stone castle under a starry night sky", req.input_text)

        # Image provider should NOT have generated a new image
        image_provider.generate.assert_not_called()

        # Video provider should receive the existing base reference bytes directly
        video_provider.generate.assert_called_once()
        vid_req = video_provider.generate.call_args[0][0]
        self.assertEqual(vid_req.image_bytes, raw_scene_bytes)
        self.assertEqual(vid_req.end_image_bytes, raw_scene_bytes)

        # Manifest contains start_image and video files
        manifest = animation_tools._find_video_animation(animation_id)
        self.assertIsNotNone(manifest)
        self.assertEqual(manifest["type"], "video")
        expected_start_frame = str(Path(animation_tools.animations_dir) / animation_id / "start_frame.webp")
        self.assertEqual(manifest["start_image"], expected_start_frame)
        self.assertEqual(manifest["start_frame"], expected_start_frame)
        self.assertEqual(manifest["provider"]["start_image_reference"], "castle.png")

    @patch("tools.image.image_tool.get_image_provider")
    def test_create_animation_video_with_decision_provider_loop_sets_ending_frame_equal_to_start_frame(self, mock_get_provider):
        raw_scene_bytes = fake_image_bytes()
        image_provider = MagicMock()
        video_provider = MagicMock()
        video_provider.generate.return_value = VideoGenerationResult(
            video_bytes=fake_video_bytes(),
            mime_type="video/mp4",
            provider="fal-minimax-h3-turbo",
            model="minimax/h3-max-turbo/image-to-video",
            request_id="vid-dp-loop-true",
            video_url="https://fal.media/loop_true.mp4",
        )
        video_provider.model = "minimax/h3-max-turbo/image-to-video"
        video_provider.is_image_to_video = True

        mock_decision_provider = MagicMock(spec=DecisionProvider)
        mock_decision_provider.decide.side_effect = [
            DecisionResult(
                provider="test-decisions",
                model="test-model",
                answers={
                    "loop_animation": PredicateAnswer(
                        name="loop_animation", probability=0.95
                    ),
                },
            ),
            DecisionResult(
                provider="test-decisions",
                model="test-model",
                answers={
                    "new_base_image_necessary": PredicateAnswer(
                        name="new_base_image_necessary", probability=0.1
                    ),
                },
            ),
        ]

        canvas_state_service = CanvasStateService(self.manager)
        image_tools = self.make_image_tools(self.config, "loop_true_theater", self.manager, canvas_state_service=canvas_state_service)
        reference_manager = MagicMock()
        ref = ImageReference(
            name="pond.png",
            data=raw_scene_bytes,
            mime_type="image/png",
            label="Pond",
            description="A serene koi pond with gentle water ripples",
        )
        reference_manager.reconcile_prompt_references.side_effect = lambda prompt, visual=None: (prompt, {})
        reference_manager.resolve_provider_references.return_value = ([ref], None)
        reference_manager.decision_provider = mock_decision_provider

        animation_tools = self.make_animation_tools(
            image_tools,
            image_provider,
            MagicMock(),
            MagicMock(),
            {"forced_technique": "video", "cooldown_duration": 0},
            video_provider=video_provider,
            reference_manager=reference_manager,
            decision_provider=mock_decision_provider,
        )

        result = animation_tools.create_animation(
            "Koi fish swimming calmly in a circular ripple pattern.",
            "koi_loop",
            reference_images="pond",
        )
        animation_tools.join_generation()

        animation_id = re.search(r"Animation ID: '([^']+)'", result).group(1)

        self.assertEqual(mock_decision_provider.decide.call_count, 2)
        video_provider.generate.assert_called_once()
        vid_req = video_provider.generate.call_args[0][0]
        # Ending frame must be equal to starting frame
        self.assertEqual(vid_req.image_bytes, raw_scene_bytes)
        self.assertEqual(vid_req.end_image_bytes, vid_req.image_bytes)

        manifest = animation_tools._find_video_animation(animation_id)
        self.assertIsNotNone(manifest)
        self.assertTrue(manifest["loop"])
        expected_frame = str(Path(animation_tools.animations_dir) / animation_id / "start_frame.webp")
        self.assertEqual(manifest["start_frame"], expected_frame)
        self.assertEqual(manifest["end_frame"], expected_frame)
        self.assertIsNotNone(animation_tools.visual.resolve_image_path(f"{animation_id}_end_frame"))

    @patch("tools.image.image_tool.get_image_provider")
    def test_create_animation_video_with_decision_provider_no_loop_does_not_set_ending_frame(self, mock_get_provider):
        raw_scene_bytes = fake_image_bytes()
        image_provider = MagicMock()
        video_provider = MagicMock()
        video_provider.generate.return_value = VideoGenerationResult(
            video_bytes=fake_video_bytes(),
            mime_type="video/mp4",
            provider="fal-minimax-h3-turbo",
            model="minimax/h3-max-turbo/image-to-video",
            request_id="vid-dp-no-loop",
            video_url="https://fal.media/no_loop.mp4",
        )
        video_provider.model = "minimax/h3-max-turbo/image-to-video"
        video_provider.is_image_to_video = True

        mock_decision_provider = MagicMock(spec=DecisionProvider)
        mock_decision_provider.decide.side_effect = [
            DecisionResult(
                provider="test-decisions",
                model="test-model",
                answers={
                    "loop_animation": PredicateAnswer(
                        name="loop_animation", probability=0.05
                    ),
                },
            ),
            DecisionResult(
                provider="test-decisions",
                model="test-model",
                answers={
                    "new_base_image_necessary": PredicateAnswer(
                        name="new_base_image_necessary", probability=0.1
                    ),
                },
            ),
        ]

        canvas_state_service = CanvasStateService(self.manager)
        image_tools = self.make_image_tools(self.config, "no_loop_theater", self.manager, canvas_state_service=canvas_state_service)
        reference_manager = MagicMock()
        ref = ImageReference(
            name="gate.png",
            data=raw_scene_bytes,
            mime_type="image/png",
            label="Gate",
            description="A grand castle gate about to be breached",
        )
        reference_manager.reconcile_prompt_references.side_effect = lambda prompt, visual=None: (prompt, {})
        reference_manager.resolve_provider_references.return_value = ([ref], None)
        reference_manager.decision_provider = mock_decision_provider

        animation_tools = self.make_animation_tools(
            image_tools,
            image_provider,
            MagicMock(),
            MagicMock(),
            {"forced_technique": "video", "cooldown_duration": 0},
            video_provider=video_provider,
            reference_manager=reference_manager,
            decision_provider=mock_decision_provider,
        )

        result = animation_tools.create_animation(
            "The iron gate shatters as a battering ram crashes through.",
            "gate_breach",
            reference_images="gate",
        )
        animation_tools.join_generation()

        animation_id = re.search(r"Animation ID: '([^']+)'", result).group(1)

        self.assertEqual(mock_decision_provider.decide.call_count, 2)
        video_provider.generate.assert_called_once()
        vid_req = video_provider.generate.call_args[0][0]
        # Ending frame must NOT be set when decision returns False
        self.assertEqual(vid_req.image_bytes, raw_scene_bytes)
        self.assertIsNone(vid_req.end_image_bytes)

        manifest = animation_tools._find_video_animation(animation_id)
        self.assertIsNotNone(manifest)
        self.assertFalse(manifest["loop"])
        self.assertNotIn("end_frame", manifest)

    def test_animation_tools_exposes_loop_decision_helpers(self):
        self.assertIs(AnimationTools.check_loop_animation, AnimationProvider.check_loop_animation)
        self.assertIs(AnimationTools.should_loop_animation, AnimationProvider.check_loop_animation)
        self.assertIs(AnimationTools.is_loop_animation, AnimationProvider.check_loop_animation)
        self.assertIs(AnimationTools.decide_loop_animation, AnimationProvider.check_loop_animation)

    def test_create_animation_notifies_canvas_manager(self) -> None:
        video_provider = MagicMock()
        video_provider.generate.return_value = VideoGenerationResult(
            video_bytes=fake_video_bytes(),
            mime_type="video/mp4",
            provider="test",
            model="test",
        )
        image_provider = MagicMock()
        image_provider.generate.return_value = ImageGenerationResult(
            image_bytes=fake_image_bytes(),
            mime_type="image/jpeg",
            provider="test",
            model="test",
        )
        canvas_mock = MagicMock()
        canvas_mock.visual.pinned = False
        theater = self.manager.theater("notify_test")
        theater.manager.get_theater_config = MagicMock(return_value={
            "visuals": {},
            "animation": {"forced_technique": "video", "cooldown_duration": 0},
        })
        animation_tools = AnimationTools(
            theater,
            canvas_mock,
            MagicMock(),
            MagicMock(),
            image_provider=image_provider,
            video_provider=video_provider,
            reference_manager=ReferenceManager(theater, story_state=canvas_mock.story),
        )
        animation_tools.create_animation("test prompt", "test_notify")
        animation_tools.join_generation()
        canvas_mock.notify_animations_updated.assert_called_once()

    def test_create_animation_reconciles_bracketed_references_and_reports_canonical_name(self) -> None:
        from providers import ChoiceAnswer

        video_provider = MagicMock()
        video_provider.generate.return_value = VideoGenerationResult(
            video_bytes=fake_video_bytes(),
            mime_type="video/mp4",
            provider="test",
            model="test",
        )
        image_provider = MagicMock()
        image_provider.generate.return_value = ImageGenerationResult(
            image_bytes=fake_image_bytes(),
            mime_type="image/png",
            provider="test",
            model="test",
        )
        canvas_state_service = CanvasStateService(self.manager)
        theater_id = "anim_reconcile_tags"
        theater = self.manager.theater(theater_id)
        canvas = canvas_state_service.get(theater_id)
        decision_provider = MagicMock(spec=DecisionProvider)
        ref_manager = ReferenceManager(
            theater,
            story_state=canvas.story,
            image_provider=image_provider,
            decision_provider=decision_provider,
        )
        ref_manager.create_or_update_character(
            name="Captain Vane",
            description="Scarred captain",
            gender="male",
        )
        image_provider.generate.reset_mock()

        decision_provider.decide.side_effect = [
            DecisionResult(
                provider="test",
                model="test",
                answers={
                    "matched_reference": ChoiceAnswer(name="matched_reference", choice="Captain Vane"),
                    "is_same_reference": PredicateAnswer(name="is_same_reference", probability=0.94),
                },
            ),
            DecisionResult(
                provider="test",
                model="test",
                answers={
                    "loop_animation": PredicateAnswer(name="loop_animation", probability=0.05),
                },
            ),
            DecisionResult(
                provider="test",
                model="test",
                answers={
                    "new_base_image_necessary": PredicateAnswer(
                        name="new_base_image_necessary", probability=0.10
                    ),
                },
            ),
        ]
        image_tools = self.make_image_tools(
            self.config,
            theater_id,
            self.manager,
            canvas_state_service=canvas_state_service,
            reference_manager=ref_manager,
        )
        animation_tools = self.make_animation_tools(
            image_tools,
            image_provider,
            MagicMock(),
            MagicMock(),
            {"forced_technique": "video", "cooldown_duration": 0},
            video_provider=video_provider,
            reference_manager=ref_manager,
            decision_provider=decision_provider,
        )

        result = animation_tools.create_animation(
            "<Capt. Vane> raises his lantern in the fog.",
            "vane_lantern",
        )
        animation_tools.join_generation()

        self.assertIn("Reconciled references: <Capt. Vane> -> <Captain Vane>.", result)
        video_provider.generate.assert_called_once()
        vid_req = video_provider.generate.call_args.args[0]
        self.assertIn("<Captain Vane>", vid_req.prompt)

    def test_create_animation_does_not_expose_technique_parameter(self) -> None:
        import inspect

        params = inspect.signature(AnimationTools.create_animation).parameters
        self.assertNotIn("technique", params)
        self.assertEqual(
            list(params),
            ["self", "scene_prompt", "animation_name", "reference_images"],
        )


