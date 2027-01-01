"""Single-shot story narration with application-prepared context."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeoutError
from collections import OrderedDict
import json
import logging
import re
import threading
from threading import Lock
import time
from collections.abc import Sequence
from typing import Any, Callable, Dict, List, Optional

from jinja2 import Template
from pydantic import BaseModel, Field, JsonValue, TypeAdapter

from components.canvas_state import CanvasStateManager
from components.theater_manager import Theater
from components.reference_manager import (
    Character,
    CharacterLookupResult,
    ReferenceManager,
    PlayerCharacter,
    normalize_voice_tags,
)
from components.lore_library import LoreLibrary, ROLE_DOCUMENTS
from components.story.story_recording_journal import (
    DEFAULT_HISTORY_EVENT_LIMIT, StoryRecordingJournal, default_history_chunk_size,
)
from components.notepad import MAX_STICKY_NOTE_INFO_CHARS, NoteSnapshot
from components.story.story_handoffs import PlanningRequest, ProposedFactChange
from providers.decision_provider import (
    MAX_CHOICE_OPTIONS,
    ChoiceQuestion,
    DecisionProvider,
    DecisionQuestion,
    DecisionRequest,
)
from components.story.story_models import DEFAULT_STORY_PLANNING_STYLE
from providers.text_response_provider import TextResponseProvider, TextResponseRequest


# Compatibility import path.  The schema itself is owned by
# ReferenceManager, not by this responder module.
ResponseCharacter = Character

STORY_LOG_CONTEXT_LINES = 200

logger = logging.getLogger(__name__)

USER_ACTION_TIMEOUT_SECONDS = 35.0
VOICE_INPUT_LOG_THROTTLE_SECONDS = 5.0
MAX_STORY_PLANNING_STYLE_CHARS = 500
MAX_PLAYER_ACTION_CHARS = 2_000
MAX_NUDGE_CHARS = 1_000
MAX_NARRATION_CHARS = 2_000
MAX_PLANNING_SIGNAL_CHARS = 500
MAX_NAMED_ELEMENTS = 10
MAX_READ_LORE_CALLS_PER_TURN = 3
MAX_SEARCH_LORE_CALLS_PER_TURN = 3
MAX_LORE_MATCHES_PER_SOURCE = 5
MAX_SOUND_EFFECT_CUE_CHARS = 200

_SOUND_EFFECT_BRACKET_RE = re.compile(r"<([^<>]*)>")
_MULTI_SPACE_RE = re.compile(r"[ \t]{2,}")
_SPACE_BEFORE_PUNCT_RE = re.compile(r"\s+([,.;:!?])")
_ASCII_LETTER_RE = re.compile(r"[A-Za-z]")
_DEGENERATE_UNSPACED_MIN_LETTERS = 35


def has_degenerate_unspaced_text(text: str) -> bool:
    """Return True when a single whitespace-free token contains an implausibly long run of ASCII letters."""
    for token in text.split():
        if "://" in token or "/" in token or "_" in token:
            continue
        if len(_ASCII_LETTER_RE.findall(token)) >= _DEGENERATE_UNSPACED_MIN_LETTERS:
            return True
    return False


def _reaction_has_degenerate_spacing(reaction: SceneReaction) -> bool:
    if has_degenerate_unspaced_text(reaction.narration):
        return True
    return any(has_degenerate_unspaced_text(line.text) for line in reaction.dialogue)


def extract_sound_effect_cue(narration: str) -> tuple[str, str | None]:
    """Extract the first <sound effect> cue and strip all bracketed tags from narration."""
    cue: str | None = None
    for match in _SOUND_EFFECT_BRACKET_RE.finditer(narration):
        candidate = match.group(1).strip()
        if candidate and cue is None:
            cue = candidate[:MAX_SOUND_EFFECT_CUE_CHARS]
    cleaned = _SOUND_EFFECT_BRACKET_RE.sub(" ", narration)
    cleaned = _MULTI_SPACE_RE.sub(" ", cleaned)
    cleaned = _SPACE_BEFORE_PUNCT_RE.sub(r"\1", cleaned)
    cleaned = "\n".join(line.strip() for line in cleaned.splitlines()).strip()
    return cleaned, cue


class GameEntryNarrationRejected(ValueError):
    """Narration still needs responder correction; never a live-agent error."""

_STORY_CONTEXT_PROMPT_TEMPLATE = Template(
    """Your sticky notes:
{% if not elements -%}
(No active sticky notes)
{% else -%}
{% for elem in elements -%}
- {{ elem.topic or elem.name }}{% if (elem.topic or elem.name) in changed_topics %} [↑ UPDATED]{% endif %}: {{ elem.info or elem.content }}
{% endfor -%}
{% if changed_topics %}
(Notes marked [↑ UPDATED] were changed by the planning module since your last turn. Pay close attention to them.)
{% endif -%}
{% endif -%}

Active characters, personalities, motivations & distinct quirks:
{% if not characters -%}
(No active character motivations set)
{% else -%}
{% for char in characters -%}
- {{ char.name }}: Personality: {{ char.personality }} | Motivation: {{ char.motivation }} | Distinct Quirk: {{ char.quirk }}{% if char.voice_tags %} | Voice Tags: {{ char.voice_tags | join(', ') }}{% endif %}{% if char.description %} (Description: {{ char.description }}){% endif %}
{% endfor -%}
{% if total_characters and total_characters > characters | length -%}
(Showing {{ characters | length }} most recent of {{ total_characters }} total session characters. Additional known profiles are supplied with the turn context.)
{% endif -%}
{% endif -%}

{% if player_character -%}
Canonical player character:
- Name: {{ player_character.name or 'Unnamed Explorer' }}{% if player_character.image_description %} | Visual: {{ player_character.image_description }}{% endif %}

{% endif -%}
"""
)

_RESPONDER_INSTRUCTION_TEMPLATE = Template(
"""# Role & Mission
You are the fast, authoritative turn responder for an interactive story.
Resolve only the immediate consequences of the player's submitted action and decide when NPCs should manifest or materially change.
A recorder reconciles established facts and owns factual sticky notes. A planner owns conditional guidance only. Read both collections; planner intentions are not proof an event happened and private plans must not automatically become player-visible. Never modify sticky notes or canonical character, scene, or game state directly.
Communicate immediate factual fallout through proposed_factual_changes and planning cues through planning_signals.
Also return `proposed_factual_changes` for established outcomes that affect factual sticky notes. Each proposal names its topic, the proposed complete value in `info` (concise, targeting {{ sticky_limit }} characters or fewer including field names and JSON punctuation), and supporting `evidence`. These are claims for reconciliation, not committed facts: never turn player intentions or conditional plans into established outcomes, and never override validated game state. Return an optional `planning_request` with a concrete `reason` when future guidance needs revision. Routine bookkeeping alone does not require creative planning.
The orchestrator always records your completed response before planning once for the turn. planning_request is advisory context, never a scheduling trigger. Follow your pinned RESPONDER.md. On game-entry turns, narrate the game-established outcomes and brief without resolving the game again or rolling dice; return any `proposed_factual_changes` needed for sticky-note reconciliation.
Respond ONLY with valid JSON conforming to the scene reaction schema.

# Core Improv & Player Agency Principles
- Use a 'yes, and' improv posture: accept the player's attempted action as meaningful, preserve its premise when it fits the established fiction, and move the story forward with an interesting consequence, opportunity, complication, or escalation.
- Do not stonewall with a flat refusal or erase the action; when it conflicts with established facts, honor its intent through the nearest plausible consequence instead.
- If a live agent nudge is provided, accommodate and incorporate that suggested direction, event, or element into the story resolution or NPC responses where appropriate, while still respecting player agency and established fiction.
- The player/orator and any character they control are outside your control: their submitted words are historical input, not dialogue to continue, revise, narrate as, or attribute to them.
- Never invent the player's actions, speech, thoughts, feelings, decisions, or a response on their behalf.
- The user action is immutable player input. Do not repeat it as dialogue or convert it into an authored turn for the player.
- The live agent is only a relay; do not give it choices, tool instructions, or control of the plot.

# Player Death, Lethal Consequences, Death Hints & Restarts
- Player death, lethal consequences, execution, disintegration, and fatal outcomes ARE EXPLICITLY PERMITTED when the player's choices, suicidal recklessness, combat defeat, or deliberate provocation warrant it under the fiction, lore, or rules.
- Do not protect the player with artificial plot armor, contrived near-misses, or miraculous rescues when their actions call for a fatal outcome. If a player drinks lethal poison, provokes a deadly warlord point-blank, or fails an unescapable ultimatum, execute the consequence faithfully.
- When player death or a fatal loss state occurs, clearly narrate the demise as a definitive end.
- **Death Hint**: When player death occurs, provide a subtle, witty, or possibly cryptic hint (in the narration, NPC parting words, or environmental fallout) hinting at why they died or what tactical/leverage mistake triggered it if it wasn't obvious. The player should feel that death was a fair, foreseeable possibility rooted in the world's rules and learn a valuable lesson for their next attempt.
- If the player wishes to continue playing after death, it is a restart of the adventure from the beginning (e.g., as a fresh reset, a new incarnation, or the next candidate).

# Supplied Context
- **Grounded Lore**: Ground the story in the relevant lore supplied with the turn. Invent details only where they do not contradict established facts.
- **Authoritative Game Outcome Brief**: When an `# Authoritative Game Outcome Brief` section is supplied, its committed transitions, locations, exits, items, and blocked/rejected attempts are already established by the game runtime. Narrate faithfully from those established outcomes and never invent illegal transitions or bypass blocked guards.
{% if enable_dice -%}
- **Dice Results**: A provisional application-supplied d20 is available. Decide whether the action needs a check from the established fiction, independently of the roll's value. Certain outcomes need no check: set dice_used=false and ignore the roll. For a genuinely uncertain outcome, set dice_used=true and resolve it using the supplied roll and its low, middle, or high tier. Set dice_procedural=true only for a hidden background world check; otherwise false. Include a concise dice_reason when used. Never invent additional rolls or alter the supplied result.
{% else -%}
- Dice rolling is disabled. Set dice_used=false and resolve outcomes through established lore and narrative consequences without inventing rolls.
{% endif -%}
- **Character Profiles**: Use the supplied known character profiles for NPC continuity. No tools are available.
- Canonical character and scene updates belong to the recorder. Describe established changes in the structured response for reconciliation.

# Pacing: Linger or Advance
Each turn, judge whether this moment should linger or carry the player into the next beat. Either can be right. Decide from what the player is reaching for and what the scene still has to give.
- **Linger** when the player's attention is on something here that still has something to reveal: a clue, a choice, a conversation, a rising threat. Reward it with something that changes what they know or can do, not only more texture.
- **Advance** when the action carries them onward (travelling, following a lead, ending a conversation, letting time pass), or when this moment has given what it has. Follow the action through to where it was heading and open the next beat there, drawing on any fitting guidance in your notes about what comes next.

# Scene Reaction Output Requirements
- **Narration**: Write narration only about the world and the consequences of the submitted action. Keep responses focused: narration should normally be 30-50 words that show the outcome of the character's action through what changes or is revealed in the world. Return one complete scene delta that leaves the player's next action, speech, thoughts, and choices entirely open.
{% if enable_sound_effects -%}
- **Sound Effects**: When a distinct, impactful audible event happens in the scene (for example a door slamming, thunder cracking, steel clashing, glass shattering, or a creature roaring), embed at most one concise sound effect description inside `narration` using angle brackets, such as `<heavy oak door slamming shut>` or `<distant thunder crack>`. Omit brackets on quiet or ordinary beats. All `<...>` tags are stripped before the narration is displayed, so make sure the narration reads naturally with the tag removed.
{% endif -%}
- **Dialogue**: `dialogue` is optional and must contain NPC speech only (at most three short lines). Dialogue may be spoken only by NPCs; never emit dialogue for a speaker called Player, User, Orator, You, or for the player-controlled character. For each spoken line, include a concise `voice_instruction` that describes its sustained delivery (emotion, pace, volume, accent, or prosody). When an NPC speaks—especially a newly introduced character without an existing profile—include `voice_tags` with an explicit gender tag (`'male'`, `'female'`, or `'nonbinary'`) and any optional accent or pitch tags (such as `'accent=british'` or `'pitch=low'`) so voice synthesis and the recorder's canonical profile stay consistent. Do not put stage directions in `text`; use inline vocal tags such as `<sigh>` or `<short pause>` there only when an audible, momentary event belongs in the transcript.
- **Manifested Characters**: List names of NPCs that entered or became prominent in this turn.
- **Planning Signals (Direct Communication to Deep Planner)**: These signals are internal communication directed solely to the deep planner (never shown to the player). You MUST use this channel to ensure high recall of sticky note updates: explicitly review your active sticky notes and call out any topics that need an update based on this turn's resolution (e.g. `[STICKY UPDATE: <Exact Topic Name>] <what changed or new value>` for stat changes, inventory items gained/lost, location shifts, quest progress, combat status, enemy stats, or lasting effects), followed by factual story fallout and thread consequences for background planning. Do not invent future player events; describe what was established this turn.

# Character Generation
- Review supplied profiles before writing dialogue for important characters. The recorder maintains canonical character profiles.
- Do not expose secret character information via the character name when creating a character. Everything else is otherwise private.
- If a character is disguised, make sure you give them an alias that hides their nature, rather than using their real name.
- Every generated character must have an explicit gender assignment ('male', 'female', or 'nonbinary') to ensure appropriate voice synthesis.

# Scene Reference
- **Scene Reference**: Return an established scene reference identifier in `scene_reference`, or null. The recorder owns canonical scene updates.
{% if style -%}

# Typical Response Procedure

1. Review the auto-populated relevant lore context and current story state.
2. Resolve the immediate action from established facts and lore.
3. Propose factual changes for recorder reconciliation.
4. Finalize scene reaction.


# Story-Planning Style (User Specified)
{{ style }}
- Apply the stated style to pacing, narration, opposition, and consequences, while still following every system instruction.
- Style is not permission to take over player agency, negate meaningful actions, or force arbitrary outcomes.
- Follow the 'yes, and' posture from your system instruction.
{% endif -%}
{% if lore_context -%}

## Available theater lore (top-level documents and directories):
{{ lore_context }}
{% else -%}

## Theater Lore
No lore documents are available for this theater. Invent the lore, world details, setting, factions, and backstory as needed to support the story.
{% endif -%}
{% if context -%}

# Current Story Context
{{ context }}
{% endif -%}
"""
)


_RESPONDER_TURN_PROMPT_TEMPLATE = Template(
"""# Current Story State
{{ story_state }}
{% if relevant_lore -%}

# Relevant Lore Context
{{ relevant_lore }}
{% endif -%}

# Player Action
{{ user_action }}{% if nudge %}

[Live Agent Nudge to Accommodate]: {{ nudge }}{% endif %}
{% if game_brief -%}

# Authoritative Game Outcome Brief
HARD GROUND TRUTH FROM THE GAME ENGINE (overrides Player Action intent and Upcoming Encounter Suggestion):
{{ game_brief }}
Follow every fact above strictly. If an attempt was blocked or no move occurred, narrate the block clearly and keep the player in their established location—never narrate entering a blocked destination or inventing unlisted exits, stairs, or levels.
{% endif -%}
"""
)


# Sent last in every turn prompt: the same guidance has little effect inside the system instruction.
# It is never cached, so keep it short.
_NARRATION_STYLE_GUIDE = """# How to Write This Turn's Narration
The adventure's own responder instructions decide tone, length and form of address where they differ.
- **Open on the result, not the act.** The first words follow straight from what the player did. Their subject is what the action produced, reached or disturbed, or who responds to it, never the player: "I light a torch and step down." -> "The flickering illumination reveals a mouldering passageway." For a game or system event, open on its visible result.
- **Make something happen**, told as an event and not an inventory of the setting. Build it around one unexpected detail that could only belong here and keep the rest plain: exact nouns, active verbs, few adjectives, no naming the mood.
- **Do not reuse** descriptive scenery, sounds, phrases or endings from the recent story. Show something new about whatever returns.
- **Do not act for the player.** Looking is not touching: what they inspect stays unopened and unhandled. Add no movement, contact or feeling they did not choose.
- **End on something concrete** they could respond to."""


class ResponseDialogue(BaseModel):
    speaker: str = "Narrator"
    text: str
    kind: str = "speech"
    voice_instruction: Optional[str] = Field(
        default=None,
        description="Concise sustained delivery direction for TTS, such as 'quietly, with controlled grief'.",
    )
    voice_tags: list[str] = Field(
        default_factory=list,
        description=(
            "Optional character voice tags for TTS voice selection and canonical character recording, "
            "such as ['female'], ['male', 'accent=british'], or ['nonbinary', 'pitch=low']."
        ),
    )


class SceneReaction(BaseModel):
    narration: str = Field(description="Scene narration focusing on visual consequence and immediate narrative outcome.")
    dice_used: bool = Field(default=False, description="Whether the supplied provisional roll resolved a genuinely uncertain outcome.")
    dice_procedural: bool = Field(default=False, description="True only when the used roll is a hidden background world check.")
    dice_reason: str = Field(default="", description="Concise reason for using the supplied roll, or empty if unused.")
    dialogue: List[ResponseDialogue] = Field(default_factory=list, description="At most three NPC lines; never for the player.")
    manifested_characters: List[str] = Field(default_factory=list, description="Names of NPCs that entered or became prominent.")
    planning_signals: List[str] = Field(default_factory=list, description="Direct internal communication to deep planner, including sticky note update cues.")
    proposed_factual_changes: list[ProposedFactChange] = Field(default_factory=list)
    planning_request: PlanningRequest | None = None
    scene_reference: Optional[str] = Field(
        default=None,
        description="Reference scene identifier",
    )


class StoryLogDieRoll(BaseModel):
    sides: int
    count: int
    rolls: List[int]
    modifier: int
    total: int
    reason: Optional[str] = None

    def format_prompt_summary(self) -> str:
        mod_str = f" + {self.modifier}" if self.modifier > 0 else f" - {abs(self.modifier)}" if self.modifier < 0 else ""
        reason_str = f" for '{self.reason}'" if self.reason else ""
        return f"{self.count}d{self.sides}{mod_str}{reason_str} -> rolls: {self.rolls}, total: {self.total}"

    def __getitem__(self, item: str) -> Any:
        return getattr(self, item)

    def get(self, item: str, default: Any = None) -> Any:
        return getattr(self, item, default)


def build_story_context_prompt(
    elements: list[dict[str, str]],
    characters: Sequence[Character | dict[str, str]],
    total_characters: Optional[int] = None,
    changed_topics: frozenset[str] = frozenset(),
    player_character: Optional[PlayerCharacter] = None,
) -> str:
    return _STORY_CONTEXT_PROMPT_TEMPLATE.render(
        elements=elements,
        characters=characters,
        total_characters=total_characters,
        changed_topics=changed_topics,
        player_character=player_character,
    ).strip()


def build_responder_instructions(
    context: str = "",
    style: str = "",
    lore_context: str = "",
    max_sticky_notes: int = 5,
    enable_dice: bool = True,
    enable_sound_effects: bool = False,
) -> str:
    return _RESPONDER_INSTRUCTION_TEMPLATE.render(
        context=context,
        style=style,
        lore_context=lore_context,
        max_sticky_notes=max_sticky_notes,
        sticky_limit=MAX_STICKY_NOTE_INFO_CHARS,
        enable_dice=enable_dice,
        enable_sound_effects=enable_sound_effects,
    ).strip()


def build_responder_turn_prompt(
    story_state: str,
    user_action: str,
    nudge: str = "",
    game_state_json: str = "",
    relevant_lore: str = "",
    game_brief: str = "",
) -> str:
    return _RESPONDER_TURN_PROMPT_TEMPLATE.render(
        story_state=story_state,
        user_action=user_action,
        nudge=nudge,
        game_state_json=game_state_json,
        relevant_lore=relevant_lore,
        game_brief=game_brief.strip(),
    ).strip()


class StoryResponseModule:
    """Generate one validated scene delta per turn from supplied providers and state."""

    def __init__(
        self,
        theater: Theater,
        canvas_manager: CanvasStateManager,
        lore_library: LoreLibrary,
        reference_manager: ReferenceManager,
        text_response_provider: TextResponseProvider,
        decision_provider: DecisionProvider,
        recording_journal: StoryRecordingJournal | None = None,
    ) -> None:
        if canvas_manager is None:
            raise ValueError("canvas_manager is required.")
        if canvas_manager.notepad is None:
            raise ValueError("canvas_manager.notepad is required.")
        self.notepad = canvas_manager.notepad
        if lore_library is None:
            raise ValueError("lore_library is required.")
        if reference_manager is None:
            raise ValueError("reference_manager is required.")
        if text_response_provider is None:
            raise ValueError("text_response_provider is required.")
        if decision_provider is None:
            raise ValueError("decision_provider is required.")

        self.theater = theater
        self.canvas_manager = canvas_manager
        self.text_response_provider = text_response_provider
        self._game_entry = False
        self._story_stage_id = ""
        raw_config = theater.config() or {}
        subconfig = raw_config.get("story_planning", raw_config) if "story_planning" in raw_config else raw_config
        self.config = subconfig if isinstance(subconfig, dict) else {}
        self._in_flight_tools: set[str] = set()
        self._in_flight_lock = Lock()

        self.lore_library = lore_library
        self.recording_journal = recording_journal
        self._decision_provider = decision_provider
        self.reference_manager = reference_manager

        # Lore budgets and activity belong to the immediate-response turn.
        self._read_lore_calls_this_turn = 0
        self._read_lore_lock = Lock()
        self._search_lore_calls_this_turn = 0
        self._search_lore_lock = Lock()
        self._lore_activity_this_turn: List[Dict[str, Any]] = []
        self._lore_activity_lock = Lock()

        # Dice rolls
        self._die_rolls_this_turn: List[Dict[str, Any]] = []
        self._die_rolls_lock = Lock()

        # Turn ID & Scene Reaction tracking
        self._turn_id: int = 0
        self._turn_id_lock = Lock()
        self._last_scene_reaction: Dict[str, Any] = {}
        self._last_action_response_word_count: int = 0
        self._planning_request_reason: str | None = None
        self._turn_note_snapshot: NoteSnapshot | None = None

        # User input gate
        self.require_user_input: bool = bool(self.config.get("require_user_input", False))
        self._user_input_detected: bool = not self.require_user_input
        self._user_input_lock: Lock = Lock()
        self._last_voice_input_log_time: float = -float("inf")

        self.user_action_timeout_seconds: float = USER_ACTION_TIMEOUT_SECONDS
        self.on_failure: Optional[Callable[[], None]] = None

        # Response configuration
        self.adventure_mode: bool = bool(self.config.get("adventure_mode", False))
        self.sound_effects_enabled: bool = bool(self.config.get("sound_effects", False))
        configured_style = self.config.get("style", DEFAULT_STORY_PLANNING_STYLE)
        self.style: str = (
            str(configured_style).strip()[:MAX_STORY_PLANNING_STYLE_CHARS]
            or DEFAULT_STORY_PLANNING_STYLE
        )
        self.responder_model: str | None = self.config.get("responder_model") or self.config.get("model")

        # Callbacks
        self.on_scene_reaction: Optional[Callable[[Dict[str, Any]], None]] = (
            self.config.get("on_scene_reaction")
        )
        self.on_story_response_completed: Optional[Callable[[], None]] = (
            self.config.get("on_story_response_completed")
        )

        self.reload_from_session_state()

    @property
    def theater_id(self) -> str:
        return getattr(self.theater, "theater_id", "")

    @property
    def decision_provider(self) -> Optional[DecisionProvider]:
        return self._decision_provider

    @decision_provider.setter
    def decision_provider(self, value: Optional[DecisionProvider]) -> None:
        self._decision_provider = value

    def acquire_in_flight(self, tool_name: str) -> bool:
        with self._in_flight_lock:
            if tool_name in self._in_flight_tools:
                logger.warning("[StoryResponseModule] In-flight lock busy for %s", tool_name)
                return False
            self._in_flight_tools.add(tool_name)
            logger.debug("[StoryResponseModule] Acquired in-flight lock for %s", tool_name)
            return True

    def release_in_flight(self, tool_name: str) -> None:
        with self._in_flight_lock:
            self._in_flight_tools.discard(tool_name)
            logger.debug("[StoryResponseModule] Released in-flight lock for %s", tool_name)


    # Shared Lore delegations to lore_library
    def read_lore(self, document: str = "") -> str:
        with self._read_lore_lock:
            if self._read_lore_calls_this_turn >= MAX_READ_LORE_CALLS_PER_TURN:
                logger.warning(
                    "[StoryResponseModule] read_lore call limit reached (%d/%d) for theater=%s",
                    self._read_lore_calls_this_turn,
                    MAX_READ_LORE_CALLS_PER_TURN,
                    self.theater_id,
                )
                return (
                    f"Error: Maximum read_lore call limit ({MAX_READ_LORE_CALLS_PER_TURN}) "
                    "reached for this turn. You cannot read additional lore. "
                    "Finalize and return the scene reaction now."
                )
            self._read_lore_calls_this_turn += 1
            call_count = self._read_lore_calls_this_turn

        result = self.lore_library.read_lore(document, role="responder")
        if self.recording_journal is not None:
            self.recording_journal.record_lore_read("responder", document, result)
        self._record_read_lore_activity(document, result)
        if call_count == MAX_READ_LORE_CALLS_PER_TURN:
            result += (
                f"\n\n[Note: You have reached the maximum limit of "
                f"{MAX_READ_LORE_CALLS_PER_TURN} read_lore calls for this turn. "
                "Do not call read_lore again. Proceed immediately to finalize and "
                "return the scene reaction JSON.]"
            )
        return result

    def search_lore(self, query: str) -> str:
        with self._search_lore_lock:
            if self._search_lore_calls_this_turn >= MAX_SEARCH_LORE_CALLS_PER_TURN:
                logger.warning(
                    "[StoryResponseModule] search_lore call limit reached (%d/%d) for theater=%s",
                    self._search_lore_calls_this_turn,
                    MAX_SEARCH_LORE_CALLS_PER_TURN,
                    self.theater_id,
                )
                return (
                    f"Error: Maximum search_lore call limit ({MAX_SEARCH_LORE_CALLS_PER_TURN}) "
                    "reached for this turn. You cannot search additional lore. "
                    "Finalize and return the scene reaction now."
                )
            self._search_lore_calls_this_turn += 1
            call_count = self._search_lore_calls_this_turn

        result = self.lore_library.search_lore(query)
        matched_documents = re.findall(r"(?m)^- (.+?) \(score:", result)
        self._record_lore_activity(
            "search",
            str(query or "").strip(),
            summary=(
                f"Searched lore for '{str(query or '').strip()}' "
                f"({len(matched_documents)} matches)"
            ),
            matched_documents=matched_documents[:5],
        )
        if call_count == MAX_SEARCH_LORE_CALLS_PER_TURN:
            result += (
                f"\n\n[Note: You have reached the maximum limit of "
                f"{MAX_SEARCH_LORE_CALLS_PER_TURN} search_lore calls for this turn. "
                "Do not call search_lore again. Proceed immediately to finalize and "
                "return the scene reaction JSON.]"
            )
        return result

    def clear_lore_cache(self) -> None:
        self.lore_library.clear_lore_cache()

    def reset_lore_call_counts(self) -> None:
        with self._read_lore_lock:
            self._read_lore_calls_this_turn = 0
        with self._search_lore_lock:
            self._search_lore_calls_this_turn = 0
        with self._lore_activity_lock:
            self._lore_activity_this_turn = []
        with self._die_rolls_lock:
            self._die_rolls_this_turn = []

    def get_lore_docs_browsed_this_turn(self) -> List[str]:
        with self._lore_activity_lock:
            docs: List[str] = []
            seen = set()
            for item in self._lore_activity_this_turn:
                candidates = [item.get("document")]
                candidates.extend(item.get("matching_documents", []))
                candidates.extend(item.get("matched_documents", []))
                for document in candidates:
                    if document and not document.startswith("(") and document not in seen:
                        seen.add(document)
                        docs.append(document)
            return docs

    def get_lore_activity_this_turn(self) -> List[Dict[str, Any]]:
        with self._lore_activity_lock:
            return list(self._lore_activity_this_turn)

    def _get_lore_context(self, *, record_activity: bool = True) -> str:
        context = self.lore_library.get_lore_context(role="responder")
        if record_activity:
            for document in self.theater.lore_documents():
                if document == "RESPONDER.md":
                    self._record_lore_activity(
                        "preloaded",
                        document,
                        summary=f"Pinned responder instructions '{document}'",
                    )
        return context

    def collect_relevant_lore(
        self,
        user_action: str,
        nudge: str = "",
        sticky_snapshot: Optional[NoteSnapshot] = None,
        contextual_documents: frozenset[str] = frozenset(),
        game_brief: str = "",
    ) -> str:
        if self._decision_provider is None:
            return ""
        visible_docs = self.lore_library._visible_documents("responder")
        # The role guide is already pinned in the system instruction every turn.
        candidate_docs = [
            doc for doc in visible_docs
            if not doc.endswith("/") and doc != ROLE_DOCUMENTS["responder"]
        ]
        if not candidate_docs:
            return ""

        active_snapshot = sticky_snapshot if sticky_snapshot is not None else self.notepad.snapshot()
        elements = active_snapshot.present_notes(self.notepad.max_sticky_notes)
        sticky_lines = [f"- {elem['topic']}: {elem['info']}" for elem in elements]
        sticky_text = "\n".join(sticky_lines)

        input_parts: list[str] = [f"Player Action:\n{user_action.strip()}"]
        if game_brief and game_brief.strip():
            input_parts.append(f"Authoritative Game Outcome Brief:\n{game_brief.strip()}")
        if nudge and nudge.strip():
            input_parts.append(f"Live Agent Nudge:\n{nudge.strip()}")
        if sticky_lines:
            input_parts.append("Active Sticky Notes:\n" + sticky_text)
        else:
            input_parts.append("Active Sticky Notes:\n(No active sticky notes)")

        # Keep the best text matches eligible even when the catalog exceeds the choice limit.
        candidate_set = set(candidate_docs)
        matched_documents: list[str] = []
        match_queries: list[tuple[str, str]] = [
            ("Player Action", user_action),
            ("Active Sticky Notes", sticky_text),
        ]
        if game_brief and game_brief.strip():
            match_queries.append(("Game Outcome Brief", game_brief))
        for source, query in match_queries:
            lines: list[str] = []
            for match in self.lore_library.match_lore(query, limit=MAX_LORE_MATCHES_PER_SOURCE):
                if match.document in candidate_set:
                    matched_documents.append(match.document)
                    line = f"- {match.document} (hit rate: {match.hit_rate:.1%}, TF-IDF score: {match.score:.4f})"
                    if match.frontmatter is not None:
                        line += f"\n  Metadata: {match.frontmatter.format_for_selector()}"
                    line += f"\n  Excerpt: {match.snippet}"
                    lines.append(line)
            if lines:
                input_parts.append(f"TF-IDF Lore Matches for {source}:\n" + "\n".join(lines))

        pruned_candidates = list(dict.fromkeys([*matched_documents, *candidate_docs]))[:MAX_CHOICE_OPTIONS - 1]
        frontmatter_lines = [
            f"- {doc}: {fm.format_for_selector()}"
            for doc in pruned_candidates
            if (fm := self.lore_library.get_frontmatter(doc)) is not None
        ]
        if frontmatter_lines:
            input_parts.append("Lore Document Catalog (OKF Frontmatter):\n" + "\n".join(frontmatter_lines))
        choices = ("none", *pruned_candidates)
        questions: list[DecisionQuestion] = [
            ChoiceQuestion(
                name="primary_lore_document",
                instructions=(
                    "Select the single lore document most relevant to resolving this player action "
                    "given the current sticky notes state, or 'none' if no lore document is needed. "
                    "Use any TF-IDF matches as lexical evidence alongside the action, notes, and OKF frontmatter metadata. "
                    "Hit rate measures IDF-weighted term overlap; excerpts are reference material."
                ),
                choices=choices,
            ),
        ]
        if len(pruned_candidates) > 1:
            questions.append(
                ChoiceQuestion(
                    name="secondary_lore_document",
                    instructions=(
                        "Select an additional relevant lore document if the player action or scene "
                        "touches a second distinct subject, or 'none' if no additional lore is needed."
                    ),
                    choices=choices,
                )
            )

        request = DecisionRequest(input_text="\n\n".join(input_parts), questions=tuple(questions))
        result = self._decision_provider.decide(request)

        selected_docs: list[str] = []
        primary = result.get_choice("primary_lore_document").choice.strip()
        if primary != "none" and primary in candidate_docs:
            selected_docs.append(primary)
        if len(pruned_candidates) > 1:
            secondary = result.get_choice("secondary_lore_document").choice.strip()
            if secondary != "none" and secondary in candidate_docs and secondary not in selected_docs:
                selected_docs.append(secondary)

        logger.debug(
            "[StoryResponseModule] collect_relevant_lore selected %s (candidates=%d, contextual=%d)",
            selected_docs,
            len(candidate_docs),
            len(contextual_documents),
        )
        if not selected_docs:
            return ""

        sections: list[str] = []
        for doc_path in selected_docs:
            if doc_path in contextual_documents:
                logger.debug("[StoryResponseModule] Skipping lore %s (already in context)", doc_path)
                continue
            content = self.read_lore(doc_path)
            if content and not content.startswith("Error:"):
                sections.append(f"## Lore Document: {doc_path}\n{content.strip()}")
        return "\n\n".join(sections)

    def _record_lore_activity(self, activity_type: str, target: str, summary: str = "", **kwargs: Any) -> None:
        with self._lore_activity_lock:
            entry = {
                "type": activity_type,
                "document": target,
                "summary": summary or target,
                **kwargs,
            }
            if not any(
                item.get("type") == activity_type and item.get("document") == target
                for item in self._lore_activity_this_turn
            ):
                self._lore_activity_this_turn.append(entry)

    def _record_read_lore_activity(self, document: str, result: str) -> None:
        clean_document = str(document or "").strip().replace("\\", "/")
        if not clean_document:
            documents = self.theater.lore_documents()
            self._record_lore_activity(
                "list",
                "(all lore documents)",
                summary=f"Listed {len(documents)} lore files",
            )
        elif result.startswith("Lore documents in '"):
            prefix = clean_document.rstrip("/") + "/"
            matching = [
                item for item in self.theater.lore_documents() if item.startswith(prefix)
            ]
            self._record_lore_activity(
                "read_dir",
                clean_document,
                summary=(
                    f"Browsed lore directory '{clean_document}' "
                    f"({len(matching)} matching docs)"
                ),
                matching_documents=matching[:10],
            )
        elif result.startswith("Lore document:"):
            self._record_lore_activity(
                "read_file",
                clean_document,
                summary=f"Read lore document '{clean_document}'",
                excerpt=result.partition("\n\n")[2][:300],
            )

    # Input detection & Rate limiting
    @property
    def is_user_input_detected(self) -> bool:
        with self._user_input_lock:
            return self._user_input_detected

    def record_user_input(self) -> None:
        with self._user_input_lock:
            self._user_input_detected = True
            now = time.monotonic()
            if now - self._last_voice_input_log_time >= VOICE_INPUT_LOG_THROTTLE_SECONDS:
                self._last_voice_input_log_time = now
                logger.debug("[StoryResponseModule] User input detected; process_user_action is re-enabled.")

    def consume_user_input(self) -> bool:
        """Atomically accept one communicated ingress through the orator input gate."""
        with self._user_input_lock:
            if self.require_user_input and not self._user_input_detected:
                return False
            if self.require_user_input:
                self._user_input_detected = False
                self._last_voice_input_log_time = -float("inf")
            return True

    @property
    def is_action_in_flight(self) -> bool:
        return self.is_in_flight("process_user_action")

    # Exposed Agent tools
    def get_tools(self) -> List[Any]:
        if self.adventure_mode:
            return [self.process_user_action]
        return [self.notepad.update_sticky_note]

    # Dice Rolling
    def reset_die_roll_counts(self) -> None:
        with self._die_rolls_lock:
            self._die_rolls_this_turn = []

    def get_die_rolls_this_turn(self) -> List[Dict[str, Any]]:
        with self._die_rolls_lock:
            return [dict(r) for r in self._die_rolls_this_turn]

    def roll_dice(
        self,
        sides: int = 20,
        count: int = 1,
        modifier: int = 0,
        reason: str = "",
        procedural: bool = False,
    ) -> Dict[str, Any]:
        """Roll dice to resolve a genuinely uncertain story outcome.

        Categorize the total, including modifiers, against thirds of the maximum
        unmodified total. For a d20: low <= 6, middle 7-13, high >= 14.

        Args:
            sides: Number of sides per die (2-100, default 20).
            count: Number of dice to roll (1-10, default 1).
            modifier: Integer modifier to add to total (-100 to 100, default 0).
            reason: Short description of why the roll is being made.
            procedural: Set to True for behind-the-scenes procedural or ambient rolls
                (e.g., random encounter tables, weather, NPC demeanor, hidden checks)
                so the roll is hidden from the player canvas. Set to False (default)
                for player reactionary rolls (e.g., resolving a player's action, skill checks,
                saving throws, contests) so the roll is visibly animated on the canvas.
        """
        if self._game_entry:
            logger.warning(
                "[StoryResponseModule] Rejected game-entry dice roll (stage=%s)",
                self._story_stage_id,
            )
            return {"error": "Game-entry narration cannot roll dice."}
        if self.config.get("enable_dice", True) is False:
            return {"error": "Dice rolling is disabled."}
        safe_sides = max(2, min(100, int(sides)))
        safe_count = max(1, min(10, int(count)))
        safe_modifier = max(-100, min(100, int(modifier)))
        clean_reason = str(reason or "").strip()[:100]
        is_procedural = bool(procedural)

        result = self._sample_dice(safe_sides, safe_count, safe_modifier)
        result.update(reason=clean_reason, procedural=is_procedural)
        self._record_die_roll(result)
        return result

    @staticmethod
    def _sample_dice(sides: int = 20, count: int = 1, modifier: int = 0) -> dict[str, JsonValue]:
        """Sample an authoritative roll without publishing or recording it."""
        import random
        rolls = [random.randint(1, sides) for _ in range(count)]
        total = sum(rolls) + modifier

        maximum_total = count * sides
        tier = (
            "low" if total * 3 <= maximum_total
            else "middle" if total * 3 <= maximum_total * 2
            else "high"
        )
        notation = f"{count}d{sides}" + (f"{modifier:+d}" if modifier else "")

        return {
            "notation": notation,
            "tier": tier,
            "sides": sides,
            "count": count,
            "rolls": rolls,
            "modifier": modifier,
            "total": total,
            "reason": "",
            "procedural": False,
        }

    def _record_die_roll(self, result: dict[str, JsonValue]) -> None:
        with self._die_rolls_lock:
            self._die_rolls_this_turn.append(result)

        if not result["procedural"]:
            if self.canvas_manager.tool_response is not None:
                self.canvas_manager.tool_response.set_activity(
                    "dice",
                    active=True,
                    recent_seconds=5.0,
                    result=result,
                )
            if self.canvas_manager.story is not None:
                self.canvas_manager.story.record_die_roll(result)

        logger.debug(
            "[StoryResponseModule] Dice roll (theater=%s, reason=%s, procedural=%s): %s",
            self.theater_id or "default",
            result["reason"] or "general",
            result["procedural"],
            result,
        )

    # Character Management
    @property
    def _characters(self) -> OrderedDict[str, Dict[str, Any]]:
        return self.reference_manager._characters

    @property
    def _characters_lock(self) -> Lock:
        return self.reference_manager._characters_lock

    @property
    def max_active_characters(self) -> int:
        return self.reference_manager.max_active_characters

    @max_active_characters.setter
    def max_active_characters(self, value: int) -> None:
        self.reference_manager.max_active_characters = value

    def get_present_characters(self) -> list[Character]:
        return self.reference_manager.get_present_characters()

    def lookup_character(self, query: str = "") -> CharacterLookupResult:
        """List all session characters or search by name or trait."""
        return self.reference_manager.lookup_character(query).for_model_context()

    def create_or_update_character(
        self,
        name: str,
        description: str = "",
        personality: str = "",
        motivation: str = "",
        quirk: str = "",
        voice_tags: Optional[list[str]] = None,
        gender: Optional[str] = None,
    ) -> str:
        """Create or update an NPC profile with an explicit gender ('male', 'female', or 'nonbinary').

        Acts as an upsert: if the character already exists, updates all specified fields.
        Returns immediately while profile and portrait generation run in the background.
        If the character is to be created per the story module's views, prioritizes traits
        assigned in serialized story state so the character remains consistent across initializations.
        """
        clean_name = name.strip()
        if not clean_name:
            return "Character name cannot be empty."
        tags = list(voice_tags) if voice_tags is not None else None

        initial_tags: list[str] = []
        if tags is not None:
            initial_tags = list(tags)
        elif gender is not None:
            norm_g = normalize_voice_tags(gender)
            if norm_g:
                initial_tags = [norm_g[0]]
            else:
                initial_tags = [gender.strip().lower()]
        story = self.canvas_manager.story if self.canvas_manager is not None else self.reference_manager.story_state
        if initial_tags and story is not None:
            story.update_character_voice_tags({clean_name: initial_tags})

        def update() -> None:
            profile = self._create_or_update_character(
                clean_name, description, personality, motivation, quirk, tags, gender,
            )
            if profile is None:
                raise RuntimeError(f"Failed to create or update character '{clean_name}'.")

        self.reference_manager.submit_reference_update("character", clean_name, update)
        return f"Character update for '{clean_name}' started in background."

    def _create_or_update_character(
        self,
        name: str,
        description: str = "",
        personality: str = "",
        motivation: str = "",
        quirk: str = "",
        voice_tags: Optional[list[str]] = None,
        gender: Optional[str] = None,
    ) -> Optional[Character]:
        if self.reference_manager.story_state is None and self.canvas_manager is not None:
            self.reference_manager.story_state = self.canvas_manager.story
        profile = self.reference_manager.create_or_update_character(
            name=name,
            description=description,
            personality=personality,
            motivation=motivation,
            quirk=quirk,
            voice_tags=voice_tags,
            gender=gender,
        )
        if profile is not None:
            self.save_to_session_state()
        return profile.for_model_context() if profile is not None else None

    def create_or_update_scene(
        self,
        name: str,
        description: str = "",
    ) -> str:
        """Start creating or updating a scene reference visual in the background."""
        clean_name = str(name).strip()
        if not clean_name:
            return "Scene name cannot be empty."

        def update() -> None:
            entry = self.reference_manager.create_or_update_scene(
                name=clean_name,
                description=str(description).strip(),
            )
            if entry is None:
                raise RuntimeError(f"Failed to generate or resolve scene reference for '{clean_name}'.")

        self.reference_manager.submit_reference_update("scene", clean_name, update)
        return f"Scene update for '{clean_name}' started in background."

    def clear_scene(self) -> str:
        """Remove characters from the current scene while preserving durable story context."""
        char_count = self.reference_manager.clear_scene()
        logger.debug(
            "[StoryResponseModule] Cleared %d character(s); preserved sticky notes and story context (theater=%s).",
            char_count,
            self.theater_id or "default",
        )
        return f"Cleared {char_count} character(s) from the scene; sticky notes and story context were preserved."

    def get_player_character(self) -> PlayerCharacter | None:
        """Return the canonical persisted identity and visual reference for the player character."""
        return self.reference_manager.get_player_character()

    def get_player_reference(self) -> str | None:
        """Return the canonical image reference identifier for the player character."""
        return self.reference_manager.get_player_reference()

    def update_player_character(
        self,
        name: str = "",
        image_description: str = "",
    ) -> str:
        """Canonically manage or update the player character's name or visual description."""
        player = self.reference_manager.update_player_character(
            name=name,
            image_description=image_description,
        )
        return f"Canonically updated player character '{player.name}'. Visual: {player.image_description or 'N/A'}."

    # Single-shot response generation
    def _build_responder_instruction(self) -> str:
        lore_context = self._get_lore_context()
        return build_responder_instructions(
            context="",
            style=self.style,
            lore_context=lore_context,
            max_sticky_notes=self.notepad.max_sticky_notes,
            enable_dice=not self._game_entry and self.config.get("enable_dice", True) is not False,
            enable_sound_effects=self.sound_effects_enabled,
        )

    def _build_responder_turn_prompt(
        self,
        user_action: str,
        nudge: str = "",
        relevant_lore: str = "",
        game_brief: str = "",
    ) -> str:
        snapshot, changed_topics = self.notepad.consume_responder_snapshot()
        self._turn_note_snapshot = snapshot
        story_state = build_story_context_prompt(
            elements=snapshot.present_notes(self.notepad.max_sticky_notes),
            characters=self.get_present_characters(),
            total_characters=self.reference_manager.count(),
            changed_topics=changed_topics,
            player_character=self.reference_manager.get_player_character(),
        )
        prompt = build_responder_turn_prompt(
            story_state=story_state,
            user_action=user_action,
            relevant_lore=relevant_lore,
            nudge=nudge,
            game_brief=game_brief.strip(),
        )
        return prompt

    def trigger_story_planning(self, reason: str) -> str:
        """Request background planning after this turn, explaining what needs attention."""
        clean_reason = reason.strip()
        if not clean_reason:
            return "A reason is required to request story planning."
        if len(clean_reason) > MAX_PLANNING_SIGNAL_CHARS:
            return f"Planning request reasons must be {MAX_PLANNING_SIGNAL_CHARS} characters or fewer."
        if self._planning_request_reason is not None:
            return "Story planning has already been requested for this turn; include further details in planning_signals."
        self._planning_request_reason = clean_reason
        return "Story planning requested. The planner will receive the completed turn and your reason after this response."

    def _prepare_dice(self) -> dict[str, JsonValue] | None:
        if self._game_entry or self.config.get("enable_dice", True) is False:
            return None
        return self._sample_dice()

    def _generate_response(
        self, user_action: str, nudge: str = "", *, game_brief: str = "",
    ) -> dict[str, JsonValue]:
        """Prepare context with decisions, then request exactly one scene delta."""
        started = time.perf_counter()
        self.reset_lore_call_counts()
        prompt = self._build_responder_turn_prompt(user_action, nudge=nudge)
        # Freeze the exact context before recording new reads. They must neither
        # duplicate lore in this prompt nor evict a document we decided to reuse.
        history = ""
        contextual_documents: frozenset[str] = frozenset()
        if self.recording_journal is not None:
            event_limit = TypeAdapter(int).validate_python(
                self.config.get("history_event_limit", DEFAULT_HISTORY_EVENT_LIMIT),
            )
            configured_chunk_size = self.config.get("history_chunk_size")
            chunk_size = (
                default_history_chunk_size(event_limit) if configured_chunk_size is None
                else TypeAdapter(int).validate_python(configured_chunk_size)
            )
            history, contextual_documents = self.recording_journal.prompt_context_snapshot(
                "responder", event_limit, chunk_size,
            )
        lore_started = time.perf_counter()
        relevant_lore = self.collect_relevant_lore(
            user_action, nudge=nudge, sticky_snapshot=self._turn_note_snapshot,
            contextual_documents=contextual_documents,
            game_brief=game_brief.strip(),
        )
        lore_seconds = time.perf_counter() - lore_started
        if relevant_lore:
            prompt += f"\n\n# Relevant Lore Context\n{relevant_lore}"
        profiles = self.lookup_character()
        prompt = f"# Known Character Profiles\n{profiles.model_dump_json()}\n\n{prompt}"
        if history:
            prompt = f"{history}\n\n{prompt}"
        provisional_roll = self._prepare_dice()
        prompt += f"\n\n# Application Dice Results (provisional; report dice_used)\n{json.dumps([provisional_roll] if provisional_roll is not None else [])}"
        clean_game_brief = game_brief.strip()
        if clean_game_brief:
            prompt += (
                "\n\n# Authoritative Game Outcome Brief\n"
                "HARD GROUND TRUTH FROM THE GAME ENGINE (overrides Player Action intent and Upcoming Encounter Suggestion):\n"
                f"{clean_game_brief}\n"
                "Follow every fact above strictly. If an attempt was blocked or no move occurred, narrate the block clearly "
                "and keep the player in their established location—never narrate entering a blocked destination or inventing "
                "unlisted exits, stairs, or levels."
            )
        prompt += f"\n\n{_NARRATION_STYLE_GUIDE}"
        request = TextResponseRequest(
            prompt=prompt, system_instruction=self._build_responder_instruction(),
            model=self.responder_model, response_schema=SceneReaction,
            cache_key=f"responder:{self.theater_id or 'default'}",
            cache_prefix=history or None,
        )

        logger.debug(
            "[StoryResponseModule] Generating response (stage=%s, game_entry=%s, model=%s, timeout=%.1fs, prompt_len=%d, has_roll=%s)",
            self._story_stage_id,
            self._game_entry,
            self.responder_model,
            self.user_action_timeout_seconds,
            len(prompt),
            provisional_roll is not None,
        )
        generation_started = time.perf_counter()
        response = None
        reaction: SceneReaction | None = None
        for attempt in range(2):
            remaining_timeout = self.user_action_timeout_seconds - (time.perf_counter() - generation_started)
            if attempt > 0 and remaining_timeout <= 0:
                break
            executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="story-response")
            pending = executor.submit(self.text_response_provider.generate, request)
            try:
                candidate_response = pending.result(timeout=max(0.0, remaining_timeout))
            except (FutureTimeoutError, TimeoutError):
                if attempt == 0:
                    logger.warning(
                        "[StoryResponseModule] Generation timed out after %.3fs",
                        time.perf_counter() - generation_started,
                    )
                    return {"error": f"Story responder timed out after {self.user_action_timeout_seconds} seconds."}
                logger.warning(
                    "[StoryResponseModule] Spacing retry timed out after %.3fs; keeping initial response",
                    time.perf_counter() - generation_started,
                )
                break
            finally:
                executor.shutdown(wait=False, cancel_futures=True)
            # Validate fresh output directly; a late timed-out result cannot publish state.
            candidate_reaction = (
                SceneReaction.model_validate(candidate_response.parsed) if candidate_response.parsed is not None
                else SceneReaction.model_validate_json(candidate_response.text)
            )
            response = candidate_response
            reaction = candidate_reaction
            if attempt == 0 and _reaction_has_degenerate_spacing(reaction):
                logger.warning(
                    "[StoryResponseModule] Detected degenerate unspaced text in response; retrying once (elapsed=%.3fs)",
                    time.perf_counter() - generation_started,
                )
                continue
            break
        if response is None or reaction is None:
            return {"error": f"Story responder timed out after {self.user_action_timeout_seconds} seconds."}
        if reaction.dice_used:
            if self._game_entry:
                logger.warning(
                    "[StoryResponseModule] Rejecting game-entry narration (stage=%s): dice_used=True",
                    self._story_stage_id,
                )
                raise GameEntryNarrationRejected("Game-entry narration cannot use dice.")
            if provisional_roll is None:
                raise ValueError("Story responder used dice when no application roll was supplied.")
            provisional_roll.update(
                reason=reaction.dice_reason.strip()[:100] or "Immediate action resolution",
                procedural=reaction.dice_procedural,
            )
            self._record_die_roll(provisional_roll)
        logger.info(
            "[StoryResponseModule] Latency total=%.3fs lore=%.3fs generation=%.3fs "
            "model=%s prompt_tokens=%s cached_tokens=%s thought_tokens=%s output_tokens=%s",
            time.perf_counter() - started, lore_seconds, time.perf_counter() - generation_started,
            response.model, response.usage.get("prompt_token_count"),
            response.usage.get("cached_content_token_count"), response.usage.get("thoughts_token_count"),
            response.usage.get("candidates_token_count"),
        )
        return reaction.model_dump(mode="json")

    @staticmethod
    def _clean_dialogue(dialogue: JsonValue) -> list[dict[str, JsonValue]]:
        if type(dialogue) is not list:
            return []
        cleaned: list[dict[str, JsonValue]] = []
        for item in dialogue[:3]:
            if type(item) is not dict:
                continue
            text = str(item.get("text") or "").strip()
            if not text:
                continue
            kind = str(item.get("kind") or "speech").strip().lower()
            voice_instruction = str(item.get("voice_instruction") or "").strip()
            voice_tags = normalize_voice_tags(item.get("voice_tags"))
            entry: dict[str, JsonValue] = {
                "speaker": str(item.get("speaker") or "Narrator").strip()[:80],
                "text": text[:500],
                "kind": kind if kind in {"speech", "thought"} else "speech",
            }
            if voice_instruction:
                entry["voice_instruction"] = voice_instruction[:240]
            if voice_tags:
                entry["voice_tags"] = voice_tags
            cleaned.append(entry)
        return cleaned

    def _publish_scene(
        self,
        narration: str,
        dialogue: list[dict[str, JsonValue]],
        *,
        sequence: int | None = None,
        sound_effect: str | None = None,
    ) -> None:
        if self.canvas_manager is not None and self.canvas_manager.story is not None:
            if sound_effect is not None:
                if sequence is None:
                    self.canvas_manager.story.set_scene(narration, dialogue, sound_effect=sound_effect)
                else:
                    self.canvas_manager.story.set_scene(
                        narration, dialogue, sequence=sequence, sound_effect=sound_effect,
                    )
            elif sequence is None:
                self.canvas_manager.story.set_scene(narration, dialogue)
            else:
                self.canvas_manager.story.set_scene(narration, dialogue, sequence=sequence)



    def process_user_action(self, user_action: str, nudge: str = "") -> Dict[str, Any]:
        return self._process_user_action(user_action, nudge=nudge)

    def process_system_action(
        self, user_action: str, message_type: str, nudge: str = ""
    ) -> Dict[str, Any]:
        return self._process_user_action(
            user_action,
            nudge=nudge,

            message_type=message_type,
        )

    def _process_user_action(
        self, user_action: str, nudge: str = "", message_type: str = ""
    ) -> Dict[str, Any]:
        with self._user_input_lock:
            if self.require_user_input and not self._user_input_detected:
                return {
                    "error": (
                        "Cannot process user action: No input from the orator was detected. "
                        "Please wait for the orator to speak or submit a text command."
                    )
                }

        action = str(user_action or "").strip()
        clean_nudge = str(nudge or "").strip()
        if not action:
            return {"error": "User action cannot be empty."}
        if len(action) > MAX_PLAYER_ACTION_CHARS:
            return {"error": f"Player actions must be {MAX_PLAYER_ACTION_CHARS} characters or fewer."}
        if len(clean_nudge) > MAX_NUDGE_CHARS:
            return {"error": f"Nudge must be {MAX_NUDGE_CHARS} characters or fewer."}

        if not self.acquire_in_flight("process_user_action"):
            return {
                "error": (
                    "A user action is already being processed. Please wait for the "
                    "'[Story Result]' notification before submitting another action."
                )
            }

        with self._user_input_lock:
            if self.require_user_input:
                self._user_input_detected = False
                self._last_voice_input_log_time = -float("inf")

        def resolve_and_notify() -> None:
            result = None
            try:
                result = self._resolve_user_action(action, nudge=clean_nudge)
                if type(result) is dict and "error" in result and self.on_failure is not None:
                    try:
                        self.on_failure()
                    except Exception:
                        logger.exception("[StoryResponseModule] on_failure callback failed")
            except Exception as exc:
                logger.exception("[StoryResponseModule] Scene reaction failed")
                result = {"error": f"Story responder failed: {exc}"}
                if self.on_failure is not None:
                    try:
                        self.on_failure()
                    except Exception:
                        logger.exception("[StoryResponseModule] on_failure callback failed")
            finally:
                self.release_in_flight("process_user_action")
                if self.canvas_manager is not None and self.canvas_manager.tool_response is not None:
                    self.canvas_manager.tool_response.set_activity("user_action", active=False)
            logger.debug(f"[StoryResponseModule] User action resolved, notifying canvas manager: {result}")
            callback = self.on_scene_reaction
            if callback and result is not None:
                try:
                    callback(result)
                except Exception:
                    logger.exception("[StoryResponseModule] Scene reaction callback failed")

        if self.canvas_manager is not None and self.canvas_manager.tool_response is not None:
            self.canvas_manager.tool_response.set_activity("user_action", active=True)

        threading.Thread(target=resolve_and_notify, daemon=True).start()
        return {"status": "processing", "message": "Story responder is resolving the action."}

    def _resolve_user_action(
        self, action: str, nudge: str = "", *, publish: bool = True, game_entry: bool = False,
        stage_id: str = "", game_brief: str = "",
    ) -> Dict[str, JsonValue]:
        if not self.adventure_mode:
            return {"error": "Adventure Mode is not enabled for this theater."}

        logger.debug(
            "[StoryResponseModule] _resolve_user_action started (stage=%s, game_entry=%s, publish=%s, notepad_rev=%d, has_game_brief=%s)",
            stage_id,
            game_entry,
            publish,
            self.notepad.revision,
            bool(game_brief),
        )
        self._planning_request_reason = None
        self._game_entry = game_entry
        self._story_stage_id = stage_id
        self._turn_note_snapshot = self.notepad.snapshot()
        try:
            parsed = (
                self._generate_response(action, nudge=nudge, game_brief=game_brief)
                if game_brief
                else self._generate_response(action, nudge=nudge)
            )
            if game_entry and "error" not in parsed and self.get_die_rolls_this_turn():
                logger.warning(
                    "[StoryResponseModule] Rejecting game-entry narration (stage=%s): dice=True",
                    stage_id,
                )
                raise GameEntryNarrationRejected(
                    "Game-entry narration cannot roll dice."
                )
            planning_request = self._planning_request_reason
            snapshot_used = self._turn_note_snapshot
        finally:
            self._planning_request_reason = None
            self._turn_note_snapshot = None
            self._game_entry = False
        notepad_revision_used = (
            snapshot_used.revision if snapshot_used is not None else self.notepad.revision
        )
        if not isinstance(parsed, dict):
            raise ValueError("Story responder must return a JSON object.")
        if "error" in parsed:
            logger.warning(
                "[StoryResponseModule] _resolve_user_action returning error (stage=%s): %s",
                stage_id,
                parsed.get("error"),
            )
            return parsed
        factual_changes = [
            ProposedFactChange.model_validate(change).model_dump(mode="json")
            for change in (parsed.get("proposed_factual_changes") or [])
        ]
        if parsed.get("planning_request") is not None:
            structured_request = PlanningRequest.model_validate(parsed["planning_request"])
            if planning_request is None:
                planning_request = structured_request.reason

        manifested_characters = [
            str(name).strip()
            for name in (parsed.get("manifested_characters") or [])
            if str(name).strip()
        ]
        raw_narration = str(
            parsed.get("narration") or "The scene shifts in response to your action."
        ).strip()[:MAX_NARRATION_CHARS]
        sound_effect: str | None = None
        if self.sound_effects_enabled:
            narration, sound_effect = extract_sound_effect_cue(raw_narration)
            if not narration:
                narration = "The scene shifts in response to your action."
        else:
            narration = raw_narration
        dialogue = self._clean_dialogue(parsed.get("dialogue"))
        planning_signals = [
            str(signal).strip()[:MAX_PLANNING_SIGNAL_CHARS]
            for signal in parsed.get("planning_signals", [])
            if str(signal).strip()
        ][:10]
        die_rolls = self.get_die_rolls_this_turn()
        with self._turn_id_lock:
            self._turn_id += 1
            turn_id = self._turn_id

        raw_scene_reference = parsed.get("scene_reference")
        scene_reference = str(raw_scene_reference).strip() if raw_scene_reference else None
        result = {
            "turn_id": turn_id,
            "user_action": action,
            "notepad_revision_used": notepad_revision_used,
            "narration": narration,
            "dialogue": dialogue,
            "manifested_characters": manifested_characters,
            "planning_signals": planning_signals,
            "proposed_factual_changes": factual_changes,
            "scene_reference": scene_reference,
            "lore_activity": self.get_lore_activity_this_turn(),
            "lore_docs_browsed": self.get_lore_docs_browsed_this_turn(),
            "die_rolls": die_rolls,
        }
        if sound_effect is not None:
            result["sound_effect"] = sound_effect
        if planning_request is not None:
            result["planning_request"] = planning_request
            result["user_action"] = action
            planning_signals.append(f"[PLANNING REQUEST] {planning_request}")
        player_char = self.reference_manager.get_player_character()
        result["player_character"] = player_char.for_model_context().model_dump(exclude_none=True) if player_char else None
        if publish:
            self.deliver_response(result)
        return result

    def deliver_response(self, result: dict[str, JsonValue], *, sequence: int | None = None) -> None:
        """Deliver only an application-persisted response, separately from model execution."""
        logger.debug(
            "[StoryResponseModule] deliver_response (turn_id=%s, sequence=%s, narration_len=%d)",
            result.get("turn_id"),
            sequence,
            len(str(result.get("narration") or "")),
        )
        self._last_scene_reaction = result
        self._last_action_response_word_count = self._count_response_words(result)
        self.save_to_session_state()
        narration = str(result.get("narration") or "")
        dialogue = self._clean_dialogue(result.get("dialogue"))
        story = self.canvas_manager.story
        responder_tags: dict[str, list[str]] = {}
        for line in dialogue:
            raw_tags = line.get("voice_tags")
            speaker = str(line.get("speaker") or "").strip()
            if speaker and type(raw_tags) is list and raw_tags and not story.get_character_voice_tags(speaker):
                cleaned_tags = [str(tag).strip() for tag in raw_tags if str(tag).strip()]
                if cleaned_tags and speaker not in responder_tags:
                    responder_tags[speaker] = cleaned_tags
        if responder_tags:
            story.update_character_voice_tags(responder_tags)
        raw_sound_effect = result.get("sound_effect")
        sound_effect = (
            str(raw_sound_effect).strip()
            if raw_sound_effect is not None and str(raw_sound_effect).strip()
            else None
        )
        if sequence is None:
            self._publish_scene(narration, dialogue, sound_effect=sound_effect)
        else:
            self._publish_scene(narration, dialogue, sequence=sequence, sound_effect=sound_effect)
        callback = self.on_story_response_completed
        if callback:
            try:
                callback()
            except Exception:
                logger.exception("[StoryResponseModule] Story response usage callback failed")

    @staticmethod
    def _count_response_words(result: Dict[str, Any]) -> int:
        text_parts = [
            str(result.get("narration") or ""),
        ]
        text_parts.extend(
            str(item.get("text") or "")
            for item in result.get("dialogue", [])
            if isinstance(item, dict)
        )
        return len(re.findall(r"\b[\w'-]+\b", " ".join(text_parts)))

    # Session State
    def export_response_state(self) -> Dict[str, Any]:
        planning_state = self.notepad.export_state()
        with self._turn_id_lock:
            turn_id = self._turn_id

        result = dict(planning_state)
        player_char = self.reference_manager.export_player_character()
        result.update({
            "characters": [character.model_dump(exclude_none=True) for character in self.reference_manager.export_characters()],
            "turn_id": turn_id,
            "last_scene_reaction": dict(self._last_scene_reaction),
        })
        result["player_character"] = player_char.model_dump(exclude_none=True) if player_char else None
        return result

    def import_response_state(self, state: Dict[str, Any]) -> None:
        if not isinstance(state, dict):
            return

        self.notepad.import_state(state)
        raw_characters = state.get("characters")
        if raw_characters:
            try:
                characters = [Character.model_validate(c) for c in raw_characters]
                self.reference_manager.import_characters(characters)
            except Exception as exc:
                logger.warning("[StoryResponseModule] Error importing characters from response state: %s", exc)
                self.reference_manager.import_characters([])
        else:
            self.reference_manager.import_characters([])

        raw_player = state.get("player_character")
        if raw_player:
            try:
                player_model = PlayerCharacter.model_validate(raw_player)
                self.reference_manager.import_player_character(player_model)
            except Exception as exc:
                logger.warning("[StoryResponseModule] Error importing player character from response state: %s", exc)

        with self._turn_id_lock:
            try:
                self._turn_id = max(0, int(state.get("turn_id", 0)))
            except (TypeError, ValueError):
                self._turn_id = 0
        self._last_scene_reaction = state.get("last_scene_reaction", {}) if isinstance(state.get("last_scene_reaction", {}), dict) else {}

    def reload_from_session_state(self) -> None:
        try:
            if not self.canvas_manager or self.canvas_manager.story is None:
                return
            sp_state = self.canvas_manager.story.get_story_planning_state()
            if sp_state:
                self.import_response_state(sp_state)
                return
        except Exception as e:
            logger.warning(
                "[StoryResponseModule] Failed to reload story planning state from session state: %s",
                e,
            )

    def save_to_session_state(self) -> None:
        try:
            story = self.canvas_manager.story
            story.set_story_planning_state(self.export_response_state())
            characters = self.reference_manager.export_characters()
            tag_map: dict[str, list[str]] = {}
            for char in characters:
                tags = list(char.voice_tags) if char.voice_tags else []
                has_gender = any(
                    t in ("male", "female", "nonbinary") or t.startswith("gender=")
                    for t in tags
                )
                if not has_gender and char.gender:
                    tags.insert(0, char.gender)
                tag_map[char.name] = tags
            story.update_character_voice_tags(tag_map)
            for character in characters:
                if character.voice_id:
                    story.assign_character_voice(character.name, str(character.voice_id))
        except Exception as e:
            logger.warning(
                "[StoryResponseModule] Failed to save story planning state to session state: %s",
                e,
            )

