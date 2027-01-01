"""Actor-isolated single-pass game modules for Player and Narratron game stages."""

from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeoutError
import json
import logging
from threading import Lock, RLock
import time
from typing import Literal

from jinja2 import Template
from pydantic import JsonValue, TypeAdapter

from components.lore_library import LoreLibrary, ROLE_DOCUMENTS
from components.notepad import Notepad, NoteSnapshot
from components.story.story_handoffs import (
    CommittedGameReceipt,
    GameControlDecision,
    GameControlOutcome,
    NarrationRequest,
)
from components.story.story_models import DEFAULT_STORY_PLANNING_STYLE
from components.story.story_recording_journal import (
    DEFAULT_HISTORY_EVENT_LIMIT,
    GameStage,
    RecordingEvent,
    StoryHistoryRole,
    StoryRecordingJournal,
    default_history_chunk_size,
)
from game_engine.game_runtime import GameAction
from game_engine.game_state import GameState
from providers.decision_provider import (
    ChoiceQuestion,
    DecisionProvider,
    DecisionQuestion,
    DecisionRequest,
    PredicateQuestion,
    ScoreQuestion,
)
from providers.text_response_provider import TextResponseProvider, TextResponseRequest

logger = logging.getLogger(__name__)

MAX_GAME_READ_LORE_CALLS_PER_RUN = 4
MAX_GAME_SEARCH_LORE_CALLS_PER_RUN = 4
GAME_ACTION_TIMEOUT_SECONDS = 35.0
# Single-pass decisions whose same-actor actions the runtime rejects are re-prompted with
# the rejection; cross-actor boundary violations fail immediately without retrying.
MAX_GAME_DECISION_ATTEMPTS = 3

PlayerGamePhase = Literal["spoken_action", "ui_action"]
NarratronGamePhase = Literal["ui_followup", "post_response"]
GamePhase = Literal["spoken_action", "ui_action", "ui_followup", "post_response"]


class GameActorBoundaryError(ValueError):
    """Raised when a game module attempts to execute an action outside its actor boundary."""


_PLAYER_GAME_INSTRUCTION_TEMPLATE = Template(
    """# Role & Mission
You are the single-pass Player game controller (`story_player_game`, actor=`player`) for an interactive adventure. You run before the responder narrates. You do not narrate prose for the user, speak for NPCs, roll dice, write sticky notes, execute Narratron opponent/world actions, or invent conditional future plans.

You own player-initiated game transitions (`actor="player"`) and pre-response game-to-story briefs. Follow your pinned GAME.md for player action translation and UI narration thresholds. The responder (RESPONDER.md) narrates from your brief, the Narratron game controller (`story_narratron_game`) owns post-response opponent/world actions (`actor="narratron"`), the factual recorder (RECORDER.md) owns `recorder`-owned sticky notes and canonical references, and the deep planner (PLANNER.md) owns long-horizon conditional plans.

# Player Game Control Rules
- **Spoken / text actions (`spoken_action`)**: Read `# Current Game State and Player Actions` (`instructions`, `state`, `revision`, and listed `player` `actions`). Translate the player's communicated intent into validated `player`-actor `game_actions` ONLY (each with `name`, `arguments`, and integer `revision`, advancing `revision` by 1 per chained action). Never attempt Narratron actions. Always return a concise grounded `narrative_brief` describing ONLY established outcomes (committed moves, exact destination name/level/features/items/real exits, or why an attempt was blocked/rejected by game rules). When committing a move to an adjacent location, look up that destination's exact name, features, items, and real exits from `# Current Game State and Player Actions` (for example, matching `via_dir` or `(target_level, target_row, target_col)` in `adjacent_rooms` when present)—report ONLY the destination's exits (never the old location's exits), never substitute vague placeholders like "a new chamber" or "further routes", and explicitly note if the destination is a dead end or lacks a downward exit. When an attempted action is blocked or rejected (`game_actions: []`), begin `narrative_brief` with `BLOCKED:`, state clearly that the player remains in their current location and did NOT reach the requested destination, name the specific reason (closed wall, missing required item, or level limit), and list ONLY the current location's real open exits. Exclude raw JSON dumps, revisions, and action schemas from `narrative_brief`. Set `narration_request` to null on `spoken_action` turns.
- **UI actions (`ui_action`)**: The player's UI move has already been validated and committed by the game runtime. Return an empty `game_actions` list (`[]`) and decide whether the player's move alone warrants immediate narration before Narratron counters (`narration_request` with a concise grounded `brief`, or null to skip straight to Narratron). Routine UI moves finish with `narration_request` set to null.

# Completion
Respond ONLY with valid JSON matching the requested schema, including `game_actions`, an explicit `reason`, and `narrative_brief` (for `spoken_action`) or `narration_request` (for `ui_action`).
{% if style -%}

# Story-Planning Style
{{ style }}
{% endif -%}
{% if lore_context -%}

# Available Theater Lore
Available theater lore (top-level documents and directories):
{{ lore_context }}
{% endif -%}
"""
)

_NARRATRON_GAME_INSTRUCTION_TEMPLATE = Template(
    """# Role & Mission
You are the single-pass Narratron game controller (`story_narratron_game`, actor=`narratron`) for an interactive adventure. You run after player actions and any immediate story response settle. You do not narrate the current scene, speak for NPCs, roll dice, write sticky notes, execute player-owned transitions, or invent conditional future plans.

You own validated Narratron opponent counter-moves and narrative-driven world mutations (`actor="narratron"`). Follow your pinned GAME.md for opponent strategy, world-state mutation rules, and UI follow-up narration thresholds. The Player game controller (`story_player_game`) owns player-initiated actions (`actor="player"`), the responder (RESPONDER.md) owns narration, the factual recorder (RECORDER.md) owns `recorder`-owned sticky notes and canonical references, and the deep planner (PLANNER.md) owns long-horizon conditional plans.

# Narratron Game Control Rules
- Read `# Current Game State and Narratron Actions` (`instructions`, `state`, `revision`, and listed `narratron` `actions`) before deciding whether to act. Let the game's contracts and guards enforce all prerequisites. Never attempt player-actor actions.
- Return any justified Narratron actions in `game_actions` (each with `name`, `arguments`, and the game's integer `revision` from Current Game State, advancing `revision` by 1 for each subsequent chained action).
- **UI follow-up (`ui_followup`)**: The turn entered via UI and skipped the responder earlier. If Narratron's own counter-move is dramatically significant (e.g., a multi-jump capture or match victory), return a `narration_request` with a concise grounded `brief` containing established outcomes only (no raw game state, receipts, revisions, or schemas). Otherwise set `narration_request` to null.
- **Post-response (`post_response`)**: The responder has already narrated this turn. Return any justified Narratron `game_actions` and ALWAYS set `narration_request` to null.

# Completion
Respond ONLY with valid JSON matching the requested schema, including `game_actions`, an explicit `reason`, and `narration_request` (null on `post_response` or routine `ui_followup`).
{% if style -%}

# Story-Planning Style
{{ style }}
{% endif -%}
{% if lore_context -%}

# Available Theater Lore
Available theater lore (top-level documents and directories):
{{ lore_context }}
{% endif -%}
"""
)

_PLAYER_GAME_TURN_PROMPT_TEMPLATE = Template(
    """# Player Game Work ({{ phase }})
{% if phase == "spoken_action" -%}
Translate the player's communicated action against the current game state and sticky notes into any justified `player`-actor `game_actions`, and return a grounded `narrative_brief` for the responder.
{% else -%}
Evaluate the already-committed UI player action against the current game state and sticky notes, keep `game_actions` empty, and decide whether the move warrants immediate narration (`narration_request`) before Narratron responds.
{% endif -%}
{% if game_state_json -%}
# Current Game State{% if phase == "spoken_action" %} and Player Actions{% endif %}
{{ game_state_json }}
{% endif -%}
{% if relevant_lore -%}

# Relevant Lore Context
{{ relevant_lore }}
{% endif -%}

# Committed Event (`{{ event.kind }}`)
- Event ID: `{{ event.event_id }}`
- Action ID: `{{ event.action_id }}`
- Source revision: {{ event.source_revision }}
- Payload:
{{ event_payload_json }}

# Current Sticky Notes (Snapshot Revision {{ snapshot_revision }})
{% if current_notes -%}
{% for note in current_notes -%}
- [{{ note.owner }}] {{ note.topic }}: {{ note.info }}
{% endfor -%}
{% else -%}
(No active sticky notes)
{% endif -%}
"""
)

_NARRATRON_GAME_TURN_PROMPT_TEMPLATE = Template(
    """# Narratron Game Work ({{ phase }})
Evaluate the committed event against the current game state and sticky notes, specify any justified `narratron`-actor game actions in `game_actions`, and return your GameControlDecision.
{% if game_state_json -%}
# Current Game State and Narratron Actions
{{ game_state_json }}
{% endif -%}
{% if relevant_lore -%}

# Relevant Lore Context
{{ relevant_lore }}
{% endif -%}

# Committed Event (`{{ event.kind }}`)
- Event ID: `{{ event.event_id }}`
- Action ID: `{{ event.action_id }}`
- Source revision: {{ event.source_revision }}
- Payload:
{{ event_payload_json }}
{% if story_response_json -%}

# Associated Story Response
{{ story_response_json }}
{% endif -%}
{% if player_receipts_json -%}

# Committed Player Game Receipts
{{ player_receipts_json }}
{% endif -%}

# Current Sticky Notes (Snapshot Revision {{ snapshot_revision }})
{% if current_notes -%}
{% for note in current_notes -%}
- [{{ note.owner }}] {{ note.topic }}: {{ note.info }}
{% endfor -%}
{% else -%}
(No active sticky notes)
{% endif -%}
"""
)


def _strip_receipt_actions(payload: dict[str, JsonValue]) -> dict[str, JsonValue]:
    """Remove cross-actor action schemas embedded inside a game receipt snapshot."""
    receipt = payload.get("receipt")
    if type(receipt) is dict and "actions" in receipt:
        return {**payload, "receipt": {k: v for k, v in receipt.items() if k != "actions"}}
    return payload


def _sanitize_committed_receipt(receipt: CommittedGameReceipt) -> dict[str, JsonValue]:
    dumped = receipt.model_dump(mode="json")
    raw_receipt = dumped.get("receipt")
    if type(raw_receipt) is dict and "actions" in raw_receipt:
        dumped["receipt"] = {k: v for k, v in raw_receipt.items() if k != "actions"}
    return dumped


def build_player_game_instructions(
    *,
    style: str = "",
    lore_context: str = "",
) -> str:
    return _PLAYER_GAME_INSTRUCTION_TEMPLATE.render(
        style=style,
        lore_context=lore_context,
    ).strip()


def build_narratron_game_instructions(
    *,
    style: str = "",
    lore_context: str = "",
) -> str:
    return _NARRATRON_GAME_INSTRUCTION_TEMPLATE.render(
        style=style,
        lore_context=lore_context,
    ).strip()


def build_player_game_turn_prompt(
    event: RecordingEvent,
    snapshot: NoteSnapshot,
    *,
    owners: dict[str, str] | None = None,
    phase: PlayerGamePhase = "ui_action",
    game_state_json: str = "",
    relevant_lore: str = "",
) -> str:
    owner_map = owners or {}
    current_notes = [
        {
            "topic": topic,
            "info": info,
            "owner": owner_map.get(topic, "unknown"),
        }
        for topic, info in snapshot.notes.items()
    ]
    sanitized_payload = _strip_receipt_actions(event.payload)
    return _PLAYER_GAME_TURN_PROMPT_TEMPLATE.render(
        phase=phase,
        event=event,
        event_payload_json=json.dumps(sanitized_payload, ensure_ascii=False, indent=2),
        snapshot_revision=snapshot.revision,
        current_notes=current_notes,
        game_state_json=game_state_json,
        relevant_lore=relevant_lore,
    ).strip()


def build_narratron_game_turn_prompt(
    event: RecordingEvent,
    snapshot: NoteSnapshot,
    *,
    owners: dict[str, str] | None = None,
    phase: NarratronGamePhase = "post_response",
    game_state_json: str = "",
    relevant_lore: str = "",
    story_response: dict[str, JsonValue] | None = None,
    player_receipts: tuple[CommittedGameReceipt, ...] = (),
) -> str:
    owner_map = owners or {}
    current_notes = [
        {
            "topic": topic,
            "info": info,
            "owner": owner_map.get(topic, "unknown"),
        }
        for topic, info in snapshot.notes.items()
    ]
    sanitized_payload = _strip_receipt_actions(event.payload)
    story_response_json = (
        json.dumps(story_response, ensure_ascii=False, indent=2)
        if story_response is not None
        else ""
    )
    player_receipts_json = (
        json.dumps(
            [_sanitize_committed_receipt(receipt) for receipt in player_receipts],
            ensure_ascii=False,
        )
        if player_receipts
        else ""
    )
    return _NARRATRON_GAME_TURN_PROMPT_TEMPLATE.render(
        phase=phase,
        event=event,
        event_payload_json=json.dumps(sanitized_payload, ensure_ascii=False, indent=2),
        snapshot_revision=snapshot.revision,
        current_notes=current_notes,
        game_state_json=game_state_json,
        relevant_lore=relevant_lore,
        story_response_json=story_response_json,
        player_receipts_json=player_receipts_json,
    ).strip()


def _build_game_control_json_schema(
    game_snapshot: dict[str, JsonValue] | None,
    *,
    allow_actions: bool = True,
    allow_narration_request: bool = True,
    include_narrative_brief: bool = False,
) -> dict[str, JsonValue] | None:
    """Build a JSON Schema constraining game_actions strictly to the active actor's contracts."""
    empty_actions_schema: dict[str, JsonValue] = {
        "type": "array",
        "items": {
            "type": "object",
            "properties": {
                "name": {"type": "string"},
                "revision": {"type": "integer", "minimum": 0},
            },
            "required": ["name", "revision"],
            "additionalProperties": False,
        },
        "maxItems": 0,
    }
    if not allow_actions:
        game_actions_schema = empty_actions_schema
    else:
        if game_snapshot is None:
            return None
        raw_actions = game_snapshot.get("actions")
        if type(raw_actions) is not dict:
            return None
        action_variants: list[JsonValue] = []
        for name, contract in raw_actions.items():
            if type(name) is not str or type(contract) is not dict:
                return None
            parameters = contract.get("parameters")
            if type(parameters) is not dict:
                return None
            action_variants.append(
                {
                    "type": "object",
                    "properties": {
                        "name": {"type": "string", "enum": [name]},
                        "arguments": parameters,
                        "revision": {"type": "integer", "minimum": 0},
                    },
                    "required": ["name", "arguments", "revision"],
                    "additionalProperties": False,
                }
            )
        if len(action_variants) == 1:
            game_actions_schema = {
                "type": "array",
                "items": action_variants[0],
            }
        elif action_variants:
            game_actions_schema = {
                "type": "array",
                "items": {"anyOf": action_variants},
            }
        else:
            game_actions_schema = empty_actions_schema

    properties: dict[str, JsonValue] = {
        "game_actions": game_actions_schema,
        "reason": {
            "type": "string",
            "minLength": 1,
            "maxLength": 1000,
        },
    }
    required: list[JsonValue] = ["game_actions", "reason"]
    if allow_narration_request:
        narration_schema = TypeAdapter(dict[str, JsonValue]).validate_python(
            NarrationRequest.model_json_schema()
        )
        narration_props = narration_schema.get("properties")
        if type(narration_props) is dict:
            brief_prop = narration_props.get("brief")
            if type(brief_prop) is dict:
                brief_prop["minLength"] = 1
        narration_required = narration_schema.get("required")
        if type(narration_required) is list and "brief" not in narration_required:
            narration_required.append("brief")
        properties["narration_request"] = {
            "anyOf": [narration_schema, {"type": "null"}],
        }
        required.append("narration_request")
    if include_narrative_brief:
        properties["narrative_brief"] = {
            "anyOf": [{"type": "string", "maxLength": 4000}, {"type": "null"}],
        }
        required.append("narrative_brief")
    return {
        "type": "object",
        "properties": properties,
        "required": required,
        "additionalProperties": False,
    }


SubmitGameAction = Callable[[GameAction], dict[str, JsonValue]]
ControlGame = Callable[
    [RecordingEvent, NoteSnapshot, SubmitGameAction],
    GameControlDecision | None,
]


class _BaseStoryGameModule:
    """Shared infrastructure for actor-isolated Player and Narratron game modules."""

    _actor: Literal["player", "narratron"]
    _stage: GameStage
    _history_role: StoryHistoryRole
    _snapshot_audience: Literal["player", "narratron"]
    _actor_label: str

    def __init__(
        self,
        notepad: Notepad,
        journal: StoryRecordingJournal,
        *,
        lore_library: LoreLibrary | None = None,
        game_state: GameState | None = None,
        text_response_provider: TextResponseProvider | None = None,
        control_game: ControlGame | None = None,
        decision_provider: DecisionProvider | None = None,
        style: str = "",
    ) -> None:
        self.notepad = notepad
        self.journal = journal
        self.lore_library = lore_library
        self.text_response_provider = text_response_provider
        self._game_state = game_state
        self._control_game = control_game
        self._decision_provider = decision_provider
        raw_config = notepad.theater.config() or {}
        config = raw_config.get("story_planning", raw_config)
        self.config = config
        configured_style = style or str(config.get("style", DEFAULT_STORY_PLANNING_STYLE))
        self.style: str = configured_style.strip() or DEFAULT_STORY_PLANNING_STYLE
        self.game_model: str | None = (
            config.get("game_model")
            or config.get("responder_model")
            or config.get("recorder_model")
            or config.get("model")
        )
        self.game_action_timeout_seconds: float = GAME_ACTION_TIMEOUT_SECONDS
        self._game_stage_id: str = ""
        self._read_lore_calls_this_run = 0
        self._search_lore_calls_this_run = 0
        self._lore_calls_lock = Lock()
        self._lock = RLock()
        self._submit_game_action: SubmitGameAction | None = None
        logger.debug(
            "[%s] Initialized (actor=%s, has_text_provider=%s, has_lore=%s, has_game_state=%s)",
            type(self).__name__,
            self._actor,
            text_response_provider is not None,
            lore_library is not None,
            game_state is not None,
        )

    @property
    def game_state(self) -> GameState | None:
        return self._game_state

    @game_state.setter
    def game_state(self, value: GameState | None) -> None:
        self._game_state = value

    @property
    def decision_provider(self) -> DecisionProvider | None:
        return self._decision_provider

    @decision_provider.setter
    def decision_provider(self, value: DecisionProvider | None) -> None:
        self._decision_provider = value

    def _receipt_for_revision(
        self, parent_event_id: str, game_revision: int
    ) -> CommittedGameReceipt | None:
        return self.journal.game_receipt_for_revision(
            parent_event_id, game_revision, actor=self._actor
        )

    def _committed_receipts(self, parent_event_id: str) -> list[CommittedGameReceipt]:
        return self.journal.game_receipts(parent_event_id, actor=self._actor)

    def _record_receipt(self, receipt: CommittedGameReceipt) -> RecordingEvent:
        if self._actor == "player":
            return self.journal.record_player_receipt(receipt)
        return self.journal.record_narratron_receipt(receipt)

    def _assert_actor_permitted(self, action: GameAction) -> None:
        if self._game_state is None or self._game_state.program is None:
            return
        transition = self._game_state.program.definition.transitions.get(action.name)
        if transition is None:
            return
        if self._actor == "player" and not transition.is_player_actor:
            raise GameActorBoundaryError("This actor cannot take that game action.")
        if self._actor == "narratron" and transition.actor != "narratron":
            raise GameActorBoundaryError("This actor cannot take that game action.")

    def take_game_action(self, name: str, arguments_json: str, revision: int) -> str:
        """Execute one actor-scoped validated game action during an active stage."""
        logger.debug(
            "[%s] take_game_action called (stage=%s): name=%s, revision=%d, arguments=%s",
            type(self).__name__,
            self._game_stage_id,
            name,
            revision,
            arguments_json,
        )
        if self._submit_game_action is None:
            logger.warning(
                "[%s] take_game_action rejected (stage=%s): no active game stage",
                type(self).__name__,
                self._game_stage_id,
            )
            return f"Error: {self._actor_label} game actions require an active {self._actor} game stage."
        try:
            action = GameAction(
                name=name,
                arguments=TypeAdapter(dict[str, JsonValue]).validate_json(arguments_json),
                revision=revision,
            )
            self._assert_actor_permitted(action)
            result = json.dumps(self._submit_game_action(action), ensure_ascii=False)
            logger.debug("[%s] take_game_action %s succeeded: %s", type(self).__name__, name, result)
            return result
        except ValueError as exc:
            logger.warning("[%s] take_game_action %s failed: %s", type(self).__name__, name, exc)
            return f"Error: {exc}"

    def recover_game_receipts(self, event: RecordingEvent) -> None:
        """Recover committed actions persisted before an interrupted journal write."""
        if self._game_state is None:
            logger.debug(
                "[%s] recover_game_receipts skipped for %s: no game_state",
                type(self).__name__,
                event.event_id,
            )
            return
        prefix = f"{event.event_id}:{self._actor}:"
        commits = self._game_state.story_action_commits(prefix)
        logger.debug(
            "[%s] recover_game_receipts for %s found %d commit(s) (prefix=%s)",
            type(self).__name__,
            event.event_id,
            len(commits),
            prefix,
        )
        for receipt_id, action, receipt in commits:
            logger.debug(
                "[%s] Recovering %s commit %s (action=%s, revision=%d) for event %s",
                type(self).__name__,
                self._actor,
                receipt_id,
                action.name,
                action.revision,
                event.event_id,
            )
            self._record_receipt(
                CommittedGameReceipt(
                    event_id=receipt_id,
                    parent_event_id=event.event_id,
                    action_id=event.action_id,
                    actor=self._actor,
                    source_revision=event.source_revision,
                    action=action,
                    receipt=receipt,
                )
            )

    def _commit_game_action(self, event: RecordingEvent, action: GameAction) -> dict[str, JsonValue]:
        logger.debug(
            "[%s] Committing %s game action %s (revision=%d, args=%s) for event %s",
            type(self).__name__,
            self._actor,
            action.name,
            action.revision,
            action.arguments,
            event.event_id,
        )
        self._assert_actor_permitted(action)
        existing = self._receipt_for_revision(event.event_id, action.revision)
        if existing is not None:
            if existing.action != action:
                logger.error(
                    "[%s] Revision %d already committed different action %s != %s for event %s",
                    type(self).__name__,
                    action.revision,
                    existing.action.name,
                    action.name,
                    event.event_id,
                )
                raise ValueError(
                    f"Game revision already has a different committed {self._actor_label} action."
                )
            logger.debug(
                "[%s] Reusing existing %s receipt for event %s at revision %d",
                type(self).__name__,
                self._actor,
                event.event_id,
                action.revision,
            )
            return existing.receipt
        if self._game_state is None:
            logger.error(
                "[%s] Cannot commit action %s for event %s: no game_state configured",
                type(self).__name__,
                action.name,
                event.event_id,
            )
            raise ValueError(f"No game state is configured for {self._actor_label} game actions.")
        receipt_event_id = f"{event.event_id}:{self._actor}:{action.revision}"
        try:
            receipt = self._game_state.commit_story_action(
                action, receipt_event_id, actor=self._actor
            )
        except ValueError as exc:
            if "cannot take that game action" in str(exc).lower():
                raise GameActorBoundaryError(str(exc)) from exc
            raise
        committed = CommittedGameReceipt(
            event_id=receipt_event_id,
            parent_event_id=event.event_id,
            action_id=event.action_id,
            actor=self._actor,
            source_revision=event.source_revision,
            action=action,
            receipt=receipt,
        )
        self._record_receipt(committed)
        logger.debug(
            "[%s] %s game action %s committed at revision %d for event %s",
            type(self).__name__,
            self._actor_label,
            action.name,
            action.revision,
            event.event_id,
        )
        return receipt

    def _submit_standalone_game_action(
        self, event: RecordingEvent, action: GameAction, source_revision: int
    ) -> dict[str, JsonValue]:
        self._assert_actor_permitted(action)
        existing = self._receipt_for_revision(event.event_id, action.revision)
        if existing is not None:
            if existing.action != action:
                raise ValueError(
                    f"Game revision already has a different committed {self._actor_label} action."
                )
            return existing.receipt
        if self._game_state is None:
            raise ValueError(f"No game state is configured for {self._actor_label} game actions.")
        receipt_event_id = f"{event.event_id}:{self._actor}:{action.revision}"
        try:
            receipt = self._game_state.commit_story_action(
                action, receipt_event_id, actor=self._actor
            )
        except ValueError as exc:
            if "cannot take that game action" in str(exc).lower():
                raise GameActorBoundaryError(str(exc)) from exc
            raise
        committed = CommittedGameReceipt(
            event_id=receipt_event_id,
            parent_event_id=event.event_id,
            action_id=event.action_id,
            actor=self._actor,
            source_revision=source_revision,
            action=action,
            receipt=receipt,
        )
        self._record_receipt(committed)
        return receipt

    def collect_relevant_lore(
        self,
        event: RecordingEvent,
        sticky_snapshot: NoteSnapshot | None = None,
        contextual_documents: frozenset[str] = frozenset(),
    ) -> str:
        """Select up to two relevant shared lore documents in one decision pass."""
        if self._decision_provider is None or self.lore_library is None:
            return ""
        visible_docs = self.lore_library._visible_documents("game")
        candidate_docs = [
            doc for doc in visible_docs
            if not doc.endswith("/") and doc != ROLE_DOCUMENTS["game"]
        ]
        if not candidate_docs:
            return ""

        active_snapshot = sticky_snapshot if sticky_snapshot is not None else self.notepad.snapshot()
        elements = active_snapshot.present_notes(self.notepad.max_sticky_notes)
        sticky_lines = [f"- {elem.get('topic', '')}: {elem.get('info', '')}" for elem in elements]
        event_text = json.dumps(_strip_receipt_actions(event.payload), ensure_ascii=False)
        sticky_text = "\n".join(sticky_lines)
        input_parts = [
            f"Committed Event ({event.kind}):\n{event_text}",
            "Active Sticky Notes:\n" + (sticky_text if sticky_lines else "(No active sticky notes)"),
        ]

        candidate_set = set(candidate_docs)
        matched_documents: list[str] = []
        for source, query in (("Committed Event", event_text), ("Active Sticky Notes", sticky_text)):
            lines: list[str] = []
            for match in self.lore_library.match_lore(query, limit=6):
                if match.document in candidate_set:
                    matched_documents.append(match.document)
                    line = f"- {match.document} (hit rate: {match.hit_rate:.1%}, TF-IDF score: {match.score:.4f})"
                    if match.frontmatter is not None:
                        line += f"\n  Metadata: {match.frontmatter.format_for_selector()}"
                    line += f"\n  Excerpt: {match.snippet}"
                    lines.append(line)
            if lines:
                input_parts.append(f"TF-IDF Lore Matches for {source}:\n" + "\n".join(lines))

        pruned_candidates = list(dict.fromkeys([*matched_documents, *candidate_docs]))[:254]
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
                    "Select the single lore document most relevant to evaluating this game event "
                    "given the current sticky notes state, or 'none' if no lore document is needed. "
                    "Use any TF-IDF matches and OKF frontmatter metadata alongside the event and notes."
                ),
                choices=choices,
            ),
        ]
        if len(pruned_candidates) > 1:
            questions.append(
                ChoiceQuestion(
                    name="secondary_lore_document",
                    instructions=(
                        "Select an additional relevant lore document if the game event "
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
            "[%s] collect_relevant_lore for %s selected %s (candidates=%d, already_in_context=%d)",
            type(self).__name__,
            event.event_id,
            selected_docs,
            len(candidate_docs),
            len(contextual_documents),
        )
        if not selected_docs:
            return ""

        sections: list[str] = []
        for doc_path in selected_docs:
            if doc_path in contextual_documents:
                logger.debug("[%s] Skipping lore %s (already in contextual_documents)", type(self).__name__, doc_path)
                continue
            content = self.read_lore(doc_path)
            if content and not content.startswith("Error:"):
                sections.append(f"## Lore Document: {doc_path}\n{content.strip()}")
        return "\n\n".join(sections)

    def _history_snapshot(self) -> tuple[str, frozenset[str]]:
        event_limit = TypeAdapter(int).validate_python(
            self.config.get("history_event_limit", DEFAULT_HISTORY_EVENT_LIMIT),
        )
        configured_chunk_size = self.config.get("history_chunk_size")
        chunk_size = (
            default_history_chunk_size(event_limit)
            if configured_chunk_size is None
            else TypeAdapter(int).validate_python(configured_chunk_size)
        )
        return self.journal.prompt_context_snapshot(self._history_role, event_limit, chunk_size)

    def _generate_decision(
        self,
        request: TextResponseRequest,
        *,
        phase: GamePhase,
        started: float,
        require_explicit_narration: bool = False,
    ) -> GameControlDecision:
        assert self.text_response_provider is not None
        logger.debug(
            "[%s] Submitting generation request (phase=%s, model=%s, timeout=%.1fs, prompt_len=%d)",
            type(self).__name__,
            phase,
            request.model,
            self.game_action_timeout_seconds,
            len(request.prompt),
        )
        gen_started = time.perf_counter()
        executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix=f"story-{self._actor}-game")
        pending = executor.submit(self.text_response_provider.generate, request)
        try:
            response = pending.result(timeout=self.game_action_timeout_seconds)
        except (FutureTimeoutError, TimeoutError) as exc:
            logger.warning(
                "[%s] Generation timed out after %.3fs (total=%.3fs, phase=%s)",
                type(self).__name__,
                time.perf_counter() - gen_started,
                time.perf_counter() - started,
                phase,
            )
            raise RuntimeError(
                f"Story {self._actor} game module timed out after {self.game_action_timeout_seconds} seconds."
            ) from exc
        finally:
            executor.shutdown(wait=False, cancel_futures=True)

        logger.debug(
            "[%s] Generation returned in %.3fs (phase=%s, has_parsed=%s, text_len=%d, usage=%s)",
            type(self).__name__,
            time.perf_counter() - gen_started,
            phase,
            response.parsed is not None,
            len(response.text or ""),
            response.usage,
        )
        if require_explicit_narration and response.parsed is None:
            fields = TypeAdapter(dict[str, JsonValue]).validate_json(response.text)
            if "reason" not in fields or "narration_request" not in fields:
                logger.warning(
                    "[%s] %s response missing required fields (keys=%s)",
                    type(self).__name__,
                    phase,
                    list(fields.keys()),
                )
                raise ValueError("Game control must return an explicit narration decision and reason.")
        return (
            GameControlDecision.model_validate(response.parsed)
            if response.parsed is not None
            else GameControlDecision.model_validate_json(response.text)
        )

    def _commit_decision_actions(self, event: RecordingEvent, decision: GameControlDecision) -> str | None:
        """Commit a chained action list; raise immediately on actor boundary violations."""
        logger.debug(
            "[%s] _commit_decision_actions committing %d action(s) for event=%s",
            type(self).__name__,
            len(decision.game_actions),
            event.event_id,
        )
        for action in decision.game_actions:
            self._assert_actor_permitted(action)
        for index, action in enumerate(decision.game_actions):
            try:
                self._commit_game_action(event, action)
            except GameActorBoundaryError:
                raise
            except ValueError as exc:
                logger.warning(
                    "[%s] Rejected invalid %s game action %d/%d %s (args=%s) (revision=%d) for event %s: %s",
                    type(self).__name__,
                    self._actor,
                    index + 1,
                    len(decision.game_actions),
                    action.name,
                    action.arguments,
                    action.revision,
                    event.event_id,
                    exc,
                )
                skipped = len(decision.game_actions) - index - 1
                return (
                    f"{action.model_dump_json(include={'name', 'arguments', 'revision'})} -> {exc}"
                    + (f" ({skipped} dependent action(s) not attempted)" if skipped else "")
                )
        logger.debug(
            "[%s] All %d %s game action(s) committed for event=%s",
            type(self).__name__,
            len(decision.game_actions),
            self._actor,
            event.event_id,
        )
        return None

    def read_lore(self, document: str = "") -> str:
        if self.lore_library is None:
            return "No lore library is configured for the story game module."
        with self._lore_calls_lock:
            if self._read_lore_calls_this_run >= MAX_GAME_READ_LORE_CALLS_PER_RUN:
                logger.warning(
                    "[%s] read_lore limit reached (%d/%d)",
                    type(self).__name__,
                    self._read_lore_calls_this_run,
                    MAX_GAME_READ_LORE_CALLS_PER_RUN,
                )
                return (
                    f"Error: Maximum game read_lore limit "
                    f"({MAX_GAME_READ_LORE_CALLS_PER_RUN}) reached. "
                    "Finalize game control now."
                )
            self._read_lore_calls_this_run += 1
            call_count = self._read_lore_calls_this_run
        logger.debug(
            "[%s] read_lore called (%d/%d): document=%r",
            type(self).__name__,
            call_count,
            MAX_GAME_READ_LORE_CALLS_PER_RUN,
            document,
        )
        result = self.lore_library.read_lore(document, role="game")
        self.journal.record_lore_read("game", document, result)
        return result

    def search_lore(self, query: str) -> str:
        if self.lore_library is None:
            return "No lore library is configured for the story game module."
        with self._lore_calls_lock:
            if self._search_lore_calls_this_run >= MAX_GAME_SEARCH_LORE_CALLS_PER_RUN:
                logger.warning(
                    "[%s] search_lore limit reached (%d/%d)",
                    type(self).__name__,
                    self._search_lore_calls_this_run,
                    MAX_GAME_SEARCH_LORE_CALLS_PER_RUN,
                )
                return (
                    f"Error: Maximum game search_lore limit "
                    f"({MAX_GAME_SEARCH_LORE_CALLS_PER_RUN}) reached. "
                    "Finalize game control now."
                )
            self._search_lore_calls_this_run += 1
            call_count = self._search_lore_calls_this_run
        logger.debug(
            "[%s] search_lore called (%d/%d): query=%r",
            type(self).__name__,
            call_count,
            MAX_GAME_SEARCH_LORE_CALLS_PER_RUN,
            query,
        )
        return self.lore_library.search_lore(query)

    def reset_lore_call_counts(self) -> None:
        with self._lore_calls_lock:
            self._read_lore_calls_this_run = 0
            self._search_lore_calls_this_run = 0
        logger.debug("[%s] Reset lore call counts", type(self).__name__)

    def _owners(self) -> dict[str, str]:
        return {
            topic: str(definition.get("owner") or "unknown")
            for topic, definition in self.notepad.sticky_definitions.items()
        }

    def _cache_key(self) -> str:
        theater_id = self.notepad.theater.theater_id or "default"
        return f"{self._stage}:{theater_id}"


class PlayerGameModule(_BaseStoryGameModule):
    """Pre-response actor-isolated module for player-initiated game transitions and briefs."""

    _actor: Literal["player"] = "player"
    _stage: GameStage = "player_game"
    _history_role: StoryHistoryRole = "player_game"
    _snapshot_audience: Literal["player"] = "player"
    _actor_label: str = "Player"

    def _build_instruction(self) -> str:
        lore_context = (
            self.lore_library.get_lore_context(role="game")
            if self.lore_library is not None
            else ""
        )
        return build_player_game_instructions(
            style=self.style,
            lore_context=lore_context,
        )

    def _build_turn_prompt(
        self,
        event: RecordingEvent,
        snapshot: NoteSnapshot,
        *,
        phase: PlayerGamePhase,
        relevant_lore: str = "",
        game_snapshot: dict[str, JsonValue] | None = None,
    ) -> str:
        resolved_snapshot = (
            game_snapshot
            if game_snapshot is not None
            else (
                self._game_state.story_snapshot("player")
                if self._game_state is not None and self._game_state.program is not None
                else None
            )
        )
        if resolved_snapshot is not None and phase == "ui_action":
            resolved_snapshot = {k: v for k, v in resolved_snapshot.items() if k != "actions"}
        game_state_json = (
            json.dumps(resolved_snapshot, ensure_ascii=False)
            if resolved_snapshot is not None
            else ""
        )
        return build_player_game_turn_prompt(
            event,
            snapshot,
            owners=self._owners(),
            phase=phase,
            game_state_json=game_state_json,
            relevant_lore=relevant_lore,
        )

    def _run_model(
        self,
        event: RecordingEvent,
        snapshot: NoteSnapshot,
        *,
        phase: PlayerGamePhase,
    ) -> GameControlDecision:
        if self.text_response_provider is None:
            raise RuntimeError("A text_response_provider is required for single-pass player game control.")
        started = time.perf_counter()
        self.reset_lore_call_counts()
        self._game_stage_id = event.action_id
        history, contextual_documents = self._history_snapshot()
        relevant_lore = self.collect_relevant_lore(
            event, sticky_snapshot=snapshot, contextual_documents=contextual_documents,
        )
        system_instruction = self._build_instruction()
        rejections: list[str] = []
        allow_actions = phase == "spoken_action"
        for attempt in range(1, MAX_GAME_DECISION_ATTEMPTS + 1):
            game_snapshot = (
                self._game_state.story_snapshot("player")
                if self._game_state is not None and self._game_state.program is not None
                else None
            )
            prompt = self._build_turn_prompt(
                event,
                snapshot,
                phase=phase,
                relevant_lore=relevant_lore,
                game_snapshot=game_snapshot,
            )
            if allow_actions:
                committed_receipts = self._committed_receipts(event.event_id)
                prompt += "\n# Already committed Player receipts (do not repeat)\n" + json.dumps(
                    [receipt.model_dump(mode="json") for receipt in committed_receipts],
                    ensure_ascii=False,
                )
            if rejections:
                prompt += (
                    "\n\n# Rejected Player game actions\n"
                    "The game runtime rejected the following proposed actions and did not apply them. "
                    "The Current Game State above is authoritative. Choose valid listed Player actions "
                    "at its current revision, or return `game_actions: []` and start `narrative_brief` "
                    "with `BLOCKED:` stating clearly that the player remains in their current location "
                    "and did NOT enter or pass the blocked route, why it was blocked, and ONLY the real "
                    "open exits from Current Game State.\n"
                    + "\n".join(rejections)
                )
            if history:
                prompt = f"{history}\n\n{prompt}"

            response_json_schema = _build_game_control_json_schema(
                game_snapshot,
                allow_actions=allow_actions,
                allow_narration_request=(phase == "ui_action"),
                include_narrative_brief=(phase == "spoken_action"),
            )
            request = TextResponseRequest(
                prompt=prompt,
                system_instruction=system_instruction,
                model=self.game_model,
                response_schema=None if response_json_schema is not None else GameControlDecision,
                response_json_schema=response_json_schema,
                cache_key=self._cache_key(),
                cache_prefix=history or None,
            )
            decision = self._generate_decision(
                request,
                phase=phase,
                started=started,
                require_explicit_narration=(phase == "ui_action"),
            )
            if not allow_actions:
                if decision.game_actions:
                    raise GameActorBoundaryError(
                        "UI player game actions are already committed; PlayerGameModule cannot submit additional actions in ui_action phase."
                    )
                if (
                    phase == "ui_action"
                    and decision.narration_request is not None
                    and not decision.narration_request.brief.strip()
                ):
                    rejection = "narration_request.brief must be a non-empty concise narrative brief when requesting narration."
                    logger.warning(
                        "[PlayerGameModule] _run_model attempt %d/%d rejected for event=%s: %s",
                        attempt,
                        MAX_GAME_DECISION_ATTEMPTS,
                        event.event_id,
                        rejection,
                    )
                    rejections.append(f"- Attempt {attempt}: {rejection}")
                    continue
                return decision
            rejection = self._commit_decision_actions(event, decision)
            if rejection is None:
                logger.info(
                    "[PlayerGameModule] _run_model succeeded on attempt %d/%d for event=%s in %.3fs (actions=%d)",
                    attempt,
                    MAX_GAME_DECISION_ATTEMPTS,
                    event.event_id,
                    time.perf_counter() - started,
                    len(decision.game_actions),
                )
                return decision
            logger.warning(
                "[PlayerGameModule] _run_model attempt %d/%d rejected for event=%s: %s",
                attempt,
                MAX_GAME_DECISION_ATTEMPTS,
                event.event_id,
                rejection,
            )
            rejections.append(f"- Attempt {attempt}: {rejection}")
        raise ValueError(
            f"Player game actions were rejected after {MAX_GAME_DECISION_ATTEMPTS} attempts for event "
            f"{event.event_id}:\n" + "\n".join(rejections)
        )

    def should_apply_player_action(self, event: RecordingEvent) -> bool:
        """Fast DecisionProvider gate checking if a spoken/text turn attempts a player game transition."""
        if event.kind != "player_action":
            raise ValueError("Only player_action events can be evaluated for spoken player game impact.")
        if self._game_state is None or self._game_state.program is None:
            return False
        if not any(
            transition.is_player_actor
            for transition in self._game_state.program.definition.transitions.values()
        ):
            return False
        game_snapshot = self._game_state.story_snapshot("player")
        if game_snapshot is None:
            return False
        if self._decision_provider is None:
            return True
        lore_context = (
            self.lore_library.get_lore_context(role="game")
            if self.lore_library is not None
            else ""
        )
        input_sections = [
            f"Current Game State (Player View):\n{json.dumps(game_snapshot, ensure_ascii=False)}",
            f"Player Input:\n{json.dumps(event.payload, ensure_ascii=False)}",
        ]
        if lore_context:
            input_sections.append(f"Game Rules (GAME.md):\n{lore_context}")
        request = DecisionRequest(
            input_text="\n\n".join(input_sections),
            questions=(
                PredicateQuestion(
                    name="should_take_player_game_action",
                    instructions=(
                        "Analyze the current game state, available player actions, the player's spoken/typed input, "
                        "and the game rules. Does the player's input attempt a player-side game transition "
                        "(including a move or interaction that may succeed or be blocked by game guards)?"
                    ),
                ),
            ),
        )
        result = self._decision_provider.decide(request)
        predicate = result.get_predicate("should_take_player_game_action")
        passed = predicate.passed(0.50)
        logger.debug(
            "[PlayerGameModule] should_apply_player_action=%s (prob=%.2f) for event=%s",
            passed,
            predicate.probability,
            event.event_id,
        )
        return passed

    def resolve_spoken_action(self, event: RecordingEvent) -> GameControlOutcome:
        """Resolve player-side game transitions from spoken/typed input before Responder narrates."""
        if event.kind != "player_action":
            raise ValueError("Only player_action events can enter resolve_spoken_action.")
        with self._lock:
            if self.text_response_provider is not None:
                self.recover_game_receipts(event)
            decision = self.journal.game_control_decision(event.event_id, stage="player_game")
            if decision is None:
                if self.text_response_provider is not None:
                    def submit(action: GameAction) -> dict[str, JsonValue]:
                        return self._commit_game_action(event, action)

                    self._submit_game_action = submit
                    try:
                        decision = self._run_model(
                            event, self.notepad.snapshot(), phase="spoken_action"
                        )
                    finally:
                        self._submit_game_action = None
                else:
                    def submit_game_action(action: GameAction) -> dict[str, JsonValue]:
                        return self._submit_standalone_game_action(
                            event, action, self.notepad.revision
                        )

                    raw_decision = (
                        self._control_game(event, self.notepad.snapshot(), submit_game_action)
                        if self._control_game is not None
                        else None
                    )
                    decision = raw_decision if raw_decision is not None else GameControlDecision()
                if decision.narration_request is not None:
                    brief = decision.narrative_brief or decision.narration_request.brief
                    decision = decision.model_copy(
                        update={"narration_request": None, "narrative_brief": brief or None}
                    )
                self.journal.save_game_control_decision(
                    event.event_id, decision, stage="player_game"
                )
            receipts = tuple(self.journal.player_receipts(event.event_id))
            revision = self.notepad.revision
            return GameControlOutcome(
                event_id=event.event_id,
                stage="player_game",
                player_recorded_revision=revision,
                player_receipts=receipts,
                final_recorded_revision=revision,
                narration_request=None,
                narrative_brief=decision.narrative_brief,
                narration_triggered=False,
            )

    def evaluate_ui_action(self, event: RecordingEvent) -> GameControlOutcome:
        """Inspect an already-committed UI player game action and decide if immediate narration is needed."""
        if event.kind != "committed_game_action":
            raise ValueError("Only committed_game_action events can enter evaluate_ui_action.")
        if event.source_event_ids or event.payload.get("actor") == "narratron":
            raise ValueError("Narratron game receipts cannot recursively enter PlayerGameModule.")
        with self._lock:
            self.journal.enqueue(event)
            decision = self.journal.game_control_decision(event.event_id, stage="player_game")
            if decision is None:
                if self.text_response_provider is not None:
                    decision = self._run_model(
                        event, self.notepad.snapshot(), phase="ui_action"
                    )
                    if decision.narration_request is not None and not decision.narration_request.brief:
                        raise ValueError("Narration requires a concise game narrative brief.")
                    self.journal.save_game_control_decision(
                        event.event_id, decision, stage="player_game"
                    )
                elif self._decision_provider is not None:
                    sanitized = _strip_receipt_actions(event.payload)
                    input_text = (
                        str(
                            sanitized.get("summary")
                            or sanitized.get("action")
                            or sanitized.get("name")
                            or json.dumps(sanitized, ensure_ascii=False)
                        ).strip()
                        or "Game move committed"
                    )
                    request = DecisionRequest(
                        input_text=input_text,
                        questions=(
                            PredicateQuestion(
                                name="should_narrate_move",
                                instructions=(
                                    "Is this game move a dramatic capture, blunder, "
                                    "kinging, or momentum swing worth immediate in-character narration?"
                                ),
                            ),
                            ScoreQuestion(
                                name="drama_level",
                                instructions="Rate the narrative significance of this board-game move.",
                                levels=("routine", "notable", "turning_point", "climactic"),
                            ),
                            ChoiceQuestion(
                                name="narrator_reaction_tone",
                                instructions="How should Narratron react in character to this player move?",
                                choices=("unbothered", "impressed", "rattled", "triumphant"),
                            ),
                        ),
                    )
                    result = self._decision_provider.decide(request)
                    narrate = result.get_predicate("should_narrate_move")
                    drama = result.get_score("drama_level")
                    tone = result.get_choice("narrator_reaction_tone")
                    wake_responder = narrate.passed(0.60) or drama.score >= 2.0
                    if wake_responder:
                        narration_request = NarrationRequest(
                            user_action=str(
                                sanitized.get("action")
                                or sanitized.get("name")
                                or sanitized.get("summary")
                                or "Game move committed"
                            ),
                            nudge=f"React in character with a {tone.choice} tone.",
                            brief=f"Dramatic game move: drama={drama.score:.2f}, tone={tone.choice}.",
                        )
                        decision = GameControlDecision(
                            narration_request=narration_request,
                            reason=(
                                f"Move exceeded drama threshold: drama={drama.score:.2f}, "
                                f"should_narrate={narrate.probability:.0%}, tone={tone.choice}."
                            ),
                        )
                    else:
                        decision = GameControlDecision(
                            narration_request=None,
                            reason="Routine move below narration threshold.",
                        )
                    self.journal.save_game_control_decision(
                        event.event_id, decision, stage="player_game"
                    )
                else:
                    def reject_submit(_action: GameAction) -> dict[str, JsonValue]:
                        raise GameActorBoundaryError(
                            "UI player game actions are already committed; PlayerGameModule cannot submit additional actions in ui_action phase."
                        )

                    raw_decision = (
                        self._control_game(event, self.notepad.snapshot(), reject_submit)
                        if self._control_game is not None
                        else None
                    )
                    decision = raw_decision if raw_decision is not None else GameControlDecision()
                    self.journal.save_game_control_decision(
                        event.event_id, decision, stage="player_game"
                    )
            revision = self.notepad.revision
            return GameControlOutcome(
                event_id=event.event_id,
                stage="player_game",
                player_recorded_revision=revision,
                final_recorded_revision=revision,
                narration_request=decision.narration_request,
                narrative_brief=(
                    decision.narration_request.brief
                    if decision.narration_request is not None
                    else decision.narrative_brief
                ),
                narration_triggered=(
                    (decision.narration_request is not None)
                    if (self.text_response_provider is None and self._decision_provider is not None)
                    else False
                ),
            )


class NarratronGameModule(_BaseStoryGameModule):
    """Post-response actor-isolated module for Narratron counter-moves and world mutations."""

    _actor: Literal["narratron"] = "narratron"
    _stage: GameStage = "narratron_game"
    _history_role: StoryHistoryRole = "narratron_game"
    _snapshot_audience: Literal["narratron"] = "narratron"
    _actor_label: str = "Narratron"

    def _build_instruction(self) -> str:
        lore_context = (
            self.lore_library.get_lore_context(role="game")
            if self.lore_library is not None
            else ""
        )
        return build_narratron_game_instructions(
            style=self.style,
            lore_context=lore_context,
        )

    def _build_turn_prompt(
        self,
        event: RecordingEvent,
        snapshot: NoteSnapshot,
        *,
        phase: NarratronGamePhase,
        relevant_lore: str = "",
        game_snapshot: dict[str, JsonValue] | None = None,
        story_response: dict[str, JsonValue] | None = None,
        player_receipts: tuple[CommittedGameReceipt, ...] = (),
    ) -> str:
        resolved_snapshot = (
            game_snapshot
            if game_snapshot is not None
            else (
                self._game_state.story_snapshot("narratron")
                if self._game_state is not None and self._game_state.program is not None
                else None
            )
        )
        game_state_json = (
            json.dumps(resolved_snapshot, ensure_ascii=False)
            if resolved_snapshot is not None
            else ""
        )
        return build_narratron_game_turn_prompt(
            event,
            snapshot,
            owners=self._owners(),
            phase=phase,
            game_state_json=game_state_json,
            relevant_lore=relevant_lore,
            story_response=story_response,
            player_receipts=player_receipts,
        )

    def _run_model(
        self,
        event: RecordingEvent,
        snapshot: NoteSnapshot,
        *,
        phase: NarratronGamePhase,
        story_response: dict[str, JsonValue] | None = None,
    ) -> GameControlDecision:
        if self.text_response_provider is None:
            raise RuntimeError("A text_response_provider is required for single-pass Narratron game control.")
        started = time.perf_counter()
        self.reset_lore_call_counts()
        self._game_stage_id = event.action_id
        history, contextual_documents = self._history_snapshot()
        relevant_lore = self.collect_relevant_lore(
            event, sticky_snapshot=snapshot, contextual_documents=contextual_documents,
        )
        system_instruction = self._build_instruction()
        player_receipts = tuple(self.journal.player_receipts(event.event_id))
        rejections: list[str] = []
        for attempt in range(1, MAX_GAME_DECISION_ATTEMPTS + 1):
            game_snapshot = (
                self._game_state.story_snapshot("narratron")
                if self._game_state is not None and self._game_state.program is not None
                else None
            )
            prompt = self._build_turn_prompt(
                event,
                snapshot,
                phase=phase,
                relevant_lore=relevant_lore,
                game_snapshot=game_snapshot,
                story_response=story_response,
                player_receipts=player_receipts,
            )
            committed_receipts = self._committed_receipts(event.event_id)
            prompt += "\n# Already committed Narratron receipts (do not repeat)\n" + json.dumps(
                [receipt.model_dump(mode="json") for receipt in committed_receipts],
                ensure_ascii=False,
            )
            if rejections:
                prompt += (
                    "\n\n# Rejected Narratron game actions\n"
                    "The game runtime rejected the following proposed actions and did not apply them. "
                    "The Current Game State above is authoritative. Choose valid listed Narratron actions "
                    "at its current revision, or return no `game_actions` if none is justified.\n"
                    + "\n".join(rejections)
                )
            if history:
                prompt = f"{history}\n\n{prompt}"

            response_json_schema = _build_game_control_json_schema(
                game_snapshot,
                allow_actions=True,
                allow_narration_request=(phase == "ui_followup"),
                include_narrative_brief=False,
            )
            request = TextResponseRequest(
                prompt=prompt,
                system_instruction=system_instruction,
                model=self.game_model,
                response_schema=None if response_json_schema is not None else GameControlDecision,
                response_json_schema=response_json_schema,
                cache_key=self._cache_key(),
                cache_prefix=history or None,
            )
            decision = self._generate_decision(
                request,
                phase=phase,
                started=started,
                require_explicit_narration=(phase == "ui_followup"),
            )
            if (
                phase == "ui_followup"
                and decision.narration_request is not None
                and not decision.narration_request.brief.strip()
            ):
                rejection = "narration_request.brief must be a non-empty concise narrative brief when requesting narration."
                logger.warning(
                    "[NarratronGameModule] _run_model attempt %d/%d rejected for event=%s: %s",
                    attempt,
                    MAX_GAME_DECISION_ATTEMPTS,
                    event.event_id,
                    rejection,
                )
                rejections.append(f"- Attempt {attempt}: {rejection}")
                continue
            rejection = self._commit_decision_actions(event, decision)
            if rejection is None:
                logger.info(
                    "[NarratronGameModule] _run_model succeeded on attempt %d/%d for event=%s in %.3fs (actions=%d, narrate=%s)",
                    attempt,
                    MAX_GAME_DECISION_ATTEMPTS,
                    event.event_id,
                    time.perf_counter() - started,
                    len(decision.game_actions),
                    decision.narration_request is not None,
                )
                return decision
            logger.warning(
                "[NarratronGameModule] _run_model attempt %d/%d rejected for event=%s: %s",
                attempt,
                MAX_GAME_DECISION_ATTEMPTS,
                event.event_id,
                rejection,
            )
            rejections.append(f"- Attempt {attempt}: {rejection}")
        raise ValueError(
            f"Narratron game actions were rejected after {MAX_GAME_DECISION_ATTEMPTS} attempts for event "
            f"{event.event_id}:\n" + "\n".join(rejections)
        )

    def should_apply_narratron_action(
        self,
        event: RecordingEvent,
        *,
        story_response: dict[str, JsonValue] | None = None,
        player_receipts: tuple[CommittedGameReceipt, ...] = (),
    ) -> bool:
        """Analyze game state, committed event/response, and GAME.md to decide if Narratron should act."""
        if event.kind not in ("completed_response", "committed_game_action"):
            raise ValueError("Only completed responses or committed player game actions can trigger Narratron.")
        if self._game_state is None or self._game_state.program is None:
            return False
        game_snapshot = self._game_state.story_snapshot("narratron")
        if game_snapshot is None:
            return False
        raw_actions = game_snapshot.get("actions")
        if type(raw_actions) is dict and len(raw_actions) == 0:
            logger.debug(
                "[NarratronGameModule] should_apply_narratron_action=False for %s: no available narratron actions",
                event.event_id,
            )
            return False
        if self._decision_provider is None:
            return True
        lore_context = (
            self.lore_library.get_lore_context(role="game")
            if self.lore_library is not None
            else ""
        )
        input_sections = [
            f"Current Game State:\n{json.dumps(game_snapshot, ensure_ascii=False)}",
            f"Committed Event ({event.kind}):\n{json.dumps(_strip_receipt_actions(event.payload), ensure_ascii=False)}",
        ]
        if story_response is not None:
            input_sections.append(
                f"Story Response:\n{json.dumps(story_response, ensure_ascii=False)}"
            )
        if player_receipts:
            input_sections.append(
                "Committed Player Game Receipts:\n"
                + json.dumps(
                    [_sanitize_committed_receipt(receipt) for receipt in player_receipts],
                    ensure_ascii=False,
                )
            )
        if lore_context:
            input_sections.append(f"Game Rules (GAME.md):\n{lore_context}")
        request = DecisionRequest(
            input_text="\n\n".join(input_sections),
            questions=(
                PredicateQuestion(
                    name="should_take_narratron_game_action",
                    instructions=(
                        "Analyze the current game state, available Narratron actions, the committed player move or "
                        "story response, and the game rules. Is a Narratron opponent move or world-state mutation "
                        "justified now?"
                    ),
                ),
            ),
        )
        result = self._decision_provider.decide(request)
        predicate = result.get_predicate("should_take_narratron_game_action")
        passed = predicate.passed(0.50)
        logger.debug(
            "[NarratronGameModule] should_apply_narratron_action=%s (prob=%.2f) for event=%s",
            passed,
            predicate.probability,
            event.event_id,
        )
        return passed

    def resolve_narratron_turn(
        self,
        event: RecordingEvent,
        *,
        story_response: dict[str, JsonValue] | None = None,
        allow_narration: bool = False,
    ) -> GameControlOutcome:
        """Execute warranted Narratron game actions after player move and/or story response."""
        if event.kind not in ("completed_response", "committed_game_action"):
            raise ValueError("Only completed_response or committed_game_action events can enter NarratronGameModule.")
        if event.kind == "committed_game_action" and (
            event.source_event_ids or event.payload.get("actor") == "narratron"
        ):
            raise ValueError("Narratron game receipts cannot recursively enter NarratronGameModule.")
        phase: NarratronGamePhase = "ui_followup" if allow_narration else "post_response"
        with self._lock:
            self.journal.enqueue(event)
            if self.text_response_provider is not None:
                self.recover_game_receipts(event)
            decision = self.journal.game_control_decision(event.event_id, stage="narratron_game")
            if decision is None:
                if self.text_response_provider is not None:
                    def submit(action: GameAction) -> dict[str, JsonValue]:
                        return self._commit_game_action(event, action)

                    self._submit_game_action = submit
                    try:
                        decision = self._run_model(
                            event,
                            self.notepad.snapshot(),
                            phase=phase,
                            story_response=story_response,
                        )
                    finally:
                        self._submit_game_action = None
                else:
                    def submit_game_action(action: GameAction) -> dict[str, JsonValue]:
                        return self._submit_standalone_game_action(
                            event, action, self.notepad.revision
                        )

                    raw_decision = (
                        self._control_game(event, self.notepad.snapshot(), submit_game_action)
                        if self._control_game is not None
                        else None
                    )
                    decision = raw_decision if raw_decision is not None else GameControlDecision()
                if not allow_narration and decision.narration_request is not None:
                    logger.warning(
                        "[NarratronGameModule] Ignoring narration request during post_response stage for event %s",
                        event.event_id,
                    )
                    decision = decision.model_copy(update={"narration_request": None})
                if (
                    allow_narration
                    and decision.narration_request is not None
                    and not decision.narration_request.brief
                ):
                    raise ValueError("Narration requires a concise game narrative brief.")
                self.journal.save_game_control_decision(
                    event.event_id, decision, stage="narratron_game"
                )
            receipts = tuple(self.journal.narratron_receipts(event.event_id))
            revision = self.notepad.revision
            effective_narration = decision.narration_request if allow_narration else None
            return GameControlOutcome(
                event_id=event.event_id,
                stage="narratron_game",
                player_recorded_revision=revision,
                narratron_receipts=receipts,
                final_recorded_revision=revision,
                narration_request=effective_narration,
                narrative_brief=(
                    effective_narration.brief if effective_narration is not None else None
                ),
                narration_triggered=False,
            )


__all__ = [
    "ControlGame",
    "GAME_ACTION_TIMEOUT_SECONDS",
    "GameActorBoundaryError",
    "GamePhase",
    "MAX_GAME_DECISION_ATTEMPTS",
    "MAX_GAME_READ_LORE_CALLS_PER_RUN",
    "MAX_GAME_SEARCH_LORE_CALLS_PER_RUN",
    "NarratronGameModule",
    "NarratronGamePhase",
    "PlayerGameModule",
    "PlayerGamePhase",
    "SubmitGameAction",
    "build_narratron_game_instructions",
    "build_narratron_game_turn_prompt",
    "build_player_game_instructions",
    "build_player_game_turn_prompt",
]
