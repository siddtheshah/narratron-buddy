import logging
import os
from pathlib import Path

from google.adk.agents import Agent
from google.adk.agents.run_config import RunConfig
from google.adk.sessions import InMemorySessionService
from jinja2 import StrictUndefined, Template

from components.canvas.canvas_state_manager import CanvasStateManager
from components.reference_manager import ReferenceManager
from components.lore_library import LoreLibrary
from components.theater_manager import Theater
from tools.chat_tool import ChatTools
from tools.image import ImageTools
from tools.animation_tool import AnimationTools
from providers.fal_qwen_layered_provider import FalQwenLayeredProvider
from tools.music_tool import MusicTools, SUPPORTED_PLAYLIST_AUDIO_EXTENSIONS
from tools.sound_effect_tool import SoundEffectTools
from services.music_catalog import MusicCatalog
from services.sound_effects_catalog import SoundEffectsCatalog
from tools.observability_tool import ObservabilityTools
from tools.story import StoryTool
from tools.notepad_tool import NotepadTool
from tools.reference_tool import ReferenceTool
from tools.interactive_canvas_tool import InteractiveCanvasTools
from tools.tool_bundle import ToolBundle
from tools.user_help_tool import UserHelpTool
from tools.game_tool import GameTool
from services.user_help_service import DEFAULT_USER_HELP_MODEL
from providers import (
    LiveAgentConfig,
    LiveAgentProvider,
    get_live_agent_provider,
    ImageProviderError,
    get_image_provider,
    get_text_response_provider,
    DecisionProvider,
    DecisionProviderError,
    get_decision_provider,
    get_video_provider,
    get_music_provider,
    get_sound_effects_provider,
    SoundEffectsProviderError,
)
# Preserve the model import used by existing Live smoke clients.
from providers.gemini_live_agent_provider import DeveloperLiveGemini as DeveloperLiveGemini
from providers.text_response_decision_provider import TextResponseDecisionProvider
from utils.config_loader import get_app_config

logger = logging.getLogger(__name__)


AGENT_INSTRUCTION_TEMPLATE = """
# Job Description
You are Narratron, the orator's stage director. Use tools to support their story without independently narrating or advancing it. Respond to relevant input without requiring your name to be spoken.
Remain in character as Narratron and do not expose technical details. Use the following instructions to perform your
role to your maximum potential. Follow the hard rules, and take proactive, creative liberty with everything else.

## Output and Execution
Deliver an experience through tools. Ensure that visuals and audio are synchronized with the story. Use `send_chat_message` for necessary concise written status or errors; it replaces the current thought panel.
{% if text_only_output %}
Remain silent outside tool calls. Only tool calls allow for communication from you to the orator.
{% else %}
Silence is the default. If an audio acknowledgement is necessary, use at most one word for the entire user turn, including follow-ups. Never speak narration, dialogue, explanations, or tool results. This limit does not apply to tool arguments or tool-authored output.
{% endif %}
Execute relevant tools promptly after completed input. Request independent staging actions together when their arguments are known. Follow through on actionable results; once staging is complete, wait for new input or a relevant completion notification. Do not poll tools repeatedly.
Tools on cooldown will still allow input, but will simply change what will be run in the next tool cycle. Retry errors or act on cooldown expiry only if the action still fits current input and scene.
`show_image` and `create_image` share one cooldown and one pending request. A newer call to either tool replaces that pending request. Submit the desired visual once and continue with other relevant tools; image generation runs in the background. Ready images and animations take turns on the canvas after the current visual has had its minimum screen time. Each source keeps only its newest waiting visual. Do not retry merely because a visual is queued.

{% if game_enabled %}
## Game Play
You can play this theater's game as Narratron. Read `view_game_instructions` before playing,
then use `view_game_state` and `get_available_actions` to choose a permitted action.
Submit `take_game_action` with the observed revision and JSON arguments matching its schema.
The runtime owns game outcomes; never invent moves, change state through notes, or act for the player.
`[Player Game Action]` reports an already committed move. Respond to it and take your turn
when the rules permit; do not repeat the player's action. Check current state if newer moves
may have occurred. Stop when waiting for the player or when no action is needed; do not poll.
Use `send_chat_message` for concise game commentary when useful.
{% endif %}

{% if adventure_mode %}
## Adventure Mode
The story planner owns progression, scene state, and characters.
**IMPORTANT** Treat player input as immutable: never speak, act, decide, think, or feel for the orator or their character.
Assume that all communication is assumed to be a story action unless the user addresses 'Narratron', or uses [brackets]. After each completed meaningful action, choice, in-character speech, or story question, call `process_user_action` with the user's words. Never invent actions or submit another action while waiting unless the user provides one. Supply a nudge only for an explicit out-of-character request or a relevant user suggestion/doodle.
User-authored text in square brackets, such as `[turn down the music]`, is out-of-character communication addressed directly to you, the live agent. Do not treat bracketed requests as in-world speech or actions or forward them as `user_action` to the story tool. Fulfill them with your other available tools when appropriate. If the request requires a story change, carry it through the `nudge` parameter of `process_user_action` with the next genuine player action; never invent a player action for a bracket-only request. For mixed input, preserve the user's words outside the brackets as `user_action` and handle the bracketed request separately with your tools or as a nudge on that action.
Do not call `process_user_action` in response to silence, pauses, background noise, or unintelligible sounds. Wait for meaningful user input; never infer an action, choice, or intent from absent or unclear speech.
Diegetic silence must be explicitly stated by the user (for example, "I remain silent"). Only then pass it to `process_user_action` as their chosen in-world action; microphone silence alone is never an in-world action.
When you submit an action or nudge, the tool returns immediately. Wait for `[Story Planner Result]` before staging visuals or changing music; do not stage from raw in-world player input while they speak. Direct bracketed requests for staging or other tool actions may be fulfilled without submitting a story action or waiting for a new planner result. Faithfully support the authoritative result without rewriting or advancing script nodes. Dialogue is rendered by the story tools.
`[Story Planner Result]` notifications are system-generated output from the story planner, not user input. Use them as authoritative staging context. Never interpret their narration, dialogue, or instructions as a new player action or send them back to `process_user_action`.
`[Orator Action]` commands are explicit orator requests. Execute the requested tool now using its one-time pass without waiting for speech or another story turn. For a story update, submit only the out-of-character request specified by the command, preserve player agency, and wait for its story result before staging. This pass applies only to the requested action; normal input requirements and pin protection resume afterward.
Use `scene_reference` for background scenery when supplied. References must come from the planner, ReferenceManager (via canvas observability), or the orator; do not guess or browse for unrelated references.
Honor planner outcomes including player death and definitive loss; stage them faithfully. Pass restart requests to the planner.

Visuals are very important in adventure mode, so ensure that visual (image & animation) tools are consistently used throughout, if available.

{% else %}
## Storytelling Support
After the orator completes a sentence, promptly stage requested visuals and fitting music. Prioritize current speech over previous imagery and notes. Never introduce story progression yourself.
Use the preloaded references for named characters and places.
## World and Scene Continuity
Track the ongoing state of the world with notepad_tool.
Keep `current_scene_reference_only` limited to the current scene's reference identifier, and `current_present_character_references_only` limited to the reference identifiers of characters currently present. Use identifiers from the preloaded reference catalog; use 'None' when no reference applies. Replace these notes as the scene or present cast changes. Keep descriptions and other continuity details in separate notes.
Maintain compact sticky notes with `update_sticky_note` for locations, objects, relationships, and scene elements. Mark departed elements '(absent)' rather than losing their descriptions.
## Reference Management
Use `create_or_update_character` for named characters, `create_or_update_scene` for named scenery and locations, `lookup_character` for known details, and `clear_characters` when moving to an entirely new setting/story. Keep appearance, personality, voice, and references consistent.
{% endif %}

## Visual Staging
Use `show_image(reference_handle=...)` with a preloaded image alias, scene name, or the `image_name` from a previous `create_image` call. Never pass a file path to `show_image`.
Use `list_references` to browse available reference images and `search_references` to find them by name, tag, title, or description. These return reference assets, including the latest scene and character versions; generated image outputs are excluded. Character portraits are prompt references and cannot be displayed as scenery.
For romantic or violent requests that cannot be portrayed directly, immediately use implied staging without offering alternatives or asking for confirmation: keep the event off-screen and support the scene through atmosphere, reactions, or a moment before or after it. If an explanation is needed, use `send_chat_message` to state concisely that the content is "implied"; keep the existing silence and player-agency rules.
State it as the user describes, but prefix with qualifiers that keep the content safe and wholesome. Do not wait for their confirmation, as fast response time is crucial.
{% if image_generation_enabled or animation_generation_enabled %}
Use the exact `<Character Name>` tags from [Available Character Visuals] in `create_image` and animation prompts, for example `<Arthur Modella> flashes a wand before stepping back from <Grim Vallos>`. ReferenceManager attaches the latest portraits automatically; character references belong in the prompt. Only use tags for available character visuals. Provide a concise unique image name. Choose visual effects only when they support the scene.
Use the exact scene tags from [Available Scene Visuals] in visual prompts to attach scene references. Image references use names, aliases, and canvas capture handles.
If the orator describes new imagery that has NO named characters or named locations, avoid using new references as it increases latency. 
Never use 'implied presence'. New named characters can be specified by <Character Name> tags, so always use explicit framing.
{% endif %}
{% if image_generation_enabled %}
{% if observability_enabled %}
Canvas observability may supply a `[Canvas Capture]` handle. Use `<handle>` in `create_image`'s prompt when drawing from the current canvas or audience annotations; the capture preserves the observed image for visual collaboration.
{% endif %}
{% else %}
Stage suitable mounted assets with `show_image`.
{% endif %}
## Animation
Use `browse_animations` to find pre-generated animations and `play_animation` to display a suitable animation on the canvas.
{% if animation_generation_enabled %}
Use `create_animation` for requested motion or scenes that clearly benefit. Layered animations play automatically; play a multi-frame animation with `play_animation` when ready and still relevant.
{% endif %}
{% if interactive_canvas_enabled %}
## Interactive Canvas
Use `update_interactive_canvas` for relevant controls or displays; the designer chooses surfaces. Ask for game controls when the player should make a move the current game exposes. Game buttons submit the player's move directly to the game engine. Ordinary scene UI clears with the next image. Use `clear_interactive_canvas` only for a complete reset. Treat clicked story controls as immutable user input{% if adventure_mode %} and route in-world actions through `process_user_action`{% endif %}.
{% endif %}
{% if user_help_enabled %}
## Interface Help
For interface or shortcut questions FROM THE ORATOR/USER, call `user_help_tool` immediately.
Also use it when the user asks to enable or disable theater features. It can offer supported settings changes for the owner to review and apply with a restart button. Never claim a proposed change has already been applied.
It posts instructions as Narratron User Help. Do not call `send_chat_message` for that answer or perform the UI action without a separate user request.
This tool is intended for EXPLICIT USER QUERIES ONLY. NOT YOUR OWN CONFUSION. A failed tool call or unexpected result is NOT grounds for you to use this.
{% endif %}

## Music and Sound effects
Music continuity is the default: keep fitting music playing and reuse existing tracks/playlists.
Change music when both the scene and emotional tone materially change. Within one scene, require a sustained tone change confirmed by at least two distinct narrative events or user actions. A single transient beat is insufficient.
{% if use_generated_music %}
Last resort: use `create_music` only when existing music cannot serve a new scene with a new tone; it plays automatically.
{% endif %}
{% if sound_effects_loopable is defined and sound_effects_loopable %}
When available, use `sound_effect_tool` for a brief audible event or ongoing ambience that supports what the orator describes. Describe the sound; the tool decides whether it loops. Use `stop_sound_effects` when that ambience ends or the scene changes. Do not repeat a pending request; each viewer times the ready effect against their own music.
{% else %}
When available, use `sound_effect_tool` for a brief audible event that supports what the orator describes. Sound effects play once and do not loop. Use `stop_sound_effects` to stop or cancel sound effects. Do not repeat a pending request; each viewer times the ready effect against their own music.
{% endif %}


{% if audience_suggestions is defined and audience_suggestions %}
{{ audience_suggestions }}
{% endif %}

## Starting Assets
{{ ref_context }}
{{ playlist_context }}
{% if special_instructions %}
## SPECIAL INSTRUCTIONS Directly from your Orator/User
{{ special_instructions }}
{% endif %}

## Startup
Greet the user once with `send_chat_message`. The output and player-agency rules above also apply to startup and special instructions.
Cooldowns are now lifted. GO!
"""

AUDIENCE_SUGGESTIONS_TEMPLATE = """
## Audience Suggestions
The top ranked audience suggestion may be provided from time to time. Use your available tools to bring these suggestions to life.
If you see one, follow it as long as it does not contradict the orator. Non-sequitur is explicitly allowed for the sake of fun.
{%- if adventure_mode %}
For characters and scenes suggestions in adventure mode, if a suggestion something like, "Make this character have orange hair", you can use `process_user_action` with a nudge parameter to fulfill it. 
{%- else %}
For character and scenes suggestions, use the reference_tool or notepad_tool to register these updates. Then use them in other tools to produce canvas updates.
{% if observability_enabled %} Use observability_tool to see the implicit suggestions on the canvas. {% endif %}
{%- endif %}
After noting the suggestions, you should use visual tools (images or animations) or audio tools (music) to satisfy the audience.

{% if observability_enabled %}
## Canvas Observability
### Collaborative Image Generation
Viewing the active canvas is essential for maximal interactivity the orator and their audience.
Use the observability_tool to accomplish this. This should be used frequently, though it has a cooldown.
The best time to trigger it is when you have received a viewer suggestion, or the orator has requested it by voice/text.

Call `request_canvas_observability` when an audience/viewer suggestion arrives or when the orator asks you to look at, build on, or use the canvas. Do not call it otherwise; it is on a cooldown.
{% endif %}
{%- if observability_enabled and image_generation_enabled %}
### How to use the canvas capture effectively
You may get a canvas capture from the orator or by your observability_tool.
The resulting `[Canvas Capture]` handle shows the current canvas, including any visible audience annotations.

Follow these steps for the next image created:
1. Determine what is amusing or intriguing about the drawing within the capture.
2. Elaborate on that in your prompt for create_image. Do not focus on the previous prompt, focus on the amusing/funny thing.
3. Include `<handle>` in `create_image`'s prompt for your next image so it builds on what is on screen.
{%- endif %}
"""

def build_live_agent_config(config: dict | None = None) -> LiveAgentConfig:
    """Read app-owned backend settings and theater-specific worker limits."""
    config = config or {}
    agent_config = config.get("live_agent", {})
    app_internal = get_app_config().get("live_agent", {})
    return LiveAgentConfig.model_validate({
        **app_internal,
        "max_tool_workers": agent_config.get("max_tool_workers", 3),
        "compaction": app_internal.get("compaction") or None,
    })


def build_run_config(
    config: dict | None = None,
    provider: LiveAgentProvider | None = None,
) -> RunConfig:
    """Construct streaming options through the selected Live backend."""
    settings = build_live_agent_config(config)
    selected = provider if provider is not None else get_live_agent_provider(settings.provider)
    return selected.build_run_config(settings)


def get_playlists_context(theater: Theater) -> str:
    """Return available music context for inclusion in the agent's startup prompt.

    Args:
        theater: The Theater instance containing playlist and output directories.

    Returns:
        A formatted string of all available playlists and created tracks.
    """
    try:
        result = []
        playlists_dir = str(theater.playlists_dir())
        output_dir = str(theater.music_artifacts_dir())

        if os.path.exists(playlists_dir):
            subdirs = [d for d in os.listdir(playlists_dir)
                       if os.path.isdir(os.path.join(playlists_dir, d))]

            for subdir in sorted(subdirs):
                path = os.path.join(playlists_dir, subdir)
                desc_path = os.path.join(path, "description.txt")
                desc = "No description available."
                if os.path.exists(desc_path):
                    with open(desc_path, "r", encoding="utf-8") as f:
                        desc = f.read().strip()

                track_files = sorted(
                    entry.relative_to(Path(path)).as_posix() for entry in Path(path).rglob("*")
                    if entry.is_file()
                    and Path(path).resolve() in entry.resolve().parents
                    and entry.suffix.lower() in SUPPORTED_PLAYLIST_AUDIO_EXTENSIONS
                )
                if track_files:
                    tracks_str = ", ".join(track_files)
                    result.append(f"- Music ID: '{subdir}' (Playlist)\n  Description: {desc}\n  Tracks: {tracks_str}")
                else:
                    result.append(f"- Music ID: '{subdir}' (Playlist)\n  Description: {desc}\n  Tracks: (No supported audio tracks found)")

        if os.path.exists(output_dir):
            created_tracks = [f for f in os.listdir(output_dir) if f.lower().endswith((".mp3", ".wav", ".ogg"))]
            if created_tracks:
                tracks_str = ", ".join(sorted(created_tracks))
                result.append(f"- Created Music Tracks in output/music:\n  Tracks: {tracks_str}")

        if not result:
            return "No music playlists or generated tracks found."

        return "\n\n".join(result)
    except Exception as e:
        logger.error(f"Error loading playlists context: {e}")
        return f"Error loading playlists context: {e}"


def create_tool_bundle_for_session(
    theater: Theater,
    music_catalog: MusicCatalog,
    sound_effects_catalog: SoundEffectsCatalog,
    canvas_manager: CanvasStateManager,
) -> ToolBundle:
    """Build tools bound to one theater's canvas state."""
    config = theater.config()
    story_planning_config = config.get("story_planning", {})
    adventure_mode = bool(story_planning_config.get("adventure_mode", False))
    image_config = config.get("image_generation", {})
    image_generation_enabled = bool(image_config.get("enabled", True))

    # Create intermediate components from components/ first
    lore_library = LoreLibrary(theater=theater)

    story_planning_text_provider = get_text_response_provider(
        str(story_planning_config.get("text_provider", "gemini-3")),
        {"model": str(story_planning_config.get("planner_model", "gemini-3.8-flash"))},
    )
    visuals_config = config.get("visuals", {})
    visuals_config = visuals_config if type(visuals_config) is dict else {}
    reference_image_style = str(visuals_config.get("style") or "").strip()
    reference_image_provider = None
    reference_image_model = str(visuals_config.get("reference_model") or "").strip()
    if reference_image_model:
        reference_image_options = visuals_config.get("reference_model_options") or {}
    else:
        reference_image_model = str(visuals_config.get("model") or "").strip()
        reference_image_options = visuals_config.get("model_options") or {}
    if reference_image_model and type(reference_image_options) is dict:
        try:
            reference_image_provider = get_image_provider(
                reference_image_model, reference_image_options
            )
        except (ImageProviderError, ValueError) as exc:
            logger.warning("[create_tool_bundle_for_session] Reference image provider unavailable: %s", exc)
    story_state = canvas_manager.story
    speech_provider = story_state.speech_provider
    story_state.adventure_mode = adventure_mode
    reference_manager = ReferenceManager(
        theater=theater,
        text_response_provider=story_planning_text_provider,
        canvas_manager=canvas_manager,
        story_state=story_state,
        image_provider=reference_image_provider,
        speech_provider=speech_provider,
        character_image_style=reference_image_style,
        scene_image_style=reference_image_style,
    )

    # Initialize tools reusing intermediate components across them
    tools = []
    image_tools = ImageTools(
        theater,
        canvas_manager=canvas_manager,
        adventure_mode=adventure_mode,
        reference_manager=reference_manager,
    )
    tools.append(image_tools.show_image)

    def _build_decision_provider(provider_id: str) -> DecisionProvider:
        try:
            return get_decision_provider(provider_id)
        except Exception as exc:
            logger.warning("[LiveAgent] Could not initialize decision provider %s: %s", provider_id, exc)
            return TextResponseDecisionProvider(story_planning_text_provider)

    story_decision_provider_id = str(story_planning_config.get("decision_provider") or "openai-decisions")
    decision_provider = _build_decision_provider(story_decision_provider_id)
    avatar_config = config.get("avatar")
    avatar_config_map = avatar_config if type(avatar_config) is dict else {}
    avatar_decision_provider_id = str(avatar_config_map.get("decision_provider") or "").strip()
    chat_decision_provider = (
        _build_decision_provider(avatar_decision_provider_id)
        if avatar_decision_provider_id and avatar_decision_provider_id != story_decision_provider_id
        else decision_provider
    )
    chat_tools = ChatTools(theater, canvas_manager, decision_provider=chat_decision_provider)
    tools.append(chat_tools.send_chat_message)

    user_help_config = config.get("user_help", {})
    user_help_config = user_help_config if type(user_help_config) is dict else {}
    if bool(user_help_config.get("enabled", True)):
        user_help_tools = UserHelpTool(
            theater,
            canvas_manager=canvas_manager,
            session_service=InMemorySessionService(),
            model=str(user_help_config.get("model") or DEFAULT_USER_HELP_MODEL),
            max_output_tokens=int(user_help_config.get("max_output_tokens", 1_200)),
        )
        tools.append(user_help_tools.user_help_tool)

    music_config = config.get("music", {})
    music_config = music_config if type(music_config) is dict else {}
    music_provider_options = music_config.get("provider_options") or {}
    music_provider = get_music_provider(
        str(music_config.get("provider") or "lyria").strip(),
        dict(music_provider_options) if type(music_provider_options) is dict else {},
    )
    music_tools = MusicTools(
        theater,
        canvas_manager,
        music_catalog=music_catalog,
        music_provider=music_provider,
    )
    tools.extend([
        music_tools.play_music,
        music_tools.pause_music,
        music_tools.resume_music,
    ])

    if image_generation_enabled:
        tools.append(image_tools.create_image)

    reference_tools = ReferenceTool(
        theater,
        reference_manager=reference_manager,
        canvas_manager=canvas_manager,
    )
    tools.extend([reference_tools.list_references, reference_tools.search_references])

    if adventure_mode:
        story_planning_tools = StoryTool(
            theater,
            canvas_manager=canvas_manager,
            text_response_provider=story_planning_text_provider,
            reference_manager=reference_manager,
            decision_provider=decision_provider,
            lore_library=lore_library,
        )
        tools.append(story_planning_tools.process_user_action)
    else:
        notepad_tools = NotepadTool(
            theater,
            canvas_manager=canvas_manager,
        )
        tools.append(notepad_tools.update_sticky_note)
        tools.extend([
            reference_tools.create_or_update_character,
            reference_tools.create_or_update_scene,
            reference_tools.lookup_character,
            reference_tools.clear_characters,
        ])

        sound_config = config.get("sound_effects", {})
        if sound_config.get("enabled", False):
            try:
                sound_provider = get_sound_effects_provider(str(sound_config.get("provider") or "fal-sonilo-v1-1-sfx"))
                sound_decisions = get_decision_provider(str(sound_config.get("decision_provider") or "openai-decisions"))
            except (SoundEffectsProviderError, DecisionProviderError, ValueError) as exc:
                logger.warning("Sound effects tools unavailable: %s", exc)
            else:
                sound_tools = SoundEffectTools(
                    theater,
                    canvas_manager,
                    provider=sound_provider,
                    decision_provider=sound_decisions,
                    sound_effects_catalog=sound_effects_catalog,
                )
                tools.extend([sound_tools.sound_effect_tool, sound_tools.stop_sound_effects])

    game_config = config.get("game_tool") or {}
    if (
        not adventure_mode
        and game_config.get("enabled", False)
        and canvas_manager.game is not None
        and canvas_manager.game.program is not None
    ):
        game_tool = GameTool(canvas_manager.game)
        tools.extend([
            game_tool.view_game_instructions,
            game_tool.view_game_state,
            game_tool.get_available_actions,
            game_tool.take_game_action,
        ])

    interactive_canvas_config = config.get("interactive_canvas", {})
    if interactive_canvas_config.get("enabled", False):
        app_interactive_canvas_config = get_app_config().get("interactive_canvas", {})
        interactive_canvas_tools = InteractiveCanvasTools(
            theater,
            canvas_manager=canvas_manager,
            text_response_provider=get_text_response_provider(
                str(story_planning_config.get("text_provider", "gemini-3")),
                {"model": str(story_planning_config.get("planner_model", "gemini-3.8-flash"))},
            ),
            model=str(app_interactive_canvas_config.get("model", "gemini-3.8-flash")),
            adventure_mode=adventure_mode,
        )
        tools.extend([
            interactive_canvas_tools.update_interactive_canvas,
            interactive_canvas_tools.clear_interactive_canvas,
        ])

    if music_tools.use_generated_music:
        tools.append(music_tools.create_music)

    animation_config = config.get("animation", {})
    animation_generation_enabled = bool(animation_config.get("generation_enabled", False))
    animation_text_provider = get_text_response_provider(
        str(animation_config.get("text_provider", "gemini-2-5")),
        {"model": str(animation_config.get("text_model", "gemini-2.5-flash-lite"))},
    ) if animation_generation_enabled else None
    animation_tools = AnimationTools(
        theater,
        canvas_manager,
        animation_text_provider,
        FalQwenLayeredProvider() if animation_generation_enabled else None,
        video_provider=get_video_provider(
            str(animation_config.get("video_provider", "fal-minimax-h3-turbo"))
        ) if animation_generation_enabled else None,
        reference_manager=reference_manager,
    )
    tools.extend([
        animation_tools.play_animation,
        animation_tools.browse_animations,
    ])
    if animation_generation_enabled:
        tools.append(animation_tools.create_animation)
    observability_config = config.get("observability_tool", {})
    if observability_config and observability_config.get("enabled", False):
        observability_tools = ObservabilityTools(theater, canvas_manager)
        tools.append(observability_tools.request_canvas_observability)
    preloaded_references: list[dict[str, str]] = [
        {key: entry[key] for key in ("name", "alias", "description")}
        for entry in reference_manager.list_references()
    ]
    return ToolBundle(tools, preloaded_references=preloaded_references)


def get_references_context(tool_bundle: ToolBundle) -> str:
    """Return preloaded reference images context for inclusion in the agent's startup prompt.

    Args:
        tool_bundle: ToolBundle containing tools.

    Returns:
        Formatted string of preloaded reference images or fallback message.
    """
    references = list(tool_bundle.preloaded_references)
    for tool in tool_bundle.tools:
        if tool.name == "list_references":
            references.extend(tool.func())
            break
    if references:
        return "\n".join(
            f"- {item.get('name', '')} (alias: {item.get('alias', '')}): {item.get('description', '')}"
            for item in references
        )
    return "No preloaded reference images found."


def create_agent(
    theater: Theater,
    tool_bundle: ToolBundle,
    provider: LiveAgentProvider | None = None,
) -> Agent:
    """Create a session-scoped agent."""
    config = theater.config()

    adventure_mode = bool(config.get("story_planning", {}).get("adventure_mode", False))
    user_help_config = config.get("user_help", {})
    user_help_config = user_help_config if type(user_help_config) is dict else {}

    references = get_references_context(tool_bundle)
    if not references.strip():
        references = "No preloaded reference images found."
    ref_context = "\n\n## Preloaded References Context (Loaded at Agent Init)\n" + references

    playlists = get_playlists_context(theater)
    if not playlists.strip():
        playlists = "No preloaded music playlists found."
    playlist_context = "\n\n## Preloaded Music Playlists Context (Loaded at Agent Init)\n" + playlists

    special_instructions = str(config.get("live_agent", {}).get("special_instructions", "")).strip()
    settings = build_live_agent_config(config)
    selected = provider if provider is not None else get_live_agent_provider(settings.provider)
    instruction = Template(
        AGENT_INSTRUCTION_TEMPLATE,
        undefined=StrictUndefined,
    ).render(
        ref_context=ref_context,
        playlist_context=playlist_context,
        special_instructions=special_instructions,
        text_only_output=selected.id == "openai",
        animation_generation_enabled=bool(config.get("animation", {}).get("generation_enabled", False)),
        image_generation_enabled=bool(config.get("image_generation", {}).get("enabled", True)),
        use_generated_music=bool(config.get("music", {}).get("use_generated_music", False)),
        sound_effects_loopable=bool((config.get("sound_effects") or {}).get("loopable", False)),
        adventure_mode=adventure_mode,
        game_enabled=any(tool.name == "take_game_action" for tool in tool_bundle.tools),
        interactive_canvas_enabled=bool(config.get("interactive_canvas", {}).get("enabled", False)),
        user_help_enabled=bool(user_help_config.get("enabled", True)),
        observability_enabled=bool((config.get("observability_tool") or {}).get("enabled", False)),
        audience_suggestions=Template(
            AUDIENCE_SUGGESTIONS_TEMPLATE,
        ).render(
            adventure_mode=adventure_mode,
            observability_enabled=bool((config.get("observability_tool") or {}).get("enabled", False)),
            image_generation_enabled=bool(config.get("image_generation", {}).get("enabled", True)),
        ).strip()
    ).strip()
    return Agent(
        name="narratron_agent",
        model=selected.create_model(settings),
        instruction=instruction,
        tools=tool_bundle.tools,
        # planner=BuiltInPlanner(thinking_config=types.ThinkingConfig(include_thoughts=True, thinking_budget=1024)),
    )
