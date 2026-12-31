"""Unit tests for shared character generation and state management."""

from types import SimpleNamespace
import json
from io import BytesIO
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest.mock import MagicMock, patch

from PIL import Image
import yaml

from providers import (
    ChoiceAnswer,
    DecisionProvider,
    DecisionProviderError,
    DecisionRequest,
    DecisionResult,
    ImageGenerationRequest,
    ImageGenerationResult,
    ImageProvider,
    ImageProviderError,
    PredicateAnswer,
    SpeechProvider,
    TextResponseProvider,
    TextResponseResult,
)
from components.canvas.story_state import StoryState
from components.canvas.tool_response_state import ToolResponseState
from components.canvas_state import CanvasStateManager
from services.quirk_service import QuirkGeneratorService
from components.reference_manager import (
    Character,
    PlayerCharacter,
    REFERENCE_IMAGE_REGENERATION_THRESHOLD,
    ReferenceManager,
    normalize_voice_tags,
)
from components.notepad import Notepad
from components.theater_manager import Theater, TheaterManager


class TestNormalizeVoiceTags(unittest.TestCase):
    def test_normalizes_filters_and_deduplicates_tags(self) -> None:
        self.assertEqual(
            normalize_voice_tags([" Female ", "unknown", "female", "MALE"]),
            ["female", "male"],
        )
        self.assertEqual(normalize_voice_tags("male, FEMALE unsupported"), ["male", "female"])
        self.assertEqual(normalize_voice_tags("non-binary, nb, FEMALE"), ["nonbinary", "female"])
        self.assertEqual(normalize_voice_tags(None), [])


class TestReferenceManager(unittest.TestCase):
    def _make_theater(self, directory: str, *, reference_generation_enabled: bool = True) -> Theater:
        theater = Theater(TheaterManager(directory), "stage")
        theater.directory().mkdir(parents=True, exist_ok=True)
        (theater.directory() / "theater.yaml").write_text(
            f"reference_generation_enabled: {'true' if reference_generation_enabled else 'false'}\n",
            encoding="utf-8",
        )
        return theater

    def test_disabled_reference_generation_persists_records_without_images(self) -> None:
        self.theater.config.return_value = {"reference_generation_enabled": False}
        manager = ReferenceManager(self.theater, story_state=StoryState(), image_provider=self.image_provider)
        self.assertFalse(manager.reference_generation_enabled)
        character = manager.create_or_update_character(
            "Mira", description="A ranger", personality="Brave", motivation="Help",
            quirk="Hums", gender="female",
        )
        assert character is not None
        self.assertEqual(character.name, "Mira")
        self.assertIsNone(character.image_reference_path)
        scene = manager.create_or_update_scene("Harbor", "A quiet harbor")
        self.assertEqual(scene, {"name": "Harbor", "description": "A quiet harbor"})
        self.assertEqual(manager.create_or_update_scene("Harbor"), scene)
        manager.update_player_character(name="Explorer", image_description="A traveler")
        self.assertEqual(manager.available_character_images(), {})
        self.assertEqual(manager.available_scene_images(), {})
        self.assertEqual(manager.generate_references_from_context("<Mira> in <Harbor>"), {})
        self.assertEqual(manager.resolve_provider_references(prompt="<Mira> in <Harbor>"), ([], None))
        restarted = ReferenceManager(self.theater, story_state=StoryState(), image_provider=self.image_provider)
        self.assertEqual(restarted.lookup_character("Mira").characters[0].description, "A ranger")
        self.assertEqual(restarted.create_or_update_scene("Harbor"), scene)
        self.image_provider.generate.assert_not_called()

    def test_disabled_reference_generation_keeps_imported_images_usable(self) -> None:
        self.theater.config.return_value = {"reference_generation_enabled": False}
        source = Path(self.reference_directory.name) / "source.png"
        Image.new("RGB", (8, 8), "blue").save(source)
        manager = ReferenceManager(self.theater, story_state=StoryState(), image_provider=self.image_provider)
        manager.create_or_update_character(
            "Mira", personality="Brave", motivation="Help", quirk="Hums", gender="female",
            image_reference=str(source),
        )
        manager.create_or_update_scene("Harbor", "A quiet harbor", image_reference=str(source))
        manager.create_or_update_character("Mira", description="Wearing a red cloak")
        manager.create_or_update_scene("Harbor", "A stormy harbor")
        references, error = manager.resolve_provider_references(prompt="<Mira> in <Harbor> beside <Missing>")
        self.assertIsNone(error)
        self.assertEqual(len(references), 2)
        self.assertEqual([ref.kind for ref in references], ["character", "scene"])
        self.image_provider.generate.assert_not_called()

    def test_background_updates_are_ordered_and_unrelated_references_do_not_wait(self) -> None:
        release = threading.Event()
        started = threading.Event()
        second_started = threading.Event()
        updates: list[str] = []

        def first() -> None:
            started.set()
            if not release.wait(5):
                raise TimeoutError("Test did not release first update")
            updates.append("first")

        def second() -> None:
            second_started.set()
            updates.append("second")

        try:
            self.manager.submit_reference_update("scene", "Old Harbor", first)
            self.assertTrue(started.wait(1))
            self.manager.submit_reference_update("scene", "old_harbor", second)
            self.manager.wait_for_reference_updates(["Elsewhere"], timeout=0)
            self.assertFalse(second_started.is_set())
            with self.assertRaises(TimeoutError):
                self.manager.wait_for_reference_updates(["OLD HARBOR"], timeout=0)
            release.set()
            self.manager.wait_for_reference_updates(["old_harbor"], timeout=5)
            self.assertEqual(updates, ["first", "second"])
        finally:
            release.set()
            self.manager.wait_for_reference_updates(["Old Harbor"], timeout=5)

    def test_failed_background_update_surfaces_and_can_be_retried(self) -> None:
        def fail() -> None:
            raise ValueError("Provider unavailable")

        retried = threading.Event()
        self.manager.submit_reference_update("character", "Mira", fail)
        with self.assertRaisesRegex(RuntimeError, "Failed to prepare character"):
            self.manager.wait_for_reference_updates(["Mira"], timeout=5)
        self.manager.submit_reference_update("character", "Mira", retried.set)
        self.manager.wait_for_reference_updates(["Mira"], timeout=5)
        self.assertTrue(retried.is_set())

    def test_submit_reference_update_manages_canvas_activity(self) -> None:
        started = threading.Event()
        release = threading.Event()

        def background_job() -> None:
            started.set()
            release.wait(timeout=5)

        self.canvas_manager.tool_response = MagicMock(spec=ToolResponseState)
        self.manager.submit_reference_update("character", "Mira", background_job)
        self.assertTrue(started.wait(timeout=5))
        self.canvas_manager.tool_response.set_activity.assert_called_with("reference", active=True)

        release.set()
        self.manager.wait_for_reference_updates(["Mira"], timeout=5)
        self.canvas_manager.tool_response.set_activity.assert_called_with("reference", active=False)

    def test_create_or_update_character_triggers_reference_activity_indicator(self) -> None:
        self.canvas_manager.tool_response = MagicMock(spec=ToolResponseState)
        self.manager.create_or_update_character(
            name="Alden",
            description="A knight in gleaming plate",
            gender="male",
        )
        self.canvas_manager.tool_response.set_activity.assert_any_call("reference", active=True)
        self.canvas_manager.tool_response.set_activity.assert_any_call("reference", active=False)

    def test_create_or_update_scene_triggers_reference_activity_indicator(self) -> None:
        self.canvas_manager.tool_response = MagicMock(spec=ToolResponseState)
        self.manager.create_or_update_scene(
            name="Castle",
            description="A high stone citadel overlooking the sea",
        )
        self.canvas_manager.tool_response.set_activity.assert_any_call("reference", active=True)
        self.canvas_manager.tool_response.set_activity.assert_any_call("reference", active=False)

    def test_overlapping_reference_updates_terminate_only_when_all_jobs_complete(self) -> None:
        activity_calls: list[bool] = []
        mock_tool_response = MagicMock(spec=ToolResponseState)

        def record_activity(tool: str, active: bool = True) -> None:
            if tool == "reference":
                activity_calls.append(active)

        mock_tool_response.set_activity = record_activity
        self.canvas_manager.tool_response = mock_tool_response

        started1 = threading.Event()
        release1 = threading.Event()
        started2 = threading.Event()
        release2 = threading.Event()

        orig_bind = self.manager._bind_character_image

        def delayed_bind(char: Character) -> None:
            if char.name == "CharA":
                started1.set()
                release1.wait(timeout=5)
            elif char.name == "CharB":
                started2.set()
                release2.wait(timeout=5)
            orig_bind(char)

        self.manager._bind_character_image = delayed_bind

        t1 = threading.Thread(target=lambda: self.manager.create_or_update_character("CharA", gender="female"))
        t2 = threading.Thread(target=lambda: self.manager.create_or_update_character("CharB", gender="male"))

        t1.start()
        self.assertTrue(started1.wait(timeout=5))
        self.assertEqual(activity_calls, [True])

        t2.start()
        self.assertTrue(started2.wait(timeout=5))
        self.assertEqual(activity_calls, [True])

        release1.set()
        t1.join(timeout=5)
        self.assertEqual(activity_calls, [True])

        release2.set()
        t2.join(timeout=5)
        self.assertEqual(activity_calls, [True, False])

    def test_model_context_hides_bindings_without_changing_persisted_characters(self) -> None:
        character = Character(
            name="Arthur Modella", gender="male", description="A wizard",
            image_reference="portrait_alias", image_reference_path="private/Arthur/2.png",
            image_reference_source="generated",
        )
        player = PlayerCharacter(
            name="Grim Vallos", image_description="A knight", reference="player_alias",
            reference_path="private/Grim/1.png", reference_source="existing",
        )
        lookup = self.manager.lookup_character()
        lookup.characters = [character]
        lookup.player = player
        model_context = lookup.for_model_context()

        self.assertEqual(model_context.characters[0].name, "Arthur Modella")
        self.assertEqual(model_context.characters[0].description, "A wizard")
        self.assertIsNone(model_context.characters[0].image_reference)
        self.assertIsNone(model_context.characters[0].image_reference_path)
        self.assertIsNone(model_context.characters[0].image_reference_source)
        self.assertEqual(model_context.player.image_description, "A knight")
        self.assertIsNone(model_context.player.reference)
        self.assertIsNone(model_context.player.reference_path)
        self.assertIsNone(model_context.player.reference_source)
        self.assertEqual(character.image_reference_path, "private/Arthur/2.png")
        self.assertEqual(player.reference_path, "private/Grim/1.png")
        self.assertNotIn("player_alias", player.describe())
        self.assertNotIn("player_alias", lookup.describe())
        self.assertNotIn("private/", model_context.model_dump_json(exclude_none=True))

    def setUp(self) -> None:
        self.reference_directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.reference_directory.cleanup)
        self.theater = MagicMock(spec=Theater)
        self.theater.config.return_value = {}
        self.theater.canvas_captures_dir.return_value = Path(self.reference_directory.name) / "output/canvas_captures"
        self.theater.scenes_dir.return_value = Path(self.reference_directory.name) / "references/scenes"
        self.theater.updated_scenes_dir.return_value = Path(self.reference_directory.name) / "output/scenes"
        self.theater.characters_dir.return_value = Path(self.reference_directory.name) / "references/characters"
        self.theater.updated_characters_dir.return_value = Path(self.reference_directory.name) / "output/characters"
        self.theater.directory.return_value = Path(self.reference_directory.name)
        self.theater.references_dir.return_value = Path(self.reference_directory.name) / "references"
        self.provider = MagicMock(spec=TextResponseProvider)
        self.notepad = MagicMock(spec=Notepad)
        self.notepad.get_present_elements.return_value = [
            {"topic": "Quest", "info": "Recover the starblade"}
        ]
        self.canvas_manager = MagicMock(spec=CanvasStateManager)
        self.canvas_manager.notepad = self.notepad
        self.image_provider = MagicMock(spec=ImageProvider)
        self.image_provider.generate.side_effect = ImageProviderError("not used by this test")
        self.speech_provider = MagicMock(spec=SpeechProvider)
        self.speech_provider.select_voice.return_value = "voice_default"
        self.story_state = StoryState()
        self.manager = ReferenceManager(
            theater=self.theater,
            text_response_provider=self.provider,
            canvas_manager=self.canvas_manager,
            story_state=self.story_state,
            image_provider=self.image_provider,
            speech_provider=self.speech_provider,
        )

    def test_scene_updates_preserve_authored_images_and_survive_restart(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            theater = self._make_theater(directory)
            authored = theater.scenes_dir() / "Old Harbor" / "1.png"
            authored.parent.mkdir(parents=True)
            Image.new("RGB", (8, 8), "blue").save(authored)
            original = authored.read_bytes()
            payload = BytesIO()
            Image.new("RGB", (8, 8), "orange").save(payload, "PNG")
            self.image_provider.generate.side_effect = None
            self.image_provider.generate.return_value = ImageGenerationResult(
                image_bytes=payload.getvalue(), mime_type="image/png", provider="fake", model="scene",
            )
            manager = ReferenceManager(theater, text_response_provider=self.provider, story_state=StoryState(), image_provider=self.image_provider, scene_image_style="Watercolor")
            initial = manager.create_or_update_scene("Old Harbor", "A quiet harbor")
            self.assertIsNotNone(initial)
            assert initial is not None
            self.image_provider.generate.assert_not_called()
            manager.create_or_update_scene("old_harbor", "A quiet harbor")
            self.image_provider.generate.assert_not_called()
            updated = manager.create_or_update_scene("Old Harbor", "The harbor at sunset")
            self.assertIsNotNone(updated)
            assert updated is not None
            expected = theater.updated_scenes_dir() / "Old_Harbor" / "2.png"
            self.assertEqual(updated["path"], str(expected))
            self.assertEqual(updated["alias"], "output/artifacts/updated_references/scenes/Old_Harbor/2.png")
            request = self.image_provider.generate.call_args.args[0]
            self.assertEqual(request.references[0].data, original)
            self.assertEqual(request.aspect_ratio, "16:9")
            self.assertIn("Watercolor", request.prompt)
            self.assertIn("sunset", request.prompt)
            manager.create_or_update_scene("Old Harbor", "The harbor at sunset")
            self.image_provider.generate.assert_called_once()
            self.assertEqual(authored.read_bytes(), original)
            self.assertEqual(list(authored.parent.iterdir()), [authored])
            # A newly authored iteration must not overwrite a session's identity.
            Image.new("RGB", (8, 8), "green").save(authored.parent / "3.png")
            restored = ReferenceManager(theater, text_response_provider=self.provider, story_state=StoryState())
            self.assertEqual(restored.available_scene_images(), {"Old Harbor": str(expected)})
            for query in ("Old Harbor", "old_harbor", str(authored), initial["alias"]):
                self.assertEqual(restored.get_latest_reference_path_for_scene(query), str(expected))
            self.assertIsNone(restored.get_scene_visual_path("Old"))
            self.assertIsNone(restored.get_latest_reference_path_for_scene(""))

    def test_scene_creation_chains_iterations_across_supported_formats(self) -> None:
        for mime, image_format, extension in (("image/png", "PNG", ".png"), ("image/jpeg", "JPEG", ".jpg"), ("image/webp", "WEBP", ".webp")):
            with self.subTest(mime=mime), tempfile.TemporaryDirectory() as directory:
                theater = self._make_theater(directory)
                payload = BytesIO()
                Image.new("RGB", (8, 8), "blue").save(payload, image_format)
                self.image_provider.reset_mock()
                self.image_provider.generate.side_effect = None
                self.image_provider.generate.return_value = ImageGenerationResult(
                    image_bytes=payload.getvalue(), mime_type=mime, provider="fake", model="scene",
                )
                manager = ReferenceManager(theater, text_response_provider=self.provider, story_state=StoryState(), image_provider=self.image_provider)
                first = manager.create_or_update_scene("Forest", "Tall trees")
                assert first is not None
                self.assertEqual(Path(first["path"]).name, f"1{extension}")
                self.assertEqual(self.image_provider.generate.call_args.args[0].references, [])
                second = manager.create_or_update_scene("Forest", "Burning trees")
                assert second is not None
                self.assertEqual(Path(second["path"]).name, f"2{extension}")
                reference = self.image_provider.generate.call_args.args[0].references[0]
                self.assertEqual(reference.mime_type, mime)
                self.assertEqual(reference.data, Path(first["path"]).read_bytes())

    def test_scene_image_imports_use_session_copies(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            theater = self._make_theater(directory)
            source = theater.references_dir() / "harbor.webp"
            source.parent.mkdir(parents=True)
            Image.new("RGB", (8, 8), "blue").save(source)
            manager = ReferenceManager(theater, text_response_provider=self.provider, story_state=StoryState(), image_provider=self.image_provider)
            entry = manager.create_or_update_scene("Harbor", image_reference="references/harbor.webp")
            assert entry is not None
            copied = theater.updated_scenes_dir() / "Harbor" / "1.webp"
            self.assertEqual(entry["path"], str(copied))
            self.assertEqual(copied.read_bytes(), source.read_bytes())
            self.assertEqual(manager.create_or_update_scene("Harbor", image_reference=entry["alias"]), entry)
            self.assertEqual(list(copied.parent.iterdir()), [copied])
            self.image_provider.generate.assert_not_called()
            with self.assertRaisesRegex(ValueError, "supported image"):
                manager.create_or_update_scene("Harbor", image_reference="missing.png")

    def test_scene_generation_failure_preserves_previous_iteration_and_allows_retry(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            theater = self._make_theater(directory)
            authored = theater.scenes_dir() / "Forest" / "1.png"
            authored.parent.mkdir(parents=True)
            Image.new("RGB", (8, 8), "blue").save(authored)
            manager = ReferenceManager(theater, text_response_provider=self.provider, story_state=StoryState(), image_provider=self.image_provider)
            first = manager.create_or_update_scene("Forest", "Tall trees")
            self.assertEqual(manager.create_or_update_scene("Forest", "Burning trees"), first)
            self.assertEqual(manager.create_or_update_scene("Forest", "Burning trees"), first)
            self.assertEqual(self.image_provider.generate.call_count, 2)
            self.assertIsNone(manager.create_or_update_scene("Missing", "A new location"))
            without_provider = ReferenceManager(theater, text_response_provider=self.provider, story_state=StoryState())
            self.assertIsNone(without_provider.create_or_update_scene("Missing"))
            self.assertEqual(without_provider.create_or_update_scene("Forest"), first)

    def test_initialization_registers_authored_and_session_scenes_without_generation(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            theater = self._make_theater(directory)
            authored = theater.scenes_dir() / "Ancient Library" / "1.png"
            authored.parent.mkdir(parents=True)
            Image.new("RGB", (8, 8), "blue").save(authored)
            session = theater.updated_scenes_dir() / "Moonlit Forest" / "2.png"
            session.parent.mkdir(parents=True)
            Image.new("RGB", (8, 8), "green").save(session)
            with patch.object(ReferenceManager, "create_or_update_scene", autospec=True, side_effect=ReferenceManager.create_or_update_scene) as register:
                manager = ReferenceManager(theater, story_state=StoryState(), image_provider=self.image_provider)
            images = manager.available_scene_images()
            self.assertEqual(set(images), {"Ancient Library", "Moonlit Forest"})
            self.assertEqual(register.call_count, 2)
            for name, path in images.items():
                register.assert_any_call(manager, name=name, description="", image_reference=path)
                self.assertEqual(manager.get_scene_visual_path(name), path)
                self.assertEqual(manager.create_or_update_scene(name)["path"], path)
            self.image_provider.generate.assert_not_called()
            self.assertEqual(Path(images["Ancient Library"]).read_bytes(), authored.read_bytes())
            self.assertEqual(images["Moonlit Forest"], str(session))
            self.assertEqual(len(list(session.parent.iterdir())), 1)
            self.assertEqual(len(list(authored.parent.iterdir())), 1)

    def test_scene_yaml_initializes_without_copying_and_persists_updates(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            theater = self._make_theater(directory)
            authored = theater.scenes_dir() / "Old Harbor"
            authored.mkdir(parents=True)
            portrait = authored / "1.png"
            Image.new("RGB", (8, 8), "blue").save(portrait)
            original_image = portrait.read_bytes()
            profile = authored / "scene.yaml"
            profile.write_text("description: A harbor at dawn\n", encoding="utf-8")
            original_profile = profile.read_bytes()
            manager = ReferenceManager(theater, story_state=StoryState(), image_provider=self.image_provider)
            self.assertEqual(manager.get_scene_visual_path("Old Harbor"), str(portrait))
            self.assertEqual(manager._scene_descriptions["old_harbor"], "A harbor at dawn")
            self.assertFalse(theater.updated_scenes_dir().exists())
            self.image_provider.generate.assert_not_called()
            payload = BytesIO()
            Image.new("RGB", (8, 8), "red").save(payload, "PNG")
            self.image_provider.generate.side_effect = None
            self.image_provider.generate.return_value = ImageGenerationResult(
                image_bytes=payload.getvalue(), mime_type="image/png", provider="fake", model="scene",
            )
            updated = manager.create_or_update_scene("Old Harbor", description="A harbor at sunset")
            assert updated is not None
            session = theater.updated_scenes_dir() / "Old_Harbor"
            self.assertEqual(updated["path"], str(session / "2.png"))
            self.assertFalse((session / "1.png").exists())
            self.assertEqual(self.image_provider.generate.call_args.args[0].references[0].data, original_image)
            self.assertEqual(yaml.safe_load((session / "scene.yaml").read_text(encoding="utf-8")), {"description": "A harbor at sunset"})
            restored = ReferenceManager(theater, story_state=StoryState(), image_provider=self.image_provider)
            self.assertEqual(restored._scene_descriptions["old_harbor"], "A harbor at sunset")
            self.assertEqual(restored.get_scene_visual_path("Old Harbor"), updated["path"])
            self.image_provider.generate.assert_called_once()
            self.assertEqual(portrait.read_bytes(), original_image)
            self.assertEqual(profile.read_bytes(), original_profile)

    def test_yaml_only_scene_registers_description_without_creating_session_files(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            theater = self._make_theater(directory)
            profile = theater.scenes_dir() / "Old Harbor" / "scene.yaml"
            profile.parent.mkdir(parents=True)
            profile.write_text("description: A harbor at dawn\n", encoding="utf-8")
            manager = ReferenceManager(theater, story_state=StoryState())
            self.assertEqual(manager._scene_descriptions["old_harbor"], "A harbor at dawn")
            self.assertFalse(theater.updated_scenes_dir().exists())

    def test_scene_library_ignores_loose_images_and_rejects_invalid_names(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            theater = self._make_theater(directory)
            theater.scenes_dir().mkdir(parents=True)
            Image.new("RGB", (8, 8), "blue").save(theater.scenes_dir() / "Forest.png")
            manager = ReferenceManager(theater, text_response_provider=self.provider, story_state=StoryState())
            self.assertEqual(manager.available_scene_images(), {})
            self.assertFalse(theater.updated_scenes_dir().exists())
            for name in ("", " ", ".", ".."):
                with self.assertRaises(ValueError):
                    manager.create_or_update_scene(name)

    def test_requires_theater(self) -> None:
        with self.assertRaisesRegex(ValueError, "theater is required"):
            ReferenceManager(
                theater=None,  # type: ignore[arg-type]
                text_response_provider=self.provider, story_state=StoryState(),
            )

    def _create_character(self, name: str, description: str = "") -> str:
        return self.manager.create_or_update_character(
            name=name,
            description=description,
            personality="Resolute",
            motivation="Protect the realm",
            quirk="Counts every doorway",
            voice_tags=["female"],
        )

    def test_loads_and_normalizes_initial_characters(self) -> None:
        manager = ReferenceManager(
            self.theater,
            text_response_provider=self.provider,
            canvas_manager=self.canvas_manager,
            story_state=self.story_state,
            image_provider=self.image_provider,
            speech_provider=self.speech_provider,
        )
        characters = manager._parse_initial_characters({
            "Kaelen": {
                "description": "Ranger",
                "personality": "Stoic",
                "voice_type": "MALE, unsupported",
            }
        })
        manager.import_characters(characters)

        self.assertEqual(
            manager.get_present_characters(),
            [
                {
                    "name": "Kaelen",
                    "alias": "kaelen",
                    "gender": "male",
                    "description": "Ranger",
                    "personality": "Stoic",
                    "motivation": "",
                    "quirk": "",
                    "voice_tags": ["male"],
                    "voice_id": "voice_default",
                }
            ],
        )

    def test_limits_present_characters_without_discarding_history(self) -> None:
        manager = ReferenceManager(
            self.theater,
            text_response_provider=self.provider,
            canvas_manager=self.canvas_manager,
            story_state=self.story_state,
            image_provider=self.image_provider,
            speech_provider=self.speech_provider,
        )
        manager.max_active_characters = 2
        for name in ("One", "Two", "Three"):
            manager.create_or_update_character(
                name=name,
                personality="Steady",
                motivation="Help",
                quirk="Hums",
                voice_tags="male",
            )

        self.assertEqual(
            [character["name"] for character in manager.get_present_characters()],
            ["Two", "Three"],
        )
        self.assertEqual(len(manager.export_characters()), 3)

    def test_lookup_lists_and_searches_all_session_characters(self) -> None:
        self._create_character("Lyra", "A mystic scholar")
        self._create_character("Kaelen", "A forest ranger")

        listing = self.manager.lookup_character()
        match = self.manager.lookup_character("scholar")

        self.assertEqual(listing.total_count, 2)
        self.assertEqual(len(listing.characters), 2)
        self.assertIn("Characters encountered (2 total):", listing)
        self.assertEqual(match.total_count, 1)
        self.assertEqual(match.characters[0].name, "Lyra")
        self.assertIn("Lyra", match)
        self.assertNotIn("Kaelen", match)
        pirate = self.manager.lookup_character("pirate")
        self.assertEqual(pirate.total_count, 0)
        self.assertEqual(len(pirate.characters), 0)
        self.assertIn("No characters matching", pirate)

    def test_lookup_character_name_only(self) -> None:
        self._create_character("Lyra", "A mystic scholar")
        self._create_character("Kaelen", "A forest ranger")
        self.manager.update_player_character(
            name="Aiden",
            reference="aiden_img",
            image_description="A battle-tested paladin",
        )

        # Prompt contains Lyra by name -> matches
        res = self.manager.lookup_character("Lyra casts a protective ward", name_only=True)
        self.assertEqual(len(res.characters), 1)
        self.assertEqual(res.characters[0].name, "Lyra")
        self.assertIsNone(res.player)

        # Prompt contains character description/trait ('scholar'), but name_only is True -> no match
        res_trait = self.manager.lookup_character("A mystic scholar reads a dusty book", name_only=True)
        self.assertEqual(len(res_trait.characters), 0)
        self.assertIsNone(res_trait.player)

        # Prompt mentions both Kaelen and Aiden by name -> matches both NPC and player
        res_multi = self.manager.lookup_character("Kaelen and Aiden enter the dense forest", name_only=True)
        self.assertEqual(len(res_multi.characters), 1)
        self.assertEqual(res_multi.characters[0].name, "Kaelen")
        self.assertIsNotNone(res_multi.player)
        if res_multi.player is not None:
            self.assertEqual(res_multi.player.name, "Aiden")

        # Prompt mentions 'paladin' description -> does NOT match player when name_only is True
        res_paladin = self.manager.lookup_character("The paladin raises their shield", name_only=True)
        self.assertIsNone(res_paladin.player)

    def test_generates_missing_profile_fields_from_provider_and_planning_elements(self) -> None:
        self.provider.generate.return_value = SimpleNamespace(
            text=(
                "```json\n"
                '{"personality":"Patient","motivation":"Find truth",'
                '"voice_tags":["male"]}\n'
                "```"
            )
        )
        quirk_service = MagicMock(spec=QuirkGeneratorService)
        quirk_service.get_random_quirk.return_value = "Polishes a brass key"

        with patch(
            "components.reference_manager.get_quirk_generator_service",
            return_value=quirk_service,
        ):
            profile = self.manager.create_or_update_character("Orin", "An archivist")

        self.assertEqual(profile["personality"], "Patient")
        self.assertEqual(profile["motivation"], "Find truth")
        self.assertEqual(profile["voice_tags"], ["male"])
        self.assertEqual(profile["quirk"], "Polishes a brass key")
        quirk_service.get_random_quirk.assert_called_once_with(exclude=[])
        request = self.provider.generate.call_args.args[0]
        self.assertIn("Recover the starblade", request.prompt)
        self.notepad.get_present_elements.assert_called_once_with()

    def test_generation_prompt_uses_live_speech_provider_tag_catalog(self) -> None:
        speech_provider = MagicMock(spec=SpeechProvider)
        speech_provider.get_supported_voice_tags.return_value = {
            "accent": ("British", "General American"),
            "gender": ("female", "male", "nonbinary"),
            "persona": ("Narrator",),
        }
        manager = ReferenceManager(self.theater, text_response_provider=self.provider, canvas_manager=self.canvas_manager, story_state=self.story_state, image_provider=self.image_provider, speech_provider=speech_provider)
        self.provider.generate.return_value = SimpleNamespace(
            text='{"personality":"Patient","motivation":"Find truth","gender":"female","voice_tags":["gender=female","accent=British","persona=Narrator"]}'
        )

        profile = manager.create_or_update_character("Orin")

        prompt = self.provider.generate.call_args.args[0].prompt
        self.assertIn("accent: British, General American", prompt)
        self.assertIn("persona: Narrator", prompt)
        self.assertEqual(profile.voice_tags, ["female", "gender=female", "accent=British", "persona=Narrator"])

    def test_uses_defaults_when_generation_fails(self) -> None:
        self.provider.generate.side_effect = RuntimeError("provider unavailable")
        quirk_service = MagicMock(spec=QuirkGeneratorService)
        quirk_service.get_random_quirk.return_value = "Checks the exits"

        with patch(
            "components.reference_manager.get_quirk_generator_service",
            return_value=quirk_service,
        ):
            profile = self.manager.create_or_update_character("Mira")

        self.assertEqual(profile["personality"], "Enigmatic and watchful.")
        self.assertEqual(profile["motivation"], "Survive and prosper in the current scene.")
        self.assertEqual(profile["voice_tags"], ["female"])
        self.assertEqual(profile["quirk"], "Checks the exits")
        quirk_service.get_random_quirk.assert_called_once_with(exclude=[])

    def test_generated_quirk_excludes_quirks_of_present_characters(self) -> None:
        self._create_character("Lyra")
        quirk_service = MagicMock(spec=QuirkGeneratorService)
        quirk_service.get_random_quirk.return_value = "Checks the exits"

        with patch(
            "components.reference_manager.get_quirk_generator_service",
            return_value=quirk_service,
        ):
            profile = self.manager.create_or_update_character(
                "Mira",
                personality="Watchful",
                motivation="Keep everyone safe",
                voice_tags=["female"],
            )

        self.assertEqual(profile["quirk"], "Checks the exits")
        quirk_service.get_random_quirk.assert_called_once_with(
            exclude=["Counts every doorway"]
        )

    def test_create_or_update_character_mutates_state_and_notifies(self) -> None:
        result = self._create_character("Lyra")

        self.assertIn("Created character 'Lyra'", result)
        self.assertEqual(self.manager.count(), 1)

    def test_stores_character_models_by_stable_alias(self) -> None:
        self._create_character("Mara Venn")

        self.assertEqual(list(self.manager._characters), ["mara_venn"])
        self.assertIsInstance(self.manager._characters["mara_venn"], Character)

    def test_empty_character_name_does_not_mutate_or_notify(self) -> None:
        result = self._create_character("   ")

        self.assertIsNone(result)
        self.assertEqual(self.manager.count(), 0)

    def test_applies_at_most_two_character_updates(self) -> None:
        updates = [
            {
                "name": name,
                "personality": "Alert",
                "motivation": "Investigate",
                "quirk": "Tilts their head",
                "voice_tags": ["male"],
            }
            for name in ("One", "Two", "Three")
        ]

        manifested = self.manager.apply_character_updates(updates)

        self.assertEqual([character["name"] for character in manifested], ["One", "Two"])
        self.assertEqual(self.manager.count(), 2)

    def test_clear_scene_returns_count_and_notifies(self) -> None:
        self._create_character("Lyra")
        self._create_character("Kaelen")

        removed = self.manager.clear_scene()

        self.assertEqual(removed, 2)
        self.assertEqual(self.manager.get_present_characters(), [])

    def test_export_is_defensive_and_import_replaces_state(self) -> None:
        self._create_character("Lyra")
        exported = self.manager.export_characters()
        exported[0].name = "Changed"
        self.assertEqual(self.manager.get_present_characters()[0].name, "Lyra")

        self.manager.import_characters(
            [{"name": "Orin", "description": "Archivist", "voice_tags": "male", "gender": "male"}]
        )
        self.assertEqual([character["name"] for character in self.manager.export_characters()], ["Orin"])
        self.assertEqual(self.manager.export_characters()[0]["voice_tags"], ["male"])
        self.assertEqual(self.manager.export_characters()[0]["gender"], "male")

    def test_create_or_update_character_with_explicit_gender_and_nonbinary(self) -> None:
        quirk_service = MagicMock(spec=QuirkGeneratorService)
        quirk_service.get_random_quirk.return_value = "Plays with a coin"

        with patch(
            "components.reference_manager.get_quirk_generator_service",
            return_value=quirk_service,
        ):
            # Explicit male
            male_prof = self.manager.create_or_update_character("Cedric", gender="male")
            self.assertEqual(male_prof["gender"], "male")
            self.assertIn("male", male_prof["voice_tags"])

            # Explicit nonbinary
            nb_prof = self.manager.create_or_update_character("Rowan", gender="nonbinary")
            self.assertEqual(nb_prof["gender"], "nonbinary")
            self.assertIn("nonbinary", nb_prof["voice_tags"])

            # Alias nb
            nb_alias = self.manager.create_or_update_character("Ash", gender="nb")
            self.assertEqual(nb_alias["gender"], "nonbinary")
            self.assertIn("nonbinary", nb_alias["voice_tags"])

    def test_get_character_voice_tags_direct_lookup(self) -> None:
        self.manager.create_or_update_character("Rowan", gender="nonbinary")
        self.assertEqual(self.manager.get_character_voice_tags("Rowan"), ["nonbinary"])
        self.assertEqual(self.manager.get_character_voice_tags("rowan"), ["nonbinary"])
        self.assertEqual(self.manager.get_character_voice_tags("Unknown"), [])

    def test_reference_manager_binds_exact_reference_and_stable_voice(self) -> None:
        speech_provider = MagicMock(spec=SpeechProvider)
        speech_provider.select_voice.return_value = "voice_lyra"
        with tempfile.TemporaryDirectory() as ref_dir:
            ref_path = str(Path(ref_dir) / "lyra.png")
            Image.new("RGB", (10, 10), color="pink").save(ref_path)
            theater = MagicMock(spec=Theater)
            theater.scenes_dir.return_value = Path("/nonexistent/base_scenes")
            theater.updated_scenes_dir.return_value = Path("/nonexistent/scenes")
            theater.characters_dir.return_value = Path("/nonexistent/base_characters")
            theater.updated_characters_dir.return_value = Path(ref_dir) / "references" / "characters"
            theater.references_dir.return_value = Path(ref_dir)
            manager = ReferenceManager(
                theater,
                text_response_provider=self.provider, canvas_manager=self.canvas_manager, story_state=self.story_state, image_provider=self.image_provider, speech_provider=speech_provider,
            )

            manager.create_or_update_character(
                "Lyra", personality="Curious", motivation="Learn", quirk="Hums",
                gender="female", image_reference="lyra",
            )
            # A later profile update does not silently replace either identity binding.
            manager.create_or_update_character("Lyra", personality="Brave", motivation="Learn", quirk="Hums", gender="female")

            character = manager.export_characters()[0]
            self.assertEqual(character["image_reference"], "output/artifacts/updated_references/characters/Lyra/1.png")
            self.assertEqual(Path(character.image_reference_path).read_bytes(), Path(ref_path).read_bytes())
            self.assertTrue(Path(character.image_reference_path).is_relative_to(theater.updated_characters_dir()))
            self.assertEqual(character["voice_id"], "voice_lyra")
            speech_provider.select_voice.assert_called_once()

    def test_reference_manager_generates_a_dedicated_portrait_without_image_tools(self) -> None:
        image = Image.new("RGB", (8, 8), "purple")
        payload = BytesIO()
        image.save(payload, "PNG")
        provider = MagicMock(spec=ImageProvider)
        provider.generate.return_value = ImageGenerationResult(
            image_bytes=payload.getvalue(), mime_type="image/png", provider="fast", model="portrait",
        )
        with tempfile.TemporaryDirectory() as directory:
            output = str(Path(directory) / "Mira" / "1.png")
            theater = MagicMock(spec=Theater)
            theater.scenes_dir.return_value = Path("/nonexistent/base_scenes")
            theater.updated_scenes_dir.return_value = Path("/nonexistent/scenes")
            theater.characters_dir.return_value = Path("/nonexistent/base_characters")
            theater.updated_characters_dir.return_value = Path(directory)
            theater.references_dir.return_value = Path(directory)
            manager = ReferenceManager(
                theater,
                text_response_provider=self.provider, canvas_manager=self.canvas_manager, story_state=self.story_state, image_provider=provider, speech_provider=self.speech_provider,
            )
            manager.create_or_update_character("Mira", personality="Alert", motivation="Help", quirk="Hums", gender="female")
            character = manager.export_characters()[0]
            self.assertEqual(character["image_reference_path"], output)
            self.assertTrue(Path(output).is_file())
        provider.generate.assert_called_once()

    def test_reference_manager_gating_and_iteration_chaining(self) -> None:
        image = Image.new("RGB", (8, 8), "purple")
        payload = BytesIO()
        image.save(payload, "PNG")
        provider = MagicMock(spec=ImageProvider)
        provider.generate.return_value = ImageGenerationResult(
            image_bytes=payload.getvalue(), mime_type="image/png", provider="fast", model="portrait",
        )
        with tempfile.TemporaryDirectory() as directory:
            iter1_output = str(Path(directory) / "Soran" / "1.png")
            iter2_output = str(Path(directory) / "Soran" / "2.png")

            theater = MagicMock(spec=Theater)
            theater.scenes_dir.return_value = Path("/nonexistent/base_scenes")
            theater.updated_scenes_dir.return_value = Path("/nonexistent/scenes")
            theater.characters_dir.return_value = Path("/nonexistent/base_characters")
            theater.updated_characters_dir.return_value = Path(directory)
            theater.references_dir.return_value = Path(directory)
            manager = ReferenceManager(
                theater,
                text_response_provider=self.provider, canvas_manager=self.canvas_manager, story_state=self.story_state, image_provider=provider, speech_provider=self.speech_provider,
            )

            # 1. Initial creation generates iteration 1
            char1 = manager.create_or_update_character(
                "Soran", description="A young scout in leather tunic", personality="Brave", gender="male",
            )
            self.assertIsNotNone(char1)
            self.assertEqual(char1["image_reference_path"], iter1_output)
            self.assertTrue(Path(iter1_output).is_file())
            self.assertEqual(provider.generate.call_count, 1)

            # Verify call 1 had no reference images
            req1 = provider.generate.call_args_list[0][0][0]
            self.assertEqual(len(req1.references), 0)

            # 2. Updating personality/quirk without description change does NOT regenerate
            char2 = manager.create_or_update_character(
                "Soran", personality="Cautious and observant", quirk="Fidgets with compass",
            )
            self.assertIsNotNone(char2)
            self.assertEqual(char2["image_reference_path"], iter1_output)
            self.assertEqual(provider.generate.call_count, 1)  # No new generation!

            # 3. Updating with the identical description does NOT regenerate
            char3 = manager.create_or_update_character(
                "Soran", description="A young scout in leather tunic",
            )
            self.assertIsNotNone(char3)
            self.assertEqual(char3["image_reference_path"], iter1_output)
            self.assertEqual(provider.generate.call_count, 1)  # Still 1!

            # 4. Updating description DOES regenerate, producing iteration 2 with iteration 1 as reference
            char4 = manager.create_or_update_character(
                "Soran", description="Battle-hardened scout wearing spiked iron armor and a wolf cloak",
            )
            self.assertIsNotNone(char4)
            self.assertEqual(char4["image_reference_path"], iter2_output)
            self.assertTrue(Path(iter2_output).is_file())
            self.assertEqual(provider.generate.call_count, 2)

            # Verify call 2 had iteration 1 as reference
            req2 = provider.generate.call_args_list[1][0][0]
            self.assertEqual(len(req2.references), 1)
            self.assertEqual(req2.references[0].name, "1.png")
            self.assertEqual(req2.references[0].label, "Soran")

            # 5. Querying latest reference path returns iteration 2
            latest_path = manager.get_latest_reference_path_for_character("Soran")
            self.assertEqual(latest_path, iter2_output)
            # Querying by directory also returns iteration 2
            self.assertEqual(manager.get_latest_reference_path_for_character("references/Soran"), iter2_output)
            # Querying by iteration 1 also returns latest iteration 2
            self.assertEqual(manager.get_latest_reference_path_for_character("references/Soran/1.png"), iter2_output)

    def test_player_character_schema_and_aliases(self) -> None:
        player = PlayerCharacter(
            name="Aiden",
            reference="hero_ref",
            image_description="A weary wanderer in leather armor",
        )
        self.assertEqual(player.name, "Aiden")
        self.assertEqual(player.reference, "hero_ref")
        self.assertEqual(player.image_description, "A weary wanderer in leather armor")
        self.assertEqual(player.description, "A weary wanderer in leather armor")
        self.assertEqual(player.image_reference, "hero_ref")
        self.assertEqual(player["name"], "Aiden")
        self.assertEqual(player["reference"], "hero_ref")

        # Test alias coercion from dict
        player2 = PlayerCharacter.model_validate({
            "name": "Rowan",
            "description": "Silver-haired mage",
            "image_reference": "rowan_portrait",
        })
        self.assertEqual(player2.name, "Rowan")
        self.assertEqual(player2.image_description, "Silver-haired mage")
        self.assertEqual(player2.reference, "rowan_portrait")

    def test_reference_manager_manages_player_character_and_binds_reference(self) -> None:
        with tempfile.TemporaryDirectory() as ref_dir:
            ref_path = str(Path(ref_dir) / "hero.png")
            Image.new("RGB", (10, 10), color="blue").save(ref_path)
            theater = MagicMock(spec=Theater)
            theater.scenes_dir.return_value = Path("/nonexistent/base_scenes")
            theater.updated_scenes_dir.return_value = Path("/nonexistent/scenes")
            theater.characters_dir.return_value = Path("/nonexistent/base_characters")
            theater.updated_characters_dir.return_value = Path(ref_dir) / "references" / "characters"
            theater.references_dir.return_value = Path(ref_dir)
            manager = ReferenceManager(
                theater,
                text_response_provider=self.provider, canvas_manager=self.canvas_manager, story_state=self.story_state, image_provider=self.image_provider, speech_provider=self.speech_provider,
            )

            self.assertIsNone(manager.get_player_character())
            self.assertIsNone(manager.get_player_reference())

            player = manager.update_player_character(
                name="Valen",
                reference="hero",
                image_description="Tall knight in etched plate armor",
            )
            self.assertEqual(player.name, "Valen")
            self.assertEqual(player.reference, "output/artifacts/updated_references/characters/Valen/1.png")
            self.assertEqual(Path(player.reference_path).read_bytes(), Path(ref_path).read_bytes())
            self.assertTrue(Path(player.reference_path).is_relative_to(theater.updated_characters_dir()))
            self.assertEqual(player.reference_source, "existing")
            self.assertEqual(manager.get_player_reference(), player.reference)

            # Calling update again preserves bindings unless reference is updated
            updated = manager.update_player_character(image_description="Armor now tarnished")
            self.assertEqual(updated.image_description, "Armor now tarnished")
            self.assertEqual(updated.reference, player.reference)
            self.assertEqual(updated.reference_path, player.reference_path)

    def test_reference_manager_generates_player_portrait_when_missing(self) -> None:
        image = Image.new("RGB", (8, 8), "blue")
        payload = BytesIO()
        image.save(payload, "PNG")
        provider = MagicMock(spec=ImageProvider)
        provider.generate.return_value = ImageGenerationResult(
            image_bytes=payload.getvalue(), mime_type="image/png", provider="fast", model="portrait",
        )
        with tempfile.TemporaryDirectory() as directory:
            output = str(Path(directory) / "Valen" / "1.png")
            theater = MagicMock(spec=Theater)
            theater.scenes_dir.return_value = Path("/nonexistent/base_scenes")
            theater.updated_scenes_dir.return_value = Path("/nonexistent/scenes")
            theater.characters_dir.return_value = Path("/nonexistent/base_characters")
            theater.updated_characters_dir.return_value = Path(directory)
            theater.references_dir.return_value = Path(directory)
            manager = ReferenceManager(
                theater,
                text_response_provider=self.provider, canvas_manager=self.canvas_manager, story_state=self.story_state, image_provider=provider, speech_provider=self.speech_provider,
            )
            player = manager.update_player_character(
                name="Valen",
                image_description="Cloaked rogue with twin daggers",
            )
            self.assertEqual(player.reference_path, output)
            self.assertEqual(player.reference_source, "generated")
            self.assertTrue(Path(output).is_file())
        provider.generate.assert_called_once()

    def test_player_character_gating_and_iteration_chaining(self) -> None:
        image = Image.new("RGB", (8, 8), "purple")
        payload = BytesIO()
        image.save(payload, "PNG")
        provider = MagicMock(spec=ImageProvider)
        provider.generate.return_value = ImageGenerationResult(
            image_bytes=payload.getvalue(), mime_type="image/png", provider="fast", model="portrait",
        )
        with tempfile.TemporaryDirectory() as directory:
            iter1_output = str(Path(directory) / "Valen" / "1.png")
            iter2_output = str(Path(directory) / "Valen" / "2.png")

            theater = MagicMock(spec=Theater)
            theater.scenes_dir.return_value = Path("/nonexistent/base_scenes")
            theater.updated_scenes_dir.return_value = Path("/nonexistent/scenes")
            theater.characters_dir.return_value = Path("/nonexistent/base_characters")
            theater.updated_characters_dir.return_value = Path(directory)
            theater.references_dir.return_value = Path(directory)
            manager = ReferenceManager(
                theater,
                text_response_provider=self.provider, canvas_manager=self.canvas_manager, story_state=self.story_state, image_provider=provider, speech_provider=self.speech_provider,
            )

            # 1. Initial creation generates iteration 1
            p1 = manager.update_player_character(
                name="Valen", image_description="A young scout in leather tunic",
            )
            self.assertEqual(p1.reference_path, iter1_output)
            self.assertTrue(Path(iter1_output).is_file())
            self.assertEqual(provider.generate.call_count, 1)

            # Verify call 1 had no reference images
            req1 = provider.generate.call_args_list[0][0][0]
            self.assertEqual(len(req1.references), 0)

            # 2. Updating name only without description change does NOT regenerate
            p2 = manager.update_player_character(name="Valen the Scout")
            self.assertEqual(p2.name, "Valen the Scout")
            self.assertEqual(p2.reference_path, iter1_output)
            self.assertEqual(provider.generate.call_count, 1)

            # 3. Updating with the identical description does NOT regenerate
            p3 = manager.update_player_character(image_description="A young scout in leather tunic")
            self.assertEqual(p3.reference_path, iter1_output)
            self.assertEqual(provider.generate.call_count, 1)

            # 4. Updating description DOES regenerate, producing iteration 2 with iteration 1 as reference
            p4 = manager.update_player_character(
                image_description="Battle-hardened scout wearing spiked iron armor and a wolf cloak",
            )
            self.assertEqual(p4.reference_path, iter2_output)
            self.assertTrue(Path(iter2_output).is_file())
            self.assertEqual(provider.generate.call_count, 2)

            # Verify call 2 had iteration 1 as reference
            req2 = provider.generate.call_args_list[1][0][0]
            self.assertEqual(len(req2.references), 1)
            self.assertEqual(req2.references[0].name, "1.png")
            self.assertEqual(req2.references[0].label, "Valen the Scout")

            # 5. Querying latest reference path returns iteration 2
            self.assertEqual(manager.get_latest_reference_path_for_character("Valen the Scout"), iter2_output)
            self.assertEqual(manager.get_latest_reference_path_for_character("player"), iter2_output)
            self.assertEqual(manager.get_latest_reference_path_for_character("references/Valen"), iter2_output)
            self.assertEqual(manager.get_latest_reference_path_for_character("references/Valen/1.png"), iter2_output)

    def test_player_character_export_and_import(self) -> None:
        manager = ReferenceManager(
            self.theater, text_response_provider=self.provider, canvas_manager=self.canvas_manager, story_state=self.story_state, image_provider=self.image_provider, speech_provider=self.speech_provider,
        )
        manager.update_player_character(
            name="Cora",
            reference="cora_portrait",
            image_description="Alchemist with goggles",
        )
        exported = manager.export_player_character()
        self.assertIsNotNone(exported)
        self.assertEqual(exported["name"], "Cora")
        self.assertEqual(exported["image_description"], "Alchemist with goggles")

        manager2 = ReferenceManager(
            self.theater, text_response_provider=self.provider, canvas_manager=self.canvas_manager, story_state=self.story_state, image_provider=self.image_provider, speech_provider=self.speech_provider,
        )
        manager2.import_player_character(exported)
        player2 = manager2.get_player_character()
        self.assertIsNotNone(player2)
        self.assertEqual(player2.name, "Cora")

    def test_lookup_character_includes_player_character(self) -> None:
        self.manager.update_player_character(
            name="Aiden",
            reference="aiden_img",
            image_description="A battle-tested paladin",
        )
        self._create_character("Lyra", "A mystic scholar")

        listing = self.manager.lookup_character()
        self.assertEqual(listing.total_count, 2)
        self.assertEqual(len(listing.characters), 1)
        self.assertIsNotNone(listing.player)
        if listing.player is not None:
            self.assertEqual(listing.player.name, "Aiden")
        self.assertIn("Characters encountered (2 total):", listing)
        self.assertIn("[Player Character] Aiden:", listing)
        self.assertIn("Lyra", listing)

        match_player = self.manager.lookup_character("paladin")
        self.assertEqual(match_player.total_count, 1)
        self.assertIsNotNone(match_player.player)
        if match_player.player is not None:
            self.assertEqual(match_player.player.name, "Aiden")
        self.assertEqual(len(match_player.characters), 0)
        self.assertIn("Aiden", match_player)
        self.assertNotIn("Lyra", match_player)

    def test_create_or_update_character_upsert_existing_updates_only_specified_fields(self) -> None:
        self.manager.create_or_update_character(
            name="Orin",
            description="An archivist",
            personality="Patient",
            motivation="Find truth",
            quirk="Polishes a brass key",
            gender="male",
            voice_tags=["male"],
        )
        self.provider.generate.reset_mock()

        # Update description and personality only; leave motivation, quirk, gender, voice unspecified
        updated = self.manager.create_or_update_character(
            name="Orin",
            description="Chief Archivist of the High Library",
            personality="Obsessive and perfectionist",
        )

        self.assertIsNotNone(updated)
        self.provider.generate.assert_not_called()
        self.assertEqual(updated.description, "Chief Archivist of the High Library")
        self.assertEqual(updated.personality, "Obsessive and perfectionist")
        self.assertEqual(updated.motivation, "Find truth")
        self.assertEqual(updated.quirk, "Polishes a brass key")
        self.assertEqual(updated.gender, "male")
        self.assertEqual(updated.voice_tags, ["male"])
        self.assertEqual(self.manager.count(), 1)

    def test_create_or_update_character_upsert_updates_gender_and_voice_tags(self) -> None:
        self.manager.create_or_update_character(
            name="Rowan",
            description="A wandering healer",
            personality="Empathetic",
            motivation="Heal the afflicted",
            quirk="Collects herbs in pockets",
            gender="female",
            voice_tags=["female"],
        )
        self.provider.generate.reset_mock()

        updated = self.manager.create_or_update_character(
            name="Rowan",
            gender="nonbinary",
        )

        self.assertIsNotNone(updated)
        self.provider.generate.assert_not_called()
        self.assertEqual(updated.gender, "nonbinary")
        self.assertIn("nonbinary", updated.voice_tags)
        self.assertNotIn("female", updated.voice_tags)
        self.assertEqual(updated.personality, "Empathetic")

    def test_create_or_update_character_prioritizes_serialized_story_state_across_initializations(self) -> None:
        # Simulate serialized story state loaded from previous session/persistence
        serialized_story_state = {
            "story_planning_state": {
                "characters": [
                    {
                        "name": "Boran",
                        "alias": "boran",
                        "gender": "male",
                        "description": "Veteran gatekeeper of Ironhold",
                        "personality": "Stoic and unwavering",
                        "motivation": "Protect the city gates",
                        "quirk": "Chews dried mint leaves",
                        "voice_tags": ["male"],
                        "voice_id": "voice_boran_unique",
                        "image_reference": "boran_face_ref",
                    }
                ]
            }
        }
        story_state = StoryState()
        story_state.load(serialized_story_state)
        self.manager.story_state = story_state
        self.assertEqual(self.manager.count(), 0)
        self.provider.generate.reset_mock()

        # Story module views propose creating Boran with contradictory traits
        profile = self.manager.create_or_update_character(
            name="Boran",
            description="A young, timid sentry",
            personality="Cowardly and easily frightened",
            motivation="Flee from danger",
            quirk="Fidgets nervously",
            gender="female",
        )

        self.assertIsNotNone(profile)
        # LLM text provider shouldn't need to generate missing traits
        self.provider.generate.assert_not_called()

        # Serialized traits must take priority over story module's views for consistency
        self.assertEqual(profile.gender, "male")
        self.assertEqual(profile.personality, "Stoic and unwavering")
        self.assertEqual(profile.motivation, "Protect the city gates")
        self.assertEqual(profile.quirk, "Chews dried mint leaves")
        self.assertEqual(profile.description, "Veteran gatekeeper of Ironhold")
        self.assertEqual(profile.voice_id, "voice_boran_unique")
        self.assertEqual(profile.image_reference, "boran_face_ref")
        self.assertEqual(self.manager.count(), 1)

    def test_create_or_update_character_partial_serialized_fills_missing_from_views_or_generation(self) -> None:
        serialized_story_state = {
            "story_planning_state": {
                "characters": [
                    {
                        "name": "Kael",
                        "alias": "kael",
                        "gender": "nonbinary",
                        "voice_tags": ["nonbinary"],
                        "personality": "Stealthy rogue",
                    }
                ]
            }
        }
        story_state = StoryState()
        story_state.load(serialized_story_state)
        self.manager.story_state = story_state
        quirk_service = MagicMock(spec=QuirkGeneratorService)
        quirk_service.get_random_quirk.return_value = "Always counts coins twice"

        # Story module specifies motivation, but quirk is missing in both
        with patch(
            "components.reference_manager.get_quirk_generator_service",
            return_value=quirk_service,
        ):
            profile = self.manager.create_or_update_character(
                name="Kael",
                description="Shadow operative",
                motivation="Recover the stolen ledger",
            )

        self.assertIsNotNone(profile)
        # Serialized traits prioritized
        self.assertEqual(profile.gender, "nonbinary")
        self.assertEqual(profile.personality, "Stealthy rogue")
        # Missing from serialized filled by story module view
        self.assertEqual(profile.motivation, "Recover the stolen ledger")
        self.assertEqual(profile.description, "Shadow operative")
        # Missing quirk generated
        self.assertEqual(profile.quirk, "Always counts coins twice")

    def test_create_or_update_character_preserves_explicit_gender_when_story_state_only_has_voice_id(self) -> None:
        self.speech_provider.get_supported_voice_tags.return_value = {
            "gender": ("female", "male", "nonbinary"),
            "pitch": ("low", "medium", "high"),
        }
        story_state = StoryState()
        story_state.assign_character_voice("Vault Keeper", "voice-aria")
        self.manager.story_state = story_state

        profile = self.manager.create_or_update_character(
            name="Vault Keeper",
            description="Cloaked custodian",
            personality="Measured",
            motivation="Protect the vault",
            quirk="Taps silver rings",
            gender="nonbinary",
            voice_tags=["nonbinary", "accent=british"],
        )

        self.assertIsNotNone(profile)
        self.assertEqual(profile.gender, "nonbinary")
        self.assertEqual(profile.voice_tags, ["nonbinary", "accent=british"])
        self.assertEqual(profile.voice_id, "voice-aria")

    def test_create_or_update_character_accepts_responder_voice_tags_when_recorder_omits_them(self) -> None:
        self.speech_provider.get_supported_voice_tags.return_value = {
            "gender": ("female", "male", "nonbinary"),
            "pitch": ("low", "medium", "high"),
        }
        story_state = StoryState()
        story_state.update_character_voice_tags({"Captain Soren": ["male", "accent=scottish"]})
        story_state.assign_character_voice("Captain Soren", "voice-bram")
        self.manager.story_state = story_state

        profile = self.manager.create_or_update_character(
            name="Captain Soren",
            description="Harbor captain",
            personality="Gruff",
            motivation="Guard the pier",
            quirk="Taps compass glass",
        )

        self.assertIsNotNone(profile)
        self.assertEqual(profile.gender, "male")
        self.assertEqual(profile.voice_tags, ["male", "accent=scottish"])
        self.assertEqual(profile.voice_id, "voice-bram")

    def test_get_character_references(self) -> None:
        manager = ReferenceManager(
            self.theater, text_response_provider=self.provider, canvas_manager=self.canvas_manager, story_state=self.story_state, image_provider=self.image_provider, speech_provider=self.speech_provider
        )
        self.assertEqual(manager.get_character_references(), [])

        manager.set_player_character(
            PlayerCharacter(name="Aiden", reference="hero_portrait", reference_path="/references/hero.png")
        )
        self.assertEqual(manager.get_character_references(), ["hero_portrait", "/references/hero.png"])

        manager.create_or_update_character(
            "Lyra",
            personality="Curious",
            motivation="Explore",
            quirk="Hums",
            gender="female",
            image_reference="lyra_portrait",
        )
        # Lyra portrait alias and deduplication
        refs = manager.get_character_references()
        self.assertIn("hero_portrait", refs)
        self.assertIn("lyra_portrait", refs)
        self.assertEqual(len(refs), len(set(r.casefold() for r in refs)))

    def test_reference_manager_resolves_existing_reference_for_character_name_slug(self) -> None:
        provider = MagicMock(spec=ImageProvider)
        with tempfile.TemporaryDirectory() as ref_dir:
            ref_path = str(Path(ref_dir) / "lady_lux.jpg")
            Image.new("RGB", (10, 10), color="yellow").save(ref_path)
            theater = MagicMock(spec=Theater)
            theater.scenes_dir.return_value = Path("/nonexistent/base_scenes")
            theater.updated_scenes_dir.return_value = Path("/nonexistent/scenes")
            theater.characters_dir.return_value = Path("/nonexistent/base_characters")
            theater.updated_characters_dir.return_value = Path(ref_dir) / "references" / "characters"
            theater.references_dir.return_value = Path(ref_dir)
            manager = ReferenceManager(
                theater,
                text_response_provider=self.provider, canvas_manager=self.canvas_manager, story_state=self.story_state, image_provider=provider, speech_provider=self.speech_provider,
            )

            char = manager.create_or_update_character(
                "Lady Lux",
                personality="Glamorous",
                motivation="Freedom",
                quirk="Plays sax riffs",
                gender="female",
            )

            self.assertIsNotNone(char)
            self.assertEqual(char.image_reference, "output/artifacts/updated_references/characters/Lady_Lux/1.jpg")
            self.assertEqual(Path(char.image_reference_path).read_bytes(), Path(ref_path).read_bytes())
            self.assertTrue(Path(char.image_reference_path).is_relative_to(theater.updated_characters_dir()))
            self.assertEqual(char["image_reference_source"], "existing")
            provider.generate.assert_not_called()

    def test_reference_manager_prefers_base_reference_over_generated_character_png(self) -> None:
        provider = MagicMock(spec=ImageProvider)
        with tempfile.TemporaryDirectory() as ref_dir:
            gen_path = str(Path(ref_dir) / "Lady_Lux_character.png")
            ref_path = str(Path(ref_dir) / "lady_lux.jpg")
            Image.new("RGB", (10, 10), color="gray").save(gen_path)
            Image.new("RGB", (10, 10), color="yellow").save(ref_path)
            theater = MagicMock(spec=Theater)
            theater.scenes_dir.return_value = Path("/nonexistent/base_scenes")
            theater.updated_scenes_dir.return_value = Path("/nonexistent/scenes")
            theater.characters_dir.return_value = Path("/nonexistent/base_characters")
            theater.updated_characters_dir.return_value = Path(ref_dir) / "references" / "characters"
            theater.references_dir.return_value = Path(ref_dir)
            manager = ReferenceManager(
                theater,
                text_response_provider=self.provider, canvas_manager=self.canvas_manager, story_state=self.story_state, image_provider=provider, speech_provider=self.speech_provider,
            )

            char = manager.create_or_update_character(
                "Lady Lux",
                personality="Glamorous",
                motivation="Freedom",
                quirk="Plays sax riffs",
                gender="female",
            )

            self.assertIsNotNone(char)
            self.assertEqual(char.image_reference, "output/artifacts/updated_references/characters/Lady_Lux/1.jpg")
            self.assertEqual(Path(char.image_reference_path).read_bytes(), Path(ref_path).read_bytes())
            self.assertTrue(Path(char.image_reference_path).is_relative_to(theater.updated_characters_dir()))
            self.assertEqual(char["image_reference_source"], "existing")
            provider.generate.assert_not_called()

    def test_reference_manager_resolves_player_character_by_slug(self) -> None:
        provider = MagicMock(spec=ImageProvider)
        with tempfile.TemporaryDirectory() as ref_dir:
            ref_path = str(Path(ref_dir) / "retro_pulsar.jpg")
            Image.new("RGB", (10, 10), color="blue").save(ref_path)
            theater = MagicMock(spec=Theater)
            theater.scenes_dir.return_value = Path("/nonexistent/base_scenes")
            theater.updated_scenes_dir.return_value = Path("/nonexistent/scenes")
            theater.characters_dir.return_value = Path("/nonexistent/base_characters")
            theater.updated_characters_dir.return_value = Path(ref_dir) / "references" / "characters"
            theater.references_dir.return_value = Path(ref_dir)
            manager = ReferenceManager(
                theater,
                text_response_provider=self.provider, canvas_manager=self.canvas_manager, story_state=self.story_state, image_provider=provider, speech_provider=self.speech_provider,
            )

            player = manager.update_player_character(
                name="Retro Pulsar",
                image_description="Astronaut in 1960s suit",
            )

            self.assertEqual(player.name, "Retro Pulsar")
            self.assertEqual(player.reference, "output/artifacts/updated_references/characters/Retro_Pulsar/1.jpg")
            self.assertEqual(Path(player.reference_path).read_bytes(), Path(ref_path).read_bytes())
            self.assertTrue(Path(player.reference_path).is_relative_to(theater.updated_characters_dir()))
            self.assertEqual(player.reference_source, "existing")
            provider.generate.assert_not_called()


    def test_adventure_characters_are_loaded_only_when_introduced(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            theater = self._make_theater(directory)
            authored = theater.characters_dir() / "Arthur Modella"
            authored.mkdir(parents=True)
            portrait = authored / "1.png"
            Image.new("RGB", (8, 8), "blue").save(portrait)
            profile = authored / "character.yaml"
            profile.write_text(
                "description: A wizard\npersonality: Patient\nmotivation: Find truth\n"
                "quirk: Hums\ngender: male\nvoice_tags: [male]\n", encoding="utf-8",
            )
            original = profile.read_bytes()
            session = theater.updated_characters_dir() / "Unseen Guard"
            session.mkdir(parents=True)
            (session / "character.yaml").write_bytes(original)
            Image.new("RGB", (8, 8), "red").save(session / "1.png")
            state = StoryState(adventure_mode=True)
            with patch.object(Theater, "config", return_value={"story_planning": {"adventure_mode": True}}):
                manager = ReferenceManager(
                    theater, text_response_provider=self.provider, story_state=state,
                    image_provider=self.image_provider, speech_provider=self.speech_provider,
                )
            self.assertEqual(manager.count(), 0)
            self.assertEqual(manager.lookup_character().characters, [])
            self.assertEqual(manager.get_present_characters(), [])
            self.assertEqual(state.get_characters(), {})
            self.assertEqual(state.get_character_references(), [])
            self.assertNotIn("characters", state.serialize())
            self.provider.generate.assert_not_called()
            self.image_provider.generate.assert_not_called()
            self.speech_provider.select_voice.assert_not_called()
            self.assertEqual(set(manager.available_character_images()), {"Arthur Modella", "Unseen Guard"})

            character = manager.create_or_update_character("arthur_modella", motivation="Protect the pass")
            assert character is not None
            self.assertEqual(character.description, "A wizard")
            self.assertEqual(character.personality, "Patient")
            self.assertEqual(character.motivation, "Protect the pass")
            self.assertEqual(character.quirk, "Hums")
            self.assertEqual(character.gender, "male")
            self.assertEqual(character.voice_tags, ["male"])
            self.assertEqual(Path(character.image_reference_path).read_bytes(), portrait.read_bytes())
            self.assertEqual([c.name for c in manager.get_present_characters()], [character.name])
            self.assertEqual(list(state.get_characters()), [character.name])
            self.assertEqual(len(state.serialize()["characters"]), 1)
            self.assertEqual(manager.lookup_character("Unseen Guard").characters, [])
            self.provider.generate.assert_not_called()
            self.image_provider.generate.assert_not_called()
            self.assertEqual(profile.read_bytes(), original)

            guard = manager.create_or_update_character("Unseen Guard")
            assert guard is not None
            self.assertEqual(guard.personality, "Patient")
            self.assertEqual(manager.count(), 2)

    def test_authored_characters_are_registered_at_initialization_and_tags_resolve(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            theater = self._make_theater(directory)
            base = theater.characters_dir()
            (base / "Grim Vallos").mkdir(parents=True)
            (base / "Arthur Modella").mkdir()
            Image.new("RGB", (8, 8), "red").save(base / "Arthur Modella" / "1.png")
            Image.new("RGB", (8, 8), "blue").save(base / "Grim Vallos" / "1.png")
            Image.new("RGB", (8, 8), "green").save(base / "Grim Vallos" / "2.png")
            self.provider.generate.return_value = SimpleNamespace(
                text='{"personality":"Patient","motivation":"Find truth","gender":"male","voice_tags":["male"]}'
            )
            with patch.object(ReferenceManager, "create_or_update_character", autospec=True, side_effect=ReferenceManager.create_or_update_character) as register:
                manager = ReferenceManager(theater, text_response_provider=self.provider, story_state=self.story_state)
            self.assertEqual(register.call_count, 2)
            self.assertEqual(manager.count(), 2)
            self.assertEqual([character.name for character in manager.lookup_character().characters], ["Arthur Modella", "Grim Vallos"])
            self.assertEqual([character.name for character in manager.get_present_characters()], ["Arthur Modella", "Grim Vallos"])
            self.assertEqual([character["name"] for character in self.story_state.get_present_characters()], ["Arthur Modella", "Grim Vallos"])

            references, error = manager.resolve_provider_references(
                None, "<Arthur Modella> steps back from <Grim Vallos> as <Arthur Modella> waves.",
            )

            self.assertIsNone(error)
            self.assertEqual([ref.label for ref in references], ["Arthur Modella", "Grim Vallos"])
            self.assertEqual(references[0].data, (base / "Arthur Modella" / "1.png").read_bytes())
            self.assertEqual(references[1].data, (base / "Grim Vallos" / "2.png").read_bytes())
            self.assertFalse(theater.updated_characters_dir().exists())
            self.assertEqual(manager.count(), 2)
            self.assertEqual(set(manager.available_character_images()), {"Arthur Modella", "Grim Vallos"})

    def test_character_yaml_initializes_traits_and_persists_session_updates(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            theater = self._make_theater(directory)
            authored = theater.characters_dir() / "Arthur Modella"
            authored.mkdir(parents=True)
            Image.new("RGB", (8, 8), "blue").save(authored / "1.png")
            profile = authored / "character.yaml"
            profile.write_text(
                "description: A silver-haired wizard\npersonality: Patient\nmotivation: Find truth\nquirk: Hums\ngender: male\nvoice_tags: [male]\n", encoding="utf-8",
            )
            original = profile.read_bytes()
            manager = ReferenceManager(theater, story_state=StoryState(), text_response_provider=self.provider, image_provider=self.image_provider)
            character = manager.lookup_character("Arthur Modella").characters[0]
            self.assertEqual(character.description, "A silver-haired wizard")
            self.assertEqual(character.personality, "Patient")
            self.assertEqual(character.motivation, "Find truth")
            self.assertEqual(character.quirk, "Hums")
            self.assertEqual(character.gender, "male")
            self.assertEqual(character.voice_tags, ["male"])
            self.provider.generate.assert_not_called()
            self.image_provider.generate.assert_not_called()
            self.assertFalse(theater.updated_characters_dir().exists())
            manager.create_or_update_character("Arthur Modella", personality="Bold")
            saved = theater.updated_characters_dir() / "Arthur_Modella" / "character.yaml"
            self.assertEqual(yaml.safe_load(saved.read_text(encoding="utf-8"))["personality"], "Bold")
            restored = ReferenceManager(theater, story_state=StoryState(), text_response_provider=self.provider)
            self.assertEqual(restored.lookup_character("Arthur Modella").characters[0].personality, "Bold")
            self.provider.generate.assert_not_called()
            self.assertEqual(profile.read_bytes(), original)

    def test_character_yaml_without_portrait_registers_character(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            theater = self._make_theater(directory)
            authored = theater.characters_dir() / "Arthur Modella"
            authored.mkdir(parents=True)
            (authored / "character.yaml").write_text("personality: Patient\ngender: male\n", encoding="utf-8")
            manager = ReferenceManager(theater, story_state=StoryState())
            self.assertEqual(manager.count(), 1)
            self.assertEqual(manager.lookup_character().characters[0].personality, "Patient")
            self.assertFalse(theater.updated_characters_dir().exists())

    def test_invalid_character_yaml_falls_back_to_normal_registration(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            theater = self._make_theater(directory)
            authored = theater.characters_dir() / "Arthur Modella"
            authored.mkdir(parents=True)
            Image.new("RGB", (8, 8), "blue").save(authored / "1.png")
            (authored / "character.yaml").write_text("gender: [invalid]\n", encoding="utf-8")
            with self.assertLogs("components.reference_manager", level="WARNING"):
                manager = ReferenceManager(theater, story_state=StoryState())
            self.assertEqual(manager.count(), 1)
            self.assertIsNotNone(manager.lookup_character().characters[0].image_reference_path)

    def test_character_yaml_loads_gender_with_case_insensitivity_and_aliases(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            theater = self._make_theater(directory)
            authored_f = theater.characters_dir() / "Elena Vance"
            authored_f.mkdir(parents=True)
            (authored_f / "character.yaml").write_text("gender: Female\nvoice_tags: [accent=British]\n", encoding="utf-8")

            authored_nb = theater.characters_dir() / "Zephyr"
            authored_nb.mkdir(parents=True)
            (authored_nb / "character.yaml").write_text("gender: Non-binary\n", encoding="utf-8")

            manager = ReferenceManager(theater, story_state=StoryState())
            elena = manager.lookup_character("Elena Vance").characters[0]
            self.assertEqual(elena.gender, "female")
            self.assertEqual(manager.get_character_voice_tags("Elena Vance"), ["female", "accent=british"])

            zephyr = manager.lookup_character("Zephyr").characters[0]
            self.assertEqual(zephyr.gender, "nonbinary")
            self.assertEqual(manager.get_character_voice_tags("Zephyr"), ["nonbinary"])

    def test_character_yaml_extracts_gender_from_voice_tags_if_gender_omitted(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            theater = self._make_theater(directory)
            authored = theater.characters_dir() / "Soran"
            authored.mkdir(parents=True)
            (authored / "character.yaml").write_text("voice_tags: [gender=male, accent=French]\n", encoding="utf-8")

            manager = ReferenceManager(theater, story_state=StoryState())
            soran = manager.lookup_character("Soran").characters[0]
            self.assertEqual(soran.gender, "male")
            self.assertIn("gender=male", soran.voice_tags)

    def test_character_yaml_gender_prioritized_over_decision_guesses(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            theater = self._make_theater(directory)
            theater.directory().mkdir(parents=True, exist_ok=True)
            (theater.directory() / "theater.yaml").write_text("story_planning:\n  adventure_mode: true\n", encoding="utf-8")
            authored = theater.characters_dir() / "The Caretaker"
            authored.mkdir(parents=True)
            (authored / "character.yaml").write_text("gender: nonbinary\nvoice_tags: [whisper]\n", encoding="utf-8")

            manager = ReferenceManager(theater, story_state=StoryState())
            # In adventure mode, library characters are not pre-registered.
            # Simulate a decision or responder tool introducing the character with an inferred gender guess.
            caretaker = manager.create_or_update_character("The Caretaker", gender="male")
            self.assertIsNotNone(caretaker)
            self.assertEqual(caretaker.gender, "nonbinary")
            tags = manager.get_character_voice_tags("The Caretaker")
            self.assertIn("nonbinary", tags)

    def test_initialization_registers_entire_catalog_beyond_active_limit(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            theater = self._make_theater(directory)
            for index in range(7):
                folder = theater.characters_dir() / f"Character {index}"
                folder.mkdir(parents=True)
                Image.new("RGB", (8, 8), "blue").save(folder / "1.png")
            manager = ReferenceManager(theater, story_state=StoryState())
            self.assertEqual(manager.count(), 7)
            self.assertEqual(len(manager.lookup_character().characters), 7)
            self.assertEqual(len(manager.get_present_characters()), manager.max_active_characters)
            self.assertTrue(all(character.image_reference_path for character in manager.lookup_character().characters))

    def test_character_updates_and_reinitialization_preserve_authored_images(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            theater = self._make_theater(directory)
            authored = theater.characters_dir() / "Arthur Modella" / "1.png"
            authored.parent.mkdir(parents=True)
            Image.new("RGB", (8, 8), "blue").save(authored)
            original = authored.read_bytes()
            payload = BytesIO()
            Image.new("RGB", (8, 8), "orange").save(payload, "PNG")
            provider = MagicMock(spec=ImageProvider)
            provider.generate.return_value = ImageGenerationResult(
                image_bytes=payload.getvalue(), mime_type="image/png", provider="fake", model="portrait",
            )
            manager = ReferenceManager(theater, text_response_provider=self.provider, story_state=StoryState(), image_provider=provider)
            manager.create_or_update_character("Arthur Modella", description="A wizard", gender="male", personality="Wise", motivation="Learn", quirk="Hums")
            provider.generate.assert_not_called()
            manager.create_or_update_character("Arthur Modella", description="A wizard with orange hair")
            updated = theater.updated_characters_dir() / "Arthur_Modella" / "2.png"
            self.assertEqual(manager.get_character_visual_path("Arthur Modella"), str(updated))
            self.assertFalse((updated.parent / "1.png").exists())
            self.assertEqual(provider.generate.call_args.args[0].references[0].data, original)
            self.assertEqual(authored.read_bytes(), original)
            self.assertEqual(list(authored.parent.iterdir()), [authored])

            restored = ReferenceManager(theater, text_response_provider=self.provider, story_state=StoryState())
            self.assertEqual(restored.get_character_visual_path("Arthur Modella"), str(updated))
            references, error = restored.resolve_provider_references(None, "<Arthur Modella> smiles.")
            self.assertIsNone(error)
            self.assertEqual(references[0].data, updated.read_bytes())

    def test_loose_authored_portraits_are_not_discovered_or_bound(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            theater = self._make_theater(directory)
            theater.characters_dir().mkdir(parents=True)
            portrait = theater.characters_dir() / "Arthur Modella.png"
            Image.new("RGB", (8, 8), "blue").save(portrait)
            manager = ReferenceManager(theater, text_response_provider=self.provider, story_state=StoryState())

            self.assertEqual(manager.available_character_images(), {})
            self.assertIsNone(manager.get_character_visual_path("Arthur Modella"))
            self.assertIsNone(manager._reference_entry(str(portrait)))
            self.assertFalse(theater.updated_characters_dir().exists())
            references, error = manager.resolve_provider_references(None, "<Arthur Modella> waves.")
            self.assertEqual(references, [])
            self.assertIn("not found", error or "")
            with self.assertRaisesRegex(ValueError, "must be inside"):
                manager._session_reference_entry("Arthur Modella", portrait)

    def test_prompt_tags_do_not_match_partial_names_or_unmarked_characters(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            theater = self._make_theater(directory)
            theater.characters_dir().mkdir(parents=True)
            for name in ("Ann", "Anna"):
                (theater.characters_dir() / name).mkdir()
                Image.new("RGB", (8, 8), "blue").save(theater.characters_dir() / name / "1.png")
            manager = ReferenceManager(theater, text_response_provider=self.provider, story_state=StoryState())
            references, error = manager.resolve_provider_references(None, "<Anna> waves to Ann.")
            self.assertIsNone(error)
            self.assertEqual([ref.label for ref in references], ["Anna"])
            for name in ("An", "Ann.png", "Missing"):
                references, error = manager.resolve_provider_references(None, f"<{name}> waves.")
                self.assertEqual(references, [])
                self.assertIn("not found", error or "")

    def test_reference_manager_is_character_reference(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            theater = self._make_theater(directory)
            manager = ReferenceManager(theater, text_response_provider=self.provider, story_state=StoryState())
            self.assertFalse(manager.is_character_reference(""))
            self.assertFalse(manager.is_character_reference("   "))
            self.assertFalse(manager.is_character_reference("landscape_scene.png"))
            self.assertTrue(manager.is_character_reference("hero_character.png"))
            self.assertTrue(manager.is_character_reference("npc_portrait.jpg"))

    def test_generate_references_from_context_uses_single_text_provider_call(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            theater = self._make_theater(directory)
            payload = BytesIO()
            Image.new("RGB", (8, 8), "green").save(payload, "PNG")
            image_provider = MagicMock(spec=ImageProvider)
            image_provider.generate.return_value = ImageGenerationResult(
                image_bytes=payload.getvalue(), mime_type="image/png", provider="fake", model="gen",
            )
            text_provider = MagicMock(spec=TextResponseProvider)
            classification_json = json.dumps({
                "classifications": [
                    {"name": "Sir Galahad", "type": "character", "description": "A noble knight with silver armor."},
                    {"name": "Castle Courtyard", "type": "scene", "description": "Cobblestone courtyard with banners."},
                ]
            })
            text_provider.generate.return_value = TextResponseResult(
                text=classification_json, provider="fake", model="test"
            )

            manager = ReferenceManager(theater, text_response_provider=text_provider, story_state=StoryState(), image_provider=image_provider)
            prompt = "In <Castle Courtyard>, <Sir Galahad> raises his banner."
            generated = manager.generate_references_from_context(prompt)

            self.assertEqual(text_provider.generate.call_count, 1)
            self.assertIn("Sir Galahad", generated)
            self.assertIn("Castle Courtyard", generated)
            self.assertTrue(Path(generated["Sir Galahad"]).is_file())
            self.assertTrue(Path(generated["Castle Courtyard"]).is_file())
            self.assertIsNotNone(manager.get_character_visual_path("Sir Galahad"))
            self.assertIsNotNone(manager.get_scene_visual_path("Castle Courtyard"))

    def test_generate_references_from_context_skips_without_classifier(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            theater = self._make_theater(directory)
            payload = BytesIO()
            Image.new("RGB", (8, 8), "blue").save(payload, "PNG")
            image_provider = MagicMock(spec=ImageProvider)
            image_provider.generate.return_value = ImageGenerationResult(
                image_bytes=payload.getvalue(), mime_type="image/png", provider="fake", model="gen",
            )
            manager = ReferenceManager(theater, text_response_provider=None, story_state=StoryState(), image_provider=image_provider)
            skipped: set[str] = set()
            prompt = "<Morgana> looks across <Dark Forest>."
            generated = manager.generate_references_from_context(prompt, skipped_tags=skipped)

            self.assertEqual(generated, {})
            self.assertEqual(skipped, {"Morgana", "Dark Forest"})
            image_provider.generate.assert_not_called()
            self.assertIsNone(manager.get_character_visual_path("Morgana"))
            self.assertIsNone(manager.get_scene_visual_path("Dark Forest"))

    def test_generate_references_from_context_parallelized(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            theater = self._make_theater(directory)
            payload = BytesIO()
            Image.new("RGB", (8, 8), "purple").save(payload, "PNG")
            image_provider = MagicMock(spec=ImageProvider)
            active_threads: set[int] = set()
            lock = threading.Lock()

            def fake_generate(req: ImageGenerationRequest) -> ImageGenerationResult:
                with lock:
                    active_threads.add(threading.get_ident())
                time.sleep(0.02)
                return ImageGenerationResult(
                    image_bytes=payload.getvalue(), mime_type="image/png", provider="fake", model="gen",
                )

            image_provider.generate.side_effect = fake_generate
            text_provider = MagicMock(spec=TextResponseProvider)
            text_provider.generate.return_value = TextResponseResult(
                text=json.dumps({
                    "classifications": [
                        {"name": "Galahad", "type": "character", "description": "Knight."},
                        {"name": "Lancelot", "type": "character", "description": "Knight."},
                        {"name": "Whispering Woods", "type": "scene", "description": "Misty forest."},
                    ]
                }),
                provider="fake",
                model="test",
            )
            manager = ReferenceManager(theater, text_response_provider=text_provider, story_state=StoryState(), image_provider=image_provider)
            prompt = "<Galahad> and <Lancelot> travel through <Whispering Woods>."
            generated = manager.generate_references_from_context(prompt)

            self.assertEqual(len(generated), 3)
            self.assertGreater(len(active_threads), 1)

    def test_generate_references_from_context_skips_existing_references(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            theater = self._make_theater(directory)
            char_dir = theater.characters_dir() / "Arthur"
            char_dir.mkdir(parents=True)
            Image.new("RGB", (8, 8), "red").save(char_dir / "1.png")
            scene_dir = theater.scenes_dir() / "Camelot"
            scene_dir.mkdir(parents=True)
            Image.new("RGB", (8, 8), "gold").save(scene_dir / "1.png")

            image_provider = MagicMock(spec=ImageProvider)
            text_provider = MagicMock(spec=TextResponseProvider)
            manager = ReferenceManager(theater, text_response_provider=text_provider, story_state=StoryState(), image_provider=image_provider)
            text_provider.generate.reset_mock()
            image_provider.generate.reset_mock()

            generated = manager.generate_references_from_context("<Arthur> arrives in <Camelot>.")
            self.assertEqual(generated, {})
            text_provider.generate.assert_not_called()
            image_provider.generate.assert_not_called()

    def test_generate_references_from_context_invalid_input_raises_value_error(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            theater = self._make_theater(directory)
            manager = ReferenceManager(theater, text_response_provider=None, story_state=StoryState())
            with self.assertRaises(ValueError):
                manager.generate_references_from_context(123)  # type: ignore[arg-type]

    def test_generate_references_from_context_routes_to_decision_provider(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            theater = self._make_theater(directory)
            payload = BytesIO()
            Image.new("RGB", (8, 8), "green").save(payload, "PNG")
            image_provider = MagicMock(spec=ImageProvider)
            image_provider.generate.return_value = ImageGenerationResult(
                image_bytes=payload.getvalue(), mime_type="image/png", provider="fake", model="gen",
            )
            mock_decision_provider = MagicMock(spec=DecisionProvider)
            mock_decision_provider.decide.return_value = DecisionResult(
                provider="test_provider",
                model="test_model",
                answers={
                    "tag_ObsidianSanctum": ChoiceAnswer(name="tag_ObsidianSanctum", choice="scene"),
                    "ObsidianSanctum_gender": ChoiceAnswer(name="ObsidianSanctum_gender", choice="nonbinary"),
                    "ObsidianSanctum_pitch": ChoiceAnswer(name="ObsidianSanctum_pitch", choice="medium"),
                    "ObsidianSanctum_quirk": ChoiceAnswer(
                        name="ObsidianSanctum_quirk", choice="Speaks in hushed, measured cadences"
                    ),
                    "tag_LadyVespera": ChoiceAnswer(name="tag_LadyVespera", choice="character"),
                    "LadyVespera_gender": ChoiceAnswer(name="LadyVespera_gender", choice="female"),
                    "LadyVespera_pitch": ChoiceAnswer(name="LadyVespera_pitch", choice="low"),
                    "LadyVespera_quirk": ChoiceAnswer(
                        name="LadyVespera_quirk", choice="Clips every sentence with icy precision"
                    ),
                },
            )
            manager = ReferenceManager(
                theater, story_state=StoryState(),
                decision_provider=mock_decision_provider,
                image_provider=image_provider,
            )
            self.assertIs(manager.decision_provider, mock_decision_provider)

            context = (
                "Inside the <ObsidianSanctum>, <LadyVespera>, an elderly high inquisitor with a raspy "
                "aristocratic voice and icy composure, raises her staff to seal the vault."
            )
            generated = manager.generate_references_from_context(context)

            mock_decision_provider.decide.assert_called_once()
            decision_request: DecisionRequest = mock_decision_provider.decide.call_args[0][0]
            self.assertEqual(decision_request.input_text, context)
            question_names = {q.name for q in decision_request.questions}
            self.assertIn("tag_ObsidianSanctum", question_names)
            self.assertIn("tag_LadyVespera", question_names)
            self.assertIn("LadyVespera_gender", question_names)
            self.assertIn("LadyVespera_pitch", question_names)
            self.assertIn("LadyVespera_quirk", question_names)

            # LadyVespera should be registered as character with cast voice_tags and quirk
            lookup = manager.lookup_character("LadyVespera")
            self.assertEqual(len(lookup.characters), 1)
            char = lookup.characters[0]
            self.assertEqual(char.gender, "female")
            self.assertEqual(char.quirk, "Clips every sentence with icy precision")
            self.assertIn("female", char.voice_tags)
            self.assertIn("low", char.voice_tags)

            # ObsidianSanctum should be registered as a scene
            scene_path = theater.updated_scenes_dir() / "ObsidianSanctum" / "scene.yaml"
            self.assertTrue(scene_path.exists())
            self.assertIn("ObsidianSanctum", generated)
            self.assertIn("LadyVespera", generated)

    def test_generate_references_from_context_fallback_when_decision_provider_is_none(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            theater = self._make_theater(directory)
            text_provider = MagicMock(spec=TextResponseProvider)
            text_provider.generate.return_value = TextResponseResult(
                text=json.dumps({
                    "classifications": [
                        {"name": "LadyVespera", "type": "character", "description": "High inquisitor"},
                    ]
                }),
                provider="mock",
                model="test",
            )
            manager = ReferenceManager(theater, story_state=StoryState(), text_response_provider=text_provider, decision_provider=None)
            self.assertIsNone(manager.decision_provider)

            manager.generate_references_from_context("<LadyVespera> enters the hall.")
            text_provider.generate.assert_called_once()
            lookup = manager.lookup_character("LadyVespera")
            self.assertEqual(len(lookup.characters), 1)

    def test_scene_description_change_gated_by_strict_decision_provider(self) -> None:
        payload = BytesIO()
        Image.new("RGB", (8, 8), "orange").save(payload, "PNG")
        image_provider = MagicMock(spec=ImageProvider)
        image_provider.generate.return_value = ImageGenerationResult(
            image_bytes=payload.getvalue(), mime_type="image/png", provider="fake", model="scene",
        )
        decision_provider = MagicMock(spec=DecisionProvider)

        with tempfile.TemporaryDirectory() as directory:
            theater = self._make_theater(directory)
            manager = ReferenceManager(
                theater,
                story_state=StoryState(),
                image_provider=image_provider,
                decision_provider=decision_provider,
            )

            # Initial creation generates iteration 1 without consulting decision provider.
            initial = manager.create_or_update_scene("Old Harbor", "A quiet stone harbor with fishing boats")
            self.assertIsNotNone(initial)
            assert initial is not None
            self.assertEqual(Path(initial["path"]).name, "1.png")
            self.assertEqual(image_provider.generate.call_count, 1)
            decision_provider.decide.assert_not_called()

            # Probability just below the strict threshold (0.80) skips image regeneration
            # while still persisting the updated description.
            decision_provider.decide.return_value = DecisionResult(
                provider="test",
                model="test",
                answers={
                    "regenerate_scene_reference": PredicateAnswer(
                        name="regenerate_scene_reference",
                        probability=REFERENCE_IMAGE_REGENERATION_THRESHOLD - 0.01,
                    ),
                },
            )
            minor_update = manager.create_or_update_scene(
                "Old Harbor",
                "A quiet stone harbor with fishing boats under evening mist",
            )
            self.assertEqual(minor_update, initial)
            self.assertEqual(image_provider.generate.call_count, 1)
            decision_provider.decide.assert_called_once()
            req: DecisionRequest = decision_provider.decide.call_args.args[0]
            self.assertIn("Reference Type: scene", req.input_text)
            self.assertIn("A quiet stone harbor with fishing boats", req.input_text)
            self.assertIn("under evening mist", req.input_text)
            self.assertEqual(req.questions[0].name, "regenerate_scene_reference")
            saved_yaml = yaml.safe_load(
                (theater.updated_scenes_dir() / "Old_Harbor" / "scene.yaml").read_text(encoding="utf-8")
            )
            self.assertEqual(
                saved_yaml["description"],
                "A quiet stone harbor with fishing boats under evening mist",
            )

            # Repeating the same description does not re-query the decision provider.
            manager.create_or_update_scene(
                "Old Harbor",
                "A quiet stone harbor with fishing boats under evening mist",
            )
            decision_provider.decide.assert_called_once()

            # Probability at/above the strict threshold triggers regeneration of iteration 2.
            decision_provider.decide.return_value = DecisionResult(
                provider="test",
                model="test",
                answers={
                    "regenerate_scene_reference": PredicateAnswer(
                        name="regenerate_scene_reference",
                        probability=REFERENCE_IMAGE_REGENERATION_THRESHOLD,
                    ),
                },
            )
            major_update = manager.create_or_update_scene(
                "Old Harbor",
                "The harbor lies in smoking ruins with collapsed piers and burning wreckage",
            )
            self.assertIsNotNone(major_update)
            assert major_update is not None
            self.assertEqual(Path(major_update["path"]).name, "2.png")
            self.assertEqual(image_provider.generate.call_count, 2)
            self.assertEqual(decision_provider.decide.call_count, 2)

    def test_character_description_change_gated_by_strict_decision_provider(self) -> None:
        payload = BytesIO()
        Image.new("RGB", (8, 8), "purple").save(payload, "PNG")
        image_provider = MagicMock(spec=ImageProvider)
        image_provider.generate.return_value = ImageGenerationResult(
            image_bytes=payload.getvalue(), mime_type="image/png", provider="fake", model="portrait",
        )
        decision_provider = MagicMock(spec=DecisionProvider)

        with tempfile.TemporaryDirectory() as directory:
            theater = self._make_theater(directory)
            manager = ReferenceManager(
                theater,
                text_response_provider=self.provider,
                canvas_manager=self.canvas_manager,
                story_state=self.story_state,
                image_provider=image_provider,
                speech_provider=self.speech_provider,
                decision_provider=decision_provider,
            )

            # Initial creation generates iteration 1 without consulting decision provider.
            char1 = manager.create_or_update_character(
                "Soran",
                description="A young scout in a green leather tunic",
                personality="Brave",
                gender="male",
            )
            self.assertIsNotNone(char1)
            assert char1 is not None
            self.assertEqual(Path(char1.image_reference_path or "").name, "1.png")
            self.assertEqual(image_provider.generate.call_count, 1)
            decision_provider.decide.assert_not_called()

            # Minor/transient description update rejected by strict threshold.
            decision_provider.decide.return_value = DecisionResult(
                provider="test",
                model="test",
                answers={
                    "regenerate_character_reference": PredicateAnswer(
                        name="regenerate_character_reference",
                        probability=0.45,
                    ),
                },
            )
            char2 = manager.create_or_update_character(
                "Soran",
                description="A young scout in a green leather tunic, frowning and holding a lantern",
            )
            self.assertIsNotNone(char2)
            assert char2 is not None
            self.assertEqual(char2.image_reference_path, char1.image_reference_path)
            self.assertEqual(
                char2.description,
                "A young scout in a green leather tunic, frowning and holding a lantern",
            )
            self.assertEqual(image_provider.generate.call_count, 1)
            decision_provider.decide.assert_called_once()
            req: DecisionRequest = decision_provider.decide.call_args.args[0]
            self.assertIn("Reference Type: character", req.input_text)
            self.assertIn("Reference Name: Soran", req.input_text)
            self.assertEqual(req.questions[0].name, "regenerate_character_reference")

            # Major appearance overhaul approved by strict threshold generates iteration 2.
            decision_provider.decide.return_value = DecisionResult(
                provider="test",
                model="test",
                answers={
                    "regenerate_character_reference": PredicateAnswer(
                        name="regenerate_character_reference",
                        probability=0.92,
                    ),
                },
            )
            char3 = manager.create_or_update_character(
                "Soran",
                description="Battle-hardened knight in spiked iron plate armor and a wolf-pelt cloak",
            )
            self.assertIsNotNone(char3)
            assert char3 is not None
            self.assertEqual(Path(char3.image_reference_path or "").name, "2.png")
            self.assertEqual(image_provider.generate.call_count, 2)
            self.assertEqual(decision_provider.decide.call_count, 2)

    def test_player_description_change_gated_by_strict_decision_provider(self) -> None:
        payload = BytesIO()
        Image.new("RGB", (8, 8), "blue").save(payload, "PNG")
        image_provider = MagicMock(spec=ImageProvider)
        image_provider.generate.return_value = ImageGenerationResult(
            image_bytes=payload.getvalue(), mime_type="image/png", provider="fake", model="portrait",
        )
        decision_provider = MagicMock(spec=DecisionProvider)

        with tempfile.TemporaryDirectory() as directory:
            theater = self._make_theater(directory)
            manager = ReferenceManager(
                theater,
                text_response_provider=self.provider,
                canvas_manager=self.canvas_manager,
                story_state=self.story_state,
                image_provider=image_provider,
                speech_provider=self.speech_provider,
                decision_provider=decision_provider,
            )

            p1 = manager.update_player_character(
                name="Valen",
                image_description="A young scout in leather tunic",
            )
            self.assertEqual(Path(p1.reference_path or "").name, "1.png")
            self.assertEqual(image_provider.generate.call_count, 1)
            decision_provider.decide.assert_not_called()

            decision_provider.decide.return_value = DecisionResult(
                provider="test",
                model="test",
                answers={
                    "regenerate_character_reference": PredicateAnswer(
                        name="regenerate_character_reference",
                        probability=0.30,
                    ),
                },
            )
            p2 = manager.update_player_character(
                image_description="A young scout in leather tunic with dusty boots",
            )
            self.assertEqual(p2.reference_path, p1.reference_path)
            self.assertEqual(p2.image_description, "A young scout in leather tunic with dusty boots")
            self.assertEqual(image_provider.generate.call_count, 1)
            decision_provider.decide.assert_called_once()

            decision_provider.decide.return_value = DecisionResult(
                provider="test",
                model="test",
                answers={
                    "regenerate_character_reference": PredicateAnswer(
                        name="regenerate_character_reference",
                        probability=0.95,
                    ),
                },
            )
            p3 = manager.update_player_character(
                image_description="Cursed spectral knight clad in ornate obsidian armor",
            )
            self.assertEqual(Path(p3.reference_path or "").name, "2.png")
            self.assertEqual(image_provider.generate.call_count, 2)
            self.assertEqual(decision_provider.decide.call_count, 2)

    def test_decision_provider_not_called_when_generation_unavailable_and_errors_propagate(self) -> None:
        payload = BytesIO()
        Image.new("RGB", (8, 8), "green").save(payload, "PNG")
        image_provider = MagicMock(spec=ImageProvider)
        image_provider.generate.return_value = ImageGenerationResult(
            image_bytes=payload.getvalue(), mime_type="image/png", provider="fake", model="scene",
        )
        decision_provider = MagicMock(spec=DecisionProvider)

        with tempfile.TemporaryDirectory() as directory:
            theater = self._make_theater(directory)
            # Without an image provider, decision provider must not be called.
            no_img_mgr = ReferenceManager(
                theater,
                story_state=StoryState(),
                image_provider=None,
                decision_provider=decision_provider,
            )
            no_img_mgr.create_or_update_scene("Harbor", "Quiet harbor")
            no_img_mgr.create_or_update_scene("Harbor", "Destroyed harbor")
            decision_provider.decide.assert_not_called()

            # With an image provider, DecisionProviderError propagates rather than being swallowed.
            mgr = ReferenceManager(
                theater,
                story_state=StoryState(),
                image_provider=image_provider,
                decision_provider=decision_provider,
            )
            mgr.create_or_update_scene("Harbor", "Quiet harbor")
            decision_provider.decide.side_effect = DecisionProviderError("decision backend down")
            with self.assertRaises(DecisionProviderError):
                mgr.create_or_update_scene("Harbor", "Destroyed harbor")

    def test_character_update_reconciles_close_name_to_existing_character(self) -> None:
        decision_provider = MagicMock(spec=DecisionProvider)
        with tempfile.TemporaryDirectory() as directory:
            theater = self._make_theater(directory)
            manager = ReferenceManager(
                theater,
                story_state=StoryState(),
                decision_provider=decision_provider,
            )
            original = manager.create_or_update_character(
                name="Captain Vane",
                description="Scarred pirate captain in a dark coat",
                personality="Gruff",
                motivation="Find the sunken chart",
                quirk="Taps his compass",
                gender="male",
            )
            assert original is not None
            decision_provider.decide.assert_not_called()

            decision_provider.decide.return_value = DecisionResult(
                provider="test",
                model="test",
                answers={
                    "matched_reference": ChoiceAnswer(name="matched_reference", choice="Captain Vane"),
                    "is_same_reference": PredicateAnswer(name="is_same_reference", probability=0.95),
                },
            )
            updated = manager.create_or_update_character(
                name="Capt. Vane",
                personality="Gruff yet fiercely loyal",
                gender="male",
            )
            assert updated is not None
            self.assertEqual(updated.name, "Captain Vane")
            self.assertEqual(updated.personality, "Gruff yet fiercely loyal")
            self.assertEqual(manager.count(), 1)
            decision_provider.decide.assert_called_once()

    def test_scene_update_reconciles_close_name_to_existing_scene(self) -> None:
        payload = BytesIO()
        Image.new("RGB", (8, 8), "blue").save(payload, "PNG")
        image_provider = MagicMock(spec=ImageProvider)
        image_provider.generate.return_value = ImageGenerationResult(
            image_bytes=payload.getvalue(), mime_type="image/png", provider="fake", model="scene",
        )
        decision_provider = MagicMock(spec=DecisionProvider)
        with tempfile.TemporaryDirectory() as directory:
            theater = self._make_theater(directory)
            manager = ReferenceManager(
                theater,
                story_state=StoryState(),
                image_provider=image_provider,
                decision_provider=decision_provider,
            )
            initial = manager.create_or_update_scene("Old Harbor", "Foggy stone docks")
            assert initial is not None
            decision_provider.decide.assert_not_called()

            decision_provider.decide.side_effect = [
                DecisionResult(
                    provider="test",
                    model="test",
                    answers={
                        "matched_reference": ChoiceAnswer(name="matched_reference", choice="Old Harbor"),
                        "is_same_reference": PredicateAnswer(name="is_same_reference", probability=0.93),
                    },
                ),
                DecisionResult(
                    provider="test",
                    model="test",
                    answers={
                        "regenerate_scene_reference": PredicateAnswer(
                            name="regenerate_scene_reference", probability=0.10
                        ),
                    },
                ),
            ]
            reconciled = manager.create_or_update_scene("The Old Harbor", "Foggy stone docks at dusk")
            assert reconciled is not None
            self.assertEqual(reconciled["title"], "Reference: Old Harbor")
            self.assertEqual(list(manager.available_scene_images().keys()), ["Old Harbor"])
            self.assertEqual(image_provider.generate.call_count, 1)

    def test_prompt_bracket_references_reconcile_without_duplicate_generation(self) -> None:
        payload = BytesIO()
        Image.new("RGB", (8, 8), "purple").save(payload, "PNG")
        image_provider = MagicMock(spec=ImageProvider)
        image_provider.generate.return_value = ImageGenerationResult(
            image_bytes=payload.getvalue(), mime_type="image/png", provider="fake", model="portrait",
        )
        decision_provider = MagicMock(spec=DecisionProvider)
        with tempfile.TemporaryDirectory() as directory:
            theater = self._make_theater(directory)
            manager = ReferenceManager(
                theater,
                story_state=StoryState(),
                image_provider=image_provider,
                decision_provider=decision_provider,
            )
            manager.create_or_update_character(
                name="Captain Vane",
                description="Scarred captain",
                gender="male",
            )
            self.assertEqual(image_provider.generate.call_count, 1)

            decision_provider.decide.return_value = DecisionResult(
                provider="test",
                model="test",
                answers={
                    "matched_reference": ChoiceAnswer(name="matched_reference", choice="Captain Vane"),
                    "is_same_reference": PredicateAnswer(name="is_same_reference", probability=0.94),
                },
            )
            generated = manager.generate_references_from_context("<Capt. Vane> inspects the compass.")
            self.assertEqual(generated, {})
            self.assertEqual(image_provider.generate.call_count, 1)

            refs, err = manager.resolve_provider_references(prompt="<Capt. Vane> inspects the compass.")
            self.assertIsNone(err)
            self.assertEqual(len(refs), 1)
            self.assertEqual(refs[0].label, "Captain Vane")
            self.assertEqual(refs[0].kind, "character")

    def test_generate_references_from_context_skips_generic_tags_via_decision_provider(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            theater = self._make_theater(directory)
            payload = BytesIO()
            Image.new("RGB", (8, 8), "green").save(payload, "PNG")
            image_provider = MagicMock(spec=ImageProvider)
            image_provider.generate.return_value = ImageGenerationResult(
                image_bytes=payload.getvalue(), mime_type="image/png", provider="fake", model="gen",
            )
            mock_decision_provider = MagicMock(spec=DecisionProvider)
            mock_decision_provider.decide.return_value = DecisionResult(
                provider="test_provider",
                model="test_model",
                answers={
                    "tag_Guard": ChoiceAnswer(name="tag_Guard", choice="skip"),
                    "Guard_gender": ChoiceAnswer(name="Guard_gender", choice="male"),
                    "Guard_pitch": ChoiceAnswer(name="Guard_pitch", choice="low"),
                    "Guard_quirk": ChoiceAnswer(
                        name="Guard_quirk", choice="Clips every sentence with icy precision"
                    ),
                    "tag_Aldric": ChoiceAnswer(name="tag_Aldric", choice="character"),
                    "Aldric_gender": ChoiceAnswer(name="Aldric_gender", choice="male"),
                    "Aldric_pitch": ChoiceAnswer(name="Aldric_pitch", choice="medium"),
                    "Aldric_quirk": ChoiceAnswer(
                        name="Aldric_quirk", choice="Speaks in hushed, measured cadences"
                    ),
                },
            )
            manager = ReferenceManager(
                theater,
                story_state=StoryState(),
                decision_provider=mock_decision_provider,
                image_provider=image_provider,
            )
            skipped: set[str] = set()
            generated = manager.generate_references_from_context(
                "<Aldric> slips past the <Guard>.", skipped_tags=skipped
            )

            self.assertEqual(list(generated.keys()), ["Aldric"])
            self.assertEqual(skipped, {"Guard"})
            self.assertEqual(image_provider.generate.call_count, 1)
            self.assertIsNone(manager.get_character_visual_path("Guard"))
            decision_request: DecisionRequest = mock_decision_provider.decide.call_args[0][0]
            tag_q = next(q for q in decision_request.questions if q.name == "tag_Guard")
            self.assertIn("skip", tag_q.choices)

    def test_generate_references_from_context_skips_generic_tags_via_text_provider(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            theater = self._make_theater(directory)
            payload = BytesIO()
            Image.new("RGB", (8, 8), "yellow").save(payload, "PNG")
            image_provider = MagicMock(spec=ImageProvider)
            image_provider.generate.return_value = ImageGenerationResult(
                image_bytes=payload.getvalue(), mime_type="image/png", provider="fake", model="gen",
            )
            text_provider = MagicMock(spec=TextResponseProvider)
            text_provider.generate.return_value = TextResponseResult(
                text=json.dumps({
                    "classifications": [
                        {"name": "Bystander", "type": "skip", "description": "Generic passerby."},
                        {"name": "Lyra", "type": "character", "description": "A silver-haired bard."},
                    ]
                }),
                provider="fake",
                model="test",
            )
            manager = ReferenceManager(
                theater,
                text_response_provider=text_provider,
                story_state=StoryState(),
                image_provider=image_provider,
            )
            skipped: set[str] = set()
            generated = manager.generate_references_from_context(
                "<Lyra> waves at a <Bystander>.", skipped_tags=skipped
            )

            self.assertEqual(list(generated.keys()), ["Lyra"])
            self.assertEqual(skipped, {"Bystander"})
            self.assertEqual(image_provider.generate.call_count, 1)
            self.assertIsNone(manager.get_character_visual_path("Bystander"))


if __name__ == "__main__":
    unittest.main()


