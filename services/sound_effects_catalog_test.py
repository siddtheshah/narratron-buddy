"""Tests for SoundEffectsCatalog service."""

from __future__ import annotations

import shutil
import tempfile
import unittest
from collections.abc import Mapping, Sequence
from pathlib import Path
from unittest.mock import MagicMock, patch

from absl import flags
from absl.testing import flagsaver

from providers.decision_provider import (
    ChoiceAnswer,
    DecisionProvider,
    DecisionRequest,
    DecisionResult,
    PredicateAnswer,
    ScoreAnswer,
)
from providers.text_response_provider import (
    TextResponseProvider,
    TextResponseProviderError,
    TextResponseResult,
)
from services.sound_effects_catalog import (
    PROJECT_ROOT,
    SoundEffectsCatalog,
    SoundEffectsCatalogAppConfig,
    SoundEffectsCatalogCandidate,
    SoundEffectsCatalogEntry,
    ensure_sound_effects_catalog_root,
    get_sound_effects_catalog_root,
)
from storage.database import DatabaseManager


class TestSoundEffectsCatalogRootSelection(unittest.TestCase):
    def test_cloud_root_defaults_to_mnt_storage_sound_effects_catalog(self) -> None:
        orig_local = flags.FLAGS["testing_use_local"].value
        try:
            flags.FLAGS["testing_use_local"].value = False
            self.assertEqual(
                get_sound_effects_catalog_root(),
                Path("/mnt/storage/sound_effects_catalog"),
            )
        finally:
            flags.FLAGS["testing_use_local"].value = orig_local

    @flagsaver.flagsaver(testing_use_local=True)
    def test_local_root_uses_workspace_sound_effects_catalog_directory(self) -> None:
        self.assertEqual(
            get_sound_effects_catalog_root().resolve(),
            (PROJECT_ROOT / "sound_effects_catalog").resolve(),
        )

    def test_ensure_root_creates_directory(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "sfx_root"
            with patch(
                "services.sound_effects_catalog.get_sound_effects_catalog_root",
                return_value=target,
            ):
                created = ensure_sound_effects_catalog_root()
            self.assertEqual(created, target.resolve())
            self.assertTrue(target.is_dir())


class FakeSoundEffectsDb:
    def __init__(self) -> None:
        self.clips: list[SoundEffectsCatalogEntry] = []
        self.term_frequencies_by_id: dict[str, dict[str, int]] = {}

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
            {
                "id": clip_id,
                "filename": artifact_filename,
                "prompt": prompt,
                "provider": provider,
                "model": model,
            }
        )
        self.term_frequencies_by_id[clip_id] = dict(term_frequencies)

    def find_sound_effects_catalog_candidates(
        self,
        term_frequencies: Mapping[str, int],
        limit: int = 5,
    ) -> Sequence[SoundEffectsCatalogCandidate]:
        query_terms = set(term_frequencies.keys())
        scored: list[tuple[int, SoundEffectsCatalogEntry]] = []
        for clip in self.clips:
            clip_terms = self.term_frequencies_by_id.get(clip["id"], {})
            overlap = sum(
                min(freq, term_frequencies.get(term, 0))
                for term, freq in clip_terms.items()
                if term in query_terms
            )
            if overlap > 0:
                scored.append((overlap, clip))
        scored.sort(key=lambda item: item[0], reverse=True)
        return [
            {
                "id": clip["id"],
                "filename": clip["filename"],
                "prompt": clip["prompt"],
                "bm25_score": float(score),
            }
            for score, clip in scored[:limit]
        ]


class TestSoundEffectsCatalog(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.mkdtemp()
        self.catalog_dir = Path(self.temp_dir) / "catalog"
        self.catalog_dir.mkdir(parents=True, exist_ok=True)
        self.db = FakeSoundEffectsDb()

    def tearDown(self) -> None:
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def test_init_with_valid_arguments(self) -> None:
        catalog = SoundEffectsCatalog(
            directory=self.catalog_dir,
            database_manager=self.db,
            match_threshold=0.8,
            candidate_count=3,
        )
        self.assertEqual(catalog.directory, self.catalog_dir)
        self.assertTrue(self.catalog_dir.exists())
        self.assertIs(catalog.database_manager, self.db)
        self.assertEqual(catalog.match_threshold, 0.8)
        self.assertEqual(catalog.candidate_count, 3)

    def test_init_validates_threshold_and_candidate_count(self) -> None:
        for bad_threshold in (-0.1, 1.1, float("nan"), float("inf")):
            with self.assertRaises(ValueError):
                SoundEffectsCatalog(
                    directory=self.catalog_dir,
                    database_manager=self.db,
                    match_threshold=bad_threshold,
                )
        with self.assertRaises(ValueError):
            SoundEffectsCatalog(
                directory=self.catalog_dir,
                database_manager=self.db,
                candidate_count=0,
            )

    def test_init_with_decision_provider(self) -> None:
        mock_decision_provider = MagicMock(spec=DecisionProvider)
        catalog = SoundEffectsCatalog(
            directory=self.catalog_dir,
            database_manager=self.db,
            decision_provider=mock_decision_provider,
        )
        self.assertIs(catalog.decision_provider, mock_decision_provider)

    def test_init_defaults_directory_to_sound_effects_catalog_root(self) -> None:
        with patch(
            "services.sound_effects_catalog.get_sound_effects_catalog_root",
            return_value=self.catalog_dir,
        ) as get_root:
            catalog = SoundEffectsCatalog(database_manager=self.db)
        self.assertEqual(catalog.directory, self.catalog_dir)
        get_root.assert_called_once_with()

    def test_init_requires_database_manager(self) -> None:
        with self.assertRaises(TypeError):
            SoundEffectsCatalog()  # type: ignore[call-arg]

    def test_from_config_reads_sound_effects_section(self) -> None:
        config: SoundEffectsCatalogAppConfig = {
            "sound_effects": {
                "catalog_match_threshold": 0.75,
                "catalog_candidate_count": 8,
                "catalog_reranker_provider": "gemini-2-5",
                "catalog_reranker_model": "gemini-2.5-flash-lite",
            }
        }
        mock_db = MagicMock(spec=DatabaseManager)
        provider = MagicMock(spec=TextResponseProvider)

        with patch(
            "services.sound_effects_catalog.get_text_response_provider",
            return_value=provider,
        ) as factory:
            catalog = SoundEffectsCatalog.from_config(
                config=config,
                database_manager=mock_db,
                directory=self.catalog_dir,
            )

        factory.assert_called_once_with("gemini-2-5", {"model": "gemini-2.5-flash-lite"})
        self.assertEqual(catalog.directory, self.catalog_dir)
        self.assertEqual(catalog.match_threshold, 0.75)
        self.assertEqual(catalog.candidate_count, 8)
        self.assertIs(catalog.database_manager, mock_db)
        self.assertIs(catalog.reranker_provider, provider)

    def test_from_config_defaults_directory_and_handles_provider_error(self) -> None:
        mock_db = MagicMock(spec=DatabaseManager)
        with (
            patch(
                "services.sound_effects_catalog.get_sound_effects_catalog_root",
                return_value=self.catalog_dir,
            ) as get_root,
            patch(
                "services.sound_effects_catalog.get_text_response_provider",
                side_effect=TextResponseProviderError("missing api key"),
            ),
        ):
            catalog = SoundEffectsCatalog.from_config(
                config={},
                database_manager=mock_db,
            )
        self.assertEqual(catalog.directory, self.catalog_dir)
        self.assertIsNone(catalog.reranker_provider)
        get_root.assert_called_once_with()

    def test_from_config_passes_decision_provider(self) -> None:
        mock_db = MagicMock(spec=DatabaseManager)
        mock_decision_provider = MagicMock(spec=DecisionProvider)
        with (
            patch(
                "services.sound_effects_catalog.get_text_response_provider",
                return_value=MagicMock(spec=TextResponseProvider),
            ),
            patch("services.sound_effects_catalog.get_configured_decision_provider") as decision_factory,
        ):
            catalog = SoundEffectsCatalog.from_config(
                config={},
                database_manager=mock_db,
                directory=self.catalog_dir,
                decision_provider=mock_decision_provider,
            )
        decision_factory.assert_not_called()
        self.assertIs(catalog.decision_provider, mock_decision_provider)

    def test_from_config_resolves_central_decision_provider(self) -> None:
        mock_db = MagicMock(spec=DatabaseManager)
        mock_decision_provider = MagicMock(spec=DecisionProvider)
        config: SoundEffectsCatalogAppConfig = {
            "decisions": {"provider": "gemini-decisions", "model": "gemini-decision-2"},
        }
        with (
            patch(
                "services.sound_effects_catalog.get_text_response_provider",
                return_value=MagicMock(spec=TextResponseProvider),
            ),
            patch(
                "services.sound_effects_catalog.get_configured_decision_provider",
                return_value=mock_decision_provider,
            ) as decision_factory,
        ):
            catalog = SoundEffectsCatalog.from_config(
                config=config,
                database_manager=mock_db,
                directory=self.catalog_dir,
            )
        decision_factory.assert_called_once_with(config)
        self.assertIs(catalog.decision_provider, mock_decision_provider)

    @patch("shutil.copy2", side_effect=PermissionError("Mounted storage rejects metadata writes"))
    def test_add_copies_file_and_indexes_terms(self, copy_metadata: MagicMock) -> None:
        catalog = SoundEffectsCatalog(
            directory=self.catalog_dir,
            database_manager=self.db,
        )
        source = Path(self.temp_dir) / "thunder.wav"
        source.write_bytes(b"RIFF-test-wav")

        entry = catalog.add(source, "Loud thunder crack!", "fal-sfx", "v1")

        copy_metadata.assert_not_called()
        self.assertTrue(entry["filename"].endswith(".wav"))
        stored_file = self.catalog_dir / entry["filename"]
        self.assertTrue(stored_file.is_file())
        self.assertEqual(stored_file.read_bytes(), b"RIFF-test-wav")
        self.assertEqual(len(self.db.clips), 1)
        self.assertEqual(
            self.db.term_frequencies_by_id[entry["id"]],
            {"loud": 1, "thunder": 1, "crack": 1},
        )

    def test_add_defaults_missing_extension_to_mp3(self) -> None:
        catalog = SoundEffectsCatalog(
            directory=self.catalog_dir,
            database_manager=self.db,
        )
        source = Path(self.temp_dir) / "whoosh_clip"
        source.write_bytes(b"audio-bytes")

        entry = catalog.add(source, "sharp wind whoosh", "fal-sfx", "v1")
        self.assertTrue(entry["filename"].endswith(".mp3"))
        self.assertTrue((self.catalog_dir / entry["filename"]).is_file())

    def test_add_rejects_invalid_inputs(self) -> None:
        catalog = SoundEffectsCatalog(
            directory=self.catalog_dir,
            database_manager=self.db,
        )
        source = Path(self.temp_dir) / "door.wav"
        source.write_bytes(b"audio")

        with self.assertRaises(ValueError):
            catalog.add(source, "   ", "fal-sfx", "v1")
        with self.assertRaises(ValueError):
            catalog.add(source, "creaking door", "", "v1")
        with self.assertRaises(ValueError):
            catalog.add(source, "creaking door", "fal-sfx", "  ")
        with self.assertRaises(FileNotFoundError):
            catalog.add(Path(self.temp_dir) / "missing.wav", "creaking door", "fal-sfx", "v1")

    def test_find_match_returns_stored_clip_after_add(self) -> None:
        source = Path(self.temp_dir) / "door.wav"
        source.write_bytes(b"creak-bytes")

        catalog = SoundEffectsCatalog(
            directory=self.catalog_dir,
            database_manager=self.db,
            match_threshold=0.8,
            reranker=lambda prompt, candidates: (candidates[0]["id"], 0.94),
        )
        entry = catalog.add(source, "heavy wooden door creaking open", "fal-sfx", "v1")

        match = catalog.find_match("wooden door creaking")
        self.assertIsNotNone(match)
        assert match is not None
        self.assertEqual(match["id"], entry["id"])
        self.assertEqual(match["score"], 0.94)
        self.assertEqual(match["path"], self.catalog_dir / entry["filename"])
        self.assertEqual(match["bm25_score"], 3.0)

    def test_find_match_skips_missing_files_on_disk(self) -> None:
        mock_db = MagicMock(spec=DatabaseManager)
        mock_db.find_sound_effects_catalog_candidates.return_value = [
            {"id": "ghost_clip", "filename": "missing.wav", "prompt": "glass shatter"}
        ]
        reranker = MagicMock()
        catalog = SoundEffectsCatalog(
            directory=self.catalog_dir,
            database_manager=mock_db,
            reranker=reranker,
        )

        self.assertIsNone(catalog.find_match("glass shatter"))
        reranker.assert_not_called()

    def test_find_match_misses_on_empty_or_unsearchable_prompt(self) -> None:
        mock_db = MagicMock(spec=DatabaseManager)
        catalog = SoundEffectsCatalog(
            directory=self.catalog_dir,
            database_manager=mock_db,
        )

        self.assertIsNone(catalog.find_match("   !!!   "))
        mock_db.find_sound_effects_catalog_candidates.assert_not_called()

    def test_find_match_misses_when_no_reranker_is_configured(self) -> None:
        source = Path(self.temp_dir) / "bell.wav"
        source.write_bytes(b"bell")
        catalog = SoundEffectsCatalog(
            directory=self.catalog_dir,
            database_manager=self.db,
        )
        catalog.add(source, "brass ship bell ringing", "fal-sfx", "v1")

        self.assertIsNone(catalog.find_match("brass ship bell"))

    def test_find_match_rejects_unknown_candidate_id_from_reranker(self) -> None:
        source = Path(self.temp_dir) / "bell.wav"
        source.write_bytes(b"bell")
        catalog = SoundEffectsCatalog(
            directory=self.catalog_dir,
            database_manager=self.db,
            reranker=lambda prompt, candidates: ("nonexistent_id", 0.99),
        )
        catalog.add(source, "brass ship bell ringing", "fal-sfx", "v1")

        self.assertIsNone(catalog.find_match("brass ship bell"))

    def test_find_match_with_decision_provider_succeeds(self) -> None:
        mock_db = MagicMock(spec=DatabaseManager)
        mock_db.find_sound_effects_catalog_candidates.return_value = [
            {
                "id": "sfx_01",
                "filename": "sfx_01.wav",
                "prompt": "sharp metallic sword unsheathing",
                "bm25_score": 4.2,
            }
        ]
        (self.catalog_dir / "sfx_01.wav").write_bytes(b"dummy audio")

        mock_decision_provider = MagicMock(spec=DecisionProvider)
        mock_decision_provider.decide.return_value = DecisionResult(
            provider="test-provider",
            model="test-model",
            answers={
                "best_candidate": ChoiceAnswer(name="best_candidate", choice="sfx_01"),
                "sound_effect_fit": ScoreAnswer(name="sound_effect_fit", score=3.6),
                "reuse_recommended": PredicateAnswer(name="reuse_recommended", probability=0.95),
            },
        )

        catalog = SoundEffectsCatalog(
            directory=self.catalog_dir,
            database_manager=mock_db,
            match_threshold=0.86,
            decision_provider=mock_decision_provider,
        )

        match = catalog.find_match("sharp metallic sword unsheathing")
        self.assertIsNotNone(match)
        assert match is not None
        self.assertEqual(match["id"], "sfx_01")
        self.assertEqual(match["score"], 0.9)
        self.assertEqual(match["path"], self.catalog_dir / "sfx_01.wav")
        self.assertEqual(match["bm25_score"], 4.2)

        mock_decision_provider.decide.assert_called_once()
        request: DecisionRequest = mock_decision_provider.decide.call_args[0][0]
        self.assertIn("Requested Sound Effect Prompt: sharp metallic sword unsheathing", request.input_text)
        self.assertIn("sfx_01: sharp metallic sword unsheathing", request.input_text)
        self.assertEqual(len(request.questions), 3)
        self.assertEqual(request.questions[0].name, "best_candidate")
        self.assertEqual(request.questions[1].name, "sound_effect_fit")
        self.assertEqual(request.questions[2].name, "reuse_recommended")

    def test_find_match_with_decision_provider_rejects_none_choice(self) -> None:
        mock_db = MagicMock(spec=DatabaseManager)
        mock_db.find_sound_effects_catalog_candidates.return_value = [
            {"id": "sfx_01", "filename": "sfx_01.wav", "prompt": "thunderclap"}
        ]
        (self.catalog_dir / "sfx_01.wav").write_bytes(b"dummy audio")

        mock_decision_provider = MagicMock(spec=DecisionProvider)
        mock_decision_provider.decide.return_value = DecisionResult(
            provider="test-provider",
            model="test-model",
            answers={
                "best_candidate": ChoiceAnswer(name="best_candidate", choice="none"),
                "sound_effect_fit": ScoreAnswer(name="sound_effect_fit", score=3.8),
                "reuse_recommended": PredicateAnswer(name="reuse_recommended", probability=0.95),
            },
        )

        catalog = SoundEffectsCatalog(
            directory=self.catalog_dir,
            database_manager=mock_db,
            decision_provider=mock_decision_provider,
        )
        self.assertIsNone(catalog.find_match("thunderclap"))

    def test_find_match_with_decision_provider_rejects_below_threshold_or_low_fit(self) -> None:
        mock_db = MagicMock(spec=DatabaseManager)
        mock_db.find_sound_effects_catalog_candidates.return_value = [
            {"id": "sfx_01", "filename": "sfx_01.wav", "prompt": "thunderclap"}
        ]
        (self.catalog_dir / "sfx_01.wav").write_bytes(b"dummy audio")

        mock_decision_provider = MagicMock(spec=DecisionProvider)
        mock_decision_provider.decide.return_value = DecisionResult(
            provider="test-provider",
            model="test-model",
            answers={
                "best_candidate": ChoiceAnswer(name="best_candidate", choice="sfx_01"),
                "sound_effect_fit": ScoreAnswer(name="sound_effect_fit", score=2.5),
                "reuse_recommended": PredicateAnswer(name="reuse_recommended", probability=0.92),
            },
        )

        # Even with a lower threshold (0.50), fit.score < 3.0 is rejected.
        catalog = SoundEffectsCatalog(
            directory=self.catalog_dir,
            database_manager=mock_db,
            match_threshold=0.50,
            decision_provider=mock_decision_provider,
        )
        self.assertIsNone(catalog.find_match("thunderclap"))

    def test_find_match_with_decision_provider_rejects_when_reuse_not_recommended(self) -> None:
        mock_db = MagicMock(spec=DatabaseManager)
        mock_db.find_sound_effects_catalog_candidates.return_value = [
            {"id": "sfx_01", "filename": "sfx_01.wav", "prompt": "thunderclap"}
        ]
        (self.catalog_dir / "sfx_01.wav").write_bytes(b"dummy audio")

        mock_decision_provider = MagicMock(spec=DecisionProvider)
        mock_decision_provider.decide.return_value = DecisionResult(
            provider="test-provider",
            model="test-model",
            answers={
                "best_candidate": ChoiceAnswer(name="best_candidate", choice="sfx_01"),
                "sound_effect_fit": ScoreAnswer(name="sound_effect_fit", score=3.8),
                "reuse_recommended": PredicateAnswer(name="reuse_recommended", probability=0.50),
            },
        )

        catalog = SoundEffectsCatalog(
            directory=self.catalog_dir,
            database_manager=mock_db,
            match_threshold=0.86,
            decision_provider=mock_decision_provider,
        )
        self.assertIsNone(catalog.find_match("thunderclap"))

    def test_find_match_fallback_to_text_response_reranker_provider(self) -> None:
        mock_db = MagicMock(spec=DatabaseManager)
        mock_db.find_sound_effects_catalog_candidates.return_value = [
            {"id": "sfx_fallback", "filename": "fallback.wav", "prompt": "campfire crackling"}
        ]
        (self.catalog_dir / "fallback.wav").write_bytes(b"dummy audio")

        mock_text_provider = MagicMock(spec=TextResponseProvider)
        mock_text_provider.generate.return_value = TextResponseResult(
            text='```json\n{"id": "sfx_fallback", "score": 0.92}\n```',
            provider="gemini",
            model="gemini-2.5-flash-lite",
        )

        catalog = SoundEffectsCatalog(
            directory=self.catalog_dir,
            database_manager=mock_db,
            match_threshold=0.85,
            reranker_provider=mock_text_provider,
            decision_provider=None,
        )

        match = catalog.find_match("campfire crackling")
        self.assertIsNotNone(match)
        assert match is not None
        self.assertEqual(match["id"], "sfx_fallback")
        self.assertEqual(match["score"], 0.92)
        mock_text_provider.generate.assert_called_once()

    def test_find_match_handles_malformed_or_failed_text_reranker(self) -> None:
        mock_db = MagicMock(spec=DatabaseManager)
        mock_db.find_sound_effects_catalog_candidates.return_value = [
            {"id": "sfx_01", "filename": "sfx_01.wav", "prompt": "campfire crackling"}
        ]
        (self.catalog_dir / "sfx_01.wav").write_bytes(b"dummy audio")

        mock_text_provider = MagicMock(spec=TextResponseProvider)
        mock_text_provider.generate.return_value = TextResponseResult(
            text="not valid json",
            provider="gemini",
            model="gemini-2.5-flash-lite",
        )

        catalog = SoundEffectsCatalog(
            directory=self.catalog_dir,
            database_manager=mock_db,
            reranker_provider=mock_text_provider,
        )
        self.assertIsNone(catalog.find_match("campfire crackling"))

        mock_text_provider.generate.side_effect = TextResponseProviderError("provider down")
        self.assertIsNone(catalog.find_match("campfire crackling"))

    def test_find_match_rejected_below_threshold(self) -> None:
        mock_db = MagicMock(spec=DatabaseManager)
        mock_db.find_sound_effects_catalog_candidates.return_value = [
            {"id": "rain_id", "filename": "rain.wav", "prompt": "gentle rain on window"}
        ]
        (self.catalog_dir / "rain.wav").write_bytes(b"dummy audio")

        catalog = SoundEffectsCatalog(
            directory=self.catalog_dir,
            database_manager=mock_db,
            match_threshold=0.85,
            reranker=lambda prompt, candidates: ("rain_id", 0.70),
        )
        self.assertIsNone(catalog.find_match("gentle rain on window"))

    def test_find_match_returns_none_when_database_lookup_fails(self) -> None:
        mock_db = MagicMock(spec=DatabaseManager)
        mock_db.find_sound_effects_catalog_candidates.side_effect = RuntimeError("db unavailable")
        catalog = SoundEffectsCatalog(
            directory=self.catalog_dir,
            database_manager=mock_db,
        )
        self.assertIsNone(catalog.find_match("glass shatter"))

    def test_tokens(self) -> None:
        tokens = SoundEffectsCatalog._tokens("Heavy Metal Door Slam: Take 2!")
        self.assertEqual(tokens, ["heavy", "metal", "door", "slam", "take", "2"])


if __name__ == "__main__":
    unittest.main()
