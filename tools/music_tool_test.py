import time
import os
import shutil
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from components.theater_manager import TheaterManager
from components.canvas.canvas_state_service import CanvasStateService
from providers.decision_provider import (
    ChoiceAnswer,
    DecisionProvider,
    DecisionResult,
    PredicateAnswer,
    ScoreAnswer,
)
from providers.music_provider import (
    MusicGenerationRequest,
    MusicGenerationResult,
    MusicProvider,
    MusicProviderError,
)
from testing.base import BaseTestCase
from services.live_agent import get_playlists_context
from services.music_catalog import MusicCatalog
from tools.music_tool import MusicTools


class FakeMusicCatalogDatabase:
    """In-memory stand-in for the PostgreSQL BM25 candidate query."""
    def __init__(self):
        self.entries = []

    def add_music_catalog_track(self, track_id, artifact_filename, prompt, provider, model, term_frequencies):
        self.entries.append({"id": track_id, "filename": artifact_filename, "prompt": prompt})

    def find_music_catalog_candidates(self, term_frequencies, limit):
        return self.entries[:limit]


class TestMusicTools(BaseTestCase):
    def test_pinned_music_rejects_tool_changes(self) -> None:
        tools = self.music_tools
        tools.play_music("ambient")
        tools.canvas_manager.audio.set_pinned(True)
        assert "pinned" in tools._play_music_internal("combat")
        assert "pinned" in tools.create_music("new track")
        assert "pinned" in tools.pause_music()
        assert tools.canvas_manager.audio.current_music_id == "ambient"

    def test_orator_switch_preserves_pin_and_consumes_shared_pass(self) -> None:
        tools = self.music_tools
        tools.play_music("ambient")
        tools.canvas_manager.audio.set_pinned(True)
        tools.request_orator_bypass({"create_music", "play_music"})
        assert "Successfully" in tools.play_music("combat")
        assert tools.canvas_manager.audio.pinned is True
        assert tools.canvas_manager.audio.current_music_id == "combat"
        assert "pinned" in tools.play_music("ambient")
        assert "pinned" in tools.create_music("another track")
        assert not tools._pending_cycle_calls

    def test_orator_generated_music_plays_while_remaining_pinned(self) -> None:
        tools = self.music_tools
        tools.play_music("ambient")
        tools.canvas_manager.audio.set_pinned(True)
        provider = MagicMock(spec=MusicProvider)
        provider.id = "lyria"
        provider.generate.return_value = MusicGenerationResult(
            audio_bytes=b"music", mime_type="audio/mpeg", provider="lyria", model="test"
        )
        tools.music_provider = provider
        tools.request_orator_bypass({"create_music", "play_music"})
        assert "started in background" in tools.create_music("fresh tune", handle="fresh")
        tools.join_generation(timeout=5.0)
        assert tools.canvas_manager.audio.current_music_id == "fresh"
        assert tools.canvas_manager.audio.pinned is True
        assert "pinned" in tools.play_music("combat")

    def test_orator_switch_bypasses_cooldown_once(self) -> None:
        tools = self.music_tools
        tools.switch_cooldown = 60.0
        tools.play_music("ambient")
        tools.request_orator_bypass({"create_music", "play_music"})
        assert "Successfully" in tools.play_music("combat")
        assert tools.canvas_manager.audio.current_music_id == "combat"
        assert "scheduled" in tools.play_music("ambient")
        tools.cancel_pending_cycle_call("play_music")

    def test_orator_generation_bypasses_cooldown_once(self) -> None:
        tools = self.music_tools
        provider = MagicMock(spec=MusicProvider)
        provider.id = "lyria"
        tools.music_provider = provider
        tools.generation_cooldown = 60.0
        tools.record_tool_call("create_music")
        tools.request_orator_bypass({"create_music", "play_music"})
        assert "started in background" in tools.create_music("orator requested track")
        assert "on cooldown" in tools.create_music("another track")
        tools.join_generation(timeout=5.0)

    def setUp(self):
        super().setUp()
        self.temp_dir = tempfile.mkdtemp()
        self.catalog_dir = Path(self.temp_dir) / "catalog"
        self.theater_manager = TheaterManager(base_theaters_dir=self.temp_dir)
        self.config = {
            "music": {
                "generation_cooldown": 0.0,
                "switch_cooldown": 0.0,
                "provider": "lyria",
                "use_generated_music": True,
            }
        }
        
        self.ambient_dir = os.path.join(self.temp_dir, "test_theater", "playlists", "ambient")
        self.combat_dir = os.path.join(self.temp_dir, "test_theater", "playlists", "combat")
        os.makedirs(self.ambient_dir, exist_ok=True)
        os.makedirs(self.combat_dir, exist_ok=True)

        with open(os.path.join(self.ambient_dir, "description.txt"), "w", encoding="utf-8") as f:
            f.write("Calm ambient soundtrack.")
        with open(os.path.join(self.ambient_dir, "track1.mp3"), "w") as f:
            f.write("dummy audio")
        with open(os.path.join(self.ambient_dir, "track2.mp3"), "w") as f:
            f.write("dummy audio")

        with open(os.path.join(self.combat_dir, "battle.mp3"), "w") as f:
            f.write("dummy audio")

        self.music_tools = self.make_tools(self.config)
        self.music_tools.cooldown_duration = 0.0
        self.music_tools._last_call_times.clear()

    def tearDown(self):
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def make_tools(self, config, music_provider: MusicProvider | None = None):
        canvas_manager = CanvasStateService(self.theater_manager).get("test_theater")
        theater = self.theater_manager.theater("test_theater")
        theater.manager.get_theater_config = MagicMock(return_value=config)
        if music_provider is None:
            music_provider = MagicMock(spec=MusicProvider)
            music_provider.id = "lyria"
        return MusicTools(
            theater,
            canvas_manager=canvas_manager,
            music_catalog=MusicCatalog(
                directory=self.catalog_dir,
                database_manager=FakeMusicCatalogDatabase(),
            ),
            music_provider=music_provider,
        )

    def test_get_playlists_context(self):
        theater = self.theater_manager.theater("test_theater")
        res = get_playlists_context(theater)
        self.assertIn("ambient", res)
        self.assertIn("combat", res)
        self.assertIn("Calm ambient soundtrack.", res)
        self.assertNotIn("track1.mp3", res)

    def test_persisted_music_uses_exact_handles(self) -> None:
        track = Path(self.music_tools.output_dir) / "forest_1234567890.mp3"
        track.write_bytes(b"audio")
        context = get_playlists_context(self.music_tools.theater)
        self.assertIn("track:forest_1234567890", context)
        self.assertNotIn(track.name, context)
        self.assertEqual(self.music_tools._resolve_music_tracks("track:forest_1234567890"),
                         ["/theaters/test_theater/output/music/forest_1234567890.mp3"])
        for invalid in (track.name, "forest", "ambient/../combat", str(Path(self.ambient_dir).resolve())):
            self.assertIsNone(self.music_tools._resolve_music_tracks(invalid))

    def test_play_music_playlist_success(self):
        mock_play_cb = MagicMock()
        self.music_tools.on_play_music = mock_play_cb

        res = self.music_tools.play_music("ambient")
        self.assertIn("Successfully started playing music", res)
        mock_play_cb.assert_called_once_with(
            "ambient",
            ["/theaters/test_theater/playlists/ambient/track1.mp3", "/theaters/test_theater/playlists/ambient/track2.mp3"]
        )

    def test_play_music_not_found(self):
        res = self.music_tools.play_music("unknown")
        self.assertIn("Error: Music or playlist 'unknown' not found.", res)

    def test_missing_playlist_does_not_start_switch_cooldown(self):
        self.music_tools.cooldown_duration = 60.0

        self.assertIn("not found", self.music_tools.play_music("missing"))
        self.assertIn("Successfully started playing", self.music_tools.play_music("ambient"))

    def test_play_music_supports_all_theater_audio_formats(self):
        wav_path = os.path.join(self.ambient_dir, "rain.WAV")
        with open(wav_path, "w", encoding="utf-8") as f:
            f.write("dummy audio")

        self.music_tools.play_music("ambient")

        self.assertIn(
            "/theaters/test_theater/playlists/ambient/rain.WAV",
            self.music_tools.canvas_manager.audio.current_playlist_tracks,
        )

    def test_pause_and_resume_music(self):
        mock_pause_cb = MagicMock()
        mock_resume_cb = MagicMock()
        self.music_tools.on_pause_music = mock_pause_cb
        self.music_tools.on_resume_music = mock_resume_cb

        pause_res = self.music_tools.pause_music()
        self.assertIn("Successfully paused", pause_res)
        mock_pause_cb.assert_called_once()

        resume_res = self.music_tools.resume_music()
        self.assertIn("Successfully resumed", resume_res)
        mock_resume_cb.assert_called_once()

    def test_create_music_and_play_handle(self) -> None:
        generation_started = threading.Event()
        finish_generation = threading.Event()

        def generate(_request: MusicGenerationRequest) -> MusicGenerationResult:
            generation_started.set()
            assert finish_generation.wait(timeout=5.0)
            return MusicGenerationResult(
                audio_bytes=b"fake audio data",
                mime_type="audio/mp3",
                provider="lyria",
                model="lyria-3-pro-preview",
            )

        mock_provider = MagicMock(spec=MusicProvider)
        mock_provider.id = "lyria"
        mock_provider.generate.side_effect = generate
        self.music_tools.music_provider = mock_provider
        self.music_tools.cooldown_duration = 0.0

        res = self.music_tools.create_music("epic adventure theme", handle="hero_theme")
        try:
            self.assertIn("Music generation started in background with handle 'hero_theme'", res)
            assert generation_started.wait(timeout=5.0)
            assert self.music_tools.canvas_manager.tool_response.activity_payload()["music_generating"] is True
        finally:
            finish_generation.set()
            self.music_tools.join_generation(timeout=5.0)
        assert self.music_tools.canvas_manager.tool_response.activity_payload()["music_generating"] is False

        # Check saved file in output/music
        output_dir = self.music_tools.output_dir
        self.assertTrue(os.path.exists(output_dir))
        files = os.listdir(output_dir)
        self.assertTrue(any("hero_theme" in f for f in files))

        # Check playing by handle
        play_res = self.music_tools.play_music("hero_theme")
        self.assertIn("Successfully started playing music 'hero_theme'", play_res)

        catalog_files = [name for name in os.listdir(self.catalog_dir) if name.endswith(".mp3")]
        self.assertEqual(len(catalog_files), 1)

    def test_music_generation_activity_clears_on_failure(self) -> None:
        tools = self.music_tools
        activity = MagicMock(wraps=tools.canvas_manager.tool_response.set_activity)
        tools.canvas_manager.tool_response.set_activity = activity
        provider = MagicMock(spec=MusicProvider)
        provider.id = "lyria"
        provider.generate.return_value = MusicGenerationResult(
            audio_bytes=b"", mime_type="audio/mpeg", provider="lyria", model="test"
        )
        tools.music_provider = provider

        for error in (None, MusicProviderError("provider failed"), RuntimeError("generation failed")):
            with self.subTest(error=error):
                activity.reset_mock()
                provider.generate.side_effect = error
                assert "started in background" in tools.create_music("epic theme")
                tools.join_generation(timeout=5.0)
                assert tools.canvas_manager.tool_response.activity_payload()["music_generating"] is False
                assert [call.kwargs["active"] for call in activity.call_args_list] == [True, False]

    @patch("shutil.copy2", side_effect=PermissionError("Mounted storage rejects metadata writes"))
    def test_create_music_reuses_private_catalog_without_provider_call(self, copy_metadata: MagicMock) -> None:
        decision_provider = MagicMock(spec=DecisionProvider)
        self.music_tools.music_catalog = MusicCatalog(
            directory=self.catalog_dir,
            database_manager=FakeMusicCatalogDatabase(),
            decision_provider=decision_provider,
        )
        catalog_source = Path(self.temp_dir) / "seed.mp3"
        catalog_source.write_bytes(b"catalog audio")
        entry = self.music_tools.music_catalog.add(catalog_source, "calm forest ambience", "lyria", "test")
        decision_provider.decide.return_value = DecisionResult(
            provider="test-provider",
            model="test-model",
            answers={
                "best_candidate": ChoiceAnswer(name="best_candidate", choice=entry["id"]),
                "musical_fit": ScoreAnswer(name="musical_fit", score=3.88),
                "reuse_recommended": PredicateAnswer(name="reuse_recommended", probability=0.95),
            },
        )
        provider = MagicMock(spec=MusicProvider)
        provider.id = "lyria"
        self.music_tools.music_provider = provider

        with self.assertLogs("tools.music_tool", level="INFO") as logs:
            result = self.music_tools.create_music("calm forest ambience", handle="forest")
        copy_metadata.assert_not_called()
        self.assertIn("Catalog lookup outcome=hit elapsed_ms=", " ".join(logs.output))

        self.assertIn("Reused a matching private catalog track", result)
        decision_provider.decide.assert_called_once()
        provider.generate.assert_not_called()
        created = list(Path(self.music_tools.output_dir).glob("forest_*.mp3"))
        self.assertEqual(len(created), 1)
        self.assertEqual(created[0].read_bytes(), b"catalog audio")

    def test_play_music_cooldown(self):
        self.music_tools.cooldown_duration = 5.0
        res1 = self.music_tools.play_music("ambient")
        self.assertIn("Successfully started playing", res1)

        # Call within cooldown is scheduled
        res2 = self.music_tools.play_music("combat")
        self.assertIn("Tool 'play_music' scheduled for next cycle when cooldown expires.", res2)

        # Subsequent call updates parameters
        res3 = self.music_tools.play_music("ambient")
        self.assertIn("Tool 'play_music' parameters updated for next cycle.", res3)

        pending = self.music_tools.get_pending_cycle_call("play_music")
        self.assertIsNotNone(pending)
        self.assertEqual(pending["args"], ("ambient",))

    def test_play_music_cycle_cooldown_executes(self):
        self.music_tools.cooldown_duration = 0.1
        self.music_tools.play_music("ambient")

        mock_play_cb = MagicMock()
        self.music_tools.on_play_music = mock_play_cb

        res = self.music_tools.play_music("combat")
        self.assertIn("Tool 'play_music' scheduled for next cycle", res)
        mock_play_cb.assert_not_called()

        time.sleep(0.25)
        mock_play_cb.assert_called_once()
        self.assertEqual(mock_play_cb.call_args[0][0], "combat")

    def test_use_generated_music_config_disabled(self):
        config = {
            "music": {
                "use_generated_music": False,
                "generation_cooldown": 25.0,
            }
        }
        tools = self.make_tools(config)
        self.assertFalse(tools.use_generated_music)
        self.assertEqual(tools.generation_cooldown, 25.0)

        res = tools.create_music("test prompt")
        self.assertIn("Error: Music generation is disabled", res)

    def test_create_music_cooldown(self):
        mock_provider = MagicMock(spec=MusicProvider)
        mock_provider.id = "lyria"
        self.music_tools.music_provider = mock_provider
        self.music_tools.cooldown_duration = 5.0

        res1 = self.music_tools.create_music("epic theme 1")
        self.assertIn("Music generation started in background", res1)

        res2 = self.music_tools.create_music("epic theme 2")
        self.assertIn("create_music is on cooldown", res2)

        self.music_tools.join_generation(timeout=5.0)

    def test_switch_cooldown_config(self):
        config = {
            "music": {
                "use_generated_music": True,
                "generation_cooldown": 30.0,
                "switch_cooldown": 12.0,
            }
        }
        tools = self.make_tools(config)
        self.assertEqual(tools.generation_cooldown, 30.0)
        self.assertEqual(tools.switch_cooldown, 12.0)

    def test_style_default_loaded_from_config(self):
        config = {"music": {"style": "  orchestral epic  "}}
        tools = self.make_tools(config)
        self.assertEqual(tools.style_default, "orchestral epic")

    def test_style_default_appended_when_absent(self):
        config = {"music": {"style": "orchestral epic"}}
        tools = self.make_tools(config)
        result = tools._apply_default_style("a triumphant fanfare")
        self.assertEqual(result, "a triumphant fanfare\n\nStyle: orchestral epic")

    def test_style_default_not_appended_when_style_present(self):
        config = {"music": {"style": "orchestral epic"}}
        tools = self.make_tools(config)
        prompt = "a triumphant fanfare. Style: jazz"
        result = tools._apply_default_style(prompt)
        self.assertEqual(result, prompt)

    def test_style_default_empty_no_change(self):
        config = {"music": {}}
        tools = self.make_tools(config)
        prompt = "a triumphant fanfare"
        result = tools._apply_default_style(prompt)
        self.assertEqual(result, prompt)

    def test_create_music_sanitizes_traversal_handle_on_catalog_reuse(self) -> None:
        temp_root = Path(self.temp_dir)
        catalog_track = temp_root / "catalog.mp3"
        catalog_track.write_bytes(b"ID3catalog")
        self.music_tools.music_catalog.find_match = MagicMock(
            return_value={
                "id": 1,
                "filename": "forest.mp3",
                "path": str(catalog_track),
                "score": 0.99,
            }
        )
        result = self.music_tools.create_music("calm forest ambience", handle="../../evil")
        self.assertIn("Reused a matching private catalog track", result)
        output_files = list(Path(self.music_tools.output_dir).glob("*.mp3"))
        self.assertEqual(len(output_files), 1)
        self.assertTrue(output_files[0].name.startswith("evil_"))
        self.assertFalse(list(temp_root.glob("evil_*.mp3")))

    def test_init_requires_explicit_music_provider(self) -> None:
        theater = self.theater_manager.theater("test_theater")
        canvas_manager = CanvasStateService(self.theater_manager).get("test_theater")
        catalog = MusicCatalog(
            directory=self.catalog_dir,
            database_manager=FakeMusicCatalogDatabase(),
        )
        with self.assertRaises(TypeError):
            MusicTools(theater, canvas_manager=canvas_manager, music_catalog=catalog)  # type: ignore[call-arg]
        with self.assertRaises(ValueError):
            MusicTools(theater, canvas_manager=canvas_manager, music_catalog=catalog, music_provider=None)  # type: ignore[arg-type]

if __name__ == "__main__":
    unittest.main()
