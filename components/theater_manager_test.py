"""Tests for the theater workspace boundary."""

import io
from pathlib import Path
import tempfile
import unittest
import zipfile
from unittest.mock import patch

import pytest
from testing.reference_images import mp3_bytes, png_bytes, wav_bytes

from absl.testing import flagsaver

from components.theater_manager import (
    TheaterManager,
    asset_destination,
    extract_asset_package,
    get_ephemeral_root,
    validate_theater_id,
)


def test_animation_package_preserves_manifests_and_media(tmp_path: Path) -> None:
    files = {
        "animations/rain/video.mp4": b"video",
        "animations/rain/video.json": b'{"scene_prompt":"Rain"}',
        "animations/dance/frame_1.webp": png_bytes(),
        "animations/dance/triframe.json": b'{"frames":["frame_1.webp"]}',
    }
    package_bytes = io.BytesIO()
    with zipfile.ZipFile(package_bytes, "w") as package:
        for name, content in files.items():
            package.writestr(f"assets/{name}", content)
    references, playlists, lore, _ = extract_asset_package(package_bytes.getvalue())
    manager = TheaterManager(tmp_path)
    metadata = manager.create_theater("Stage", "stage", reference_files=references, playlists_data=playlists, lore_files=lore)
    theater = manager.theater("stage")
    assert theater.animations_dir().is_dir()
    assert not [name for name in metadata.mounted_references if "animations" in Path(name).parts]
    for name, content in files.items():
        assert (theater.directory() / name).read_bytes() == content


def test_new_theater_includes_empty_animation_directory(tmp_path: Path) -> None:
    manager = TheaterManager(tmp_path)
    manager.create_theater("Stage", "stage")
    assert manager.theater("stage").animations_dir().is_dir()


@pytest.mark.parametrize("filename", ["animations/rain/run.py", "animations/rain/state.json", "animations/../video.mp4"])
def test_invalid_animation_upload_is_rejected_before_writes(tmp_path: Path, filename: str) -> None:
    manager = TheaterManager(tmp_path)
    with pytest.raises(ValueError):
        manager.create_theater("Stage", "stage", reference_files=[(filename, b"invalid")])
    assert not manager.theater("stage").directory().exists()


def test_character_images_in_uploaded_package_preserve_named_folders(tmp_path: Path) -> None:
    manager = TheaterManager(tmp_path)
    image = png_bytes()
    package_bytes = io.BytesIO()
    with zipfile.ZipFile(package_bytes, "w") as package:
        package.writestr("assets/references/characters/Arthur Modella/1.png", image)
        package.writestr("assets/references/characters/Grim Vallos/1.png", image)
    reference_files, playlists_data, lore_files, _ = extract_asset_package(package_bytes.getvalue())
    manager.create_theater("Stage", "stage", reference_files=reference_files, playlists_data=playlists_data, lore_files=lore_files)
    assert (tmp_path / "stage/references/characters/Arthur Modella/1.png").read_bytes() == image
    assert (tmp_path / "stage/references/characters/Grim Vallos/1.png").read_bytes() == image
    assert not (tmp_path / "stage/references/1.png").exists()
    assert not (tmp_path / "stage/references/Grim Vallos.png").exists()
    theater = manager.theater("stage")
    assert theater.characters_dir() == tmp_path / "stage" / "references" / "characters"
    assert theater.updated_characters_dir() == tmp_path / "stage" / "output" / "artifacts" / "updated_references" / "characters"
    assert theater.scenes_dir() == tmp_path / "stage" / "references" / "scenes"
    assert theater.updated_scenes_dir() == tmp_path / "stage" / "output" / "artifacts" / "updated_references" / "scenes"


def test_loose_character_portrait_upload_is_rejected_before_writes(tmp_path: Path) -> None:
    manager = TheaterManager(tmp_path)
    with pytest.raises(ValueError, match="must be inside"):
        manager.create_theater("Stage", "stage", reference_files=[
            ("references/characters/Grim Vallos/1.png", png_bytes()),
            ("references/characters/Arthur Modella.png", png_bytes()),
        ])
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("filename", [
    "references/../../../outside.png", "../references/hero.png",
    "references/../hero.png", "references\\..\\..\\outside.png",
    "/references/hero.png", "C:/references/hero.png", "C:hero.png",
    "\\\\server\\share\\references\\hero.png", "references/C:/hero.png",
    "references/./hero.png", "references//hero.png", "references/hero.png:stream",
    "references/.. /hero.png", "references/NUL.png", "",
    "../planning.yaml", "../metadata.json", "stamps/../hero.png",
    "references/characters/../../outside.png", "references/characters/Arthur/../1.png",
])
def test_upload_paths_are_rejected_before_any_writes(tmp_path: Path, filename: str) -> None:
    manager = TheaterManager(tmp_path)
    with pytest.raises(ValueError):
        manager.create_theater("Attack", "attack", reference_files=[
            ("references/safe.png", png_bytes()), (filename, png_bytes()),
        ])
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("filename", [
    "lore/../../../outside.txt", "../lore/notes.txt", "/lore/notes.txt",
    "C:\\lore\\notes.txt", "lore\\..\\notes.txt",
])
def test_lore_upload_paths_are_rejected_before_any_writes(tmp_path: Path, filename: str) -> None:
    with pytest.raises(ValueError):
        TheaterManager(tmp_path).create_theater("Attack", "attack",
            reference_files=[("safe.png", png_bytes())], lore_files=[(filename, b"Lore")])
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("playlist", ["../outside", "/outside", "C:\\outside", "C:outside", "..", "nested/name", "nested\\name"])
def test_playlist_names_are_rejected_before_any_writes(tmp_path: Path, playlist: str) -> None:
    audio = mp3_bytes()
    with pytest.raises(ValueError):
        TheaterManager(tmp_path).create_theater("Attack", "attack",
            playlists_data={"safe": [("safe.mp3", audio)], playlist: [("song.mp3", audio)]})
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("filename", ["../song.mp3", "/song.mp3", "C:track.mp3", "folder\\..\\song.mp3"])
def test_playlist_track_paths_are_validated_before_flattening(tmp_path: Path, filename: str) -> None:
    with pytest.raises(ValueError):
        TheaterManager(tmp_path).create_theater("Attack", "attack", playlists_data={"ambient": [(filename, mp3_bytes())]})
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("theater_id", ["../outside", "/outside", "C:outside", "nested/name", "nested\\name", ""])
def test_creation_rejects_unsafe_theater_ids(tmp_path: Path, theater_id: str) -> None:
    with pytest.raises(ValueError):
        TheaterManager(tmp_path).create_theater("Attack", theater_id)
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("filename", [
    "references/../../../outside.png", "lore/../../../outside.txt",
    "playlists/../../outside/song.mp3", "../planning.yaml", "/references/hero.png",
    "C:/references/hero.png", "references\\..\\..\\outside.png", "../ignored.bin", "../directory/",
])
def test_zip_rejects_unsafe_paths_before_classification(tmp_path: Path, filename: str) -> None:
    archive = io.BytesIO()
    with zipfile.ZipFile(archive, "w") as package:
        package.writestr("references/safe.png", png_bytes())
        package.writestr(filename, png_bytes())
    with pytest.raises(ValueError):
        references, playlists, lore, _ = extract_asset_package(archive.getvalue())
        TheaterManager(tmp_path).create_theater("Attack", "attack",
            reference_files=references, playlists_data=playlists, lore_files=lore)
    assert list(tmp_path.iterdir()) == []


def test_resolved_asset_destination_cannot_escape_through_link(tmp_path: Path) -> None:
    root = tmp_path / "references"
    root.mkdir()
    outside = tmp_path / "outside.png"
    outside.write_bytes(b"original")
    requested = root / "linked.png"
    original_resolve = Path.resolve

    def resolve(path: Path, strict: bool = False) -> Path:
        # Windows may not grant symlink creation privileges; model its resolution.
        return outside if path == requested else original_resolve(path, strict=strict)

    with patch.object(Path, "resolve", resolve), pytest.raises(ValueError):
        asset_destination(root, "linked.png")
    assert outside.read_bytes() == b"original"


def test_valid_package_preserves_nested_assets_and_windows_separators(tmp_path: Path) -> None:
    image = png_bytes()
    audio = mp3_bytes()
    manager = TheaterManager(tmp_path)
    metadata = manager.create_theater("Safe", "safe",
        reference_files=[("adventure\\references\\maps\\hero.png", image), ("planning.yaml", b"scenes: []")],
        lore_files=[("adventure/lore/world/history.txt", b"History")],
        playlists_data={"ambient": [("folder\\rain.mp3", audio)]})
    assert metadata.mounted_references.count("maps/hero.png") == 1
    assert (tmp_path / "safe/references/maps/hero.png").read_bytes() == image
    assert (tmp_path / "safe/lore/world/history.txt").read_bytes() == b"History"
    assert (tmp_path / "safe/playlists/ambient/rain.mp3").read_bytes() == audio
    assert (tmp_path / "safe/planning.yaml").read_bytes() == b"scenes: []"


class TestTheaterRootSelection(unittest.TestCase):
    def test_cloud_ephemeral_root_defaults_to_tmp(self):
        self.assertEqual(get_ephemeral_root(), Path("/tmp/ephemeral"))

    @flagsaver.flagsaver(testing_use_local=True)
    def test_local_ephemeral_root_uses_workspace_ephemeral_directory(self):
        self.assertEqual(
            get_ephemeral_root().resolve(),
            (Path(__file__).parent.parent / "ephemeral").resolve(),
        )

    def test_theater_manager_defaults_to_ephemeral_root(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            with patch("components.theater_manager.ensure_ephemeral_root", return_value=root) as ensure_root:
                tm = TheaterManager()
            self.assertEqual(tm.base_dir, root)
            ensure_root.assert_called_once_with()


class TestTheaterManager(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.manager = TheaterManager(base_theaters_dir=self.temp_dir.name)

    def tearDown(self):
        self.temp_dir.cleanup()

    def test_stamp_package_import_and_repository_round_trip(self) -> None:
        from storage.local_theater_repository import LocalTheaterRepository

        archive = io.BytesIO()
        with zipfile.ZipFile(archive, "w") as package:
            package.writestr("adventure/stamps/tokens/hero token.png", b"stamp-image")
        images, playlists, lore, config = extract_asset_package(archive.getvalue())
        metadata = self.manager.create_theater("Stamps", "stamp-stage", reference_files=images)
        theater = self.manager.theater("stamp-stage")
        self.assertNotIn("hero token.png", metadata.mounted_references)
        self.assertEqual(theater.stamps(), [{
            "id": "theater:stamp-stage:tokens/hero token.png",
            "name": "hero token",
            "url": "/theaters/stamp-stage/stamps/tokens/hero%20token.png",
        }])
        (theater.stamps_dir() / "notes.txt").write_text("ignored", encoding="utf-8")
        self.assertEqual(len(theater.stamps()), 1)
        repository = LocalTheaterRepository(Path(self.temp_dir.name) / "repository")
        self.assertTrue(repository.export_theater("stamp-stage", theater.directory()))
        restored = Path(self.temp_dir.name) / "restored"
        self.assertTrue(repository.reconstruct_theater("stamp-stage", restored))
        self.assertEqual((restored / "stamps/tokens/hero token.png").read_bytes(), b"stamp-image")

    def test_stamp_import_rejects_traversal(self) -> None:
        with self.assertRaises(ValueError):
            self.manager.create_theater("Invalid", "bad-stamps", reference_files=[("stamps/../escape.png", b"bad")])

    def test_missing_stamp_directory_returns_empty_list(self) -> None:
        self.assertEqual(self.manager.theater("missing").stamps(), [])

    def test_create_deploy_stop_and_destroy_theater(self) -> None:
        theater = self.manager.create_theater(
            name="Fantasy Quest",
            theater_id="quest",
            reference_files=[("references/maps/hero.png", png_bytes())],
            playlists_data={"ambient": [("rain.mp3", mp3_bytes())]},
            theater_config={"live_agent": {"special_instructions": "painted fantasy"}},
        )

        theater_dir = Path(self.temp_dir.name) / "quest"
        self.assertEqual(theater.status, "created")
        self.assertTrue((theater_dir / "references" / "maps" / "hero.png").exists())
        self.assertTrue((theater_dir / "playlists" / "ambient" / "rain.mp3").exists())
        self.assertIn("special_instructions: painted fantasy", (theater_dir / "theater.yaml").read_text(encoding="utf-8"))
        self.assertEqual(self.manager.deploy_theater("quest").status, "deployed")
        self.assertEqual(self.manager.stop_theater("quest").status, "stopped")
        self.assertTrue(self.manager.destroy_theater("quest"))
        self.assertFalse(theater_dir.exists())

    def test_asset_reads_do_not_create_a_missing_theater_workspace(self):
        self.assertEqual(self.manager.get_theater_references("missing"), [])
        self.assertEqual(self.manager.get_theater_playlists("missing"), {})
        self.assertFalse(self.manager.theater("missing").directory().exists())

    def test_theater_binds_workspace_paths_and_lifecycle_operations(self) -> None:
        self.manager.create_theater(name="Bound Theater", theater_id="bound")
        theater = self.manager.theater("bound")

        self.assertEqual(theater.directory(), (Path(self.temp_dir.name) / "bound").resolve())
        self.assertEqual(theater.references_dir(), theater.directory() / "references")
        self.assertEqual(theater.image_artifacts_dir(), theater.directory() / "output" / "artifacts" / "images")
        self.assertEqual(theater.music_artifacts_dir(), theater.directory() / "output" / "music")
        self.assertEqual(theater.chats_dir(), theater.directory() / "output" / "chats")
        self.assertIsInstance(theater.config(), dict)
        self.assertEqual(theater.config(), theater.get_config())
        self.assertEqual(theater.metadata.name, "Bound Theater")
        self.assertEqual(theater.deploy().status, "deployed")
        self.assertTrue(theater.destroy())

    def test_get_theater_migrates_canvas_only_legacy_metadata(self):
        theater_dir = Path(self.temp_dir.name) / "legacy"
        theater_dir.mkdir()
        (theater_dir / "theater.json").write_text(
            '{"canvas_state": {"chat_messages": []}}', encoding="utf-8"
        )

        theater = self.manager.get_theater("legacy")

        self.assertEqual(theater.theater_id, "legacy")
        self.assertEqual(theater.name, "legacy")
        self.assertEqual(theater.canvas_state, {"chat_messages": []})
        persisted = (theater_dir / "theater.json").read_text(encoding="utf-8")
        self.assertIn('"theater_id": "legacy"', persisted)
        self.assertIn('"name": "legacy"', persisted)

    def test_record_auto_begin_persists_the_timestamp(self):
        self.manager.create_theater(name="Auto Begin", theater_id="auto-begin")

        recorded_at = self.manager.record_auto_begin("auto-begin")

        self.assertIsNotNone(recorded_at)
        self.assertEqual(
            self.manager.get_theater("auto-begin").last_auto_begin_at,
            recorded_at,
        )

    def test_extract_asset_package_groups_assets_and_rejects_oversize_input(self) -> None:
        archive = io.BytesIO()
        with zipfile.ZipFile(archive, "w") as zip_file:
            zip_file.writestr("assets/references/hero.png", b"image")
            zip_file.writestr("assets/playlists/ambient/rain.mp3", b"audio")
            zip_file.writestr("assets/lore/kingdom_history.txt", "The kingdom was founded by navigators.")
            zip_file.writestr("assets/lore/RESPONDER.md", "Resolve scenes.")
            zip_file.writestr("assets/lore/PLANNER.md", "Plan consequences.")
            zip_file.writestr("assets/lore/secret.pdf", b"not text")
            zip_file.writestr("assets/theater.yaml", "agent:\n  style: folder style\n")

        references, playlists, lore, theater_config_yaml = extract_asset_package(archive.getvalue())
        self.assertEqual(references, [("assets/references/hero.png", b"image")])
        self.assertEqual(playlists, {"ambient": [("rain.mp3", b"audio")]})
        self.assertEqual(lore, [
            ("assets/lore/kingdom_history.txt", b"The kingdom was founded by navigators."),
            ("assets/lore/RESPONDER.md", b"Resolve scenes."),
            ("assets/lore/PLANNER.md", b"Plan consequences."),
        ])
        self.assertEqual(theater_config_yaml, "agent:\n  style: folder style\n")
        with self.assertRaises(ValueError):
            extract_asset_package(b"0" * (10 * 1024 * 1024 + 1))

    def test_lore_documents_are_text_only_and_cannot_escape_lore_directory(self) -> None:
        self.manager.create_theater(
            name="Lore Theater",
            theater_id="lore",
            lore_files=[("lore/world/setting.txt", b"Floating cities."), ("lore/RESPONDER.md", b"Immediate scenes."), ("lore/PLANNER.md", b"Campaign plans.")],
        )

        self.assertEqual(self.manager.get_lore_documents("lore"), ["PLANNER.md", "RESPONDER.md", "world/setting.txt"])
        self.assertEqual(self.manager.read_lore_document("lore", "RESPONDER.md"), "Immediate scenes.")
        self.assertEqual(self.manager.read_lore_document("lore", "world/setting.txt"), "Floating cities.")
        with self.assertRaises(ValueError):
            self.manager.read_lore_document("lore", "../theater.yaml")
        with self.assertRaises(ValueError):
            self.manager.create_theater(
                name="Invalid Lore",
                theater_id="invalid-lore",
                lore_files=[("lore/notes.pdf", b"Not accepted.")],
            )

    def testget_url_for_path_resolves_output_and_reference_urls(self):
        theater = self.manager.theater("stage")
        output_file = str(theater.output_dir() / "images" / "hero.png")
        url = theater.get_url_for_path(output_file)
        self.assertEqual(url, "/theaters/stage/output/images/hero.png")

        rel_url = theater.get_url_for_path("animations/hero_anim/frame_1.png")
        self.assertEqual(rel_url, "/theaters/stage/animations/hero_anim/frame_1.png")

    def test_append_and_read_output_file_lines(self):
        self.manager.create_theater(name="Output Theater", theater_id="out_test")
        theater = self.manager.theater("out_test")
        self.assertEqual(theater.read_output_file_lines("story_log.jsonl"), [])

        theater.append_output_file("story_log.jsonl", '{"turn": 1}\n')
        theater.append_output_file("story_log.jsonl", '{"turn": 2}\n')

        lines = theater.read_output_file_lines("story_log.jsonl")
        self.assertEqual(lines, ['{"turn": 1}\n', '{"turn": 2}\n'])

    def test_output_file_cannot_escape_output_directory(self):
        self.manager.create_theater(name="Output Escape Theater", theater_id="out_esc")
        theater = self.manager.theater("out_esc")
        with self.assertRaises(ValueError):
            theater.append_output_file("../forbidden.txt", "data")
        with self.assertRaises(ValueError):
            theater.read_output_file_lines("../forbidden.txt")
        with self.assertRaises(ValueError):
            theater.append_output_file("", "data")

    def test_theater_does_not_accept_custom_config(self):
        with self.assertRaises(TypeError):
            self.manager.theater("out_test", custom_config={"key": "val"})  # type: ignore


def test_character_yaml_upload_is_preserved_beside_portraits(tmp_path: Path) -> None:
    manager = TheaterManager(tmp_path)
    manager.create_theater("Stage", "stage", reference_files=[
        ("references/characters/Arthur Modella/1.png", png_bytes()),
        ("references/characters/Arthur Modella/character.yaml", b"personality: Patient\n"),
    ])
    assert (manager.theater("stage").characters_dir() / "Arthur Modella" / "character.yaml").read_bytes() == b"personality: Patient\n"


def test_scene_yaml_upload_is_preserved_beside_scene_images(tmp_path: Path) -> None:
    manager = TheaterManager(tmp_path)
    manager.create_theater("Stage", "stage", reference_files=[
        ("references/scenes/Old Harbor/1.png", png_bytes()),
        ("references/scenes/Old Harbor/scene.yaml", b"description: A harbor at dawn\n"),
    ])
    assert (manager.theater("stage").scenes_dir() / "Old Harbor" / "scene.yaml").read_bytes() == b"description: A harbor at dawn\n"


def test_theater_scenes_and_characters_listing(tmp_path: Path) -> None:
    manager = TheaterManager(tmp_path)
    manager.create_theater("Stage", "stage", reference_files=[
        ("references/scenes/The Desk of Origins/1.png", png_bytes()),
        ("references/scenes/The Desk of Origins/scene.yaml", b"description: Ancient cedar drafting table.\n"),
        ("references/characters/The Caretaker/1.png", png_bytes()),
        ("references/characters/The Caretaker/character.yaml", b"description: Cloaked archivist\npersonality: Soft-spoken\nvoice_tags:\n  - whisper\n"),
    ])
    theater = manager.theater("stage")
    scenes = theater.scenes()
    assert len(scenes) == 1
    assert scenes[0]["name"] == "The Desk of Origins"
    assert scenes[0]["description"] == "Ancient cedar drafting table."
    assert "The%20Desk%20of%20Origins" in scenes[0]["url"]
    assert scenes[0]["id"] == "theater:stage:scene:The Desk of Origins"

    characters = theater.characters()
    assert len(characters) == 1
    assert characters[0]["name"] == "The Caretaker"
    assert characters[0]["description"] == "Cloaked archivist"
    assert characters[0]["personality"] == "Soft-spoken"
    assert characters[0]["voice_tags"] == ["whisper"]
    assert "The%20Caretaker" in characters[0]["url"]
    assert characters[0]["id"] == "theater:stage:character:The Caretaker"


@pytest.mark.parametrize("invalid_id", [
    "",
    "   ",
    ".",
    "..",
    "/outside",
    "\\outside",
    "C:outside",
    "C:\\outside",
    "nested/name",
    "nested\\name",
    "CON",
    "NUL",
    "%2e%2e",
    "theater%2e",
    "theater%2fescape",
    "trailing. ",
])
def test_validate_theater_id_rejects_unsafe_identifiers(invalid_id: str) -> None:
    with pytest.raises(ValueError):
        validate_theater_id(invalid_id)


def test_validate_theater_id_accepts_clean_identifiers() -> None:
    assert validate_theater_id("valid-theater_123") == "valid-theater_123"
    assert validate_theater_id("stage") == "stage"


def test_theater_manager_get_theater_dir_enforces_containment(tmp_path: Path) -> None:
    manager = TheaterManager(tmp_path)
    # Valid child
    assert manager._get_theater_dir("valid-id") == tmp_path.resolve() / "valid-id"

    # Symlink escape simulation
    outside = tmp_path.parent / "escaped_dir"
    target_requested = tmp_path.resolve() / "linked_theater"
    original_resolve = Path.resolve

    def mock_resolve(path: Path, strict: bool = False) -> Path:
        return outside if path == target_requested else original_resolve(path, strict=strict)

    with patch.object(Path, "resolve", mock_resolve), pytest.raises(ValueError):
        manager._get_theater_dir("linked_theater")


def test_theater_manager_destroy_theater_rejects_traversal_and_escapes(tmp_path: Path) -> None:
    manager = TheaterManager(tmp_path)
    with patch("shutil.rmtree") as mock_rmtree:
        # Traversal IDs fail before rmtree
        with pytest.raises(ValueError):
            manager.destroy_theater("..")
        with pytest.raises(ValueError):
            manager.destroy_theater(".")
        with pytest.raises(ValueError):
            manager.destroy_theater("%2e%2e")
        with pytest.raises(ValueError):
            manager.destroy_theater("C:outside")
        mock_rmtree.assert_not_called()


@pytest.mark.parametrize(
    ("filename", "payload"),
    [
        ("attack.html", b"<script>alert(document.domain)</script>"),
        ("attack.svg", b'<svg xmlns="http://www.w3.org/2000/svg"><script>alert(1)</script></svg>'),
        ("disguised.mp3", b"<html><body><script>alert(1)</script></body></html>"),
        ("polyglot.mp3", b"ID3\x04\x00\x00\x00\x00\x00\x00<script>alert(1)</script>"),
        ("wrong_container.wav", mp3_bytes()),
        ("not_audio.ogg", b"not an ogg container"),
    ],
)
def test_playlist_tracks_reject_html_svg_and_disguised_payloads_before_any_writes(
    tmp_path: Path, filename: str, payload: bytes
) -> None:
    manager = TheaterManager(tmp_path)
    with pytest.raises(ValueError):
        manager.create_theater(
            "Attack",
            "attack",
            playlists_data={"ambient": [("safe.mp3", mp3_bytes()), (filename, payload)]},
        )
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize(
    ("zip_member", "payload"),
    [
        ("playlists/ambient/attack.html", b"<script>alert(1)</script>"),
        ("playlists/ambient/attack.svg", b"<svg onload=alert(1)></svg>"),
        ("playlists/ambient/disguised.mp3", b"<!doctype html><script>alert(1)</script>"),
    ],
)
def test_zip_package_with_non_audio_playlist_entry_is_rejected_before_any_writes(
    tmp_path: Path, zip_member: str, payload: bytes
) -> None:
    archive = io.BytesIO()
    with zipfile.ZipFile(archive, "w") as package:
        package.writestr("playlists/ambient/safe.mp3", mp3_bytes())
        package.writestr(zip_member, payload)
    references, playlists, lore, _ = extract_asset_package(archive.getvalue())
    with pytest.raises(ValueError):
        TheaterManager(tmp_path).create_theater(
            "Attack",
            "attack",
            reference_files=references,
            playlists_data=playlists,
            lore_files=lore,
        )
    assert list(tmp_path.iterdir()) == []


def test_create_theater_accepts_and_lists_supported_audio_formats(tmp_path: Path) -> None:
    manager = TheaterManager(tmp_path)
    tracks = [
        ("track1.mp3", mp3_bytes()),
        ("track2.wav", wav_bytes()),
        ("track3.ogg", b"OggS\x00\x02\x00\x00"),
        ("track4.flac", b"fLaC\x00\x00\x00\x22"),
        ("track5.m4a", b"\x00\x00\x00\x18ftypM4A \x00\x00\x00\x00"),
        ("track6.aac", b"\xff\xf1\x50\x80\x02\x1f\xfc"),
    ]
    manager.create_theater("Audio Stage", "audio-stage", playlists_data={"battle": tracks})
    listed = manager.get_theater_playlists("audio-stage")
    assert [item["filename"] for item in listed["battle"]] == [name for name, _ in tracks]


def test_extract_asset_package_rejects_zip_bomb_and_forged_file_size() -> None:
    bomb = io.BytesIO()
    with zipfile.ZipFile(bomb, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("references/huge.txt", b"A" * (2 * 1024 * 1024))
    with pytest.raises(ValueError, match="compression ratio|exceeds"):
        extract_asset_package(bomb.getvalue(), max_bytes=1024 * 1024)

    cumulative = io.BytesIO()
    with zipfile.ZipFile(cumulative, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("references/part1.txt", b"B" * (70 * 1024))
        archive.writestr("references/part2.txt", b"C" * (70 * 1024))
    assert len(cumulative.getvalue()) < 64 * 1024
    with pytest.raises(ValueError, match="exceeds"):
        extract_asset_package(cumulative.getvalue(), max_bytes=64 * 1024)


def test_create_theater_copies_example_theater_avatars_without_overwriting_uploads(tmp_path: Path) -> None:
    repo_root = tmp_path / "repo"
    example_dir = repo_root / "example_theater"
    (example_dir / "references").mkdir(parents=True)
    (example_dir / "references" / "narratron_avatar.webp").write_bytes(png_bytes())
    avatar_dir = example_dir / "avatars" / "example_avatar"
    (avatar_dir / "shaders").mkdir(parents=True)
    (avatar_dir / "avatar.json").write_bytes(b'{"id":"example_avatar","model":"model.glb"}')
    (avatar_dir / "model.glb").write_bytes(b"glTF\x02\x00\x00\x00")
    (avatar_dir / "preview.webp").write_bytes(b"RIFF\x00\x00\x00\x00WEBP")
    (avatar_dir / "shaders" / "aura.vert").write_bytes(b"void main() {}")
    (avatar_dir / "shaders" / "aura.frag").write_bytes(b"void main() {}")
    (avatar_dir / "shaders" / "evil.js").write_bytes(b"alert(1)")

    manager = TheaterManager(tmp_path / "theaters")
    with patch("components.theater_manager.PROJECT_ROOT", repo_root):
        metadata = manager.create_theater("Blank Stage", "blank-stage")
        theater_dir = manager.theater("blank-stage").directory()
        assert metadata.mounted_references == ["narratron_avatar.webp"]
        assert (theater_dir / "avatars/example_avatar/avatar.json").read_bytes() == b'{"id":"example_avatar","model":"model.glb"}'
        assert (theater_dir / "avatars/example_avatar/model.glb").read_bytes() == b"glTF\x02\x00\x00\x00"
        assert (theater_dir / "avatars/example_avatar/preview.webp").read_bytes() == b"RIFF\x00\x00\x00\x00WEBP"
        assert (theater_dir / "avatars/example_avatar/shaders/aura.vert").read_bytes() == b"void main() {}"
        assert (theater_dir / "avatars/example_avatar/shaders/aura.frag").read_bytes() == b"void main() {}"
        assert not (theater_dir / "avatars/example_avatar/shaders/evil.js").exists()

        manager.create_theater(
            "Custom Stage",
            "custom-stage",
            reference_files=[("avatars/example_avatar/avatar.json", b'{"id":"custom"}')],
            theater_config={"live_agent": {}, "avatar": {"enabled": True, "package": "example_avatar"}},
        )
        custom_dir = manager.theater("custom-stage").directory()
        assert (custom_dir / "avatars/example_avatar/avatar.json").read_bytes() == b'{"id":"custom"}'
        assert (custom_dir / "avatars/example_avatar/model.glb").read_bytes() == b"glTF\x02\x00\x00\x00"

        manager.create_theater("Adventure Without Avatar", "adventure-no-avatar", theater_config={"live_agent": {}})
        assert not (manager.theater("adventure-no-avatar").directory() / "avatars").exists()

        manager.create_theater(
            "Adventure Custom Avatar",
            "adventure-custom-avatar",
            theater_config={"avatar": {"enabled": True, "package": "light-cube"}},
        )
        assert not (manager.theater("adventure-custom-avatar").directory() / "avatars" / "example_avatar").exists()



