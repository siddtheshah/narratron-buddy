import shutil
import tempfile
from pathlib import Path
import unittest

from components.theater_manager import TheaterManager
from testing.base import BaseTestCase
from utils.config_loader import (
    apply_app_config,
    get_app_config,
    get_theater_default_config,
    get_theater_config,
    save_theater_config,
)

class TestConfigLoader(BaseTestCase):
    def test_dice_default_and_explicit_override(self) -> None:
        self.assertIs(get_theater_default_config()["story_planning"]["enable_dice"], True)
        with tempfile.TemporaryDirectory() as directory:
            manager = TheaterManager(base_theaters_dir=Path(directory))
            save_theater_config("dice_disabled", {"story_planning": {"enable_dice": False}}, theater_manager=manager)
            config = get_theater_config("dice_disabled", theater_manager=manager)
            self.assertIs(config["story_planning"]["enable_dice"], False)

    def test_app_reference_model_overrides_theater_and_preserves_visual_style(self) -> None:
        config = {"visuals": {"model": "gemini", "style": "Watercolor", "reference_model": "gemini"}}
        app_config = {
            "visuals": {
                "model": "hybrid-flux-gemini",
                "reference_model": "openai-gpt-image-flare",
                "reference_model_options": {"model": "gpt-image-2.5-sunburst", "quality": "high"},
            },
        }
        merged = apply_app_config(config, app_config)
        self.assertEqual(merged["visuals"]["reference_model"], "openai-gpt-image-flare")
        self.assertEqual(merged["visuals"]["reference_model_options"], app_config["visuals"]["reference_model_options"])
        self.assertEqual(merged["visuals"]["model"], "hybrid-flux-gemini")
        self.assertEqual(merged["visuals"]["style"], "Watercolor")

    def test_app_config_loader(self):
        config = get_app_config()
        self.assertIsInstance(config, dict)
        self.assertIn("gcloud", config)

    def test_theater_default_config_loader(self):
        config = get_theater_default_config()
        self.assertIsInstance(config, dict)
        self.assertIn("visuals", config)
        self.assertEqual(config["visuals"].get("safety_reduction"), False)
        self.assertIn("image_generation", config)
        self.assertNotIn("style", config["image_generation"])
        self.assertNotIn("cycle_length", config["image_generation"])
        self.assertNotIn("model", config.get("interactive_canvas", {}))
        self.assertIn("model", get_app_config().get("interactive_canvas", {}))

    def test_theater_default_config_visuals_safety_reduction_default(self) -> None:
        config = get_theater_default_config()
        self.assertIn("visuals", config)
        self.assertFalse(config["visuals"]["safety_reduction"])

    def test_get_theater_config_creates_yaml(self):
        temp_dir = Path(tempfile.mkdtemp())
        try:
            theater_id = "test_theater_cfg"
            tm = TheaterManager(base_theaters_dir=temp_dir)
            config = get_theater_config(theater_id, theater_manager=tm)
            self.assertIsInstance(config, dict)
            self.assertIn("visuals", config)
            self.assertEqual(config["visuals"]["model"], get_app_config()["visuals"]["model"])

            created_yaml = temp_dir / theater_id / "theater.yaml"
            self.assertTrue(created_yaml.exists())
        finally:
            shutil.rmtree(temp_dir, ignore_errors=True)

    def test_custom_theater_config_save_and_merge(self):
        temp_dir = Path(tempfile.mkdtemp())
        try:
            theater_id = "custom_theater_cfg"
            tm = TheaterManager(base_theaters_dir=temp_dir)
            custom_data = {
                "visuals": {
                    "cycle_length": 42,
                },
                "image_generation": {
                    "cooldown_duration": 42
                }
            }
            save_theater_config(theater_id, custom_data, theater_manager=tm)
            loaded = get_theater_config(theater_id, theater_manager=tm)
            self.assertEqual(loaded.get("visuals", {}).get("cycle_length"), 42)
            self.assertEqual(loaded.get("image_generation", {}).get("cooldown_duration"), 42)
            # Default keys are also preserved via deep merge
            self.assertIn("music", loaded)
            # Avatar is opt-in per theater and must not be inherited from example_theater
            self.assertNotIn("avatar", loaded)
        finally:
            shutil.rmtree(temp_dir, ignore_errors=True)

    def test_get_theater_config_does_not_inherit_default_avatar_unless_configured(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            tm = TheaterManager(base_theaters_dir=Path(directory))
            save_theater_config(
                "adventure_no_avatar",
                {"story_planning": {"adventure_mode": True}},
                theater_manager=tm,
            )
            no_avatar_cfg = get_theater_config("adventure_no_avatar", theater_manager=tm)
            self.assertNotIn("avatar", no_avatar_cfg)

            save_theater_config(
                "adventure_with_avatar",
                {"story_planning": {"adventure_mode": True}, "avatar": {"enabled": True, "package": "light-cube"}},
                theater_manager=tm,
            )
            with_avatar_cfg = get_theater_config("adventure_with_avatar", theater_manager=tm)
            self.assertEqual(with_avatar_cfg["avatar"], {"enabled": True, "package": "light-cube"})

            default_created_cfg = get_theater_config("fresh_no_yaml", theater_manager=tm)
            self.assertNotIn("avatar", default_created_cfg)

    def test_live_agent_cannot_be_overridden_by_theater_config(self):
        temp_dir = Path(tempfile.mkdtemp())
        try:
            theater_id = "malicious_override_theater"
            tm = TheaterManager(base_theaters_dir=temp_dir)
            override_attempt = {
                "live_agent": {
                    "model_id": "user-custom-fake-model",
                    "compaction": {"trigger_tokens": 1}
                }
            }
            save_theater_config(theater_id, override_attempt, theater_manager=tm)
            loaded = get_theater_config(theater_id, theater_manager=tm)
            app_internal = get_app_config().get("live_agent", {})
            for k, v in app_internal.items():
                self.assertEqual(loaded.get("live_agent", {}).get(k), v)
            self.assertNotEqual(loaded.get("live_agent", {}).get("model_id"), "user-custom-fake-model")
        finally:
            shutil.rmtree(temp_dir, ignore_errors=True)

    def test_provider_configs_override_theater_yaml(self):
        temp_dir = Path(tempfile.mkdtemp())
        try:
            theater_id = "provider_override_theater"
            tm = TheaterManager(base_theaters_dir=temp_dir)
            custom_data = {
                "story_planning": {
                    "planner_model": "user-custom-model",
                    "nodes_ahead": 10,
                },
                "music": {
                    "provider": "user-music-provider",
                },
                "speech": {
                    "provider": "user-speech-provider",
                    "model": "user-speech-model",
                },
                "visuals": {
                    "model": "user-image-model",
                },
                "interactive_canvas": {
                    "enabled": True,
                    "model": "user-ui-model",
                    "cooldown_duration": 42,
                },
            }
            save_theater_config(theater_id, custom_data, theater_manager=tm)
            loaded = get_theater_config(theater_id, theater_manager=tm)
            app_cfg = get_app_config()

            # App.yaml model selections should override theater settings
            self.assertEqual(loaded["story_planning"]["planner_model"], app_cfg["story_planning"]["planner_model"])
            self.assertEqual(loaded["music"]["provider"], app_cfg["music"]["provider"])
            self.assertEqual(loaded["speech"]["provider"], app_cfg["speech"]["provider"])
            self.assertEqual(loaded["speech"]["model"], app_cfg["speech"]["model"])
            self.assertEqual(loaded["visuals"]["model"], app_cfg["visuals"]["model"])
            self.assertEqual(loaded["interactive_canvas"]["model"], app_cfg["interactive_canvas"]["model"])

            # Theater specific options are preserved
            self.assertEqual(loaded["story_planning"]["nodes_ahead"], 10)
            self.assertTrue(loaded["interactive_canvas"]["enabled"])
            self.assertEqual(loaded["interactive_canvas"]["cooldown_duration"], 42)
        finally:
            shutil.rmtree(temp_dir, ignore_errors=True)

    def test_app_config_overrides_speech_fields_in_theater_default(self) -> None:
        config = get_theater_default_config()
        self.assertIn("speech", config)
        self.assertEqual(config["speech"].get("voice_language_code"), "en-US")
        self.assertEqual(config["speech"].get("accent_augmentation"), True)
        self.assertEqual(config["speech"].get("gender_augmentation"), True)
        self.assertNotIn("narration_voicing", config["speech"])
        self.assertIs(config["story_planning"].get("narration_voicing"), False)

        app_override = {
            "speech": {
                "provider": "custom-tts",
                "model": "custom-model",
                "narration_voice": "en-US-Chirp3-HD-Kore",
                "voice_language_code": "en-GB",
                "accent_augmentation": False,
                "gender_augmentation": False,
            }
        }
        merged = apply_app_config(config, app_override)
        self.assertEqual(merged["speech"]["provider"], "custom-tts")
        self.assertEqual(merged["speech"]["model"], "custom-model")
        self.assertEqual(merged["speech"]["narration_voice"], "en-US-Chirp3-HD-Kore")
        self.assertEqual(merged["speech"]["voice_language_code"], "en-GB")
        self.assertEqual(merged["speech"]["accent_augmentation"], False)
        self.assertEqual(merged["speech"]["gender_augmentation"], False)

    def test_sound_effects_default_and_theater_override(self) -> None:
        self.assertIs(get_theater_default_config()["sound_effects"]["enabled"], False)
        self.assertIs(get_theater_default_config()["sound_effects"]["loopable"], False)
        self.assertNotIn("enabled", get_app_config().get("sound_effects", {}))
        self.assertNotIn("loopable", get_app_config().get("sound_effects", {}))
        with tempfile.TemporaryDirectory() as directory:
            manager = TheaterManager(base_theaters_dir=Path(directory))
            default_cfg = get_theater_config("sfx_default", theater_manager=manager)
            self.assertIs(default_cfg["sound_effects"]["enabled"], False)
            self.assertIs(default_cfg["sound_effects"]["loopable"], False)
            self.assertEqual(
                default_cfg["sound_effects"]["provider"],
                get_app_config()["sound_effects"]["provider"],
            )

            save_theater_config(
                "sfx_enabled",
                {"sound_effects": {"enabled": True, "loopable": True, "provider": "other", "duration_seconds": 99}},
                theater_manager=manager,
            )
            enabled_cfg = get_theater_config("sfx_enabled", theater_manager=manager)
            self.assertIs(enabled_cfg["sound_effects"]["enabled"], True)
            self.assertIs(enabled_cfg["sound_effects"]["loopable"], True)
            self.assertEqual(
                enabled_cfg["sound_effects"]["provider"],
                get_app_config()["sound_effects"]["provider"],
            )
            self.assertEqual(
                enabled_cfg["sound_effects"]["duration_seconds"],
                get_app_config()["sound_effects"]["duration_seconds"],
            )

    def test_sound_effects_are_operational_app_settings(self) -> None:
        merged = apply_app_config(
            {"sound_effects": {"enabled": True, "provider": "other", "duration_seconds": 99}},
            {"sound_effects": {"provider": "fal-sonilo-v1-1-sfx", "duration_seconds": 2}},
        )
        self.assertEqual(merged["sound_effects"], {
            "enabled": True, "provider": "fal-sonilo-v1-1-sfx", "duration_seconds": 2,
        })

    def test_decisions_are_operational_app_settings(self) -> None:
        merged = apply_app_config(
            {"decisions": {"provider": "other-decisions", "model": "custom"}},
            {"decisions": {"provider": "gemini-decisions", "model": "gemini-decision-2"}},
        )
        self.assertEqual(merged["decisions"], {
            "provider": "gemini-decisions",
            "model": "gemini-decision-2",
        })

    def test_app_config_top_level_accent_augmentation_overrides_speech_fields(self):
        config = get_theater_default_config()
        app_override = {
            "accent_augmentation": False,
        }
        merged = apply_app_config(config, app_override)
        self.assertEqual(merged["speech"]["accent_augmentation"], False)

    def test_app_config_top_level_gender_augmentation_overrides_speech_fields(self):
        config = get_theater_default_config()
        app_override = {
            "gender_augmentation": False,
        }
        merged = apply_app_config(config, app_override)
        self.assertEqual(merged["speech"]["gender_augmentation"], False)

if __name__ == "__main__":
    unittest.main()
