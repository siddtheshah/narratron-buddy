"""Single-pass long-horizon story planner with decision-based context and scratchpad carryover."""

from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
import json
import logging
from threading import Lock

from jinja2 import Template
from pydantic import JsonValue, TypeAdapter

from components.lore_library import LoreLibrary, ROLE_DOCUMENTS
from components.notepad import Notepad, NoteSnapshot, StaleNoteSnapshot
from components.reference_manager import ReferenceManager
from components.story.planner_batch import PlannerBatch, PlannerDecision, merge_reference_updates
from components.story.story_handoffs import CanonicalReferenceUpdate
from components.story.story_models import DEFAULT_STORY_PLANNING_STYLE, STORY_REQUEST_TIMEOUT
from components.story.story_recording_journal import (
    DEFAULT_HISTORY_EVENT_LIMIT,
    StoryRecordingJournal,
    default_history_chunk_size,
)
from components.theater_manager import Theater
from game_engine.game_state import GameState
from providers.decision_provider import (
    MAX_DECISION_QUESTIONS,
    DecisionProvider,
    DecisionRequest,
    PredicateQuestion,
)
from providers.text_response_provider import TextResponseProvider, TextResponseProviderError, TextResponseRequest


logger = logging.getLogger(__name__)

MAX_PLANNER_ATTEMPTS = 3
MAX_PLANNER_CONTEXT_SOURCES = 6
PLANNER_CONTEXT_MIN_PROBABILITY = 0.25
DEFAULT_TOKEN_BUDGET_PER_EVENT = 16384
DEFAULT_SCRATCHPAD_CHARACTER_LIMIT = 12000
DEFAULT_PLANNER_DEPTH = 1
MAX_DEEP_READ_LORE_CALLS_PER_RUN = MAX_PLANNER_CONTEXT_SOURCES
MAX_DEEP_SEARCH_LORE_CALLS_PER_RUN = 6


_PLANNER_INSTRUCTION_TEMPLATE = Template(
    """# Role & Mission
You are the deep planner for an interactive adventure. You do not narrate the current scene and you never choose actions, speech, thoughts, or feelings for the player. Take a broad view of the player's accumulated actions, established lore, unresolved setups, off-screen actors, deadlines, and world consequences.

You own `planner`-owned sticky notes and planner-driven reference updates. Assimilate incoming story updates and return one `PlannerDecision` with:
- `updates`: one patch per changed `planner`-owned topic (empty list if nothing changed). For field-backed notes supply `fields` as a list of `{name, value}` pairs for changed fields only, using exact field names and plain strings; omitted fields are preserved. For single-value notes supply `text` instead. Never write `recorder`-owned topics.
- `reference_updates`: optional list of player, character, or scene reference updates (`kind`: `"character"`, `"scene"`, or `"player"`; empty list if unchanged). For characters, focus primarily on how they feel, their impressions of the player and recent events, and their evolving agendas grounded in established lore (`personality`, `motivation`, `quirk`); only update `description` (visual appearance) when their plans or off-screen preparations would change how they look, or when their appearance has not been defined yet. For scenes and player references, update `description` when off-screen plans alter a location or when an upcoming reference's appearance has not been defined yet. Leave unchanged fields empty (or `null` for `gender`) so existing traits are preserved.
- `scratchpad`: optional full replacement text for your private planning scratchpad (carry forward off-screen motives, branches, dependencies, and open questions). Return `null` to keep the existing scratchpad unchanged; only supply new text when your private working plan actually changes.
{% if planner_depth > 1 -%}
- `read_lore` / `search_lore`: optional lore document paths or short search queries if the selected background is missing context you need (leave empty if you have enough). Requested excerpts will be supplied on your next internal turn.
- `done`: you have up to {{ planner_depth }} internal planning turns for this event. Set `done` to `false` to take another internal turn to refine your plan or review requested lore, or `true` when your plan is complete.
{% endif -%}
{% if allow_freeform -%}
Freeform sticky creation is enabled. Use `text` for concise contingent plans with no declared topic. Avoid duplicating existing topics. Declared topics still require their owner's schema.
{% endif -%}
Follow your pinned PLANNER.md for adventure-specific priorities. The responder (RESPONDER.md) owns immediate action resolution and narration, and the recorder (RECORDER.md) owns factual state recording and bookkeeping. Player Action events are intentions awaiting resolution: prepare plans immediately, but never record attempted actions as successful, spend resources, advance clocks, or apply consequences until a Responder Response or committed game event establishes them. The response is a second event for the same action, not another player turn; never apply its costs or consequences twice.

# Non-Negotiable Planning Rules
- Committed events are immutable facts. Replan around them; never retcon them to protect an outline.
- Review any `planning_signals` from the responder, but perform your own independent analysis across the full turn (action, narration, dialogue, dice results, and lore constraints).
- Preserve player agency. Never prescribe player actions.
- Maintain causal continuity across many turns. Advance factions and antagonists off-screen when their knowledge, resources, motives, and elapsed time justify it.
- Audit earlier player behavior when lore calls for counter-plotting. Opposition should investigate evidence the player plausibly left, but must not gain impossible knowledge.
- Think across short, medium, and long horizons, publishing concise contingent guidance in planner-owned topics.
- Keep character and scene references current via `reference_updates`: whenever an NPC's feelings, impressions of the player, or off-screen agenda shift based on established lore and recent turns, emit a `character` update (`personality`, `motivation`, `quirk`); update `description` when planned preparations would change their appearance or when a character or scene appearance is not yet defined.
- Respect field limits and keep sticky values concise. Factual inventory, location, stats, and resources are maintained by the recorder.
- Prefer established lore over invention.
{% if has_game -%}
- Read the Current Game State to develop conditional plans. Game state is read only; only the recorder executes game actions.
{% endif -%}
{% if style -%}

# Story-Planning Style
{{ style }}
{% endif -%}
{% if sticky_schema_json -%}

# Planner Sticky State Schema Reference
Each topic below is planner-owned and independently validated. Omit unchanged topics.
{{ sticky_schema_json }}
{% endif -%}
{% if lore_context -%}

# Available Theater Lore
Available theater lore (top-level documents and directories):
{{ lore_context }}
{% endif -%}
"""
)


@dataclass(frozen=True)
class PlannerProviders:
    text: TextResponseProvider
    decisions: DecisionProvider


def build_planner_instructions(
    *,
    style: str = "",
    sticky_schema_json: str = "",
    lore_context: str = "",
    has_game: bool = False,
    allow_freeform: bool = False,
    planner_depth: int = DEFAULT_PLANNER_DEPTH,
) -> str:
    return _PLANNER_INSTRUCTION_TEMPLATE.render(
        style=style,
        sticky_schema_json=sticky_schema_json,
        lore_context=lore_context,
        has_game=has_game,
        allow_freeform=allow_freeform,
        planner_depth=planner_depth,
    ).strip()


def _resolve_planner_model(config: dict[str, JsonValue]) -> str:
    deep_raw = config.get("deep_planning")
    deep_config = deep_raw if type(deep_raw) is dict else {}
    return str(
        deep_config.get("model")
        or config.get("deep_planner_model")
        or config.get("planner_model")
        or config.get("responder_model")
        or "gemini-3.5-flash-lite"
    )


def _resolve_int(value: JsonValue, default: int) -> int:
    if value is None:
        return default
    return TypeAdapter(int).validate_python(value)


def _resolve_float(value: JsonValue, default: float) -> float:
    if value is None:
        return default
    return TypeAdapter(float).validate_python(value)


class StoryPlanningModule:
    """Assimilate incoming story updates in one structured pass with private scratchpad carryover."""

    def __init__(
        self,
        *,
        theater: Theater,
        notepad: Notepad,
        lore_library: LoreLibrary,
        reference_manager: ReferenceManager,
        providers: PlannerProviders,
        recording_journal: StoryRecordingJournal | None = None,
        game_state: GameState | None = None,
        history_event_limit: int = DEFAULT_HISTORY_EVENT_LIMIT,
        history_chunk_size: int | None = None,
    ) -> None:
        self.theater = theater
        self.theater_id = theater.theater_id
        self.notepad = notepad
        self.scoped_notepad = notepad.for_role("planner")
        self.lore_library = lore_library
        self.reference_manager = reference_manager
        self.providers = providers
        self.recording_journal = recording_journal
        self.game_state = game_state
        self.story_session: None = None

        raw_config = theater.config()
        sp_raw = raw_config.get("story_planning")
        self.config: dict[str, JsonValue] = sp_raw if type(sp_raw) is dict else dict(raw_config)
        deep_raw = self.config.get("deep_planning")
        deep_config: dict[str, JsonValue] = deep_raw if type(deep_raw) is dict else {}

        self.style: str = str(self.config.get("style") or DEFAULT_STORY_PLANNING_STYLE).strip() or DEFAULT_STORY_PLANNING_STYLE
        self.deep_planner_model: str = _resolve_planner_model(self.config)
        self.deep_planner_timeout_seconds: float = _resolve_float(
            deep_config.get("timeout_seconds"), STORY_REQUEST_TIMEOUT,
        )
        self.deep_heartbeat_failure_retries: int = MAX_PLANNER_ATTEMPTS - 1
        self.token_budget_per_event: int = max(
            0,
            _resolve_int(
                deep_config.get("token_budget_per_event", self.config.get("token_budget_per_event")),
                DEFAULT_TOKEN_BUDGET_PER_EVENT,
            ),
        )
        self.scratchpad_character_limit: int = max(
            1,
            _resolve_int(
                deep_config.get("scratchpad_character_limit"),
                DEFAULT_SCRATCHPAD_CHARACTER_LIMIT,
            ),
        )
        configured_depth = _resolve_int(
            deep_config.get("depth", self.config.get("planner_depth")),
            DEFAULT_PLANNER_DEPTH,
        )
        if configured_depth < 1:
            raise ValueError("story_planning.deep_planning.depth must be at least 1.")
        self.planner_depth: int = configured_depth
        self.history_event_limit = max(0, history_event_limit)
        self.history_chunk_size = (
            default_history_chunk_size(self.history_event_limit)
            if history_chunk_size is None
            else history_chunk_size
        )

        self.staged_scratchpad: str | None = None
        self.staged_reference_updates: tuple[CanonicalReferenceUpdate, ...] = ()
        self._story_tokens_remaining = self.token_budget_per_event
        self._read_lore_calls_this_run = 0
        self._search_lore_calls_this_run = 0
        self._lore_calls_lock = Lock()
        logger.debug(
            "[StoryPlanningModule] Initialized (theater=%s, model=%s, history_limit=%d, scratchpad_limit=%d)",
            self.theater_id,
            self.deep_planner_model,
            self.history_event_limit,
            self.scratchpad_character_limit,
        )

    def reset_story_budget(self) -> None:
        self._story_tokens_remaining = self.token_budget_per_event

    def reset_deep_lore_call_counts(self) -> None:
        with self._lore_calls_lock:
            self._read_lore_calls_this_run = 0
            self._search_lore_calls_this_run = 0

    def deep_search_lore(self, query: str) -> list[dict[str, JsonValue]]:
        """Search planner-visible theater lore with per-run call accounting."""
        with self._lore_calls_lock:
            if self._search_lore_calls_this_run >= MAX_DEEP_SEARCH_LORE_CALLS_PER_RUN:
                raise ValueError("Planner lore search limit reached for this run.")
            self._search_lore_calls_this_run += 1
        matches = self.lore_library.match_lore(query, limit=8)
        return [
            {"document": match.document, "score": match.score, "snippet": match.snippet}
            for match in matches
        ]

    def deep_read_lore(self, document: str) -> str:
        """Read one planner-visible lore document with per-run call accounting."""
        with self._lore_calls_lock:
            if self._read_lore_calls_this_run >= MAX_DEEP_READ_LORE_CALLS_PER_RUN:
                raise ValueError("Planner lore read limit reached for this run.")
            self._read_lore_calls_this_run += 1
        return self.lore_library.read_lore(document, role="planner")

    def find_image_names(self, query: str = "") -> list[dict[str, str]]:
        """Find reference image tags and aliases for planner-owned sticky notes."""
        return self.reference_manager.find_image_names(query)

    def lookup_character(self, name: str = "") -> dict[str, JsonValue]:
        """Look up read-only character profile context."""
        return self.reference_manager.lookup_character(name).model_dump(mode="json")

    def get_player_character_info(self) -> dict[str, JsonValue]:
        """Return read-only player character reference profile."""
        profiles = self.reference_manager.lookup_character().for_model_context()
        if profiles.player is None:
            return {}
        return profiles.player.model_dump(mode="json")

    def apply_reference_updates(
        self,
        reference_updates: Sequence[CanonicalReferenceUpdate],
    ) -> None:
        """Apply validated planner reference updates (player, character, scene) to ReferenceManager."""
        if not reference_updates:
            return
        logger.debug(
            "[StoryPlanningModule] Applying %d planner reference update(s)",
            len(reference_updates),
        )
        for update in reference_updates:
            logger.debug(
                "[StoryPlanningModule] Applying planner reference update: kind=%s, name=%s",
                update.kind,
                update.name,
            )
            if update.kind == "player":
                self.reference_manager.update_player_character(
                    name=update.name,
                    image_description=update.description,
                )
            elif update.kind == "scene":
                self.reference_manager.create_or_update_scene(
                    name=update.name,
                    description=update.description,
                )
            else:
                self.reference_manager.create_or_update_character(
                    name=update.name,
                    description=update.description,
                    personality=update.personality,
                    motivation=update.motivation,
                    quirk=update.quirk,
                    gender=update.gender,
                    voice_tags=list(update.voice_tags),
                )

    def _scratchpad_usage(self, text: str) -> str:
        length = len(text)
        limit = self.scratchpad_character_limit
        usage = f"{length}/{limit} chars"
        if length * 5 >= limit * 4:
            usage += " (consolidate soon)"
        return usage

    def _build_instruction(self) -> str:
        lore_context = self.lore_library.get_lore_context(role="planner")
        sticky_definitions = {
            topic: {
                key: value
                for key, value in definition.items()
                if key in ("description", "fields", "render", "required", "owner") and value is not None
            }
            for topic, definition in sorted(self.notepad.sticky_definitions.items())
            if definition.get("owner") == "planner"
        }
        sticky_schema_json = (
            json.dumps(sticky_definitions, ensure_ascii=False, separators=(",", ":"))
            if sticky_definitions
            else ""
        )
        return build_planner_instructions(
            style=self.style,
            sticky_schema_json=sticky_schema_json,
            lore_context=lore_context or "",
            has_game=self.game_state is not None and self.game_state.program is not None,
            allow_freeform=not self.notepad.enforce_structured,
            planner_depth=self.planner_depth,
        )

    def _build_history_prefix(self) -> str:
        if self.recording_journal is None or self.history_event_limit == 0:
            return ""
        return self.recording_journal.prompt_context(
            "planner", self.history_event_limit, self.history_chunk_size,
        )

    def _select_context(self, query_text: str, snapshot: NoteSnapshot) -> str:
        """Select supplementary planner-visible sources once; repairs reuse the exact output."""
        candidates: dict[str, str] = {}
        scenes: dict[str, str] = {}
        for scene_name in sorted(self.reference_manager.available_scene_images()):
            scenes[f"scene {scene_name}"] = scene_name
        profiles = self.reference_manager.lookup_character().for_model_context()
        if profiles.player is not None:
            candidates["player"] = profiles.player.model_dump_json()
        for character in sorted(profiles.characters, key=lambda item: item.name):
            candidates[f"character {character.name}"] = character.model_dump_json()

        docs: dict[str, str] = {}
        visible = self.lore_library._visible_documents("planner")
        planner_doc = ROLE_DOCUMENTS["planner"]
        all_docs = {f"lore {doc}": doc for doc in sorted(visible) if not doc.endswith("/") and doc != planner_doc}
        matches = self.lore_library.match_lore(query_text, limit=12)
        ranked = [f"lore {match.document}" for match in matches if f"lore {match.document}" in all_docs]
        docs = {key: all_docs[key] for key in [*ranked, *all_docs]}

        options = [*list(docs)[:24], *list(candidates)[:20], *list(scenes)[:12]][:MAX_DECISION_QUESTIONS]
        if not options:
            return ""
        questions = tuple(
            PredicateQuestion(
                name=f"planner_context_{index}",
                instructions=(
                    f"Is '{key}' needed for long-horizon planning given the incoming story updates, "
                    "current sticky notes, and scratchpad?"
                ),
            )
            for index, key in enumerate(options)
        )
        previews = [f"{key}: {value[:160]}" for key, value in candidates.items() if key in options]
        result = self.providers.decisions.decide(
            DecisionRequest(input_text="\n".join([query_text, *previews]), questions=questions),
        )
        scored = [
            (result.get_predicate(question.name).probability, key)
            for question, key in zip(questions, options, strict=True)
        ]
        top_keys = [
            key
            for prob, key in sorted(scored, key=lambda item: (-item[0], item[1]))
            if prob >= PLANNER_CONTEXT_MIN_PROBABILITY
        ][:MAX_PLANNER_CONTEXT_SOURCES]
        selected = sorted(top_keys)
        sections: list[str] = []
        for key in selected:
            if key in docs:
                content = self.deep_read_lore(docs[key])
            elif key in scenes:
                content = self.reference_manager.get_reference_description(scenes[key])
            else:
                content = candidates[key]
            sections.append(f"{key}: {content}")
        return "\n".join(sections)

    def _build_turn_prompt(
        self,
        *,
        history_prefix: str,
        selected_context: str,
        handoff: dict[str, JsonValue],
        source: NoteSnapshot,
        scratchpad: str,
    ) -> str:
        sections: list[str] = []
        if history_prefix:
            sections.append(history_prefix.rstrip())
        if selected_context:
            sections.append("# Selected background (not new events)\n" + selected_context)
        game_state = handoff.get("game_state")
        if game_state is not None:
            sections.append("# Current Game State\n" + json.dumps(game_state, ensure_ascii=False))
        sticky_lines = [
            f"- {topic}: {info}" for topic, info in sorted(source.notes.items())
        ]
        sections.append(
            f"# Current Sticky Notes (rev {source.revision})\n"
            + ("\n".join(sticky_lines) if sticky_lines else "(No active sticky notes)")
        )
        sections.append(
            f"# Private Planning Scratchpad ({self._scratchpad_usage(scratchpad)})\n"
            + (scratchpad if scratchpad else "(Empty)")
        )
        sections.append(
            "# Incoming Story Updates\n"
            + json.dumps(handoff["story_updates"], ensure_ascii=False)
        )
        return "\n\n".join(sections)

    def _fulfill_lore_requests(
        self, read_docs: list[str], search_queries: list[str],
    ) -> str:
        """Fetch planner-requested lore docs and search snippets within per-run limits."""
        sections: list[str] = []
        for raw_query in dict.fromkeys(q.strip() for q in search_queries if q.strip()):
            try:
                hits = self.deep_search_lore(raw_query)
            except ValueError as exc:
                sections.append(f"search `{raw_query}`: {exc}")
                continue
            formatted = [
                f"- {hit['document']}: {hit['snippet']}" for hit in hits
            ]
            sections.append(
                f"search `{raw_query}`:\n" + ("\n".join(formatted) if formatted else "(No matches)")
            )
        for raw_doc in dict.fromkeys(d.strip() for d in read_docs if d.strip()):
            try:
                content = self.deep_read_lore(raw_doc)
            except (FileNotFoundError, ValueError) as exc:
                sections.append(f"lore `{raw_doc}`: unavailable ({exc})")
                continue
            sections.append(f"lore `{raw_doc}`: {content}")
        return "\n".join(sections)

    def plan_story_updates(
        self,
        handoff: dict[str, JsonValue],
        source: NoteSnapshot,
        *,
        scratchpad: str = "",
        should_interrupt: Callable[[], bool] | None = None,
    ) -> dict[str, str]:
        """Assimilate incoming story updates across up to ``planner_depth`` internal turns.

        If ``should_interrupt`` returns True before or between internal turns (for example
        because a newer recorder update committed), planning aborts with ``StaleNoteSnapshot``
        so the newer recording wins immediately.
        """
        self.staged_scratchpad = None
        self.staged_reference_updates = ()
        if self.token_budget_per_event == 0:
            logger.debug("[StoryPlanningModule] Skipping plan_story_updates: token_budget_per_event=0")
            return {}
        self.reset_deep_lore_call_counts()
        self.reset_story_budget()

        history_prefix = self._build_history_prefix()
        updates_text = json.dumps(handoff["story_updates"], ensure_ascii=False)
        query_text = "\n".join([
            updates_text,
            scratchpad,
            json.dumps(dict(sorted(source.notes.items())), ensure_ascii=False),
        ])
        selected_context = self._select_context(query_text, source)
        instruction = self._build_instruction()
        base_prompt = self._build_turn_prompt(
            history_prefix=history_prefix,
            selected_context=selected_context,
            handoff=handoff,
            source=source,
            scratchpad=scratchpad,
        )

        working_snapshot = source
        working_scratchpad = scratchpad
        staged_updates: dict[str, str] = {}
        staged_reference_updates: dict[tuple[str, str], CanonicalReferenceUpdate] = {}
        staged_scratchpad: str | None = None
        continuation_notes: list[str] = []

        history_cache_prefix = history_prefix.rstrip() or None
        planner_cache_key = f"planner:{self.theater_id or 'default'}"
        for depth_turn in range(1, self.planner_depth + 1):
            if should_interrupt is not None and should_interrupt():
                logger.info(
                    "[StoryPlanningModule] Interrupting planner before depth turn %d/%d due to newer update",
                    depth_turn,
                    self.planner_depth,
                )
                raise StaleNoteSnapshot("Planning interrupted by a newer recorder update.")

            turn_prompt = base_prompt + "".join(continuation_notes)
            if depth_turn > 1:
                turn_prompt += (
                    f"\n\n# Internal Planning Turn {depth_turn}/{self.planner_depth}\n"
                    "Refine the staged plan below or set done=true if complete."
                )
            batch = PlannerBatch(self.notepad, working_snapshot, self.scratchpad_character_limit)
            repair = ""
            decision: PlannerDecision | None = None
            turn_updates: dict[str, str] = {}
            for attempt in range(1, MAX_PLANNER_ATTEMPTS + 1):
                request = TextResponseRequest(
                    model=self.deep_planner_model,
                    system_instruction=instruction,
                    prompt=turn_prompt + repair,
                    response_schema=PlannerDecision,
                    cache_key=planner_cache_key,
                    cache_prefix=history_cache_prefix,
                )
                executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="planner-request")
                try:
                    response = executor.submit(self.providers.text.generate, request).result(
                        timeout=self.deep_planner_timeout_seconds,
                    )
                    logger.info(
                        "Planner rev=%d depth=%d/%d attempt=%d model=%s usage=%s",
                        source.revision,
                        depth_turn,
                        self.planner_depth,
                        attempt,
                        response.model,
                        response.usage,
                    )
                    decision = (
                        PlannerDecision.model_validate(response.parsed)
                        if response.parsed is not None
                        else PlannerDecision.model_validate_json(response.text)
                    )
                    turn_updates = batch.validate(decision)
                    break
                except TimeoutError:
                    if attempt == MAX_PLANNER_ATTEMPTS:
                        raise
                except (ValueError, TextResponseProviderError) as exc:
                    if attempt == MAX_PLANNER_ATTEMPTS:
                        raise
                    accepted_ref_labels = [
                        f"{u.kind}:{u.name}" for u in batch.accepted_references.values()
                    ]
                    repair = (
                        "\n\n# Repair the rejected output\n"
                        f"Error: {str(exc)[:1500]}\n"
                        f"Already accepted topics: {list(batch.accepted)}. "
                        f"Already accepted reference updates: {accepted_ref_labels}. "
                        f"Outstanding corrections: {list(batch.rejected)}. "
                        "Return the corrected PlannerDecision, omitting accepted topics and accepted reference updates. "
                        "Never include recorder topics. Omit scratchpad (null) if already accepted or unchanged."
                    )
                finally:
                    executor.shutdown(wait=False, cancel_futures=True)

            if decision is None:
                raise RuntimeError("Planner attempts exhausted.")

            if should_interrupt is not None and should_interrupt():
                logger.info(
                    "[StoryPlanningModule] Discarding planner depth turn %d/%d due to newer update",
                    depth_turn,
                    self.planner_depth,
                )
                raise StaleNoteSnapshot("Planning interrupted by a newer recorder update.")

            staged_updates.update(turn_updates)
            turn_reference_updates = batch.staged_reference_updates()
            for ref_update in turn_reference_updates:
                ref_key = (ref_update.kind, ref_update.name.strip().casefold())
                existing_update = staged_reference_updates.get(ref_key)
                staged_reference_updates[ref_key] = (
                    ref_update
                    if existing_update is None
                    else merge_reference_updates(existing_update, ref_update)
                )
            if batch.scratchpad_accepted and batch.scratchpad is not None:
                working_scratchpad = batch.scratchpad
                staged_scratchpad = batch.scratchpad

            needs_followup = (
                not decision.done
                or bool(decision.read_lore)
                or bool(decision.search_lore)
            )
            if depth_turn >= self.planner_depth or not needs_followup:
                break

            fetched_lore = self._fulfill_lore_requests(decision.read_lore, decision.search_lore)

            # Advance the local working snapshot for the next internal turn without publishing.
            merged_notes = {**working_snapshot.notes, **turn_updates}
            merged_structured = dict(working_snapshot.structured_notes)
            for topic, value in turn_updates.items():
                if topic in merged_structured:
                    merged_structured[topic] = json.loads(value)
            working_snapshot = NoteSnapshot(
                revision=working_snapshot.revision,
                schema_token=working_snapshot.schema_token,
                notes=merged_notes,
                structured_notes=merged_structured,
            )
            note = (
                f"\n\n# Staged after internal turn {depth_turn}\n"
                f"Updated topics: {json.dumps(turn_updates, ensure_ascii=False)}\n"
                f"Scratchpad ({self._scratchpad_usage(working_scratchpad)}): {working_scratchpad or '(Empty)'}"
            )
            if turn_reference_updates:
                note += (
                    "\nUpdated references: "
                    + json.dumps(
                        [u.model_dump(mode="json") for u in turn_reference_updates],
                        ensure_ascii=False,
                    )
                )
            if fetched_lore:
                note += f"\n\n# Requested Lore\n{fetched_lore}"
            continuation_notes.append(note)

        self.staged_scratchpad = staged_scratchpad
        self.staged_reference_updates = tuple(staged_reference_updates.values())
        logger.debug(
            "[StoryPlanningModule] plan_story_updates staged %d update(s): %s "
            "(reference_updates=%d, scratchpad_updated=%s, depth_limit=%d)",
            len(staged_updates),
            list(staged_updates.keys()),
            len(self.staged_reference_updates),
            self.staged_scratchpad is not None,
            self.planner_depth,
        )
        return staged_updates
