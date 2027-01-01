"""Mandatory factual recording boundary for sticky notes and canonical references."""

from collections.abc import Callable
import json
import logging
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from threading import Lock, RLock

from google.genai.errors import APIError
from jinja2 import Template
from pydantic import JsonValue

from providers.decision_provider import MAX_CHOICE_OPTIONS, ChoiceQuestion, DecisionProvider, DecisionProviderError, DecisionRequest
from providers.text_response_provider import TextResponseProvider, TextResponseProviderError, TextResponseRequest

from components.lore_library import LoreLibrary, ROLE_DOCUMENTS
from components.notepad import MAX_STICKY_NOTE_INFO_CHARS, Notepad, NoteSnapshot
from components.reference_manager import ReferenceManager
from components.story.recorder_batch import RecorderBatch, RecorderDecision
from components.story.story_handoffs import (
    CommittedGameReceipt,
    GameControlDecision,
)
from components.story.story_models import (
    DEFAULT_STORY_PLANNING_STYLE, STORY_REQUEST_TIMEOUT,
)
from components.story.story_recording_journal import RecordingEvent, StoryRecordingJournal

logger = logging.getLogger(__name__)

MAX_RECORDER_ATTEMPTS = 2
MAX_RECORDER_CONTEXT_SOURCES = 4
MAX_RECORDER_READ_LORE_CALLS_PER_RUN = MAX_RECORDER_CONTEXT_SOURCES
MAX_RECORDER_SEARCH_LORE_CALLS_PER_RUN = 4

_RECORDER_INSTRUCTION_TEMPLATE = Template(
    """# Role & Mission
You are the factual recorder for an interactive adventure. You do not narrate the current scene, speak for NPCs, roll dice, take game actions, or invent conditional future plans.

You own only `recorder`-owned sticky notes and canonical reference updates. Assimilate the committed event by deciding which recorder-owned sticky notes, if any, require an update. Return one RecorderDecision with updates and reference_updates (empty arrays if unchanged).
For each changed topic, return one patch. For field-backed notes supply fields as a list of {name, value} pairs for changed fields only, using exact field names and plain strings. Omitted fields are preserved. For single-value notes supply text instead. Never write planner topics.
{% if allow_freeform -%}
Freeform sticky creation is enabled. Use text for established facts with no declared topic. Avoid duplicating existing topics.
{% endif -%}
Follow your pinned RECORDER.md for adventure-specific recording rules. The responder (RESPONDER.md) owns immediate action resolution and narration, the game controller (GAME.md) owns validated Narratron game actions and game-to-story narration gating, and the deep planner (PLANNER.md) owns long-horizon conditional plans and `planner`-owned sticky notes.

# Factual Recording Rules
- Committed events are established facts; unconfirmed player intentions and conditional future plans are not facts.
- Reconcile responder `proposed_factual_changes` (each with `topic`, `info`, and supporting `evidence`) against established sticky notes, lore rules, actual dice results, and committed game receipts. Proposals are claims for verification, not automatic mutations: reject proposals that treat unverified intentions as outcomes or that contradict validated game state.
- Independently audit the entire committed event (player action, narration, dialogue, dice results, `planning_signals`, and game receipts) so required updates to inventory, location, stats, resources, or status are recorded even if omitted from `proposed_factual_changes`.
- Preserve causal continuity and never count a single action or its costs twice.
- Keep each complete sticky within {{ sticky_limit }} characters including field names and JSON punctuation. Do not add pipe characters inside fields. For chronological logs, summarize older events and separate entries with newlines, oldest first.

# Completion
Use the supplied context to verify the event. Prior outcomes and conditional plans are context only, never new facts to apply again.
Use reference_updates only to reconcile established canonical player, character, or scene changes; conditional future character or scene developments belong in planner notes. When creating or updating a character via reference_updates, preserve and accept any character `voice_tags` (and implied gender) provided on responder dialogue lines unless established lore or canonical state specifies otherwise. The application publishes staged factual updates together.
{% if style -%}

# Story-Planning Style
{{ style }}
{% endif -%}
{% if sticky_schema_json -%}

# Recorder Sticky State Schema Reference
{{ sticky_schema_json }}
{% endif -%}
{% if lore_context -%}

# Available Theater Lore
Available theater lore (top-level documents and directories):
{{ lore_context }}
{% endif -%}
"""
)

_RECORDER_TURN_PROMPT_TEMPLATE = Template(
    """# Recorder Work (record)
Reconcile the committed event against the current snapshot and update only `recorder`-owned sticky notes that changed.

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


def build_recorder_instructions(
    *,
    style: str = "",
    sticky_schema_json: str = "",
    lore_context: str = "",
    allow_freeform: bool = False,
) -> str:
    return _RECORDER_INSTRUCTION_TEMPLATE.render(
        sticky_limit=MAX_STICKY_NOTE_INFO_CHARS,
        style=style,
        sticky_schema_json=sticky_schema_json,
        lore_context=lore_context,
        allow_freeform=allow_freeform,
    ).strip()


def build_recorder_turn_prompt(
    event: RecordingEvent,
    snapshot: NoteSnapshot,
    *,
    owners: dict[str, str] | None = None,
) -> str:
    owner_map = owners or {}
    current_notes = [
        {
            "topic": topic,
            "info": info,
            "owner": owner_map.get(topic, "unknown"),
        }
        for topic, info in snapshot.notes.items() if owner_map.get(topic) != "planner"
    ]
    return _RECORDER_TURN_PROMPT_TEMPLATE.render(
        event=event,
        event_payload_json=json.dumps(event.payload, ensure_ascii=False),
        snapshot_revision=snapshot.revision,
        current_notes=current_notes,
    ).strip()


ReconcileFacts = Callable[[RecordingEvent, NoteSnapshot], dict[str, str]]


@dataclass(frozen=True)
class RecorderProviders:
    text: TextResponseProvider
    decisions: DecisionProvider


class StoryRecorderModule:
    """Reconcile persisted outcomes and commit recorder-owned sticky notes atomically.

    Supply providers for model recording or a custom reconciler for deterministic recording.
    The reconciler receives committed events and a consistent snapshot.
    Its returned changes are independently authorized and validated by Notepad.
    """

    def __init__(
        self,
        notepad: Notepad,
        journal: StoryRecordingJournal,
        reconcile: ReconcileFacts | None = None,
        *,
        lore_library: LoreLibrary | None = None,
        style: str = "",
        providers: RecorderProviders | None = None,
        reference_manager: ReferenceManager | None = None,
    ) -> None:
        self.scoped_notepad = notepad.for_role("recorder")  # Fail early on unmigrated ownership.
        self.notepad = notepad
        self.journal = journal
        self.lore_library = lore_library
        self.providers = providers
        self.reference_manager = reference_manager
        if providers is None and reconcile is None:
            raise ValueError("Supply recorder providers or a custom reconciler.")
        self._reconcile = reconcile or self._reconcile_model
        self._active_story_response: dict[str, JsonValue] | None = None
        raw_config = notepad.theater.config()
        config = raw_config.get("story_planning", raw_config)
        configured_style = style or str(config.get("style", DEFAULT_STORY_PLANNING_STYLE))
        self.style: str = configured_style.strip() or DEFAULT_STORY_PLANNING_STYLE
        self._read_lore_calls_this_run = 0
        self._search_lore_calls_this_run = 0
        self._lore_calls_lock = Lock()
        self._lock = RLock()
        self.model = str(config.get("recorder_model") or config.get("responder_model") or "gemini-3.5-flash-lite")
        self.history_limit = min(MAX_RECORDER_CONTEXT_SOURCES, int(config.get("history_event_limit", 20)))
        self.request_timeout = STORY_REQUEST_TIMEOUT
        logger.debug("[StoryRecorderModule] Initialized (model=%s, history_limit=%d)", self.model, self.history_limit)
        saved = journal.latest_snapshot()
        if saved is not None:
            logger.debug("[StoryRecorderModule] Restoring recorded snapshot revision=%d", saved.revision)
            notepad.restore_recorded_snapshot(saved)

    def _run_model(self, event: RecordingEvent, snapshot: NoteSnapshot) -> GameControlDecision:
        if self.providers is None:
            raise RuntimeError("Model recording requires injected providers.")
        logger.debug(
            "[StoryRecorderModule] Running recorder model for event %s (action_id=%s, snapshot_revision=%d)",
            event.event_id,
            event.action_id,
            snapshot.revision,
        )
        self.reset_lore_call_counts()
        prompt = self._build_recorder_turn_prompt(event, snapshot)
        if self._active_story_response is not None:
            prompt += "\n# Associated Story Response\n" + json.dumps(
                self._active_story_response,
                ensure_ascii=False,
            )
        player_decision = self.journal.game_control_decision(event.event_id, stage="player_game")
        player_receipts = self.journal.player_receipts(event.event_id)
        if player_receipts:
            prompt += "\n# Committed Player Game Receipts\n" + json.dumps(
                [receipt.model_dump(mode="json") for receipt in player_receipts],
                ensure_ascii=False,
            )
        elif player_decision is not None and (
            player_decision.narrative_brief or player_decision.reason
        ):
            prompt += "\n# Player Game Outcome (No Game Action Committed)\n" + json.dumps(
                {
                    "committed_actions": 0,
                    "narrative_brief": player_decision.narrative_brief,
                    "reason": player_decision.reason,
                },
                ensure_ascii=False,
            )
        narratron_receipts = self.journal.narratron_receipts(event.event_id)
        if narratron_receipts:
            prompt += "\n# Committed Narratron Game Receipts\n" + json.dumps(
                [receipt.model_dump(mode="json") for receipt in narratron_receipts],
                ensure_ascii=False,
            )
        context: str | None = None
        instruction = self._build_recorder_instruction()
        batch = RecorderBatch(self.notepad, snapshot)
        repair = ""
        for attempt in range(1, MAX_RECORDER_ATTEMPTS + 1):
            executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="recorder-request")
            try:
                if context is None:
                    context = self._select_context(prompt, snapshot, self.providers.decisions)
                    if context:
                        prompt += "\n# Selected background (not new events)\n" + context
                request = TextResponseRequest(
                    model=self.model, system_instruction=instruction, prompt=prompt + repair,
                    response_schema=RecorderDecision,
                    cache_key=f"recorder:{self.notepad.theater.theater_id or 'default'}",
                )
                future = executor.submit(self.providers.text.generate, request)
                try:
                    response = future.result(timeout=self.request_timeout)
                except TextResponseProviderError:
                    # Providers can validate the response schema before returning.
                    raise
                except RuntimeError as exc:
                    failure = exc
                    continue
                logger.info("Recorder event=%s attempt=%d model=%s usage=%s",
                            event.event_id, attempt, response.model, response.usage)
                decision = (
                    RecorderDecision.model_validate(response.parsed) if response.parsed is not None
                    else RecorderDecision.model_validate_json(response.text)
                )
                return batch.validate(decision)
            except (TimeoutError, APIError, DecisionProviderError) as exc:
                failure = exc
            except (ValueError, TextResponseProviderError) as exc:
                failure = exc
                if context is None or attempt == MAX_RECORDER_ATTEMPTS:
                    continue
                repair = (
                    "\n# Repair the rejected output\n"
                    f"Error: {str(exc)[:1500]}\nAlready accepted topics: {list(batch.accepted)}. "
                    f"Outstanding corrections: {list(batch.rejected)}. "
                    "Return the corrected batch, omitting accepted topics. "
                    "Never include planner topics. Preserve all other required changes."
                )
                if batch.references is not None:
                    repair += " Reference updates are staged. Return reference_updates=[]."
            finally:
                executor.shutdown(wait=False, cancel_futures=True)
        # Journal the empty decision so neither the next turn nor a restart retries it.
        reason = f"Recording dropped after {MAX_RECORDER_ATTEMPTS} attempts: {type(failure).__name__}"
        logger.warning("%s for event %s: %s", reason, event.event_id, failure)
        return GameControlDecision(reason=reason)

    def _select_context(self, prompt: str, snapshot: NoteSnapshot, decisions: DecisionProvider) -> str:
        """Select from visible candidates once. Repairs reuse exactly the same evidence."""
        candidates: dict[str, str] = {}
        for index, event in enumerate(self.journal.recent_history(self.history_limit)):
            view = event.for_role("recorder")
            if view is not None and event.kind != "lore_read":
                candidates[f"history {index} ({event.kind})"] = json.dumps(view["payload"], ensure_ascii=False)
        for topic, definition in self.notepad.sticky_definitions.items():
            if definition.get("owner") == "planner" and topic in snapshot.notes:
                candidates[f"plan {topic}"] = snapshot.notes[topic]
        scenes: dict[str, str] = {}
        if self.reference_manager is not None:
            scenes = {f"scene {name}": name for name in self.reference_manager.available_scene_images()}
            profiles = self.reference_manager.lookup_character().for_model_context()
            if profiles.player is not None:
                candidates["player"] = profiles.player.model_dump_json()
            for character in profiles.characters:
                candidates[f"character {character.name}"] = character.model_dump_json()
        docs: dict[str, str] = {}
        lore_match_lines: list[str] = []
        if self.lore_library is not None:
            visible = self.lore_library._visible_documents("recorder")
            docs = {f"lore {doc}": doc for doc in visible if not doc.endswith("/") and doc != ROLE_DOCUMENTS["recorder"]}
            matches = self.lore_library.match_lore(prompt, limit=8)
            ranked: list[str] = []
            for match in matches:
                key = f"lore {match.document}"
                if key in docs:
                    ranked.append(key)
                    line = f"- {key} (hit rate: {match.hit_rate:.1%}, TF-IDF score: {match.score:.4f})"
                    if match.frontmatter is not None:
                        line += f" — {match.frontmatter.format_for_selector()}"
                    lore_match_lines.append(line)
            docs = {key: docs[key] for key in [*ranked, *docs]}
        # Keep the selector small even in adventures with hundreds of references.
        options = [*list(docs)[:16], *list(candidates)[:24], *list(scenes)[:12]][:MAX_CHOICE_OPTIONS - 1]
        if not options:
            return ""
        questions = tuple(ChoiceQuestion(
            name=f"recorder_context_{index}",
            instructions="Select a distinct source needed to verify factual changes, or none.",
            choices=("none", *options),
        ) for index in range(min(MAX_RECORDER_CONTEXT_SOURCES, len(options))))
        previews: list[str] = []
        if lore_match_lines:
            previews.append("TF-IDF Lore Matches:\n" + "\n".join(lore_match_lines))
        if self.lore_library is not None:
            for key, doc_path in docs.items():
                if key in options:
                    fm = self.lore_library.get_frontmatter(doc_path)
                    if fm is not None:
                        previews.append(f"{key}: {fm.format_for_selector()}")
        previews.extend(f"{key}: {value[:160]}" for key, value in candidates.items() if key in options)
        result = decisions.decide(DecisionRequest(input_text="\n".join([prompt, *previews]), questions=questions))
        selected = dict.fromkeys(result.get_choice(q.name).choice for q in questions)
        sections: list[str] = []
        for key in selected:
            if key not in options:
                continue
            if key in docs:
                content = self.read_lore(docs[key])
            elif key in scenes and self.reference_manager is not None:
                content = self.reference_manager.get_reference_description(scenes[key])
            else:
                content = candidates[key]
            sections.append(f"{key}: {content}")
        return "\n".join(sections)

    def _reconcile_model(self, event: RecordingEvent, snapshot: NoteSnapshot) -> dict[str, str]:
        decision = self.journal.recorder_decision(event.event_id)
        if decision is None:
            logger.debug("[StoryRecorderModule] No saved decision for event %s; running recorder model", event.event_id)
            decision = self._run_model(event, snapshot)
            if decision.narration_request is not None:
                logger.warning(
                    "[StoryRecorderModule] Ignoring narration request during factual recording for event %s (kind=%s)",
                    event.event_id,
                    event.kind,
                )
                decision = decision.model_copy(update={"narration_request": None})
            self.journal.save_recorder_decision(event.event_id, decision)
        else:
            logger.debug("[StoryRecorderModule] Reusing saved recorder decision for event %s", event.event_id)
        return decision.factual_updates

    @staticmethod
    def _dialogue_voice_tags(
        event: RecordingEvent,
        story_response: dict[str, JsonValue] | None = None,
    ) -> dict[str, list[str]]:
        tags_by_speaker: dict[str, list[str]] = {}
        sources: list[dict[str, JsonValue]] = [event.payload]
        if story_response is not None:
            sources.append(story_response)
        for source in sources:
            raw_dialogue = source.get("dialogue")
            if type(raw_dialogue) is not list:
                continue
            for item in raw_dialogue:
                if type(item) is not dict:
                    continue
                speaker = str(item.get("speaker") or "").strip().lower()
                raw_tags = item.get("voice_tags")
                if not speaker or type(raw_tags) is not list:
                    continue
                cleaned = [str(tag).strip() for tag in raw_tags if str(tag).strip()]
                if cleaned and speaker not in tags_by_speaker:
                    tags_by_speaker[speaker] = cleaned
        return tags_by_speaker

    def _apply_reference_updates(
        self,
        event: RecordingEvent,
        story_response: dict[str, JsonValue] | None = None,
    ) -> None:
        decision = self.journal.recorder_decision(event.event_id)
        if decision is None or self.reference_manager is None:
            return
        if decision.reference_updates:
            logger.debug(
                "[StoryRecorderModule] Applying %d reference update(s) for event %s",
                len(decision.reference_updates),
                event.event_id,
            )
        dialogue_tags = self._dialogue_voice_tags(event, story_response)
        for update in decision.reference_updates:
            logger.debug("[StoryRecorderModule] Applying reference update: kind=%s, name=%s", update.kind, update.name)
            if update.kind == "player":
                self.reference_manager.update_player_character(name=update.name, image_description=update.description)
            elif update.kind == "scene":
                self.reference_manager.create_or_update_scene(name=update.name, description=update.description)
            else:
                voice_tags = (
                    list(update.voice_tags)
                    if update.voice_tags
                    else dialogue_tags.get(update.name.strip().lower(), [])
                )
                self.reference_manager.create_or_update_character(
                    name=update.name,
                    description=update.description,
                    personality=update.personality,
                    motivation=update.motivation,
                    quirk=update.quirk,
                    gender=update.gender,
                    voice_tags=voice_tags,
                )

    def _complete_game_recording(self, event: RecordingEvent) -> tuple[CommittedGameReceipt, ...]:
        """Publish receipts already reconciled by this event's recording invocation."""
        receipts = tuple(self.journal.game_receipts(event.event_id))
        if receipts:
            logger.debug(
                "[StoryRecorderModule] Completing %d committed game receipt(s) for event %s",
                len(receipts),
                event.event_id,
            )
        for receipt in receipts:
            if self.journal.recorded_revision(receipt.event_id) is None:
                logger.debug(
                    "[StoryRecorderModule] Committing receipt %s (rev=%d) for event %s",
                    receipt.event_id,
                    self.notepad.revision,
                    event.event_id,
                )
                self.journal.commit(receipt.event_id, self.notepad.snapshot())
        if self.journal.has_game_control_decisions(event.event_id):
            logger.debug("[StoryRecorderModule] Completing game control decisions for event %s", event.event_id)
            self.journal.complete_game_control(event.event_id)
        return receipts

    def read_lore(self, document: str = "") -> str:
        if self.lore_library is None:
            return "No lore library is configured for the story recorder."
        with self._lore_calls_lock:
            if self._read_lore_calls_this_run >= MAX_RECORDER_READ_LORE_CALLS_PER_RUN:
                logger.warning(
                    "[StoryRecorderModule] read_lore limit reached (%d/%d)",
                    self._read_lore_calls_this_run,
                    MAX_RECORDER_READ_LORE_CALLS_PER_RUN,
                )
                return (
                    f"Error: Maximum recorder read_lore limit "
                    f"({MAX_RECORDER_READ_LORE_CALLS_PER_RUN}) reached. "
                    "Finalize factual recording now."
                )
            self._read_lore_calls_this_run += 1
            call_count = self._read_lore_calls_this_run
        logger.debug(
            "[StoryRecorderModule] read_lore called (%d/%d): document=%r",
            call_count,
            MAX_RECORDER_READ_LORE_CALLS_PER_RUN,
            document,
        )
        result = self.lore_library.read_lore(document, role="recorder")
        self.journal.record_lore_read("recorder", document, result)
        return result

    def search_lore(self, query: str) -> str:
        if self.lore_library is None:
            return "No lore library is configured for the story recorder."
        with self._lore_calls_lock:
            if self._search_lore_calls_this_run >= MAX_RECORDER_SEARCH_LORE_CALLS_PER_RUN:
                logger.warning(
                    "[StoryRecorderModule] search_lore limit reached (%d/%d)",
                    self._search_lore_calls_this_run,
                    MAX_RECORDER_SEARCH_LORE_CALLS_PER_RUN,
                )
                return (
                    f"Error: Maximum recorder search_lore limit "
                    f"({MAX_RECORDER_SEARCH_LORE_CALLS_PER_RUN}) reached. "
                    "Finalize factual recording now."
                )
            self._search_lore_calls_this_run += 1
            call_count = self._search_lore_calls_this_run
        logger.debug(
            "[StoryRecorderModule] search_lore called (%d/%d): query=%r",
            call_count,
            MAX_RECORDER_SEARCH_LORE_CALLS_PER_RUN,
            query,
        )
        return self.lore_library.search_lore(query)

    def reset_lore_call_counts(self) -> None:
        with self._lore_calls_lock:
            self._read_lore_calls_this_run = 0
            self._search_lore_calls_this_run = 0
        logger.debug("[StoryRecorderModule] Reset lore call counts")

    def _recorder_sticky_schema_json(self) -> str:
        recorder_definitions = {
            topic: {
                k: v
                for k, v in definition.items()
                if k in ("description", "fields", "render", "required", "owner") and v is not None
            }
            for topic, definition in self.notepad.sticky_definitions.items()
            if definition.get("owner") == "recorder"
        }
        if not recorder_definitions:
            return ""
        return json.dumps(recorder_definitions, ensure_ascii=False)

    def _build_recorder_instruction(self) -> str:
        lore_context = (
            self.lore_library.get_lore_context(role="recorder")
            if self.lore_library is not None
            else ""
        )
        return build_recorder_instructions(
            style=self.style,
            sticky_schema_json=self._recorder_sticky_schema_json(),
            lore_context=lore_context,
            allow_freeform=not self.notepad.enforce_structured,
        )

    def _build_recorder_turn_prompt(
        self,
        event: RecordingEvent,
        snapshot: NoteSnapshot,
    ) -> str:
        owners = {
            topic: str(definition.get("owner") or "unknown")
            for topic, definition in self.notepad.sticky_definitions.items()
        }
        return build_recorder_turn_prompt(
            event,
            snapshot,
            owners=owners,
        )

    def record(
        self,
        event: RecordingEvent,
        *,
        story_response: dict[str, JsonValue] | None = None,
    ) -> int:
        """Commit model outcomes once, retaining unfinished persistence work for recovery."""
        logger.debug(
            "[StoryRecorderModule] record() called for event %s (kind=%s, action_id=%s, source_rev=%d)",
            event.event_id,
            event.kind,
            event.action_id,
            event.source_revision,
        )
        with self._lock:
            self.journal.enqueue(event)
            recorded = self.journal.recorded_revision(event.event_id)
            if recorded is not None:
                logger.debug(
                    "[StoryRecorderModule] Event %s already recorded at revision %d; skipping reconcile",
                    event.event_id,
                    recorded,
                )
                saved = self.journal.latest_snapshot()
                if saved is not None and saved.revision > self.notepad.revision:
                    self.notepad.restore_recorded_snapshot(saved)
                self._complete_game_recording(event)
                self._apply_reference_updates(event, story_response)
                return recorded
            pending = self.journal.pending()
            child_ids = {receipt.event_id for receipt in self.journal.game_receipts(event.event_id)}
            blocking_pending = [item for item in pending if item.event_id not in child_ids]
            if not blocking_pending or blocking_pending[0].event_id != event.event_id:
                logger.error(
                    "[StoryRecorderModule] Cannot record %s: oldest pending event is %s (pending_count=%d)",
                    event.event_id,
                    blocking_pending[0].event_id if blocking_pending else None,
                    len(pending),
                )
                raise ValueError("An earlier event still requires recording.")
            source = self.notepad.snapshot()
            logger.debug(
                "[StoryRecorderModule] Reconciling event %s against snapshot revision %d",
                event.event_id,
                source.revision,
            )
            self._active_story_response = story_response
            try:
                updates = self._reconcile(event, source)
            finally:
                self._active_story_response = None
            logger.debug(
                "[StoryRecorderModule] Reconciled %d update(s) for event %s: %s",
                len(updates),
                event.event_id,
                list(updates.keys()),
            )

            def persist(snapshot: NoteSnapshot) -> None:
                self.journal.commit(event.event_id, snapshot)

            revision = self.notepad.publish_role_updates(
                "recorder", updates, source=source, persist=persist,
            )
            logger.debug(
                "[StoryRecorderModule] Published recorded revision %d for event %s",
                revision,
                event.event_id,
            )
            self._complete_game_recording(event)
            self._apply_reference_updates(event, story_response)
            return revision

    def retry_pending(self) -> None:
        """Drain in causal queue order, stopping on the first unresolved failure."""
        pending = self.journal.pending()
        logger.debug("[StoryRecorderModule] retry_pending() called with %d pending event(s)", len(pending))
        for event in pending:
            self.record(event)
