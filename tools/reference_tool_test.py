"""Unit tests for ReferenceTool in tools/reference_tool.py."""

from __future__ import annotations

import unittest
from pathlib import Path
from unittest.mock import MagicMock

from PIL import Image, PngImagePlugin

from components.canvas.story_state import StoryState
from components.canvas_state import CanvasStateManager
from components.reference_manager import (
    Character,
    CharacterLookupResult,
    ReferenceManager,
)
from components.theater_manager import Theater, TheaterManager
from tools.reference_tool import ReferenceTool


class TestReferenceTool(unittest.TestCase):
    def setUp(self) -> None:
        self.theater = MagicMock(spec=Theater)
        self.theater.theater_id = "test-reference-tool"
        self.theater.config.return_value = {
            "story_planning": {
                "adventure_mode": False,
                "text_provider": "gemini-3",
                "planner_model": "gemini-3.8-flash",
            },
            "visuals": {
                "model": "hybrid-flux-gemini",
                "style": "watercolor",
            },
        }
        self.canvas = MagicMock(spec=CanvasStateManager)
        self.canvas.story = StoryState()
        self.mock_ref_mgr = MagicMock(spec=ReferenceManager)

    def test_init_with_reference_manager(self) -> None:
        tool = ReferenceTool(
            self.theater,
            reference_manager=self.mock_ref_mgr,
            canvas_manager=self.canvas,
        )
        self.assertIs(tool.reference_manager, self.mock_ref_mgr)

    def test_init_raises_when_reference_manager_is_none(self) -> None:
        with self.assertRaises(ValueError):
            ReferenceTool(self.theater, reference_manager=None)  # type: ignore

    def test_create_or_update_character_success(self) -> None:
        dummy_char = Character(
            name="Aria",
            gender="female",
            description="A wandering minstrel.",
            personality="Charming and resourceful",
            motivation="Seek ancient ballads",
            quirk="Taps her lute nervously",
            voice_tags=["female", "calm"],
            image_reference="aria_ref",
        )
        self.mock_ref_mgr.create_or_update_character.return_value = dummy_char

        tool = ReferenceTool(
            self.theater,
            canvas_manager=self.canvas,
            reference_manager=self.mock_ref_mgr,
        )
        result = tool.create_or_update_character(
            name="Aria",
            description="A wandering minstrel.",
            personality="Charming and resourceful",
            motivation="Seek ancient ballads",
            quirk="Taps her lute nervously",
            gender="female",
            voice_tags="female, calm",
        )
        self.assertIn("Aria", result)
        self.mock_ref_mgr.create_or_update_character.assert_called_once_with(
            name="Aria",
            description="A wandering minstrel.",
            personality="Charming and resourceful",
            motivation="Seek ancient ballads",
            quirk="Taps her lute nervously",
            gender="female",
            voice_tags=["female", "calm"],
        )

    def test_create_or_update_character_empty_name(self) -> None:
        tool = ReferenceTool(
            self.theater,
            canvas_manager=self.canvas,
            reference_manager=self.mock_ref_mgr,
        )
        result = tool.create_or_update_character(name="   ")
        self.assertIn("Error: Character name cannot be empty.", result)
        self.mock_ref_mgr.create_or_update_character.assert_not_called()

    def test_create_or_update_character_failed_generation(self) -> None:
        self.mock_ref_mgr.create_or_update_character.return_value = None

        tool = ReferenceTool(
            self.theater,
            canvas_manager=self.canvas,
            reference_manager=self.mock_ref_mgr,
        )
        result = tool.create_or_update_character(name="Ghost")
        self.assertIn("Error: Failed to create or update character 'Ghost'.", result)

    def test_lookup_character(self) -> None:
        dummy_char = Character(
            name="Cedric",
            gender="male",
            personality="Brave knight",
        )
        self.mock_ref_mgr.lookup_character.return_value = CharacterLookupResult(
            query="Cedric",
            characters=[dummy_char],
            player=None,
        )

        tool = ReferenceTool(
            self.theater,
            canvas_manager=self.canvas,
            reference_manager=self.mock_ref_mgr,
        )
        result = tool.lookup_character("Cedric")
        self.assertIn("Cedric", result)
        self.mock_ref_mgr.lookup_character.assert_called_once_with(query="Cedric")

    def test_clear_characters(self) -> None:
        self.mock_ref_mgr.clear_scene.return_value = 3

        tool = ReferenceTool(
            self.theater,
            canvas_manager=self.canvas,
            reference_manager=self.mock_ref_mgr,
        )
        result = tool.clear_characters()
        self.assertIn("Cleared 3 character(s)", result)
        self.mock_ref_mgr.clear_scene.assert_called_once()

    def test_delegated_state_accessors(self) -> None:
        dummy_char = Character(name="Kael", gender="male")
        self.mock_ref_mgr.get_present_characters.return_value = [dummy_char]
        self.mock_ref_mgr.get_character_references.return_value = ["kael_ref"]
        self.mock_ref_mgr.count.return_value = 1

        tool = ReferenceTool(
            self.theater,
            canvas_manager=self.canvas,
            reference_manager=self.mock_ref_mgr,
        )
        self.assertEqual(len(tool.get_present_characters()), 1)
        self.assertEqual(tool.get_present_characters()[0].name, "Kael")
        self.assertEqual(tool.get_character_references(), ["kael_ref"])
        self.assertEqual(tool.count(), 1)

    def test_create_or_update_scene_success(self) -> None:
        self.mock_ref_mgr.create_or_update_scene.return_value = {
            "name": "Ruined_Shrine_1",
            "alias": "output/artifacts/updated_references/scenes/Ruined_Shrine/1.png",
            "path": "/path/to/1.png",
        }
        tool = ReferenceTool(
            self.theater,
            canvas_manager=self.canvas,
            reference_manager=self.mock_ref_mgr,
        )
        result = tool.create_or_update_scene(
            name="Ruined Shrine",
            description="Ancient stone shrine covered in moss",
        )
        self.assertEqual(result, "Created scene reference for 'Ruined Shrine'.")
        self.assertNotIn("/path/to/1.png", result)
        self.mock_ref_mgr.create_or_update_scene.assert_called_once_with(
            name="Ruined Shrine",
            description="Ancient stone shrine covered in moss",
        )

    def test_create_or_update_scene_empty_name(self) -> None:
        tool = ReferenceTool(
            self.theater,
            canvas_manager=self.canvas,
            reference_manager=self.mock_ref_mgr,
        )
        result = tool.create_or_update_scene(name="   ")
        self.assertIn("Error: Scene name cannot be empty.", result)
        self.mock_ref_mgr.create_or_update_scene.assert_not_called()

    def test_create_or_update_scene_failure(self) -> None:
        self.mock_ref_mgr.create_or_update_scene.return_value = None
        tool = ReferenceTool(
            self.theater,
            canvas_manager=self.canvas,
            reference_manager=self.mock_ref_mgr,
        )
        result = tool.create_or_update_scene(name="Deep Cave")
        self.assertIn("Error: Failed to create or update scene 'Deep Cave'.", result)


if __name__ == "__main__":
    unittest.main()


def test_reference_discovery_searches_metadata_and_latest_versions(tmp_path: Path) -> None:
    theater = TheaterManager(base_theaters_dir=str(tmp_path)).theater("reference-search")
    theater.directory().mkdir(parents=True)
    (theater.directory() / "theater.yaml").write_text(
        "reference_generation_enabled: false\n", encoding="utf-8"
    )
    metadata = PngImagePlugin.PngInfo()
    metadata.add_text("Title", "The Candlelit Scribe")
    metadata.add_text("Description", "A chrysolic monk writing by candlelight")
    authored = theater.references_dir() / "scribe.png"
    old_scene = theater.scenes_dir() / "Harbor" / "1.png"
    latest_scene = theater.updated_scenes_dir() / "Harbor" / "2.png"
    portrait = theater.characters_dir() / "Mira" / "1.png"
    output = theater.image_artifacts_dir() / "generated_harbor.png"
    for path in (authored, old_scene, latest_scene, portrait, output):
        path.parent.mkdir(parents=True, exist_ok=True)
        Image.new("RGB", (8, 8), "blue").save(path, pnginfo=metadata if path == authored else None)
    manager = ReferenceManager(theater, story_state=StoryState())
    canvas = MagicMock(spec=CanvasStateManager)
    tool = ReferenceTool(theater, manager, canvas_manager=canvas)

    entries = tool.list_references()
    assert {entry["path"] for entry in manager.list_references()} == {str(authored), str(latest_scene), str(portrait)}
    assert all(set(entry) == {"name", "alias", "title", "description"} for entry in entries)
    assert tool.search_references("SCRIBE")[0]["title"] == "The Candlelit Scribe"
    assert tool.search_references("chrysolic")[0]["description"] == "A chrysolic monk writing by candlelight"
    assert tool.search_references("<Harbor>")[0]["name"] == "Harbor"
    assert tool.search_references("Mira")[0]["alias"] == "<Mira>"
    assert tool.search_references("generated_harbor") == []
    assert tool.search_references("") == entries
    canvas.visual.update_visual.assert_not_called()


def test_reference_tool_creates_character_and_notifies_canvas(tmp_path: Path) -> None:
    theater = TheaterManager(base_theaters_dir=str(tmp_path)).theater("char-notify")
    theater.directory().mkdir(parents=True)
    manager = ReferenceManager(theater, story_state=StoryState())
    canvas = MagicMock(spec=CanvasStateManager)
    tool = ReferenceTool(theater, manager, canvas_manager=canvas)
    tool.create_or_update_character("Rowan", description="A swift scout", gender="nonbinary")
    canvas.notify_characters_updated.assert_called()


def test_reference_tool_creates_scene_and_notifies_canvas(tmp_path: Path) -> None:
    from providers.image_provider import ImageGenerationResult, ImageProvider
    from testing.reference_images import png_bytes

    theater = TheaterManager(base_theaters_dir=str(tmp_path)).theater("scene-notify")
    theater.directory().mkdir(parents=True)
    img_provider = MagicMock(spec=ImageProvider)
    img_provider.generate.return_value = ImageGenerationResult(
        image_bytes=png_bytes(), mime_type="image/png", provider="test", model="test"
    )
    manager = ReferenceManager(theater, story_state=StoryState(), image_provider=img_provider)
    canvas = MagicMock(spec=CanvasStateManager)
    tool = ReferenceTool(theater, manager, canvas_manager=canvas)
    tool.create_or_update_scene("Overlook", description="High mountain pass")
    canvas.notify_scenes_updated.assert_called()


def test_reference_tool_returns_reconciled_character_and_scene_names(tmp_path: Path) -> None:
    from providers import ChoiceAnswer, DecisionProvider, DecisionResult, PredicateAnswer
    from providers.image_provider import ImageGenerationResult, ImageProvider
    from testing.reference_images import png_bytes

    theater = TheaterManager(base_theaters_dir=str(tmp_path)).theater("reconcile-tool")
    theater.directory().mkdir(parents=True)
    (theater.directory() / "theater.yaml").write_text(
        "reference_generation_enabled: true\n",
        encoding="utf-8",
    )
    img_provider = MagicMock(spec=ImageProvider)
    img_provider.generate.return_value = ImageGenerationResult(
        image_bytes=png_bytes(), mime_type="image/png", provider="test", model="test",
    )
    decision_provider = MagicMock(spec=DecisionProvider)
    manager = ReferenceManager(
        theater,
        story_state=StoryState(),
        image_provider=img_provider,
        decision_provider=decision_provider,
    )
    canvas = MagicMock(spec=CanvasStateManager)
    tool = ReferenceTool(theater, manager, canvas_manager=canvas)

    tool.create_or_update_character("Captain Vane", description="Scarred captain", gender="male")
    tool.create_or_update_scene("Old Harbor", description="Stone docks in fog")

    decision_provider.decide.side_effect = [
        DecisionResult(
            provider="test",
            model="test",
            answers={
                "matched_reference": ChoiceAnswer(name="matched_reference", choice="Captain Vane"),
                "is_same_reference": PredicateAnswer(name="is_same_reference", probability=0.95),
            },
        ),
        DecisionResult(
            provider="test",
            model="test",
            answers={
                "matched_reference": ChoiceAnswer(name="matched_reference", choice="Old Harbor"),
                "is_same_reference": PredicateAnswer(name="is_same_reference", probability=0.92),
            },
        ),
    ]

    char_msg = tool.create_or_update_character("Capt. Vane", personality="Loyal to his crew", gender="male")
    assert "Reconciled character 'Capt. Vane' to existing reference 'Captain Vane'" in char_msg
    assert "<Captain Vane>" in char_msg
    assert manager.count() == 1

    scene_msg = tool.create_or_update_scene("The Old Harbor")
    assert "Reconciled scene 'The Old Harbor' to existing reference 'Old Harbor'" in scene_msg
    assert "<Old Harbor>" in scene_msg
    assert list(manager.available_scene_images().keys()) == ["Old Harbor"]
