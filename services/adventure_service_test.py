"""Unit tests for services/adventure_service.py."""

import json
import base64
import hashlib
from pathlib import Path
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from absl.testing import flagsaver
from google.cloud import storage
from pydantic import ValidationError
import pytest
import yaml

import services.adventure_service as adventures
from services.adventure_service import (
    AdventureService,
    FLAGS,
    get_adventures_root,
)


@pytest.mark.parametrize("prefix", ["adventures", "/custom/presets/", ""])
@pytest.mark.parametrize("capture_catalog", [False, True])
def test_cloud_adventure_download_uses_python_transfer_manager(tmp_path: Path, prefix: str, capture_catalog: bool) -> None:
    mount = tmp_path / "mount"
    folder = mount / "Actual Folder"
    folder.mkdir(parents=True)
    (folder / "metadata.json").write_text('{"id": "public-id"}', encoding="utf-8")
    assets = {
        "theater.yaml": b"live_agent:\n  style: epic\n",
        "references/characters/Hero/1.png": b"portrait",
        "references/scenes/Forest/1.webp": b"scene",
        "stamps/token.png": b"stamp",
        "playlists/ambient/wind.mp3": b"music",
        "lore/nested/world.md": b"World lore",
        "planning.yaml": b"HUD: {}",
        "game/game.yaml": b"game: {}",
        "game/map.svg": b"<svg/>",
        "animations/rain/video.mp4": b"video",
        "animations/rain/video.json": b'{"scene_prompt":"Rain"}',
    }
    bucket = MagicMock(spec=storage.Bucket)
    bucket.name = "custom-bucket"
    root = prefix.strip("/")
    object_prefix = f"{root}/Actual Folder/" if root else "Actual Folder/"
    blobs = []
    for name, content in assets.items():
        blob = storage.Blob(object_prefix + name, bucket, generation=42)
        blob._properties["md5Hash"] = base64.b64encode(hashlib.md5(content).digest()).decode("ascii")
        blobs.append(blob)
    bucket.list_blobs.return_value = blobs.copy()
    bucket.list_blobs.return_value.append(SimpleNamespace(name=object_prefix + "lore/"))
    temporary_paths: list[Path] = []

    def download(
        source: storage.Bucket, names: list[str], *, destination_directory: str,
        blob_name_prefix: str, worker_type: str, max_workers: int, raise_exception: bool,
    ) -> list[None]:
        assert source is bucket
        assert blob_name_prefix == object_prefix
        assert worker_type == adventures.transfer_manager.THREAD
        assert max_workers == 8
        assert raise_exception
        destination = Path(destination_directory)
        temporary_paths.append(destination)
        for name in names:
            path = destination / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(assets[name])
        return [None for _ in names]

    service = AdventureService(mount)
    with flagsaver.flagsaver(testing_use_local=False), \
         patch.object(adventures, "get_adventures_root", return_value=mount), \
         patch.dict("os.environ", {"GCS_BUCKET": "custom-bucket", "GCS_ADVENTURES_PREFIX": prefix}), \
         patch.object(adventures.storage, "Client", autospec=True) as client, \
         patch.object(adventures.transfer_manager, "download_many_to_path", side_effect=download) as transfer:
        client.return_value.bucket.return_value = bucket
        catalog_assets: dict[str, storage.Blob] | None = {} if capture_catalog else None
        references, playlists, lore, config = service.load_adventure_assets("public-id", catalog_assets=catalog_assets)
        client.return_value.bucket.assert_called_once_with("custom-bucket")
        bucket.list_blobs.assert_called_once_with(prefix=object_prefix)
        transfer.assert_called_once()
        if catalog_assets is not None:
            assert set(catalog_assets.values()) == set(blobs)

    assert dict(references) == {name: data for name, data in assets.items()
                                if name.startswith(("references/", "stamps/", "game/", "animations/")) or name == "planning.yaml"}
    assert playlists == {"ambient": [("wind.mp3", b"music")]}
    assert lore == [("lore/nested/world.md", b"World lore")]
    assert config == {"live_agent": {"style": "epic"}}
    assert not temporary_paths[0].exists()


@pytest.mark.parametrize("local_mode", [True, False])
def test_explicit_local_adventure_directory_does_not_contact_gcs(tmp_path: Path, local_mode: bool) -> None:
    folder = tmp_path / "local-adventure"
    folder.mkdir()
    (folder / "theater.yaml").write_text("live_agent: {}", encoding="utf-8")
    with flagsaver.flagsaver(testing_use_local=local_mode), \
         patch.object(adventures.storage, "Client", autospec=True) as client:
        assert AdventureService(tmp_path).load_adventure_assets("local-adventure")[3] == {"live_agent": {}}
        client.assert_not_called()


@pytest.mark.parametrize("name", ["../outside.txt", "/absolute.txt", "lore/../../outside.txt", "C:/outside.txt"])
def test_cloud_adventure_rejects_unsafe_names_before_downloading(tmp_path: Path, name: str) -> None:
    bucket = MagicMock(spec=storage.Bucket)
    bucket.list_blobs.return_value = [SimpleNamespace(name="adventures/stage/" + name)]
    with patch.dict("os.environ", {"GCS_ADVENTURES_PREFIX": "adventures"}), \
         patch.object(adventures.storage, "Client", autospec=True) as client, \
         patch.object(adventures.transfer_manager, "download_many_to_path") as transfer:
        client.return_value.bucket.return_value = bucket
        with pytest.raises(ValueError):
            AdventureService._download_adventure_folder("stage", tmp_path)
        transfer.assert_not_called()
    assert list(tmp_path.iterdir()) == []


def test_cloud_adventure_download_failure_cleans_up_temporary_package(tmp_path: Path) -> None:
    folder = tmp_path / "stage"
    folder.mkdir()
    service = AdventureService(tmp_path)
    temporary_paths: list[Path] = []

    def fail_download(folder_name: str, destination: Path) -> None:
        assert folder_name == "stage"
        temporary_paths.append(destination)
        (destination / "partial.txt").write_bytes(b"partial")
        raise OSError("Download failed")

    with flagsaver.flagsaver(testing_use_local=False), \
         patch.object(adventures, "get_adventures_root", return_value=tmp_path), \
         patch.object(service, "_download_adventure_folder", side_effect=fail_download), \
         pytest.raises(OSError, match="Download failed"):
        service.load_adventure_assets("stage")
    assert not temporary_paths[0].exists()


def test_cloud_adventure_empty_prefix_is_reported(tmp_path: Path) -> None:
    with patch.object(adventures.storage, "Client", autospec=True) as client, \
         patch.object(adventures.transfer_manager, "download_many_to_path") as transfer:
        client.return_value.bucket.return_value.list_blobs.return_value = []
        with pytest.raises(FileNotFoundError, match="No adventure files"):
            AdventureService._download_adventure_folder("stage", tmp_path)
        transfer.assert_not_called()


class TestAdventureService(unittest.TestCase):
    """Tests for AdventureService listing, sorting, cover loading, and asset extraction."""

    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.local_dir = Path(self.temp_dir.name)

        # Create sample adventures locally
        self.adv1_dir = self.local_dir / "Alpha Adventure"
        self.adv1_dir.mkdir(parents=True)
        (self.adv1_dir / "metadata.json").write_text(
            json.dumps({
                "id": "alpha-adventure",
                "title": "Alpha Adventure",
                "description": "First alpha test.",
                "created_at": "2026-08-10T10:00:00Z",
                "cover_image": "references/cover.png",
                "tags": ["Sci-Fi", "Action"],
                "version": "1.2.0",
                "has_game": True,
                "age_rating": 18,
                "ios_recommended": True,
            }),
            encoding="utf-8",
        )
        (self.adv1_dir / "theater.yaml").write_text("live_agent:\n  style: epic\n", encoding="utf-8")
        refs_dir = self.adv1_dir / "references"
        refs_dir.mkdir()
        (refs_dir / "cover.png").write_bytes(b"\x89PNG\r\n\x1a\nfakeimage")
        pl_dir = self.adv1_dir / "playlists" / "battle"
        pl_dir.mkdir(parents=True)
        (pl_dir / "theme.mp3").write_bytes(b"ID3fakeaudio")
        lore_dir = self.adv1_dir / "lore"
        lore_dir.mkdir()
        (lore_dir / "history.txt").write_text("Lore history here", encoding="utf-8")

        self.adv2_dir = self.local_dir / "Beta Quest"
        self.adv2_dir.mkdir(parents=True)
        (self.adv2_dir / "metadata.json").write_text(
            json.dumps({
                "id": "beta-quest",
                "title": "Beta Quest",
                "description": "Second beta test.",
                "created_at": "2026-08-18T12:00:00Z",  # Newer than alpha
                "cover_image": "references/beta_cover.jpg",
                "tags": ["Fantasy"],
                "has_game": False,
            }),
            encoding="utf-8",
        )
        (self.adv2_dir / "theater.yaml").write_text("live_agent:\n  style: mysterious\n", encoding="utf-8")
        refs2_dir = self.adv2_dir / "references"
        refs2_dir.mkdir()
        (refs2_dir / "beta_cover.jpg").write_bytes(b"\xff\xd8\xfffakejpeg")

        self.adv3_dir = self.local_dir / "Gamma Quest"
        self.adv3_dir.mkdir(parents=True)
        (self.adv3_dir / "metadata.json").write_text(
            json.dumps({
                "id": "gamma-quest",
                "title": "Gamma Quest",
                "description": "Third test with required stickies.",
                "created_at": "2026-08-20T14:00:00Z",
                "cover_image": "references/gamma_cover.png",
                "tags": ["Adventure"],
            }),
            encoding="utf-8",
        )
        (self.adv3_dir / "theater.yaml").write_text(
            "live_agent:\n  style: space-funk\nstory_planning:\n  adventure_mode: true\n  enforce_structured: true\n",
            encoding="utf-8",
        )
        (self.adv3_dir / "planning.yaml").write_text(
            "HUD:\n  owner: recorder\n  initial: 'HP: 10'\n"
            "Radar:\n  owner: recorder\n  hidden: true\n  initial: Clear\n",
            encoding="utf-8",
        )
        refs3_dir = self.adv3_dir / "references"
        refs3_dir.mkdir()
        (refs3_dir / "gamma_cover.png").write_bytes(b"\x89PNG\r\n\x1a\nfakeimage")
        lore3_dir = self.adv3_dir / "lore"
        lore3_dir.mkdir()
        (lore3_dir / "rules.txt").write_text("Quest rules", encoding="utf-8")

    def tearDown(self):
        self.temp_dir.cleanup()

    def test_list_adventures_sorted_newest_first(self):
        service = AdventureService(base_dir=self.local_dir)
        adventures = service.list_adventures(force_refresh=True)

        self.assertEqual(len(adventures), 3)
        # Newest first: Gamma Quest (2026-08-20), Beta Quest (2026-08-18), Alpha Adventure (2026-08-10)
        self.assertEqual(adventures[0]["id"], "gamma-quest")
        self.assertEqual(adventures[1]["id"], "beta-quest")
        self.assertEqual(adventures[2]["id"], "alpha-adventure")
        self.assertEqual(adventures[0]["track_count"], 0)
        self.assertEqual(adventures[1]["track_count"], 0)
        self.assertEqual(adventures[2]["track_count"], 1)
        self.assertEqual(adventures[0]["lore_count"], 1)
        self.assertEqual(adventures[2]["lore_count"], 1)
        self.assertEqual(adventures[0]["reference_count"], 1)
        self.assertIs(adventures[0]["has_game"], False)
        self.assertIs(adventures[1]["has_game"], False)
        self.assertIs(adventures[2]["has_game"], True)
        self.assertNotIn("version", adventures[0])
        self.assertEqual(adventures[2]["version"], "1.2.0")
        self.assertEqual(adventures[0]["age_rating"], 13)
        self.assertEqual(adventures[1]["age_rating"], 13)
        self.assertEqual(adventures[2]["age_rating"], 18)
        self.assertIs(adventures[0]["ios_recommended"], False)
        self.assertIs(adventures[1]["ios_recommended"], False)
        self.assertIs(adventures[2]["ios_recommended"], True)

    def test_get_adventure_and_cover(self):
        service = AdventureService(base_dir=self.local_dir)
        adv = service.get_adventure("alpha-adventure")
        self.assertIsNotNone(adv)
        self.assertEqual(adv["title"], "Alpha Adventure")

        cover_data, ctype = service.get_adventure_cover("alpha-adventure")
        self.assertIsNotNone(cover_data)
        self.assertIn("png", ctype.lower())

    def test_load_adventure_assets(self) -> None:
        lore_dir = self.adv1_dir / "lore"
        (lore_dir / "RESPONDER.md").write_text("Resolve scenes.", encoding="utf-8")
        (lore_dir / "PLANNER.md").write_text("Plan consequences.", encoding="utf-8")
        profile_path = "references/characters/Dr. John Watson/character.yaml"
        profile = self.adv1_dir / profile_path
        profile.parent.mkdir(parents=True)
        profile.write_bytes(b"description: A doctor in a wool overcoat.")
        service = AdventureService(base_dir=self.local_dir)
        refs, playlists, lore, config = service.load_adventure_assets("alpha-adventure")

        assets = dict(refs)
        self.assertEqual(set(assets), {"references/cover.png", profile_path})
        self.assertEqual(assets[profile_path], b"description: A doctor in a wool overcoat.")
        self.assertIn("battle", playlists)
        self.assertEqual(len(playlists["battle"]), 1)
        self.assertEqual(playlists["battle"][0][0], "theme.mp3")
        self.assertEqual({path.replace("\\", "/") for path, _ in lore}, {
            "lore/history.txt", "lore/RESPONDER.md", "lore/PLANNER.md",
        })
        self.assertEqual(service.get_adventure("alpha-adventure")["lore_count"], 3)
        self.assertIn("live_agent", config)
        self.assertEqual(config["live_agent"]["style"], "epic")

    def test_adventure_package_structure_and_planning_contract(self) -> None:
        service = AdventureService(base_dir=self.local_dir)
        adv = service.get_adventure("gamma-quest")
        self.assertIsNotNone(adv)
        self.assertEqual(adv["id"], "gamma-quest")
        self.assertEqual(adv["title"], "Gamma Quest")
        self.assertEqual(adv["lore_count"], 1)

        refs, playlists, lore, config = service.load_adventure_assets("gamma-quest")
        self.assertIn("story_planning", config)
        self.assertTrue(config["story_planning"]["adventure_mode"])
        self.assertNotIn("required_stickies", config["story_planning"])
        contracts = {name: content for name, content in refs}
        schema = yaml.safe_load(contracts["planning.yaml"])
        self.assertEqual(list(schema), ["HUD", "Radar"])
        self.assertTrue(schema["Radar"]["hidden"])

    def test_cache_invalidation(self):
        service = AdventureService(base_dir=self.local_dir)
        advs1 = service.list_adventures()
        self.assertEqual(len(advs1), 3)

        # Add a new adventure folder
        adv4_dir = self.local_dir / "Delta Quest"
        adv4_dir.mkdir(parents=True)
        (adv4_dir / "metadata.json").write_text(
            json.dumps({
                "id": "delta-quest",
                "title": "Delta Quest",
                "created_at": "2026-08-25T00:00:00Z",
            }),
            encoding="utf-8",
        )

        # Without refresh/invalidation, cache is returned
        self.assertEqual(len(service.list_adventures()), 3)

        # Invalidate cache
        service.invalidate_cache()
        advs2 = service.list_adventures()
        self.assertEqual(len(advs2), 4)
        self.assertEqual(advs2[0]["id"], "delta-quest")

    def test_get_adventures_root_flags(self):
        orig_local = FLAGS["testing_use_local"].value
        try:
            # Default (cloud storage path)
            FLAGS["testing_use_local"].value = False
            self.assertEqual(get_adventures_root(), Path("/mnt/storage/adventures"))

            # Local adventures flag
            FLAGS["testing_use_local"].value = True
            self.assertEqual(get_adventures_root().name, "adventures")
        finally:
            FLAGS["testing_use_local"].value = orig_local

    def test_warm_listing_does_not_access_storage(self) -> None:
        service = AdventureService(self.local_dir)
        expected = service.list_adventures()
        with patch.object(service, "_get_cache_key", side_effect=AssertionError("Unexpected storage scan")), \
             patch.object(service, "_fetch_adventures", side_effect=AssertionError("Unexpected reload")):
            self.assertEqual(service.list_adventures(), expected)

    def test_unchanged_catalog_does_not_reload(self) -> None:
        service = AdventureService(self.local_dir)
        service.list_adventures()
        with patch.object(service, "_fetch_adventures", wraps=service._fetch_adventures) as fetch:
            self.assertFalse(service.refresh_if_changed())
        fetch.assert_not_called()

    def test_metadata_edit_refreshes_cards(self) -> None:
        service = AdventureService(self.local_dir)
        service.list_adventures()
        path = self.adv1_dir / "metadata.json"
        metadata = json.loads(path.read_text(encoding="utf-8"))
        metadata["title"] = "Updated Adventure Title"
        path.write_text(json.dumps(metadata), encoding="utf-8")
        self.assertTrue(service.refresh_if_changed())
        self.assertEqual(service.get_adventure("alpha-adventure")["title"], "Updated Adventure Title")

    def test_asset_addition_and_removal_refresh_counts(self) -> None:
        service = AdventureService(self.local_dir)
        service.list_adventures()
        path = self.adv1_dir / "lore" / "new.md"
        path.write_text("New lore", encoding="utf-8")
        self.assertTrue(service.refresh_if_changed())
        self.assertEqual(service.get_adventure("alpha-adventure")["lore_count"], 2)
        path.unlink()
        self.assertTrue(service.refresh_if_changed())
        self.assertEqual(service.get_adventure("alpha-adventure")["lore_count"], 1)

    def test_added_and_removed_adventures_refresh_catalog(self) -> None:
        service = AdventureService(self.local_dir)
        service.list_adventures()
        folder = self.local_dir / "New Adventure"
        folder.mkdir()
        self.assertTrue(service.refresh_if_changed())
        self.assertEqual(len(service.list_adventures()), 4)
        folder.rmdir()
        self.assertTrue(service.refresh_if_changed())
        self.assertEqual(len(service.list_adventures()), 3)

    def test_failed_refresh_retains_snapshot_and_retries(self) -> None:
        service = AdventureService(self.local_dir)
        expected = service.list_adventures()
        (self.adv1_dir / "lore" / "new.txt").write_text("New", encoding="utf-8")
        with patch.object(service, "_fetch_adventures", side_effect=OSError("Storage unavailable")):
            with self.assertRaises(OSError):
                service.refresh_if_changed()
        self.assertEqual(service.list_adventures(), expected)
        self.assertTrue(service.refresh_if_changed())
        self.assertEqual(service.get_adventure("alpha-adventure")["lore_count"], 2)

    def test_refresh_serves_previous_snapshot_until_complete(self) -> None:
        service = AdventureService(self.local_dir)
        expected = service.list_adventures()
        original_fetch = service._fetch_adventures

        # Observe the request path from inside an in-progress background reload.
        def fetch_during_refresh() -> list[dict]:
            self.assertIs(service.list_adventures(), expected)
            return original_fetch()

        with patch.object(service, "_fetch_adventures", side_effect=fetch_during_refresh):
            self.assertTrue(service.refresh_if_changed(force_refresh=True))

    def test_service_respects_constructor_overrides(self) -> None:
        custom_dir = self.local_dir / "custom_adv"
        custom_dir.mkdir()

        # Constructor override
        service_custom = AdventureService(base_dir=custom_dir)
        self.assertEqual(service_custom.base_dir, custom_dir.resolve())
        self.assertEqual(service_custom.list_adventures(force_refresh=True), [])

    def test_has_game_rejects_non_boolean_metadata(self) -> None:
        invalid_dir = self.local_dir / "Invalid Game Flag"
        invalid_dir.mkdir()
        (invalid_dir / "metadata.json").write_text(
            json.dumps({
                "id": "invalid-game-flag",
                "title": "Invalid Game Flag",
                "has_game": "yes",
            }),
            encoding="utf-8",
        )
        service = AdventureService(base_dir=self.local_dir)
        with self.assertRaises(ValidationError):
            service.list_adventures(force_refresh=True)

    def test_version_rejects_non_string_and_empty_metadata(self) -> None:
        invalid_dir = self.local_dir / "Invalid Version"
        invalid_dir.mkdir()
        meta_path = invalid_dir / "metadata.json"
        meta_path.write_text(
            json.dumps({
                "id": "invalid-version",
                "title": "Invalid Version",
                "version": 1,
            }),
            encoding="utf-8",
        )
        service = AdventureService(base_dir=self.local_dir)
        with self.assertRaises(ValidationError):
            service.list_adventures(force_refresh=True)

        meta_path.write_text(
            json.dumps({
                "id": "invalid-version",
                "title": "Invalid Version",
                "version": "   ",
            }),
            encoding="utf-8",
        )
        with self.assertRaises(ValueError):
            service.list_adventures(force_refresh=True)

    def test_age_rating_rejects_non_int_bool_and_non_positive_metadata(self) -> None:
        invalid_dir = self.local_dir / "Invalid Age Rating"
        invalid_dir.mkdir()
        meta_path = invalid_dir / "metadata.json"
        service = AdventureService(base_dir=self.local_dir)

        for bad_value in ("13", True, 13.5):
            meta_path.write_text(
                json.dumps({
                    "id": "invalid-age-rating",
                    "title": "Invalid Age Rating",
                    "age_rating": bad_value,
                }),
                encoding="utf-8",
            )
            with self.assertRaises(ValidationError):
                service.list_adventures(force_refresh=True)

        for non_positive in (0, -13):
            meta_path.write_text(
                json.dumps({
                    "id": "invalid-age-rating",
                    "title": "Invalid Age Rating",
                    "age_rating": non_positive,
                }),
                encoding="utf-8",
            )
            with self.assertRaises(ValueError):
                service.list_adventures(force_refresh=True)

    def test_ios_recommended_rejects_non_boolean_metadata(self) -> None:
        invalid_dir = self.local_dir / "Invalid iOS Flag"
        invalid_dir.mkdir()
        (invalid_dir / "metadata.json").write_text(
            json.dumps({
                "id": "invalid-ios-flag",
                "title": "Invalid iOS Flag",
                "ios_recommended": "yes",
            }),
            encoding="utf-8",
        )
        service = AdventureService(base_dir=self.local_dir)
        with self.assertRaises(ValidationError):
            service.list_adventures(force_refresh=True)

    def test_repo_adventures_define_explicit_age_ratings(self) -> None:
        repo_adventures_dir = Path(__file__).resolve().parent.parent / "adventures"
        folders = [folder for folder in repo_adventures_dir.iterdir() if folder.is_dir() and not folder.name.startswith(".")]
        self.assertGreater(len(folders), 0)
        for folder in folders:
            raw_meta = json.loads((folder / "metadata.json").read_text(encoding="utf-8"))
            self.assertIn("age_rating", raw_meta, f"Missing age_rating in {folder.name}/metadata.json")
            self.assertIn("ios_recommended", raw_meta, f"Missing ios_recommended in {folder.name}/metadata.json")
            self.assertIs(type(raw_meta["ios_recommended"]), bool, f"Non-bool ios_recommended in {folder.name}/metadata.json")
            expected = 18 if folder.name == "pantheon-of-hearts" else 13
            self.assertEqual(raw_meta["age_rating"], expected, f"Unexpected age_rating in {folder.name}/metadata.json")

        service = AdventureService(base_dir=repo_adventures_dir)
        catalog = {adv["id"]: adv for adv in service.list_adventures(force_refresh=True)}
        self.assertEqual(catalog["pantheon-of-hearts"]["age_rating"], 18)
        for adv_id, adv in catalog.items():
            expected = 18 if adv_id == "pantheon-of-hearts" else 13
            self.assertEqual(adv["age_rating"], expected)
            self.assertIs(type(adv["ios_recommended"]), bool)


def test_cloud_adventure_refresh_checks_only_gcs_sentinel(tmp_path: Path) -> None:
    mount = tmp_path / "adventures"
    adv_dir = mount / "Alpha"
    (adv_dir / "lore").mkdir(parents=True)
    (adv_dir / "metadata.json").write_text(
        json.dumps({"id": "alpha", "title": "Alpha", "created_at": "2026-08-10T00:00:00Z"}),
        encoding="utf-8",
    )
    (adv_dir / "lore" / "intro.md").write_text("Intro", encoding="utf-8")

    sentinel_generation: list[int | None] = [None]
    requested_blobs: list[str] = []

    def fake_get_blob(name: str) -> SimpleNamespace | None:
        requested_blobs.append(name)
        gen = sentinel_generation[0]
        return SimpleNamespace(generation=gen) if gen is not None else None

    bucket = MagicMock(spec=storage.Bucket)
    bucket.get_blob.side_effect = fake_get_blob
    bucket.list_blobs.side_effect = AssertionError("Sentinel check must not list bucket objects")
    client = MagicMock(spec=storage.Client)
    client.bucket.return_value = bucket

    with (
        flagsaver.flagsaver(testing_use_local=False),
        patch.object(adventures, "get_adventures_root", return_value=mount),
        patch.object(adventures.storage, "Client", return_value=client),
        patch("services.catalog_sentinel.local_directory_cache_key", side_effect=AssertionError("Must not scan FUSE directory")),
        patch.dict("os.environ", {"GCS_BUCKET": "test-bucket", "GCS_ADVENTURES_PREFIX": "adventures"}),
    ):
        service = AdventureService(mount)
        loaded = service.list_adventures(force_refresh=True)
        assert [item["id"] for item in loaded] == ["alpha"]
        assert requested_blobs == ["adventures/.catalog_sentinel.json"]

        # Missing or unchanged sentinel does not re-scan or reload.
        with patch.object(service, "_fetch_adventures", side_effect=AssertionError("Unexpected reload")):
            assert service.refresh_if_changed() is False

        # Update metadata on disk and advance sentinel generation -> refreshes once.
        sentinel_generation[0] = 42
        (adv_dir / "metadata.json").write_text(
            json.dumps({"id": "alpha", "title": "Alpha v2", "created_at": "2026-08-10T00:00:00Z"}),
            encoding="utf-8",
        )
        assert service.refresh_if_changed() is True
        assert service.get_adventure("alpha")["title"] == "Alpha v2"

        # Same generation on subsequent ticks skips reload.
        with patch.object(service, "_fetch_adventures", side_effect=AssertionError("Unexpected reload")):
            assert service.refresh_if_changed() is False

        # Transient sentinel check failure preserves snapshot and retries.
        bucket.get_blob.side_effect = OSError("GCS unavailable")
        with pytest.raises(OSError):
            service.refresh_if_changed()
        assert service.get_adventure("alpha")["title"] == "Alpha v2"

        bucket.get_blob.side_effect = fake_get_blob
        sentinel_generation[0] = 43
        (adv_dir / "metadata.json").write_text(
            json.dumps({"id": "alpha", "title": "Alpha v3", "created_at": "2026-08-10T00:00:00Z"}),
            encoding="utf-8",
        )
        assert service.refresh_if_changed() is True
        assert service.get_adventure("alpha")["title"] == "Alpha v3"
        client.bucket.assert_called_with("test-bucket")
        assert client.call_count == 0


if __name__ == "__main__":
    unittest.main()
