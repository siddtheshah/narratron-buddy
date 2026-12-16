"""Tests for session-scoped Narratron agent construction."""

import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Optional
from unittest.mock import ANY, MagicMock, patch

import object_registry
from components.theater_manager import Theater, TheaterManager
from providers.decision_provider import DecisionProvider
from providers.image_provider import ImageProvider
from components.canvas.canvas_state_manager import CanvasStateManager
from services.music_catalog import MusicCatalog
from services.sound_effects_catalog import SoundEffectsCatalog
from services.live_agent import (
    AGENT_INSTRUCTION_TEMPLATE,
    AUDIENCE_SUGGESTIONS_TEMPLATE,
    DeveloperLiveGemini,
    create_agent,
    create_tool_bundle_for_session,
)
from testing.game_fixtures import exchange_definition


def make_test_theater(theater_id: str, config: dict, tmp_path: Optional[Path] = None) -> MagicMock:
    theater = MagicMock(spec=Theater)
    theater.theater_id = theater_id
    theater.config.return_value = config
    base_dir = tmp_path or object_registry.theater_manager.base_dir / theater_id
    theater.directory.return_value = base_dir / "theater"
    theater.output_dir.return_value = base_dir / "output"
    theater.animations_dir.return_value = base_dir / "theater" / "animations"
    theater.references_dir.return_value = base_dir / "references"
    theater.image_artifacts_dir.return_value = base_dir / "images"
    theater.music_artifacts_dir.return_value = base_dir / "music"
    theater.playlists_dir.return_value = base_dir / "playlists"
    theater.artifacts_dir.return_value = base_dir / "artifacts"
    theater.characters_dir.return_value = base_dir / "references" / "characters"
    theater.updated_characters_dir.return_value = base_dir / "artifacts" / "updated_references" / "characters"
    theater.scenes_dir.return_value = base_dir / "references" / "scenes"
    theater.updated_scenes_dir.return_value = base_dir / "artifacts" / "updated_references" / "scenes"
    theater.references.return_value = []
    theater.playlists.return_value = {}
    theater.read_planning_schema.return_value = {"Current Scene": {"owner": "recorder", "initial": "Observatory"}}
    theater.lore_documents.return_value = []
    return theater


class TestCreateAgent(unittest.TestCase):
    @patch("services.live_agent.StoryTool")
    @patch("services.live_agent.get_text_response_provider")
    @patch("services.live_agent.get_sound_effects_provider")
    def test_sound_effects_only_registered_outside_adventures(
        self, sound_provider: MagicMock,
        text_provider: MagicMock, story_tool: MagicMock,
    ) -> None:
        for enabled, adventure in ((True, False), (True, True), (False, False)):
            sound_provider.reset_mock()
            with TemporaryDirectory() as directory:
                config = {
                    "sound_effects": {"enabled": enabled, "provider": "fal-sonilo-v1-1-sfx", "duration_seconds": 2},
                    "story_planning": {"adventure_mode": adventure},
                    "visuals": {"model": "hybrid-flux-gemini"},
                    "music": {"provider": "lyria"},
                }
                theater = make_test_theater("effects", config, Path(directory))
                bundle = create_tool_bundle_for_session(
                    theater, music_catalog=self.music_catalog, sound_effects_catalog=self.sound_effects_catalog, decision_provider=self.decision_provider, canvas_manager=CanvasStateManager(theater),
                )
                names = {tool.name for tool in bundle.tools}
                assert ("sound_effect_tool" in names) is (enabled and not adventure)
                assert ("stop_sound_effects" in names) is (enabled and not adventure)
                assert sound_provider.call_count == int(enabled and not adventure)
                if enabled and not adventure:
                    sfx_tool = next(tool for tool in bundle.tools if tool.name == "sound_effect_tool")
                    assert sfx_tool.func.__self__.sound_effects_catalog is self.sound_effects_catalog
                    assert sfx_tool.func.__self__.decision_provider is self.decision_provider
                    assert sfx_tool.func.__self__.loopable is False

    def test_sound_effects_loopable_instruction_reflects_config(self) -> None:
        for loopable in (False, True):
            with self.subTest(loopable=loopable), TemporaryDirectory() as directory:
                config = {
                    "sound_effects": {"enabled": True, "loopable": loopable},
                    "visuals": {"model": "hybrid-flux-gemini"},
                    "music": {"provider": "lyria"},
                }
                theater = make_test_theater("effects_loop", config, Path(directory))
                bundle = MagicMock()
                bundle.tools = []
                bundle.reference_tools = None
                with patch("services.live_agent.Agent") as agent:
                    create_agent(theater, bundle)
                instruction = agent.call_args.kwargs["instruction"]
                if loopable:
                    self.assertIn("the tool decides whether it loops", instruction)
                else:
                    self.assertIn("Sound effects play once and do not loop", instruction)

    @patch("services.live_agent.get_text_response_provider")
    @patch("services.live_agent.StoryTool")
    def test_game_tools_require_opt_in_valid_package_and_non_adventure_mode(
        self, mock_story_tool: MagicMock, mock_text_provider: MagicMock,
    ) -> None:
        from components.canvas_state import CanvasStateManager

        game_names = {"view_game_instructions", "view_game_state", "get_available_actions", "take_game_action"}
        for enabled, package, adventure in (
            (True, "valid", False), (False, "valid", False),
            (True, "absent", False), (True, "invalid", False), (True, "valid", True),
        ):
            with self.subTest(enabled=enabled, package=package, adventure=adventure), TemporaryDirectory() as directory:
                config = {
                    "game_tool": {"enabled": enabled},
                    "story_planning": {"adventure_mode": adventure},
                    "visuals": {"model": "hybrid-flux-gemini"},
                    "music": {"provider": "lyria"},
                }
                theater = make_test_theater("game_tools", config, Path(directory))
                if package != "absent":
                    game_dir = theater.directory() / "game"
                    game_dir.mkdir(parents=True)
                    content = exchange_definition().model_dump_json() if package == "valid" else "invalid game"
                    (game_dir / "game.yaml").write_text(content, encoding="utf-8")
                canvas = CanvasStateManager(theater)
                bundle = create_tool_bundle_for_session(theater, music_catalog=self.music_catalog, sound_effects_catalog=self.sound_effects_catalog, decision_provider=self.decision_provider, canvas_manager=canvas)
                names = {tool.name for tool in bundle.tools}
                expected = enabled and package == "valid" and not adventure
                self.assertEqual(names & game_names, game_names if expected else set())
                with patch("services.live_agent.Agent") as agent:
                    create_agent(theater, bundle)
                instruction = agent.call_args.kwargs["instruction"]
                self.assertEqual("## Game Play" in instruction, expected)

    def setUp(self) -> None:
        self.music_catalog = MagicMock(spec=MusicCatalog)
        self.sound_effects_catalog = MagicMock(spec=SoundEffectsCatalog)
        self.decision_provider = MagicMock(spec=DecisionProvider)
        for target in (
            "services.live_agent.FalQwenLayeredProvider",
            "services.live_agent.get_video_provider",
            "services.live_agent.get_music_provider",
        ):
            provider_patch = patch(target)
            provider_patch.start()
            self.addCleanup(provider_patch.stop)

    @patch("services.live_agent.Agent")
    @patch("services.live_agent.get_app_config")
    def test_create_agent_uses_injected_provider(
        self, mock_config: MagicMock, mock_agent: MagicMock,
    ) -> None:
        from providers import LiveAgentProvider

        mock_config.return_value = {"live_agent": {"provider": "alternate", "model_id": "custom"}}
        provider = MagicMock(spec=LiveAgentProvider)
        provider.id = "alternate"
        bundle = MagicMock()
        bundle.tools = []
        create_agent(make_test_theater("alternate", {}), bundle, provider=provider)
        mock_agent.assert_called_once()
        self.assertIs(mock_agent.call_args.kwargs["model"], provider.create_model.return_value)
        settings = provider.create_model.call_args.args[0]
        self.assertEqual(settings.provider, "alternate")
        self.assertEqual(settings.model_id, "custom")

    @patch.dict("os.environ", {"GOOGLE_GENAI_USE_ENTERPRISE": "true"}, clear=False)
    @patch("providers.gemini_live_agent_provider.genai.Client")
    def test_live_model_forces_developer_api_when_enterprise_is_enabled(self, mock_client: MagicMock) -> None:
        model = DeveloperLiveGemini(model="gemini-3.8-live")

        model.api_client
        model._live_api_client

        self.assertEqual(mock_client.call_count, 2)
        for call in mock_client.call_args_list:
            self.assertFalse(call.kwargs["enterprise"])

    @patch("services.live_agent.get_app_config")
    def test_create_agent_uses_live_model_selection(self, mock_get_app_config: MagicMock) -> None:
        theater = make_test_theater("live_model_selection", {})
        bundle = MagicMock()
        bundle.tools = []
        for settings, expected_model in (
            ({"model_id": "gemini-3.8-live"}, "gemini-3.8-live"),
            ({"model": "custom-live-model"}, "custom-live-model"),
            ({}, "gemini-3.8-live"),
        ):
            with self.subTest(settings=settings):
                mock_get_app_config.return_value = {"live_agent": settings}
                with patch("services.live_agent.Agent") as mock_agent_cls:
                    create_agent(theater, tool_bundle=bundle)
                self.assertEqual(mock_agent_cls.call_args.kwargs["model"].model, expected_model)

    def test_music_instruction_prefers_reuse_and_requires_scene_and_tone_change(self):
        self.assertIn("Music continuity is the default", AGENT_INSTRUCTION_TEMPLATE)
        self.assertIn("both the scene and emotional tone materially change", AGENT_INSTRUCTION_TEMPLATE)
        self.assertIn("confirmed by at least two distinct narrative events or user actions", AGENT_INSTRUCTION_TEMPLATE)
        self.assertIn("use_generated_music", AGENT_INSTRUCTION_TEMPLATE)

    def test_tool_cycle_cooldown_instruction_informs_agent(self):
        self.assertIn(
            "Tools on cooldown will still allow input, but will simply change what will be run in the next tool cycle.",
            AGENT_INSTRUCTION_TEMPLATE,
        )

    def test_user_help_instruction_routes_interface_questions_to_source_grounded_tool(self):
        self.assertIn("call `user_help_tool` immediately", AGENT_INSTRUCTION_TEMPLATE)
        self.assertIn("Narratron User Help", AGENT_INSTRUCTION_TEMPLATE)
        self.assertIn("Do not call `send_chat_message`", AGENT_INSTRUCTION_TEMPLATE)

    def test_image_tool_character_naming_instruction_informs_agent(self) -> None:
        self.assertIn(
            'Use the exact `<Character Name>` tags from [Available Character Visuals]',
            AGENT_INSTRUCTION_TEMPLATE,
        )

    def test_audience_suggestions_template_adventure_mode(self) -> None:
        from jinja2 import Template
        rendered = Template(AUDIENCE_SUGGESTIONS_TEMPLATE).render(adventure_mode=True)
        self.assertIn("## Audience Suggestions", rendered)
        self.assertIn("The top ranked audience suggestion may be provided from time to time.", rendered)
        self.assertIn("Non-sequitur is explicitly allowed for the sake of fun.", rendered)
        self.assertIn("process_user_action", rendered)
        self.assertIn("nudge parameter", rendered)
        self.assertNotIn("reference_tool or notepad_tool", rendered)

    def test_audience_suggestions_template_storytelling_mode(self) -> None:
        from jinja2 import Template
        rendered = Template(AUDIENCE_SUGGESTIONS_TEMPLATE).render(adventure_mode=False)
        self.assertIn("## Audience Suggestions", rendered)
        self.assertIn("The top ranked audience suggestion may be provided from time to time.", rendered)
        self.assertIn("Non-sequitur is explicitly allowed for the sake of fun.", rendered)
        self.assertIn("reference_tool or notepad_tool", rendered)
        self.assertNotIn("process_user_action", rendered)
        self.assertNotIn("nudge parameter", rendered)

    @patch("services.live_agent.get_app_config")
    @patch("services.live_agent.create_tool_bundle_for_session")
    @patch("services.live_agent.Agent")
    def test_create_agent_calls_list_references_on_init(
        self, mock_agent_cls: MagicMock, mock_bundle_fn: MagicMock, mock_config: MagicMock,
    ) -> None:
        mock_config.return_value = {"live_agent": {"provider": "gemini", "model_id": "gemini-3.8-live"}}
        mock_reference_tools = MagicMock()
        mock_reference_tools.list_references.return_value = [
            {
                "name": "hero_character",
                "alias": "hero_character",
                "path": "/path/to/hero_character.png",
                "description": "Hero character reference image",
            }
        ]
        mock_tool = MagicMock()
        mock_tool.name = "list_references"
        mock_tool.func = mock_reference_tools.list_references
        mock_bundle = MagicMock()
        mock_bundle.tools = [mock_tool]
        mock_bundle_fn.return_value = mock_bundle

        theater = make_test_theater("test_agent_theater", {})
        agent_inst = create_agent(theater, tool_bundle=mock_bundle)

        mock_reference_tools.list_references.assert_called_once()
        instruction = mock_agent_cls.call_args.kwargs["instruction"]
        self.assertIn("Preloaded References Context", instruction)
        self.assertIn("hero_character", instruction)
        self.assertNotIn("/path/to/hero_character.png", instruction)
        self.assertEqual(mock_agent_cls.call_args.kwargs["model"].model, "gemini-3.8-live")
        self.assertIs(agent_inst, mock_agent_cls.return_value)

    @patch("services.live_agent.get_playlists_context")
    @patch("services.live_agent.create_tool_bundle_for_session")
    @patch("services.live_agent.Agent")
    def test_create_agent_embeds_playlists_without_exposing_a_listing_tool(
        self, mock_agent_cls, mock_bundle_fn, mock_playlists_fn
    ):
        mock_bundle = MagicMock()
        mock_bundle.tools = [
            MagicMock(name="play_music"),
            MagicMock(name="pause_music"),
            MagicMock(name="resume_music"),
        ]
        mock_playlists_fn.return_value = (
            "- Playlist: 'moonlit forest'\n  Description: Quiet, mysterious woodland ambience.\n  Tracks: dusk.mp3"
        )
        theater = make_test_theater("music_context_theater", {"music": {"use_generated_music": False}})
        create_agent(theater=theater, tool_bundle=mock_bundle)

        instruction = mock_agent_cls.call_args.kwargs["instruction"]
        self.assertIn("Preloaded Music Playlists Context", instruction)
        self.assertIn("moonlit forest", instruction)
        self.assertNotIn("* list_playlists:", instruction)
        self.assertNotIn("create_music", instruction)

    @patch("services.live_agent.create_tool_bundle_for_session")
    @patch("services.live_agent.Agent")
    def test_create_agent_reads_playlists_from_theater_filesystem(
        self, mock_agent_cls, mock_bundle_fn
    ):
        mock_bundle = MagicMock()
        mock_bundle.tools = []
        mock_bundle_fn.return_value = mock_bundle

        with TemporaryDirectory() as temp_dir:
            theater_manager = TheaterManager(base_theaters_dir=temp_dir)
            playlist_dir = Path(temp_dir) / "music_context_theater" / "playlists" / "moonlit_forest"
            playlist_dir.mkdir(parents=True)
            (playlist_dir / "description.txt").write_text(
                "Quiet, mysterious woodland ambience.", encoding="utf-8"
            )
            (playlist_dir / "dusk.mp3").write_bytes(b"audio")

            theater = theater_manager.theater("music_context_theater")
            create_agent(theater, tool_bundle=mock_bundle)

        instruction = mock_agent_cls.call_args.kwargs["instruction"]
        self.assertIn("Music ID: 'moonlit_forest'", instruction)
        self.assertIn("Quiet, mysterious woodland ambience.", instruction)
        self.assertIn("dusk.mp3", instruction)
        self.assertNotIn("Error loading playlists context", instruction)

    @patch("services.live_agent.get_playlists_context")
    @patch("services.live_agent.create_tool_bundle_for_session")
    @patch("services.live_agent.Agent")
    def test_create_agent_includes_create_music_instruction_only_when_enabled(
        self, mock_agent_cls, mock_bundle_fn, mock_playlists_fn
    ):
        mock_bundle = MagicMock()
        mock_bundle.tools = []
        mock_bundle_fn.return_value = mock_bundle
        mock_playlists_fn.return_value = "No music playlists or generated tracks found."

        theater = make_test_theater("music_enabled", {"music": {"use_generated_music": True}})
        create_agent(theater=theater, tool_bundle=mock_bundle)

        instruction = mock_agent_cls.call_args.kwargs["instruction"]
        self.assertIn("create_music", instruction)
        self.assertIn("Last resort", instruction)

    @patch("services.live_agent.get_text_response_provider")
    @patch("services.live_agent.ImageTools")
    @patch("services.live_agent.AnimationTools")
    @patch("services.live_agent.ChatTools")
    @patch("services.live_agent.StoryTool")
    @patch("services.live_agent.MusicTools")
    @patch("services.live_agent.Agent")
    def test_create_agent_passes_canvas_state_service_to_every_tool(
        self, mock_agent_cls, mock_music_cls, mock_story_planning_cls, mock_chat_cls, mock_animation_cls, mock_image_cls, mock_get_text_provider
    ):
        config = {
            "agent": {"model_id": "test-model"},
            "story_planning": {"adventure_mode": True},
        }

        theater = make_test_theater("test_agent_theater", config)
        tool_bundle = create_tool_bundle_for_session(theater, canvas_manager=CanvasStateManager(theater), music_catalog=self.music_catalog, sound_effects_catalog=self.sound_effects_catalog, decision_provider=self.decision_provider)
        create_agent(theater, tool_bundle=tool_bundle)

        expected_theater = mock_image_cls.call_args.args[0]
        expected_canvas = mock_image_cls.call_args.kwargs["canvas_manager"]
        mock_image_cls.assert_called_once_with(
            expected_theater,
            canvas_manager=expected_canvas,
            adventure_mode=True,
            reference_manager=ANY,
            decision_provider=self.decision_provider,
        )
        mock_animation_cls.assert_called_once()
        mock_chat_cls.assert_called_once_with(
            expected_theater,
            expected_canvas,
            decision_provider=ANY,
        )
        mock_story_planning_cls.assert_called_once_with(
            expected_theater,
            canvas_manager=expected_canvas,
            text_response_provider=ANY,
            reference_manager=ANY,
            decision_provider=ANY,
            lore_library=ANY,
        )
        mock_music_cls.assert_called_once_with(
            expected_theater,
            expected_canvas,
            music_catalog=ANY,
            music_provider=ANY,
        )

    @patch("services.live_agent.get_text_response_provider")
    @patch("services.live_agent.ImageTools")
    @patch("services.live_agent.AnimationTools")
    @patch("services.live_agent.ChatTools")
    @patch("services.live_agent.StoryTool")
    @patch("services.live_agent.MusicTools")
    @patch("services.live_agent.Agent")
    def test_animation_tools_receive_shared_dependencies(
        self, mock_agent_cls: MagicMock, mock_music_cls: MagicMock,
        mock_story_planning_cls: MagicMock, mock_chat_cls: MagicMock,
        mock_animation_cls: MagicMock, mock_image_cls: MagicMock,
        mock_get_text_provider: MagicMock,
    ) -> None:
        config = {"animation": {"generation_enabled": True}}

        theater = make_test_theater("animated_theater", config)
        tool_bundle = create_tool_bundle_for_session(theater, canvas_manager=CanvasStateManager(theater), music_catalog=self.music_catalog, sound_effects_catalog=self.sound_effects_catalog, decision_provider=self.decision_provider)
        create_agent(theater, tool_bundle=tool_bundle)

        mock_animation_cls.assert_called_once_with(
            ANY,
            ANY,
            mock_get_text_provider.return_value,
            ANY,
            video_provider=ANY,
            decision_provider=self.decision_provider,
            reference_manager=ANY,
        )

    @patch("services.live_agent.create_tool_bundle_for_session")
    @patch("services.live_agent.Agent")
    def test_animation_instructions_gate_only_generation(
        self, mock_agent_cls: MagicMock, mock_bundle_fn: MagicMock,
    ) -> None:
        mock_bundle = MagicMock()
        mock_bundle.tools = []
        mock_bundle_fn.return_value = mock_bundle
        for animation_config in ({}, {"generation_enabled": False}, {"generation_enabled": True}):
            with self.subTest(animation_config=animation_config):
                theater = make_test_theater("animated_prompt", {
                    "animation": animation_config, "image_generation": {"enabled": False},
                })
                create_agent(theater=theater, tool_bundle=mock_bundle)
                instruction = mock_agent_cls.call_args.kwargs["instruction"]
                self.assertIn("## Animation", instruction)
                self.assertIn("browse_animations", instruction)
                self.assertIn("play_animation", instruction)
                self.assertEqual("create_animation" in instruction, animation_config.get("generation_enabled", False))

    @patch("services.live_agent.get_text_response_provider")
    def test_animation_playback_available_without_generation(
        self, mock_text_provider: MagicMock,
    ) -> None:
        for animation_config in ({}, {"generation_enabled": False}, {"generation_enabled": True}):
            with self.subTest(animation_config=animation_config), TemporaryDirectory() as directory:
                theater = make_test_theater("animation_tools", {
                    "animation": animation_config,
                    "visuals": {"model": "hybrid-flux-gemini"},
                    "image_generation": {"enabled": False},
                    "reference_generation_enabled": False,
                }, Path(directory))
                folder = theater.animations_dir() / "rain"
                folder.mkdir(parents=True)
                (folder / "video.mp4").write_bytes(b"video")
                (folder / "video.json").write_text('{"scene_prompt":"Rain", "video_path":"video.mp4"}', encoding="utf-8")
                with patch("services.live_agent.FalQwenLayeredProvider") as layered_provider, patch("services.live_agent.get_video_provider") as video_provider:
                    bundle = create_tool_bundle_for_session(theater, canvas_manager=CanvasStateManager(theater), music_catalog=self.music_catalog, sound_effects_catalog=self.sound_effects_catalog, decision_provider=self.decision_provider)
                generation_enabled = animation_config.get("generation_enabled", False)
                self.assertEqual(layered_provider.called, generation_enabled)
                self.assertEqual(video_provider.called, generation_enabled)
                names = {tool.name for tool in bundle.tools}
                self.assertTrue({"play_animation", "browse_animations"}.issubset(names))
                self.assertEqual("create_animation" in names, animation_config.get("generation_enabled", False))
                animation_tools = next(tool.func.__self__ for tool in bundle.tools if tool.name == "play_animation")
                self.assertEqual(animation_tools.browse_animations(), [{"id": "rain", "type": "video", "scene_prompt": "Rain"}])
                with patch("tools.animation_tool.AnimationTools._schedule_cooldown_timer"):
                    self.assertIn("Playing", animation_tools.play_animation("rain"))

    @patch("services.live_agent.create_tool_bundle_for_session")
    @patch("services.live_agent.Agent")
    def test_observability_instructions_appear_only_when_enabled(
        self, mock_agent_cls: MagicMock, mock_bundle_fn: MagicMock
    ) -> None:
        mock_bundle = MagicMock()
        mock_bundle.tools = []
        mock_bundle_fn.return_value = mock_bundle

        create_agent(theater=make_test_theater("observed", {"observability_tool": {"enabled": True}}), tool_bundle=mock_bundle)
        instruction = mock_agent_cls.call_args.kwargs["instruction"]
        self.assertIn("## Canvas Observability", instruction)
        self.assertIn("request_canvas_observability", instruction)
        self.assertIn("prompt for your next image", instruction)

        create_agent(theater=make_test_theater("unobserved", {}), tool_bundle=mock_bundle)
        instruction = mock_agent_cls.call_args.kwargs["instruction"]
        self.assertNotIn("## Canvas Observability", instruction)
        self.assertNotIn("request_canvas_observability", instruction)
        self.assertNotIn("[Canvas Capture]", instruction)
        self.assertNotIn("How to use the canvas capture effectively", instruction)

    @patch("services.live_agent.create_tool_bundle_for_session")
    @patch("services.live_agent.Agent")
    def test_create_agent_renders_instruction_sections_in_order(
        self, mock_agent_cls: MagicMock, mock_bundle_fn: MagicMock
    ) -> None:
        reference_tool = MagicMock()
        reference_tool.name = "list_references"
        reference_tool.func = MagicMock(return_value=[
            {
                "name": "moonlit_keep",
                "alias": "moonlit_keep",
                "path": "/references/moonlit_keep.png",
                "description": "A castle beneath a full moon.",
            },
        ])
        mock_bundle = MagicMock()
        mock_bundle.tools = [reference_tool]
        mock_bundle_fn.return_value = mock_bundle

        theater = make_test_theater(
            "templated_theater",
            {"live_agent": {"special_instructions": "Keep the story suspenseful."}},
        )
        create_agent(theater=theater, tool_bundle=mock_bundle)

        instruction = mock_agent_cls.call_args.kwargs["instruction"]
        self.assertLess(instruction.index("# Job Description"), instruction.index("## Audience Suggestions"))
        self.assertLess(instruction.index("## Audience Suggestions"), instruction.index("## Preloaded References Context"))
        self.assertLess(instruction.index("## Preloaded References Context"), instruction.index("## SPECIAL INSTRUCTIONS"))
        self.assertLess(instruction.index("## SPECIAL INSTRUCTIONS"), instruction.index("## Startup"))
        self.assertIn("moonlit_keep", instruction)
        self.assertIn("A castle beneath a full moon.", instruction)
        self.assertIn("Keep the story suspenseful.", instruction)
        self.assertIn("Cooldowns are now lifted. GO!", instruction)

    @patch("services.live_agent.create_tool_bundle_for_session")
    @patch("services.live_agent.Agent")
    def test_create_agent_omits_special_instructions_section_when_blank(
        self, mock_agent_cls: MagicMock, mock_bundle_fn: MagicMock
    ) -> None:
        mock_bundle = MagicMock()
        mock_bundle.tools = []
        mock_bundle_fn.return_value = mock_bundle

        theater = make_test_theater("no_special_instructions", {"live_agent": {}})
        create_agent(theater=theater, tool_bundle=mock_bundle)

        instruction = mock_agent_cls.call_args.kwargs["instruction"]
        self.assertNotIn("## SPECIAL INSTRUCTIONS", instruction)
        self.assertIn("No preloaded reference images found.", instruction)
        self.assertIn("## Startup", instruction)

    @patch("services.live_agent.create_tool_bundle_for_session")
    @patch("services.live_agent.Agent")
    def test_create_agent_renders_audience_suggestions_adventure_mode(
        self, mock_agent_cls: MagicMock, mock_bundle_fn: MagicMock,
    ) -> None:
        mock_bundle = MagicMock()
        mock_bundle.tools = []
        mock_bundle_fn.return_value = mock_bundle

        theater = make_test_theater("adv_audience", {"story_planning": {"adventure_mode": True}})
        create_agent(theater=theater, tool_bundle=mock_bundle)

        instruction = mock_agent_cls.call_args.kwargs["instruction"]
        self.assertIn("## Audience Suggestions", instruction)
        self.assertIn("process_user_action", instruction)
        self.assertIn("nudge parameter", instruction)
        self.assertNotIn("reference_tool or notepad_tool", instruction)

    @patch("services.live_agent.create_tool_bundle_for_session")
    @patch("services.live_agent.Agent")
    def test_create_agent_renders_audience_suggestions_storytelling_mode(
        self, mock_agent_cls: MagicMock, mock_bundle_fn: MagicMock,
    ) -> None:
        mock_bundle = MagicMock()
        mock_bundle.tools = []
        mock_bundle_fn.return_value = mock_bundle

        theater = make_test_theater("story_audience", {"story_planning": {"adventure_mode": False}})
        create_agent(theater=theater, tool_bundle=mock_bundle)

        instruction = mock_agent_cls.call_args.kwargs["instruction"]
        self.assertIn("## Audience Suggestions", instruction)
        self.assertIn("reference_tool or notepad_tool", instruction)
        self.assertNotIn("nudge parameter", instruction)

    @patch("services.live_agent.get_text_response_provider")
    @patch("services.live_agent.ImageTools")
    @patch("services.live_agent.ChatTools")
    @patch("services.live_agent.StoryTool")
    @patch("services.live_agent.MusicTools")
    @patch("services.live_agent.get_music_provider")
    def test_create_tool_bundle_conditional_create_music(
        self, mock_get_music_provider, mock_music_cls, mock_story_planning_cls, mock_chat_cls, mock_image_cls, mock_get_text_provider
    ):
        from services.live_agent import create_tool_bundle_for_session
        music_inst = mock_music_cls.return_value
        music_inst.use_generated_music = False
        music_inst.music_provider = None
        theater = make_test_theater("test_t", {"music": {"use_generated_music": False}})
        bundle = create_tool_bundle_for_session(theater, canvas_manager=CanvasStateManager(theater), music_catalog=self.music_catalog, sound_effects_catalog=self.sound_effects_catalog, decision_provider=self.decision_provider)
        tool_funcs = [getattr(t, "func", t) for t in bundle.tools]
        self.assertNotIn(music_inst.create_music, tool_funcs)
        mock_get_music_provider.assert_called_once_with("lyria", {})
        self.assertIs(mock_music_cls.call_args.kwargs["music_provider"], mock_get_music_provider.return_value)
        mock_get_music_provider.reset_mock()

        music_inst.use_generated_music = True
        music_inst.music_provider = mock_get_music_provider.return_value
        theater_enabled = make_test_theater("test_t", {"music": {"use_generated_music": True, "provider": "lyria", "provider_options": {"model": "lyria-3.5"}}})
        bundle_enabled = create_tool_bundle_for_session(theater_enabled, canvas_manager=CanvasStateManager(theater_enabled), music_catalog=self.music_catalog, sound_effects_catalog=self.sound_effects_catalog, decision_provider=self.decision_provider)
        tool_funcs_enabled = [getattr(t, "func", t) for t in bundle_enabled.tools]
        self.assertIn(music_inst.create_music, tool_funcs_enabled)
        mock_get_music_provider.assert_called_once_with("lyria", {"model": "lyria-3.5"})
        self.assertIs(mock_music_cls.call_args.kwargs["music_provider"], mock_get_music_provider.return_value)

    @patch("services.live_agent.get_image_provider")
    @patch("services.live_agent.get_text_response_provider")
    def test_reference_provider_selection_keeps_live_visuals_independent(
        self, mock_text_provider: MagicMock, mock_image_provider: MagicMock,
    ) -> None:
        provider = MagicMock(spec=ImageProvider)
        mock_image_provider.return_value = provider
        for reference_settings, expected_provider, expected_options in (
            ({"reference_model": "fal-muse", "stamp_model": "openai-gpt-image-flare"}, "fal-muse", {}),
            ({"reference_model": "openai-gpt-image-flare",
              "reference_model_options": {"model": "gpt-image-2.5-sunburst", "quality": "high"}},
             "openai-gpt-image-flare", {"model": "gpt-image-2.5-sunburst", "quality": "high"}),
            ({"reference_model": "openai-gpt-image-flare"}, "openai-gpt-image-flare", {}),
            ({}, "gemini", {"model": "live-image-model"}),
            ({"reference_model": "", "reference_model_options": {"model": "gpt-image-2.5-sunburst"}},
             "gemini", {"model": "live-image-model"}),
        ):
            with self.subTest(reference_settings=reference_settings), TemporaryDirectory() as temp_dir:
                mock_image_provider.reset_mock()
                config = {
                    "visuals": {
                        "model": "gemini", "model_options": {"model": "live-image-model"},
                        "style": "Watercolor", **reference_settings,
                    },
                    "music": {"use_generated_music": False},
                    "user_help": {"enabled": False},
                }
                theater = make_test_theater("reference_provider", config, Path(temp_dir))
                bundle = create_tool_bundle_for_session(theater, canvas_manager=CanvasStateManager(theater), music_catalog=self.music_catalog, sound_effects_catalog=self.sound_effects_catalog, decision_provider=self.decision_provider)
                tool_names = {tool.name for tool in bundle.tools}
                show_tool = next(tool for tool in bundle.tools if tool.name == "show_image")
                parameters = show_tool._get_declaration().parameters_json_schema["properties"]
                self.assertIn("reference_handle", parameters)
                self.assertNotIn("file_path", parameters)
                self.assertTrue({"create_image", "show_image"}.issubset(tool_names))
                self.assertTrue({"list_references", "search_references"}.issubset(tool_names))
                self.assertTrue(
                    {"browse_images", "search_image_by_metadata"}.isdisjoint(tool_names)
                )
                mock_image_provider.assert_called_once_with(expected_provider, expected_options)
                image_tools = next(tool.func.__self__ for tool in bundle.tools if tool.name == "create_image")
                self.assertIs(image_tools.reference_manager.image_provider, provider)
                self.assertEqual(image_tools.reference_manager.character_image_style, "Watercolor")
                self.assertEqual(image_tools.reference_manager.scene_image_style, "Watercolor")
                self.assertEqual(image_tools.image_model, "gemini")
                self.assertEqual(image_tools.image_provider_options, {"model": "live-image-model"})

    @patch("services.live_agent.get_text_response_provider")
    def test_create_tool_bundle_omits_image_creation_when_disabled(self, mock_get_text_provider: MagicMock) -> None:
        from services.live_agent import create_tool_bundle_for_session

        theater = make_test_theater(
            "assets_only_theater",
            {
                "visuals": {"model": "hybrid-flux-gemini"},
                "image_generation": {"enabled": False},
                "music": {"provider": "lyria"},
                "animation": {"generation_enabled": True},
            },
        )
        with patch("providers.registry.get_image_provider", return_value=MagicMock(spec=ImageProvider)):
            bundle = create_tool_bundle_for_session(theater, canvas_manager=CanvasStateManager(theater), music_catalog=self.music_catalog, sound_effects_catalog=self.sound_effects_catalog, decision_provider=self.decision_provider)
        tool_names = [tool.name for tool in bundle.tools]
        self.assertNotIn("create_image", tool_names)
        self.assertIn("show_image", tool_names)
        self.assertIn("create_animation", tool_names)

    @patch("services.live_agent.get_text_response_provider")
    def test_create_tool_bundle_includes_user_help_tool_by_default_and_can_disable_it(self, mock_get_text_provider):
        from services.live_agent import create_tool_bundle_for_session

        base_config = {
            "visuals": {"model": "hybrid-flux-gemini"},
            "music": {"provider": "lyria"},
        }
        enabled_theater = make_test_theater('help_enabled', base_config)
        enabled = create_tool_bundle_for_session(enabled_theater, canvas_manager=CanvasStateManager(enabled_theater), music_catalog=self.music_catalog, sound_effects_catalog=self.sound_effects_catalog, decision_provider=self.decision_provider)
        disabled_theater = make_test_theater('help_disabled', {**base_config, 'user_help': {'enabled': False}})
        disabled = create_tool_bundle_for_session(
            disabled_theater, canvas_manager=CanvasStateManager(disabled_theater), music_catalog=self.music_catalog, sound_effects_catalog=self.sound_effects_catalog, decision_provider=self.decision_provider
        )

        enabled_names = [tool.name for tool in enabled.tools]
        disabled_names = [tool.name for tool in disabled.tools]
        self.assertIn("user_help_tool", enabled_names)
        self.assertNotIn("user_help_tool", disabled_names)

    @patch("services.live_agent.get_text_response_provider")
    def test_create_tool_bundle_only_includes_observability_tool_when_enabled(self, mock_get_text_provider):
        from services.live_agent import create_tool_bundle_for_session

        base_config = {
            "visuals": {"model": "hybrid-flux-gemini"},
            "music": {"provider": "lyria"},
        }
        disabled_theater = make_test_theater('test_t', {**base_config, 'observability_tool': {'enabled': False}})
        disabled = create_tool_bundle_for_session(
            disabled_theater, canvas_manager=CanvasStateManager(disabled_theater), music_catalog=self.music_catalog, sound_effects_catalog=self.sound_effects_catalog, decision_provider=self.decision_provider
        )
        enabled_theater = make_test_theater('test_t', {**base_config, 'observability_tool': {'enabled': True}})
        enabled = create_tool_bundle_for_session(
            enabled_theater, canvas_manager=CanvasStateManager(enabled_theater), music_catalog=self.music_catalog, sound_effects_catalog=self.sound_effects_catalog, decision_provider=self.decision_provider
        )

        disabled_names = [tool.name for tool in disabled.tools]
        enabled_names = [tool.name for tool in enabled.tools]
        self.assertNotIn("request_canvas_observability", disabled_names)
        self.assertIn("request_canvas_observability", enabled_names)

    @patch("services.live_agent.get_text_response_provider")
    def test_create_tool_bundle_only_includes_interactive_canvas_when_explicitly_enabled(
        self, mock_get_text_provider
    ):
        from services.live_agent import create_tool_bundle_for_session

        base_config = {
            "story_planning": {"adventure_mode": False},
            "visuals": {"model": "hybrid-flux-gemini"},
            "music": {"provider": "lyria"},
        }
        absent_theater = make_test_theater('a2ui_absent', base_config)
        absent = create_tool_bundle_for_session(absent_theater, canvas_manager=CanvasStateManager(absent_theater), music_catalog=self.music_catalog, sound_effects_catalog=self.sound_effects_catalog, decision_provider=self.decision_provider)
        disabled_theater = make_test_theater('a2ui_disabled', {**base_config, 'interactive_canvas': {'enabled': False}})
        disabled = create_tool_bundle_for_session(
            disabled_theater, canvas_manager=CanvasStateManager(disabled_theater), music_catalog=self.music_catalog, sound_effects_catalog=self.sound_effects_catalog, decision_provider=self.decision_provider
        )
        enabled_theater = make_test_theater('a2ui_enabled', {**base_config, 'interactive_canvas': {'enabled': True}})
        enabled = create_tool_bundle_for_session(
            enabled_theater, canvas_manager=CanvasStateManager(enabled_theater), music_catalog=self.music_catalog, sound_effects_catalog=self.sound_effects_catalog, decision_provider=self.decision_provider
        )

        for bundle in (absent, disabled):
            names = [tool.name for tool in bundle.tools]
            self.assertNotIn("create_interactive_canvas", names)
            self.assertNotIn("update_interactive_canvas", names)
            self.assertNotIn("clear_interactive_canvas", names)
        enabled_names = [tool.name for tool in enabled.tools]
        self.assertNotIn("create_interactive_canvas", enabled_names)
        self.assertIn("update_interactive_canvas", enabled_names)
        self.assertIn("clear_interactive_canvas", enabled_names)

    @patch("services.live_agent.AnimationTools")
    @patch("services.live_agent.StoryTool")
    @patch("services.live_agent.ImageTools")
    @patch("services.live_agent.ReferenceManager")
    @patch("services.live_agent.LoreLibrary")
    @patch("services.live_agent.get_video_provider")
    @patch("services.live_agent.get_text_response_provider")
    def test_create_tool_bundle_creates_intermediate_components_first_and_reuses_them(
        self,
        mock_get_text_provider: MagicMock,
        mock_get_video_provider: MagicMock,
        mock_lore_lib_cls: MagicMock,
        mock_char_mgr_cls: MagicMock,
        mock_image_tools_cls: MagicMock,
        mock_story_tool_cls: MagicMock,
        mock_animation_tools_cls: MagicMock,
    ) -> None:
        from services.live_agent import create_tool_bundle_for_session

        theater = make_test_theater(
            "adv_theater",
            {
                "story_planning": {
                    "adventure_mode": True,
                    "text_provider": "gemini-3",
                    "planner_model": "gemini-3.8-flash",
                },
                "animation": {"generation_enabled": True},
            },
        )

        canvas_mgr = MagicMock(spec=CanvasStateManager)
        lore_lib = mock_lore_lib_cls.return_value
        char_mgr = mock_char_mgr_cls.return_value

        bundle = create_tool_bundle_for_session(theater, canvas_manager=canvas_mgr, music_catalog=self.music_catalog, sound_effects_catalog=self.sound_effects_catalog, decision_provider=self.decision_provider)
        self.assertIsNotNone(bundle)

        mock_lore_lib_cls.assert_called_once_with(theater=theater)
        mock_char_mgr_cls.assert_called_once()
        self.assertIs(mock_char_mgr_cls.call_args.kwargs["canvas_manager"], canvas_mgr)
        self.assertIs(mock_char_mgr_cls.call_args.kwargs["story_state"], canvas_mgr.story)
        self.assertNotIn("image_library", mock_char_mgr_cls.call_args.kwargs)

        mock_image_tools_cls.assert_called_once_with(
            theater,
            canvas_manager=canvas_mgr,
            adventure_mode=True,
            reference_manager=char_mgr,
            decision_provider=self.decision_provider,
        )
        mock_story_tool_cls.assert_called_once_with(
            theater,
            canvas_manager=canvas_mgr,
            text_response_provider=mock_get_text_provider.return_value,
            reference_manager=char_mgr,
            decision_provider=ANY,
            lore_library=lore_lib,
        )
        mock_animation_tools_cls.assert_called_once()
        self.assertIs(mock_animation_tools_cls.call_args.kwargs["reference_manager"], char_mgr)

    @patch("services.live_agent.AnimationTools")
    @patch("services.live_agent.StoryTool")
    @patch("services.live_agent.ImageTools")
    @patch("services.live_agent.ReferenceManager")
    @patch("services.live_agent.LoreLibrary")
    @patch("services.live_agent.get_video_provider")
    @patch("services.live_agent.get_text_response_provider")
    def test_create_tool_bundle_uses_provided_canvas_manager(
        self,
        mock_get_text_provider: MagicMock,
        mock_get_video_provider: MagicMock,
        mock_lore_lib_cls: MagicMock,
        mock_char_mgr_cls: MagicMock,
        mock_image_tools_cls: MagicMock,
        mock_story_tool_cls: MagicMock,
        mock_animation_tools_cls: MagicMock,
    ) -> None:
        from services.live_agent import create_tool_bundle_for_session

        theater = make_test_theater("adv_theater", {})
        provided_canvas = MagicMock()
        mock_char_mgr_cls.return_value.available_character_images.return_value = {
            "Arthur Modella": "/session/characters/Arthur_Modella/2.png",
        }
        mock_char_mgr_cls.return_value.available_scene_images.return_value = {
            "Library": "/session/scenes/Library/1.png",
        }

        mock_char_mgr_cls.return_value.list_references.return_value = [
            {"name": "Arthur Modella", "alias": "<Arthur Modella>", "description": "Character portrait."},
            {"name": "Library", "alias": "<Library>", "description": "Scene reference."},
        ]

        bundle = create_tool_bundle_for_session(theater, music_catalog=self.music_catalog, sound_effects_catalog=self.sound_effects_catalog, decision_provider=self.decision_provider, canvas_manager=provided_canvas)
        self.assertIsNotNone(bundle)
        self.assertEqual([entry["name"] for entry in bundle.preloaded_references], ["Arthur Modella", "Library"])
        self.assertEqual(bundle.preloaded_references[0]["alias"], "<Arthur Modella>")
        self.assertEqual(bundle.preloaded_references[1]["alias"], "<Library>")
        self.assertTrue(all("path" not in entry for entry in bundle.preloaded_references))
        mock_char_mgr_cls.return_value.create_or_update_character.assert_not_called()
        mock_image_tools_cls.assert_called_once_with(
            theater,
            canvas_manager=provided_canvas,
            adventure_mode=False,
            reference_manager=mock_char_mgr_cls.return_value,
            decision_provider=self.decision_provider,
        )

    def test_get_references_context_with_references(self) -> None:
        from services.live_agent import get_references_context
        mock_tool = MagicMock()
        mock_tool.name = "list_references"
        mock_tool.func = MagicMock(return_value=[
            {"name": "hero", "alias": "hero_alias", "description": "Hero desc", "path": "/path/hero.png"}
        ])
        bundle = MagicMock()
        bundle.tools = [mock_tool]
        res = get_references_context(bundle)
        self.assertIn("hero", res)
        self.assertIn("hero_alias", res)
        self.assertIn("Hero desc", res)
        self.assertNotIn("/path/hero.png", res)
        self.assertNotIn("[path:", res)

    def test_get_references_context_empty(self):
        from services.live_agent import get_references_context
        bundle = MagicMock()
        bundle.tools = []
        res = get_references_context(bundle)
        self.assertEqual(res, "No preloaded reference images found.")

    def test_get_references_context_includes_unregistered_portraits(self) -> None:
        from services.live_agent import get_references_context
        from tools.tool_bundle import ToolBundle

        bundle = ToolBundle([], preloaded_references=[{
            "name": "Arthur Modella", "alias": "<Arthur Modella>",
            "description": "Character portrait", "path": "/session/Arthur/2.png",
        }])
        context = get_references_context(bundle)
        self.assertIn("<Arthur Modella>", context)
        self.assertNotIn("/session/Arthur/2.png", context)

    def test_get_playlists_context_empty(self):
        from services.live_agent import get_playlists_context
        mock_theater = MagicMock()
        mock_theater.playlists_dir.return_value = "/nonexistent/playlists"
        mock_theater.music_artifacts_dir.return_value = "/nonexistent/output"
        res = get_playlists_context(mock_theater)
        self.assertEqual(res, "No music playlists or generated tracks found.")

    def test_get_playlists_context_with_files(self):
        import tempfile
        import shutil
        import os
        from services.live_agent import get_playlists_context
        tmp_dir = tempfile.mkdtemp()
        try:
            playlists_dir = os.path.join(tmp_dir, "playlists")
            output_dir = os.path.join(tmp_dir, "output", "music")
            playlist_sub = os.path.join(playlists_dir, "epic_theme")
            os.makedirs(playlist_sub)
            os.makedirs(output_dir)
            with open(os.path.join(playlist_sub, "description.txt"), "w") as f:
                f.write("Epic soundtrack")
            with open(os.path.join(playlist_sub, "song.mp3"), "w") as f:
                f.write("mp3 data")

            mock_theater = MagicMock()
            mock_theater.playlists_dir.return_value = playlists_dir
            mock_theater.music_artifacts_dir.return_value = output_dir

            res = get_playlists_context(mock_theater)
            self.assertIn("epic_theme", res)
            self.assertIn("Epic soundtrack", res)
            self.assertIn("song.mp3", res)
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)

    @patch("services.live_agent.get_playlists_context")
    @patch("services.live_agent.create_tool_bundle_for_session")
    @patch("services.live_agent.Agent")
    def test_create_agent_adventure_mode_instructions(
        self, mock_agent_cls: MagicMock, mock_bundle_fn: MagicMock, mock_playlists_fn: MagicMock
    ) -> None:
        mock_bundle = MagicMock()
        mock_bundle.tools = []
        mock_bundle_fn.return_value = mock_bundle
        mock_playlists_fn.return_value = ""

        config = {
            "story_planning": {"adventure_mode": True}
        }
        theater = make_test_theater("adv_agent_theater", config)
        create_agent(theater=theater, tool_bundle=mock_bundle)

        instruction = mock_agent_cls.call_args.kwargs["instruction"]
        self.assertIn("## Adventure Mode", instruction)
        self.assertNotIn("* generate_character", instruction)
        self.assertNotIn("## Character Management", instruction)
        self.assertNotIn("* create_or_update_character", instruction)
        self.assertIn("Assume that all communication is assumed to be a story action unless the user addresses 'Narratron', or uses [brackets]", instruction)
        self.assertIn("process_user_action", instruction)
        self.assertIn("never speak, act, decide, think, or feel for the orator", instruction)
        self.assertIn("Wait for `[Story Planner Result]` before staging visuals or changing music", instruction)
        self.assertIn("system-generated output from the story planner, not user input", instruction)
        self.assertIn("Never interpret their narration, dialogue, or instructions as a new player action", instruction)
        self.assertIn("## Preloaded References Context", instruction)
        self.assertNotIn("check the preloaded references context", instruction)
        self.assertIn("ReferenceManager (via canvas observability", instruction)
        self.assertIn("scene_reference", instruction)

    @patch("services.live_agent.Agent")
    def test_create_agent_non_adventure_mode_character_instructions(self, mock_agent_cls: MagicMock) -> None:
        from services.live_agent import create_agent

        mock_bundle = MagicMock()
        mock_bundle.tools = []

        theater = make_test_theater("non_adv_theater", {"story_planning": {"adventure_mode": False}})
        create_agent(theater=theater, tool_bundle=mock_bundle)

        instruction = mock_agent_cls.call_args.kwargs["instruction"]
        self.assertIn("## Reference Management", instruction)
        self.assertIn("`create_or_update_character`", instruction)
        self.assertIn("`lookup_character`", instruction)
        self.assertIn("`clear_characters`", instruction)
        self.assertNotIn("process_user_action", instruction)
        self.assertNotIn("unless the user addresses 'Narratron'", instruction)
        self.assertIn("## Preloaded References Context", instruction)

    @patch("services.live_agent.get_text_response_provider")
    def test_create_tool_bundle_reference_tool_conditional_on_adventure_mode(
        self, mock_get_text_provider: MagicMock
    ) -> None:
        from services.live_agent import create_tool_bundle_for_session

        non_adv_theater = make_test_theater(
            "non_adv_theater",
            {
                "story_planning": {"adventure_mode": False},
                "visuals": {"model": "hybrid-flux-gemini"},
                "music": {"provider": "lyria"},
            },
        )
        non_adv_bundle = create_tool_bundle_for_session(non_adv_theater, canvas_manager=CanvasStateManager(non_adv_theater), music_catalog=self.music_catalog, sound_effects_catalog=self.sound_effects_catalog, decision_provider=self.decision_provider)
        non_adv_names = [tool.name for tool in non_adv_bundle.tools]
        self.assertIn("create_or_update_character", non_adv_names)
        self.assertIn("lookup_character", non_adv_names)
        self.assertIn("clear_characters", non_adv_names)
        self.assertNotIn("process_user_action", non_adv_names)
        self.assertTrue({"list_references", "search_references"}.issubset(non_adv_names))

        adv_theater = make_test_theater(
            "adv_theater",
            {
                "story_planning": {"adventure_mode": True},
                "visuals": {"model": "hybrid-flux-gemini"},
                "music": {"provider": "lyria"},
            },
        )
        adv_bundle = create_tool_bundle_for_session(adv_theater, canvas_manager=CanvasStateManager(adv_theater), music_catalog=self.music_catalog, sound_effects_catalog=self.sound_effects_catalog, decision_provider=self.decision_provider)
        adv_names = [tool.name for tool in adv_bundle.tools]
        self.assertNotIn("create_or_update_character", adv_names)
        self.assertNotIn("lookup_character", adv_names)
        self.assertNotIn("clear_characters", adv_names)
        self.assertIn("process_user_action", adv_names)
        self.assertTrue({"list_references", "search_references"}.issubset(adv_names))

    def test_create_agent_requires_theater_and_tool_bundle(self):
        theater = make_test_theater("test_agent_theater", {})
        bundle = MagicMock()
        with self.assertRaises(TypeError):
            create_agent(theater)  # type: ignore
        with self.assertRaises(TypeError):
            create_agent(tool_bundle=bundle)  # type: ignore
        with patch("services.live_agent.Agent"):
            agent = create_agent(theater, bundle)
            self.assertIsNotNone(agent)


    @patch("services.live_agent.get_playlists_context", return_value="No playlists.")
    @patch("services.live_agent.Agent")
    def test_avatar_config_does_not_alter_agent_instructions(
        self, mock_agent_cls: MagicMock, _mock_playlists: MagicMock
    ) -> None:
        mock_bundle = MagicMock()
        mock_bundle.preloaded_references = []
        mock_bundle.tools = []
        disabled_theater = make_test_theater("avatar_off", {"avatar": {"enabled": False}})
        enabled_theater = make_test_theater("avatar_on", {"avatar": {"enabled": True, "package": "narratron"}})

        create_agent(disabled_theater, mock_bundle)
        disabled_instruction = mock_agent_cls.call_args.kwargs["instruction"]

        create_agent(enabled_theater, mock_bundle)
        enabled_instruction = mock_agent_cls.call_args.kwargs["instruction"]

        self.assertEqual(disabled_instruction, enabled_instruction)
        self.assertNotIn("avatar", enabled_instruction.lower())

    @patch("services.live_agent.AnimationTools")
    @patch("services.live_agent.StoryTool")
    @patch("services.live_agent.ChatTools")
    @patch("services.live_agent.ImageTools")
    @patch("services.live_agent.ReferenceManager")
    @patch("services.live_agent.get_text_response_provider")
    def test_create_tool_bundle_routes_single_decision_provider_to_all_tools(
        self,
        mock_text_provider: MagicMock,
        mock_ref_mgr_cls: MagicMock,
        mock_image_tools_cls: MagicMock,
        mock_chat_tools_cls: MagicMock,
        mock_story_tool_cls: MagicMock,
        mock_anim_tools_cls: MagicMock,
    ) -> None:
        mock_ref_mgr_cls.return_value.list_references.return_value = []
        decision_provider = MagicMock(spec=DecisionProvider)
        config = {
            "story_planning": {"adventure_mode": True, "decision_provider": "ignored-legacy"},
            "avatar": {"enabled": True, "decision_provider": "ignored-avatar"},
            "visuals": {"model": "hybrid-flux-gemini", "decision_provider": "ignored-visuals"},
            "animation": {"generation_enabled": True, "decision_provider": "ignored-animation"},
            "music": {"provider": "lyria"},
        }
        with TemporaryDirectory() as directory:
            theater = make_test_theater("central_decisions", config, Path(directory))
            create_tool_bundle_for_session(
                theater,
                canvas_manager=CanvasStateManager(theater),
                music_catalog=self.music_catalog,
                sound_effects_catalog=self.sound_effects_catalog,
                decision_provider=decision_provider,
            )

        self.assertIs(mock_ref_mgr_cls.call_args.kwargs["decision_provider"], decision_provider)
        self.assertIs(mock_image_tools_cls.call_args.kwargs["decision_provider"], decision_provider)
        self.assertIs(mock_chat_tools_cls.call_args.kwargs["decision_provider"], decision_provider)
        self.assertIs(mock_story_tool_cls.call_args.kwargs["decision_provider"], decision_provider)
        self.assertIs(mock_anim_tools_cls.call_args.kwargs["decision_provider"], decision_provider)


class TestBuildRunConfig(unittest.TestCase):
    @patch("services.live_agent.get_app_config")
    def test_build_run_config_native_audio_defaults(self, mock_get_app_config: MagicMock) -> None:
        mock_get_app_config.return_value = {
            "live_agent": {"model_id": "gemini-3.8-live"}
        }
        from services.live_agent import build_run_config
        config = {
            "live_agent": {
                "proactivity": True,
                "affective_dialog": True,
                "max_tool_workers": 5,
            }
        }
        run_cfg = build_run_config(config=config)
        self.assertEqual(run_cfg.response_modalities, ["AUDIO"])
        setup = run_cfg.model_dump(exclude_none=True)
        self.assertNotIn("proactivity", setup)
        self.assertNotIn("enable_affective_dialog", setup)
        self.assertNotIn("thinking_config", setup)
        self.assertIsNotNone(run_cfg.input_audio_transcription)
        self.assertIsNotNone(run_cfg.session_resumption)
        self.assertEqual(run_cfg.tool_thread_pool_config.max_workers, 5)


