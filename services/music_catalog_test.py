"""Tests for MusicCatalog service and registry integration."""

from __future__ import annotations

import shutil
import tempfile
import unittest
from collections.abc import Mapping
from pathlib import Path
from unittest.mock import MagicMock, patch

from absl import flags
from absl.testing import flagsaver

from providers.decision_provider import (
    ChoiceAnswer,
    DecisionProvider,
    DecisionProviderError,
    DecisionRequest,
    DecisionResult,
    PredicateAnswer,
    ScoreAnswer,
)
from services.music_catalog import (
    PROJECT_ROOT,
    MusicCatalog,
    get_music_catalog_root,
)
from storage.database import DatabaseManager


class TestMusicCatalogRootSelection(unittest.TestCase):
    def test_cloud_root_defaults_to_mnt_storage_music_catalog(self) -> None:
        orig_local = flags.FLAGS["testing_use_local"].value
        try:
            flags.FLAGS["testing_use_local"].value = False
            self.assertEqual(get_music_catalog_root(), Path("/mnt/storage/music_catalog"))
        finally:
            flags.FLAGS["testing_use_local"].value = orig_local

    @flagsaver.flagsaver(testing_use_local=True)
    def test_local_root_uses_workspace_music_catalog_directory(self) -> None:
        self.assertEqual(
            get_music_catalog_root().resolve(),
            (PROJECT_ROOT / "music_catalog").resolve(),
        )


class FakeMusicDb:
    def __init__(self) -> None:
        self.tracks: list[dict[str, str]] = []

    def add_music_catalog_track(
        self,
        track_id: str,
        filename: str,
        prompt: str,
        provider: str,
        model: str,
        term_frequencies: Mapping[str, int],
    ) -> None:
        self.tracks.append({
            "id": track_id,
            "filename": filename,
            "prompt": prompt,
            "provider": provider,
            "model": model,
        })

    def find_music_catalog_candidates(
        self,
        term_frequencies: Mapping[str, int],
        limit: int,
    ) -> list[dict[str, str]]:
        return [
            {"id": t["id"], "filename": t["filename"], "prompt": t["prompt"]}
            for t in self.tracks[:limit]
        ]


class TestMusicCatalog(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.mkdtemp()
        self.catalog_dir = Path(self.temp_dir) / "catalog"
        self.catalog_dir.mkdir(parents=True, exist_ok=True)
        self.db = FakeMusicDb()

    def tearDown(self) -> None:
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def test_init_with_valid_arguments(self) -> None:
        catalog = MusicCatalog(directory=self.catalog_dir, database_manager=self.db, match_threshold=0.8, candidate_count=3)
        self.assertEqual(catalog.directory, self.catalog_dir)
        self.assertTrue(self.catalog_dir.exists())
        self.assertIs(catalog.database_manager, self.db)
        self.assertEqual(catalog.match_threshold, 0.8)
        self.assertEqual(catalog.candidate_count, 3)

    def test_init_with_decision_provider(self) -> None:
        mock_decision_provider = MagicMock(spec=DecisionProvider)
        catalog = MusicCatalog(
            directory=self.catalog_dir,
            database_manager=self.db,
            decision_provider=mock_decision_provider,
        )
        self.assertIs(catalog.decision_provider, mock_decision_provider)

    def test_init_defaults_directory_to_music_catalog_root(self) -> None:
        with patch("services.music_catalog.get_music_catalog_root", return_value=self.catalog_dir) as get_root:
            catalog = MusicCatalog(database_manager=self.db)
        self.assertEqual(catalog.directory, self.catalog_dir)
        get_root.assert_called_once_with()

    def test_init_requires_database_manager(self) -> None:
        with self.assertRaises(TypeError):
            MusicCatalog()

    def test_from_config_with_mocked_database_manager(self) -> None:
        config = {
            "music": {
                "catalog_match_threshold": 0.75,
                "catalog_candidate_count": 8,
            },
            "decisions": {
                "provider": "gemini-decisions",
                "model": "gemini-decision-2",
            },
        }
        mock_db = MagicMock(spec=DatabaseManager)

        provider = MagicMock(spec=DecisionProvider)
        with patch("services.music_catalog.get_configured_decision_provider", return_value=provider) as factory:
            catalog = MusicCatalog.from_config(
                config=config,
                database_manager=mock_db,
                directory=self.catalog_dir,
            )
        factory.assert_called_once_with(config)
        self.assertEqual(catalog.directory, self.catalog_dir)
        self.assertEqual(catalog.match_threshold, 0.75)
        self.assertEqual(catalog.candidate_count, 8)
        self.assertIs(catalog.database_manager, mock_db)
        self.assertIs(catalog.decision_provider, provider)

    def test_from_config_defaults_directory(self) -> None:
        mock_db = MagicMock(spec=DatabaseManager)
        provider = MagicMock(spec=DecisionProvider)
        with (
            patch("services.music_catalog.get_music_catalog_root", return_value=self.catalog_dir) as get_root,
            patch("services.music_catalog.get_configured_decision_provider", return_value=provider) as factory,
        ):
            catalog = MusicCatalog.from_config(
                config={},
                database_manager=mock_db,
            )
        self.assertEqual(catalog.directory, self.catalog_dir)
        self.assertIs(catalog.decision_provider, provider)
        get_root.assert_called_once_with()
        factory.assert_called_once_with({})

    def test_from_config_handles_unavailable_decision_provider(self) -> None:
        mock_db = MagicMock(spec=DatabaseManager)
        with patch(
            "services.music_catalog.get_configured_decision_provider",
            side_effect=DecisionProviderError("missing key"),
        ):
            catalog = MusicCatalog.from_config(
                config={},
                database_manager=mock_db,
                directory=self.catalog_dir,
            )
        self.assertIsNone(catalog.decision_provider)

    def test_from_config_requires_database_manager(self) -> None:
        with self.assertRaises(TypeError):
            MusicCatalog.from_config(config={})

    def test_from_config_passes_decision_provider(self) -> None:
        mock_db = MagicMock(spec=DatabaseManager)
        mock_decision_provider = MagicMock(spec=DecisionProvider)
        with patch("services.music_catalog.get_configured_decision_provider") as factory:
            catalog = MusicCatalog.from_config(
                config={},
                database_manager=mock_db,
                directory=self.catalog_dir,
                decision_provider=mock_decision_provider,
            )
        factory.assert_not_called()
        self.assertIs(catalog.decision_provider, mock_decision_provider)

    def test_find_match_with_mocked_database_manager(self) -> None:
        mock_db = MagicMock(spec=DatabaseManager)
        mock_db.find_music_catalog_candidates.return_value = [
            {"id": "mock_id", "filename": "track.mp3", "prompt": "ambient meadow sound"}
        ]
        (self.catalog_dir / "track.mp3").write_bytes(b"dummy audio")

        mock_decision_provider = MagicMock(spec=DecisionProvider)
        mock_decision_provider.decide.return_value = DecisionResult(
            provider="test-provider",
            model="test-model",
            answers={
                "best_candidate": ChoiceAnswer(name="best_candidate", choice="mock_id"),
                "musical_fit": ScoreAnswer(name="musical_fit", score=3.8),
                "reuse_recommended": PredicateAnswer(name="reuse_recommended", probability=0.95),
            },
        )

        catalog = MusicCatalog(
            directory=self.catalog_dir,
            database_manager=mock_db,
            match_threshold=0.8,
            decision_provider=mock_decision_provider,
        )

        match = catalog.find_match("ambient meadow sound")

        self.assertIsNotNone(match)
        self.assertEqual(match["id"], "mock_id")
        self.assertEqual(match["score"], 0.95)
        self.assertEqual(match["path"], self.catalog_dir / "track.mp3")
        mock_db.find_music_catalog_candidates.assert_called_once()
        mock_decision_provider.decide.assert_called_once()

    def test_find_match_with_decision_provider_uses_decide_and_succeeds(self) -> None:
        mock_db = MagicMock(spec=DatabaseManager)
        mock_db.find_music_catalog_candidates.return_value = [
            {"id": "track_01", "filename": "track_01.mp3", "prompt": "tense subterranean cello"}
        ]
        (self.catalog_dir / "track_01.mp3").write_bytes(b"dummy audio")

        mock_decision_provider = MagicMock(spec=DecisionProvider)
        mock_decision_provider.decide.return_value = DecisionResult(
            provider="test-provider",
            model="test-model",
            answers={
                "best_candidate": ChoiceAnswer(name="best_candidate", choice="track_01"),
                "musical_fit": ScoreAnswer(name="musical_fit", score=3.6),
                "reuse_recommended": PredicateAnswer(name="reuse_recommended", probability=0.95),
            },
        )

        catalog = MusicCatalog(
            directory=self.catalog_dir,
            database_manager=mock_db,
            match_threshold=0.86,
            decision_provider=mock_decision_provider,
        )

        match = catalog.find_match("tense subterranean cello")

        self.assertIsNotNone(match)
        self.assertEqual(match["id"], "track_01")
        self.assertEqual(match["score"], 0.9)
        self.assertEqual(match["path"], self.catalog_dir / "track_01.mp3")

        mock_decision_provider.decide.assert_called_once()
        request: DecisionRequest = mock_decision_provider.decide.call_args[0][0]
        self.assertIn("Requested Music Prompt: tense subterranean cello", request.input_text)
        self.assertIn("track_01: tense subterranean cello", request.input_text)
        self.assertEqual(len(request.questions), 3)

        q0 = request.questions[0]
        self.assertEqual(q0.name, "best_candidate")
        self.assertEqual(q0.choices, ("track_01", "none"))

        q1 = request.questions[1]
        self.assertEqual(q1.name, "musical_fit")
        self.assertEqual(q1.levels, ("unrelated", "weak", "acceptable", "strong", "exact_match"))

        q2 = request.questions[2]
        self.assertEqual(q2.name, "reuse_recommended")

    def test_find_match_with_decision_provider_rejects_none_candidate(self) -> None:
        mock_db = MagicMock(spec=DatabaseManager)
        mock_db.find_music_catalog_candidates.return_value = [
            {"id": "track_01", "filename": "track_01.mp3", "prompt": "tense subterranean cello"}
        ]
        (self.catalog_dir / "track_01.mp3").write_bytes(b"dummy audio")

        mock_decision_provider = MagicMock(spec=DecisionProvider)
        mock_decision_provider.decide.return_value = DecisionResult(
            provider="test-provider",
            model="test-model",
            answers={
                "best_candidate": ChoiceAnswer(name="best_candidate", choice="none"),
                "musical_fit": ScoreAnswer(name="musical_fit", score=3.8),
                "reuse_recommended": PredicateAnswer(name="reuse_recommended", probability=0.95),
            },
        )

        catalog = MusicCatalog(
            directory=self.catalog_dir,
            database_manager=mock_db,
            decision_provider=mock_decision_provider,
        )

        match = catalog.find_match("tense subterranean cello")
        self.assertIsNone(match)

    def test_find_match_with_decision_provider_rejects_below_threshold(self) -> None:
        mock_db = MagicMock(spec=DatabaseManager)
        mock_db.find_music_catalog_candidates.return_value = [
            {"id": "track_01", "filename": "track_01.mp3", "prompt": "tense subterranean cello"}
        ]
        (self.catalog_dir / "track_01.mp3").write_bytes(b"dummy audio")

        mock_decision_provider = MagicMock(spec=DecisionProvider)
        mock_decision_provider.decide.return_value = DecisionResult(
            provider="test-provider",
            model="test-model",
            answers={
                "best_candidate": ChoiceAnswer(name="best_candidate", choice="track_01"),
                "musical_fit": ScoreAnswer(name="musical_fit", score=2.0),
                "reuse_recommended": PredicateAnswer(name="reuse_recommended", probability=0.90),
            },
        )

        catalog = MusicCatalog(
            directory=self.catalog_dir,
            database_manager=mock_db,
            match_threshold=0.86,
            decision_provider=mock_decision_provider,
        )

        match = catalog.find_match("tense subterranean cello")
        self.assertIsNone(match)

    def test_find_match_with_decision_provider_rejects_when_reuse_not_recommended(self) -> None:
        mock_db = MagicMock(spec=DatabaseManager)
        mock_db.find_music_catalog_candidates.return_value = [
            {"id": "track_01", "filename": "track_01.mp3", "prompt": "tense subterranean cello"}
        ]
        (self.catalog_dir / "track_01.mp3").write_bytes(b"dummy audio")

        mock_decision_provider = MagicMock(spec=DecisionProvider)
        mock_decision_provider.decide.return_value = DecisionResult(
            provider="test-provider",
            model="test-model",
            answers={
                "best_candidate": ChoiceAnswer(name="best_candidate", choice="track_01"),
                "musical_fit": ScoreAnswer(name="musical_fit", score=3.8),
                "reuse_recommended": PredicateAnswer(name="reuse_recommended", probability=0.50),
            },
        )

        catalog = MusicCatalog(
            directory=self.catalog_dir,
            database_manager=mock_db,
            match_threshold=0.86,
            decision_provider=mock_decision_provider,
        )

        match = catalog.find_match("tense subterranean cello")
        self.assertIsNone(match)

    def test_find_match_returns_none_when_decision_provider_is_none(self) -> None:
        mock_db = MagicMock(spec=DatabaseManager)
        mock_db.find_music_catalog_candidates.return_value = [
            {"id": "track_no_provider", "filename": "no_provider.mp3", "prompt": "gentle piano"}
        ]
        (self.catalog_dir / "no_provider.mp3").write_bytes(b"dummy audio")

        catalog = MusicCatalog(
            directory=self.catalog_dir,
            database_manager=mock_db,
            match_threshold=0.85,
            decision_provider=None,
        )

        self.assertIsNone(catalog.find_match("gentle piano"))

    def test_add_with_mocked_database_manager(self) -> None:
        mock_db = MagicMock(spec=DatabaseManager)
        catalog = MusicCatalog(
            directory=self.catalog_dir,
            database_manager=mock_db,
        )
        source = Path(self.temp_dir) / "test.mp3"
        source.write_bytes(b"test data")

        entry = catalog.add(source, "heroic fanfare", "lyria", "v1")

        mock_db.add_music_catalog_track.assert_called_once()
        args = mock_db.add_music_catalog_track.call_args[0]
        self.assertEqual(args[0], entry["id"])
        self.assertEqual(args[1], entry["filename"])
        self.assertEqual(args[2], "heroic fanfare")
        self.assertEqual(args[3], "lyria")
        self.assertEqual(args[4], "v1")
        self.assertTrue((self.catalog_dir / entry["filename"]).exists())

    def test_find_match_rejected_below_threshold(self) -> None:
        mock_db = MagicMock(spec=DatabaseManager)
        mock_db.find_music_catalog_candidates.return_value = [
            {"id": "battle_id", "filename": "battle.mp3", "prompt": "battle drums"}
        ]
        (self.catalog_dir / "battle.mp3").write_bytes(b"dummy audio")

        mock_decision_provider = MagicMock(spec=DecisionProvider)
        mock_decision_provider.decide.return_value = DecisionResult(
            provider="test-provider",
            model="test-model",
            answers={
                "best_candidate": ChoiceAnswer(name="best_candidate", choice="battle_id"),
                "musical_fit": ScoreAnswer(name="musical_fit", score=2.8),
                "reuse_recommended": PredicateAnswer(name="reuse_recommended", probability=0.95),
            },
        )

        catalog = MusicCatalog(
            directory=self.catalog_dir,
            database_manager=mock_db,
            match_threshold=0.85,
            decision_provider=mock_decision_provider,
        )
        match = catalog.find_match("battle drums")
        self.assertIsNone(match)

    def test_tokens(self) -> None:
        tokens = MusicCatalog._tokens("Epic Orchestral Battle: Part 1!")
        self.assertEqual(tokens, ["epic", "orchestral", "battle", "part", "1"])
