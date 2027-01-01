"""Theater-bound story processing, consumed exclusively through the canvas cycle."""

from __future__ import annotations

from concurrent.futures import Future, ThreadPoolExecutor, TimeoutError as FutureTimeoutError
from threading import Lock
import time
from uuid import uuid4
from datetime import datetime, timezone
import logging
from typing import Callable, Optional

from pydantic import BaseModel, Field, JsonValue, TypeAdapter

from components.canvas.story_state import CharacterState, PlayerCharacterState
from game_engine.game_runtime import GameAction
from components.story.story_snapshot import (
    ImageRecord,
    StoryStateDiff,
    StoryStateSnapshot,
    create_snapshot as create_story_snapshot,
    diff as compute_story_diff,
)
from components.canvas_state import CanvasStateManager
from components.theater_manager import Theater
from providers import DecisionProvider, SpeechProvider, TextResponseProvider
from components.reference_manager import ReferenceManager
from components.lore_library import LoreLibrary
from components.story.background_planning import BackgroundPlanning
from components.story.story_game_module import NarratronGameModule, PlayerGameModule
from components.story.story_planning_module import PlannerProviders, StoryPlanningModule
from components.story.story_response_module import GameEntryNarrationRejected, StoryResponseModule
from components.story.story_handoffs import ProposedFactChange
from components.story.story_recorder_module import RecorderProviders, StoryRecorderModule
from components.story.story_recording_journal import (
    DEFAULT_HISTORY_EVENT_LIMIT, RecordingEvent, StoryHistoryEvent, StoryRecordingJournal,
    default_history_chunk_size,
)
from components.story.story_session import StoryRole, StorySession
from components.story.story_turn_journal import StoryTurn, StoryTurnJournal
from components.story.input_gathering_cycle import StoryInputGatheringCycle, story_input_cycle_duration
from components.story.output_display_cycle import story_output_cycle_duration


logger = logging.getLogger(__name__)
STORY_LOG_CONTEXT_LINES = 200


def _turn_summary(turn: StoryTurn) -> str:
    return (
        f"turn_id={turn.turn_id} pos={turn.position} cycle={turn.cycle_id} "
        f"ingress={turn.ingress} player_game_done={turn.player_game_completed} "
        f"narratron_game_done={turn.narratron_game_completed} "
        f"rec_done={turn.recorder_completed} skip={turn.responder_skipped} "
        f"has_resp={turn.response is not None} deliv={turn.delivered} "
        f"owner={turn.response_owner_id} ready={turn.foreground_ready}"
    )


class StoryResponseOutput(BaseModel):
    narration: str = ""
    dialogue: list[dict[str, JsonValue]] = Field(default_factory=list)
    die_rolls: list[dict[str, JsonValue]] = Field(default_factory=list)
    scene_reference: Optional[str] = None
    sound_effect: str | None = None
    proposed_factual_changes: list[ProposedFactChange] = Field(default_factory=list)
    planning_request: str | None = None


class StoryLogEntry(BaseModel):
    type: str
    timestamp: str = Field(default_factory=lambda: datetime.now(timezone.utc).isoformat())
    action: Optional[str] = None
    output: Optional[StoryResponseOutput] = None


class StoryEngine:
    """Own and wire the story subsystem independently of live-agent tools.

    ``StoryResponseModule`` and ``StoryPlanningModule`` deliberately receive
    their dependencies instead of constructing one another. This class is the
    single composition root for the character provider, shared lore library,
    reference manager, and ADK session context.
    """

    def __init__(
        self,
        theater: Theater,
        canvas_manager: CanvasStateManager,
        text_response_provider: TextResponseProvider,
        reference_manager: ReferenceManager,
        decision_provider: DecisionProvider,
        lore_library: LoreLibrary,
        speech_provider: SpeechProvider | None = None,
    ) -> None:
        if text_response_provider is None:
            raise ValueError("text_response_provider is required.")
        if reference_manager is None:
            raise ValueError("reference_manager is required.")
        if decision_provider is None:
            raise ValueError("decision_provider is required.")
        story = canvas_manager.story
        if story is None:
            raise ValueError("StoryEngine requires canvas story state.")
        if story.cycle.is_closed:
            story.cycle = StoryInputGatheringCycle()
        if story.cycle.is_bound:
            raise ValueError("Canvas story cycle already has an engine.")

        self.theater = theater
        self.canvas_manager = canvas_manager
        self._intake_lock = Lock()
        self.text_response_provider = text_response_provider

        raw_config = theater.config() or {}
        self.config = raw_config.get("story_planning", raw_config)
        self.history_event_limit = TypeAdapter(int).validate_python(
            self.config.get("history_event_limit", DEFAULT_HISTORY_EVENT_LIMIT),
        )
        if self.history_event_limit < 0:
            raise ValueError("story_planning.history_event_limit cannot be negative.")
        configured_chunk_size = self.config.get("history_chunk_size")
        self.history_chunk_size = (
            default_history_chunk_size(self.history_event_limit)
            if configured_chunk_size is None else TypeAdapter(int).validate_python(configured_chunk_size)
        )
        if self.history_chunk_size < 1 or (self.history_event_limit and self.history_chunk_size > self.history_event_limit):
            raise ValueError("story_planning.history_chunk_size must be between one and history_event_limit.")
        self.notepad = canvas_manager.notepad
        self._story_log: list[dict[str, JsonValue]] = []
        self._on_scene_reaction: Callable[[dict[str, JsonValue]], None] | None = None
        self._load_story_log()
        self.lore_library = lore_library
        self.reference_manager = reference_manager
        if speech_provider is not None and self.reference_manager.speech_provider is None:
            self.reference_manager.speech_provider = speech_provider
        self.decision_provider = decision_provider
        self._last_recorder_error: Exception | None = None
        self._recorder_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="story-recorder")
        self._recorder_future: Future[None] | None = None
        self._recorder_lock = Lock()

        journal_path = theater.output_dir() / "story.sqlite"
        self.recording_journal = StoryRecordingJournal(journal_path)
        self.turn_journal = StoryTurnJournal(journal_path)
        self._restore_history()
        self.story_session = StorySession(
            theater.output_dir() / "story_adk.sqlite",
            str(self.config.get("session_id") or f"story_{theater.theater_id}"),
        )
        self.story_session.history_context = self._story_history_context
        self.response_module = StoryResponseModule(
            theater=theater, canvas_manager=canvas_manager, lore_library=self.lore_library,
            reference_manager=self.reference_manager,
            text_response_provider=self.text_response_provider,
            recording_journal=self.recording_journal,
            decision_provider=decision_provider,
        )
        self.planning_module = StoryPlanningModule(
            theater=theater,
            notepad=self.notepad,
            lore_library=self.lore_library,
            reference_manager=self.reference_manager,
            providers=PlannerProviders(self.text_response_provider, decision_provider),
            recording_journal=self.recording_journal,
            game_state=canvas_manager.game,
            history_event_limit=self.history_event_limit,
            history_chunk_size=self.history_chunk_size,
        )
        self.player_game_module = PlayerGameModule(
            self.notepad, self.recording_journal,
            lore_library=self.lore_library, game_state=canvas_manager.game,
            text_response_provider=self.text_response_provider,
            decision_provider=decision_provider,
        )
        self.narratron_game_module = NarratronGameModule(
            self.notepad, self.recording_journal,
            lore_library=self.lore_library, game_state=canvas_manager.game,
            text_response_provider=self.text_response_provider,
            decision_provider=decision_provider,
        )
        self.recorder_module = StoryRecorderModule(
            self.notepad, self.recording_journal,
            lore_library=self.lore_library,
            providers=RecorderProviders(self.text_response_provider, decision_provider),
            reference_manager=self.reference_manager,
        )
        self.background_planning = BackgroundPlanning(
            journal_path, self.planning_module, self.notepad, self._planning_game_snapshot,
            context_event_limit=max(1, self.history_event_limit),
            on_reference_updates=self.sync_character_bindings,
        )
        self.input_cycle = story.input_cycle
        self.output_cycle = story.output_cycle
        self.cycle = self.input_cycle
        self.input_cycle.on_wait = self._wait_for_previous_recorder
        self.input_cycle.cycle_length = story_input_cycle_duration(self.config)
        self.output_cycle.cycle_length = story_output_cycle_duration(self.config)
        self._closed = False
        self.notepad.on_change = self.response_module.save_to_session_state
        try:
            self.sync_character_bindings()
            self.output_cycle.start()
            self.cycle.bind(self._process_cycle)
            logger.info(
                "[StoryEngine] Initialized (theater=%s, has_game=%s, input_cycle=%.1fs, output_cycle=%.1fs, history_limit=%d, chunk_size=%d)",
                theater.theater_id,
                canvas_manager.game is not None,
                self.input_cycle.cycle_length,
                self.output_cycle.cycle_length,
                self.history_event_limit,
                self.history_chunk_size,
            )
            if canvas_manager.game is not None:
                try:
                    canvas_manager.game.bootstrap_if_needed()
                except Exception as exc:
                    logger.warning(
                        "[StoryEngine] Failed to bootstrap game state at init time; will retry before first turn: %s",
                        exc,
                    )
                canvas_manager.game.on_player_action = self._handle_player_game_action
                pending_game = canvas_manager.game.pending_story_actions()
                logger.debug(
                    "[StoryEngine] Draining %d pending game story action(s) at init",
                    len(pending_game),
                )
                for action, receipt in pending_game:
                    self._handle_player_game_action(action, receipt)
            self._catch_up_recorder()
            self.retry_pending_turns()
        except BaseException:
            self.close()
            raise

    def sync_character_voice_tags(self) -> None:
        self.sync_character_bindings()

    def sync_character_bindings(self) -> None:
        story = self.canvas_manager.story
        if story is None:
            return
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
        for char in characters:
            if char.voice_id:
                story.assign_character_voice(char.name, str(char.voice_id))

    def _load_story_log(self) -> None:
        if not self.theater.theater_id:
            return
        for line in self.theater.read_output_file_lines("story_log.jsonl")[-STORY_LOG_CONTEXT_LINES:]:
            try:
                self._story_log.append(StoryLogEntry.model_validate_json(line).model_dump(mode="json"))
            except ValueError:
                logger.warning("[StoryTool] Ignoring invalid story log line.")

    def append_story_log_entry(self, entry: dict[str, JsonValue]) -> None:
        parsed = StoryLogEntry.model_validate(entry)
        self._story_log.append(parsed.model_dump(mode="json"))
        self._story_log = self._story_log[-STORY_LOG_CONTEXT_LINES:]
        try:
            self.theater.append_output_file("story_log.jsonl", parsed.model_dump_json() + "\n")
        except OSError:
            logger.exception("Story log write failed; durable turn progress is retained")

    def format_recent_story_log(self) -> str:
        lines: list[str] = []
        for raw in self._story_log:
            entry = StoryLogEntry.model_validate(raw)
            if entry.type == "user_action" and entry.action:
                lines.append(f"Player: {entry.action}")
            elif entry.output is not None:
                if entry.output.narration:
                    lines.append(f"Narration: {entry.output.narration}")
                for dialogue in entry.output.dialogue:
                    if dialogue.get("text"):
                        lines.append(f"Dialogue — {dialogue.get('speaker', '')}: {dialogue['text']}")
        return "\n".join(lines)

    def _schedule_turn(self, turn: StoryTurn) -> Future[dict[str, JsonValue]]:
        logger.debug("[StoryEngine] Scheduling turn: %s", _turn_summary(turn))
        self._queue_planning_input(turn)
        return self.cycle.submit(turn.turn_id)

    def _planning_game_snapshot(self) -> dict[str, JsonValue] | None:
        game = self.canvas_manager.game
        return game.story_snapshot("narratron") if game is not None else None

    def _queue_planning_input(self, turn: StoryTurn) -> None:
        # Planning is serialized after factual recording commits (:recorded).
        return None

    def _queue_planning_progress(self, turn: StoryTurn) -> None:
        if not turn.recorder_completed:
            return None
        self.background_planning.enqueue(f"{turn.turn_id}:recorded", {
            "kind": "recorded_outcome", "turn_id": turn.turn_id,
            "action": turn.action, "nudge": turn.nudge,
            "response": turn.response,
            "game_payload": turn.game_payload, "narration_reason": turn.narration_reason,
            "sticky_notes": self.notepad.snapshot().notes,
        })

    def _recording_event(self, turn: StoryTurn) -> RecordingEvent:
        return RecordingEvent(
            event_id=f"{turn.turn_id}:recording", action_id=turn.turn_id,
            source_event_ids=(f"{turn.turn_id}:responder",) if turn.ingress == "communicated_action" else (),
            kind="committed_game_action" if turn.ingress == "game_action" else "completed_response",
            source_revision=(
                turn.source_revision
                if turn.ingress == "game_action"
                else int((turn.response or {}).get("notepad_revision_used", turn.source_revision))
            ),
            payload=turn.game_payload if turn.ingress == "game_action" else (turn.response or {}),
        )

    def _story_history_context(self, role: StoryRole) -> str:
        return self.recording_journal.prompt_context(role, self.history_event_limit, self.history_chunk_size)

    @staticmethod
    def _history_input_id(turn: StoryTurn) -> str:
        return f"{turn.turn_id}:recording" if turn.ingress == "game_action" else f"{turn.turn_id}:input"

    def _sync_game_state(self) -> None:
        game = self.canvas_manager.game
        if game is None:
            return
        if self.player_game_module.game_state is None:
            self.player_game_module.game_state = game
        if self.narratron_game_module.game_state is None:
            self.narratron_game_module.game_state = game
        game.bootstrap_if_needed()

    @staticmethod
    def _player_game_event(spoken: list[StoryTurn], owner: StoryTurn) -> RecordingEvent:
        return RecordingEvent(
            event_id=f"{owner.turn_id}:recording",
            action_id=owner.turn_id,
            kind="player_action",
            source_revision=owner.source_revision,
            payload={
                "action": "\n".join(turn.action for turn in spoken),
                "nudge": "\n".join(turn.nudge for turn in spoken if turn.nudge),
            },
        )

    def _completed_receipts(self, turn: StoryTurn) -> list[StoryHistoryEvent]:
        return [
            StoryHistoryEvent(
                event_id=receipt.event_id, action_id=turn.turn_id, kind="game_action",
                source_event_ids=(self._history_input_id(turn),),
                payload=self.recording_journal.receipt_recording_event(receipt).payload,
            )
            for receipt in self.recording_journal.game_receipts(f"{turn.turn_id}:recording")
        ]

    def _game_completion_events(self, turn: StoryTurn) -> list[StoryHistoryEvent]:
        return [
            StoryHistoryEvent(
                event_id=self._history_input_id(turn), action_id=turn.turn_id, kind="game_action",
                payload=turn.game_payload, narrative_brief=turn.narrative_brief,
            ),
            *self._completed_receipts(turn),
        ]

    def _response_completion_events(self, turns: list[StoryTurn], owner: StoryTurn) -> list[StoryHistoryEvent]:
        assert owner.response is not None
        output_id = f"{owner.turn_id}:recording" if owner.ingress == "communicated_action" else f"{owner.turn_id}:output"
        events = [
            StoryHistoryEvent(
                event_id=f"{turn.turn_id}:input", action_id=turn.turn_id, kind="player_action",
                source_event_ids=(output_id,), payload={"action": turn.action},
            )
            for turn in turns if turn.ingress == "communicated_action"
        ]
        if owner.ingress == "communicated_action":
            events.extend(self._completed_receipts(owner))
        events.append(StoryHistoryEvent(
            event_id=output_id, action_id=owner.turn_id, kind="story_output",
            source_event_ids=tuple(self._history_input_id(turn) for turn in turns), payload=owner.response,
        ))
        return events

    def _restore_history(self) -> None:
        """Seed existing saves from successful checkpoints, never from ADK prose."""
        if self.recording_journal.recent_history(1, kinds=("player_action", "game_action", "story_output")):
            return
        turns = self.turn_journal.turns()
        groups: dict[str, list[StoryTurn]] = {}
        for turn in turns:
            groups.setdefault(turn.cycle_id or turn.turn_id, []).append(turn)
        events: list[StoryHistoryEvent] = []
        for members in groups.values():
            for turn in members:
                if turn.ingress == "game_action" and turn.recorder_completed:
                    events.extend(self._game_completion_events(turn))
            for turn in members:
                if turn.response is not None and turn.recorder_completed:
                    events.extend(self._response_completion_events(members, turn))
        self.recording_journal.complete_history(events)

    def _wait_for_previous_recorder(self, timeout: float | None = None) -> Exception | None:
        with self._recorder_lock:
            future = self._recorder_future
        err: Exception | None = None
        if future is not None:
            logger.debug(
                "[StoryEngine] Waiting for previous recorder future (done=%s, timeout=%s)",
                future.done(),
                timeout,
            )
            try:
                future.result(timeout=timeout)
                logger.debug("[StoryEngine] Previous recorder future completed cleanly")
            except FutureTimeoutError as exc:
                if not future.done():
                    # Still running: keep the future so later waits observe its real outcome.
                    logger.warning("[StoryEngine] Previous recorder call still running after %ss", timeout)
                    return exc
                logger.warning("[StoryEngine] Previous recorder call failed: %s", exc)
                self._last_recorder_error = exc
                err = exc
            except Exception as exc:
                logger.warning("[StoryEngine] Previous recorder call failed: %s", exc)
                self._last_recorder_error = exc
                err = exc
            with self._recorder_lock:
                if self._recorder_future is future:
                    self._recorder_future = None
        if err is None and self._last_recorder_error is not None:
            logger.warning(
                "[StoryEngine] Carrying sticky _last_recorder_error=%s",
                self._last_recorder_error,
            )
            err = self._last_recorder_error
        return err

    def _require_earlier_cycles_completed(self, turns: list[StoryTurn]) -> None:
        """Gate dependent stages on durable turn state, not on a sticky recorder error.

        A failed recording leaves its turn incomplete, so earlier failures are caught here,
        while a failure belonging to ``turns`` itself is exactly what this batch retries.
        """
        logger.debug(
            "[StoryEngine] Checking earlier cycle completion before position=%d (batch=%s)",
            turns[0].position,
            [t.turn_id for t in turns],
        )
        rec_err = self._wait_for_previous_recorder()
        if rec_err is not None:
            logger.warning(
                "[StoryEngine] _wait_for_previous_recorder returned error before pos=%d: %s",
                turns[0].position,
                rec_err,
            )
        blocking = [
            t for t in self.turn_journal.turns()
            if t.position < turns[0].position and not t.completed
        ]
        if blocking:
            logger.error(
                "[StoryEngine] Earlier incomplete cycle(s) block pos=%d: %s",
                turns[0].position,
                [_turn_summary(t) for t in blocking],
            )
            raise RuntimeError("An earlier story cycle requires recovery.")

    def _run_recording_task(self, turns: list[StoryTurn], owner: StoryTurn | None) -> None:
        spoken = [turn for turn in turns if turn.ingress == "communicated_action"]
        logger.debug(
            "[StoryEngine] _run_recording_task started (turns=%s, owner=%s, spoken_count=%d)",
            [_turn_summary(t) for t in turns],
            owner.turn_id if owner is not None else None,
            len(spoken),
        )
        self._sync_game_state()
        try:
            for turn in turns:
                if turn.ingress == "game_action" and not turn.recorder_completed:
                    logger.debug(
                        "[StoryEngine] Recording game_action turn %s (pos=%d)",
                        turn.turn_id,
                        turn.position,
                    )
                    recording_event = self._recording_event(turn)
                    associated_response = (
                        owner.response
                        if not spoken and owner is not None and turn.turn_id == owner.turn_id and owner.response is not None
                        else None
                    )
                    if not turn.narratron_game_completed:
                        if not spoken:
                            if (
                                self.narratron_game_module.game_state is not None
                                and self.narratron_game_module.game_state.program is not None
                            ):
                                self.recording_journal.enqueue(recording_event)
                                self.narratron_game_module.recover_game_receipts(recording_event)
                            has_decision = (
                                self.recording_journal.game_control_decision(
                                    recording_event.event_id, stage="narratron_game"
                                )
                                is not None
                            )
                            has_receipts = bool(
                                self.recording_journal.narratron_receipts(recording_event.event_id)
                            )
                            should_apply = (
                                has_decision
                                or has_receipts
                                or self.narratron_game_module.should_apply_narratron_action(
                                    recording_event, story_response=associated_response
                                )
                            )
                            if should_apply:
                                self.narratron_game_module.resolve_narratron_turn(
                                    recording_event,
                                    story_response=associated_response,
                                    allow_narration=False,
                                )
                        turn.narratron_game_completed = True
                        self.turn_journal.save(turn)
                    if associated_response is not None:
                        self.recorder_module.record(recording_event, story_response=associated_response)
                    else:
                        self.recorder_module.record(recording_event)
                    self.recording_journal.complete_history(self._game_completion_events(turn))
                    turn.recorder_completed = True
                    if owner is not None and turn.turn_id != owner.turn_id:
                        turn.response_owner_id = owner.turn_id
                    self.turn_journal.save(turn)
                    self._queue_planning_progress(turn)
                    logger.debug("[StoryEngine] Recorded game_action turn %s", turn.turn_id)
            if spoken and owner is not None and not owner.recorder_completed:
                event = self._recording_event(owner)
                logger.debug(
                    "[StoryEngine] Recording spoken owner turn %s (narratron_game_completed=%s, event_id=%s)",
                    owner.turn_id,
                    owner.narratron_game_completed,
                    event.event_id,
                )
                if not owner.narratron_game_completed:
                    if (
                        self.narratron_game_module.game_state is not None
                        and self.narratron_game_module.game_state.program is not None
                    ):
                        self.recording_journal.enqueue(event)
                        self.narratron_game_module.recover_game_receipts(event)
                    player_receipts = tuple(self.recording_journal.player_receipts(event.event_id))
                    has_decision = (
                        self.recording_journal.game_control_decision(
                            event.event_id, stage="narratron_game"
                        )
                        is not None
                    )
                    has_receipts = bool(self.recording_journal.narratron_receipts(event.event_id))
                    should_apply = (
                        has_decision
                        or has_receipts
                        or self.narratron_game_module.should_apply_narratron_action(
                            event, player_receipts=player_receipts
                        )
                    )
                    logger.debug(
                        "[StoryEngine] Post-response Narratron game gate for %s: has_decision=%s, has_receipts=%s, should_apply=%s",
                        event.event_id,
                        has_decision,
                        has_receipts,
                        should_apply,
                    )
                    if should_apply:
                        self.narratron_game_module.resolve_narratron_turn(
                            event, allow_narration=False
                        )
                    owner.narratron_game_completed = True
                    self.turn_journal.save(owner)
                    logger.debug("[StoryEngine] Completed Narratron game phase for spoken owner %s", owner.turn_id)
                self.recorder_module.record(event)
                self.recording_journal.complete_history(self._response_completion_events(turns, owner))
                owner.recorder_completed = True
                self.turn_journal.save(owner)
                self._queue_planning_progress(owner)
                logger.debug("[StoryEngine] Completed recorder phase for spoken owner %s", owner.turn_id)
            if not spoken and owner is not None:
                logger.debug(
                    "[StoryEngine] Completing history for non-spoken owner %s",
                    owner.turn_id,
                )
                self.recording_journal.complete_history(self._response_completion_events(turns, owner))
            if owner is not None:
                for turn in turns:
                    if turn.turn_id != owner.turn_id:
                        turn.response_owner_id = owner.turn_id
                        if turn.ingress == "communicated_action":
                            turn.recorder_completed = True
                        self.turn_journal.save(turn)
                        self._queue_planning_progress(turn)
            self.sync_character_bindings()
            self._last_recorder_error = None
            logger.debug(
                "[StoryEngine] _run_recording_task finished cleanly (turns=%s)",
                [t.turn_id for t in turns],
            )
        except Exception as exc:
            target_id = owner.turn_id if owner is not None else turns[0].turn_id
            logger.exception("Story recorder failed for turn %s: %s", target_id, exc)
            self._last_recorder_error = exc
            if spoken and owner is not None:
                self._notify_scene_reaction({
                    "error": "Story recording failed. Progress is saved and will retry on the next action.",
                    "story_turn_id": target_id,
                })
            raise

    def _catch_up_recorder(self) -> None:
        """Catch up any turns where foreground was pushed to canvas but recorder didn't complete."""
        turns = self.turn_journal.turns()
        groups: dict[str, list[StoryTurn]] = {}
        for turn in turns:
            groups.setdefault(turn.cycle_id or turn.turn_id, []).append(turn)
        for members in groups.values():
            spoken = [t for t in members if t.ingress == "communicated_action"]
            narrated = [t for t in members if t.ingress == "game_action" and not t.responder_skipped]
            owner = spoken[0] if spoken else (narrated[0] if narrated else None)
            if owner is not None:
                if owner.response is None or owner.recorder_completed:
                    continue
            else:
                game_turns = [t for t in members if t.ingress == "game_action"]
                if (
                    not game_turns
                    or not all(
                        t.player_game_completed and t.narratron_game_completed
                        for t in game_turns
                    )
                    or not any(not t.recorder_completed for t in game_turns)
                ):
                    continue
            target_id = owner.turn_id if owner is not None else members[0].turn_id
            logger.info("[StoryEngine] Catching up recorder at init time for turn %s", target_id)
            try:
                self._run_recording_task(members, owner)
            except Exception as exc:
                logger.warning("[StoryEngine] Failed to catch up recorder for turn %s: %s", target_id, exc)

    def _set_user_action_processing(self, active: bool) -> None:
        try:
            if self.canvas_manager.tool_response is not None:
                self.canvas_manager.tool_response.set_activity("user_action", active=active)
        except Exception:
            logger.exception("Story activity notification failed")

    def _process_cycle(self, turn_ids: list[str]) -> dict[str, dict[str, JsonValue]]:
        """Recover earlier batches, then process one frozen batch of new input.

        No engine/cycle lock is held during model work, game access, or callbacks.
        Only the canvas cycle can invoke this consumer, with one worker.
        """
        logger.info("[StoryEngine] _process_cycle started for turn_ids=%s", turn_ids)
        accepted = self.turn_journal.turns()
        boundary = max(turn.position for turn in accepted if turn.turn_id in turn_ids)
        unbound: list[str] = []
        for turn in accepted:
            if turn.turn_id not in turn_ids or turn.cycle_id is not None:
                continue
            if turn.response is not None or turn.recorder_completed:
                # Saved turns from the pre-cycle scheduler already have
                # separate model outputs/receipts and must resume separately.
                logger.debug(
                    "[StoryEngine] Binding pre-progressed turn %s into solo cycle",
                    turn.turn_id,
                )
                self.turn_journal.bind_cycle([turn.turn_id])
            else:
                unbound.append(turn.turn_id)
        if unbound:
            logger.debug("[StoryEngine] Binding unbound turns into cycle %s: %s", unbound[0], unbound)
            self.turn_journal.bind_cycle(unbound)
        # Only this single consumer submits recordings. Join the prior task
        # before reading progress so a stale turn cannot queue a duplicate.
        # Each model stage has its own deadline. A mixed batch can span
        # several stages, so an observer's timeout must not release this gate.
        self._wait_for_previous_recorder()
        groups: dict[str, list[StoryTurn]] = {}
        accepted = self.turn_journal.turns()
        selected_cycles = {turn.cycle_id for turn in accepted if turn.position <= boundary and turn.cycle_id is not None}
        for turn in accepted:
            if turn.position <= boundary or turn.cycle_id in selected_cycles:
                groups.setdefault(turn.cycle_id or turn.turn_id, []).append(turn)
        logger.debug(
            "[StoryEngine] _process_cycle boundary=%d selected %d group(s): %s",
            boundary,
            len(groups),
            {cid: [_turn_summary(t) for t in members] for cid, members in groups.items()},
        )
        results: dict[str, dict[str, JsonValue]] = {}
        blocked = False
        group_items = list(groups.items())
        for index, (cycle_key, turns) in enumerate(group_items):
            if blocked:
                logger.warning(
                    "[StoryEngine] Cycle group %s BLOCKED by earlier incomplete cycle (turns=%s)",
                    cycle_key,
                    [t.turn_id for t in turns],
                )
                result: dict[str, JsonValue] = {"error": "An earlier story cycle requires recovery."}
            elif all(turn.completed and (turn.response is None or turn.delivered) for turn in turns):
                logger.debug(
                    "[StoryEngine] Cycle group %s already completed & delivered; returning cached result",
                    cycle_key,
                )
                result = next((turn.response for turn in turns if turn.response is not None), {"status": "completed", "narration_skipped": True})
            else:
                logger.info(
                    "[StoryEngine] Executing cycle group %s (%d turn(s): %s)",
                    cycle_key,
                    len(turns),
                    [t.turn_id for t in turns],
                )
                result = self._run_batch(turns)
                has_more_groups = index + 1 < len(group_items)
                if has_more_groups:
                    logger.debug(
                        "[StoryEngine] Waiting for recorder before evaluating next group after %s",
                        cycle_key,
                    )
                    self._wait_for_previous_recorder()
                refreshed = [self.turn_journal.get(turn.turn_id) for turn in turns]
                incomplete = [
                    _turn_summary(turn) if turn is not None else "missing_turn"
                    for turn in refreshed
                    if turn is None or not turn.foreground_ready or (turn.response is not None and not turn.delivered)
                ]
                with self._recorder_lock:
                    recorder_pending = self._recorder_future is not None and not self._recorder_future.done()
                foreground_delivered = (
                    "error" not in result
                    and any(turn is not None and turn.response is not None and turn.delivered for turn in refreshed)
                )
                if not has_more_groups and recorder_pending and foreground_delivered:
                    blocked = False
                    logger.debug(
                        "[StoryEngine] Cycle group %s delivered foreground; recorder running in background",
                        cycle_key,
                    )
                else:
                    blocked = bool(incomplete)
                    if blocked:
                        logger.warning(
                            "[StoryEngine] Cycle group %s left incomplete state -> BLOCKING subsequent cycles: %s (result=%s)",
                            cycle_key,
                            incomplete,
                            result,
                        )
                    else:
                        logger.debug("[StoryEngine] Cycle group %s completed cleanly", cycle_key)
            for turn in turns:
                results[turn.turn_id] = result
        logger.info(
            "[StoryEngine] _process_cycle finished for turn_ids=%s (blocked=%s)",
            turn_ids,
            blocked,
        )
        return {turn_id: results[turn_id] for turn_id in turn_ids}

    def _run_batch(self, turns: list[StoryTurn]) -> dict[str, JsonValue]:
        logger.debug(
            "[StoryEngine] _run_batch started: %s",
            [_turn_summary(t) for t in turns],
        )
        self._set_user_action_processing(True)
        try:
            # Pending windows must not leak future player actions into the
            # current responder's recent-story context.
            for turn in turns:
                if turn.ingress == "communicated_action" and not turn.action_logged:
                    turn.action_logged = True
                    self.turn_journal.save(turn)
                    self.append_story_log_entry({"type": "user_action", "action": turn.action})
            # Establish every player game outcome before Responder narrates.
            self._sync_game_state()
            for turn in turns:
                if (
                    turn.ingress != "game_action"
                    or turn.player_game_completed
                    or turn.recorder_completed
                    or turn.response is not None
                ):
                    if turn.ingress == "game_action":
                        logger.debug(
                            "[StoryEngine] Skipping PlayerGameModule for already-progressed UI turn %s (player_game_completed=%s, recorder_completed=%s)",
                            turn.turn_id,
                            turn.player_game_completed,
                            turn.recorder_completed,
                        )
                    continue
                self._require_earlier_cycles_completed(turns)
                event = self._recording_event(turn)
                logger.info(
                    "[StoryEngine] Running PlayerGameModule for UI turn %s (pos=%d, event_id=%s, action=%s)",
                    turn.turn_id,
                    turn.position,
                    event.event_id,
                    turn.game_payload.get("action"),
                )
                outcome = self.player_game_module.evaluate_ui_action(event)
                decision = self.recording_journal.game_control_decision(event.event_id, stage="player_game")
                assert decision is not None
                turn.player_game_completed = True
                turn.narration_reason = decision.reason
                turn.responder_skipped = outcome.narration_request is None
                turn.narrative_brief = (
                    outcome.narration_request.brief if outcome.narration_request is not None else None
                )
                self.turn_journal.save(turn)
                logger.info(
                    "[StoryEngine] PlayerGameModule finished for UI turn %s (responder_skipped=%s, reason=%r)",
                    turn.turn_id,
                    turn.responder_skipped,
                    turn.narration_reason,
                )

            spoken = [turn for turn in turns if turn.ingress == "communicated_action"]
            if spoken:
                spoken_owner = spoken[0]
                if (
                    not spoken_owner.player_game_completed
                    and not spoken_owner.recorder_completed
                    and spoken_owner.response is None
                ):
                    self._require_earlier_cycles_completed(turns)
                    pg_event = self._player_game_event(spoken, spoken_owner)
                    if (
                        self.player_game_module.game_state is not None
                        and self.player_game_module.game_state.program is not None
                    ):
                        self.player_game_module.recover_game_receipts(pg_event)
                    has_pg_decision = (
                        self.recording_journal.game_control_decision(
                            pg_event.event_id, stage="player_game"
                        )
                        is not None
                    )
                    has_pg_receipts = bool(self.recording_journal.player_receipts(pg_event.event_id))
                    should_run_player_game = (
                        has_pg_decision
                        or has_pg_receipts
                        or self.player_game_module.should_apply_player_action(pg_event)
                    )
                    if should_run_player_game:
                        logger.info(
                            "[StoryEngine] Running PlayerGameModule for spoken turn %s (pos=%d, event_id=%s)",
                            spoken_owner.turn_id,
                            spoken_owner.position,
                            pg_event.event_id,
                        )
                        pg_outcome = self.player_game_module.resolve_spoken_action(pg_event)
                        if pg_outcome.narrative_brief and pg_outcome.narrative_brief.strip():
                            spoken_owner.narrative_brief = pg_outcome.narrative_brief.strip()
                    spoken_owner.player_game_completed = True
                    self.turn_journal.save(spoken_owner)

            narrated = [turn for turn in turns if turn.ingress == "game_action" and not turn.responder_skipped]
            if not spoken and not narrated:
                # Routine UI move(s) skipped Responder; run NarratronGameModule now so a dramatic
                # counter-move can trigger Responder once (SM2) before recording.
                for turn in turns:
                    if turn.ingress != "game_action" or turn.narratron_game_completed or turn.recorder_completed:
                        continue
                    self._require_earlier_cycles_completed(turns)
                    event = self._recording_event(turn)
                    if (
                        self.narratron_game_module.game_state is not None
                        and self.narratron_game_module.game_state.program is not None
                    ):
                        self.recording_journal.enqueue(event)
                        self.narratron_game_module.recover_game_receipts(event)
                    has_ng_decision = (
                        self.recording_journal.game_control_decision(
                            event.event_id, stage="narratron_game"
                        )
                        is not None
                    )
                    has_ng_receipts = bool(self.recording_journal.narratron_receipts(event.event_id))
                    should_run_narratron = (
                        has_ng_decision
                        or has_ng_receipts
                        or self.narratron_game_module.should_apply_narratron_action(event)
                    )
                    if should_run_narratron:
                        logger.info(
                            "[StoryEngine] Running NarratronGameModule (ui_followup) for turn %s (pos=%d, event_id=%s)",
                            turn.turn_id,
                            turn.position,
                            event.event_id,
                        )
                        ng_outcome = self.narratron_game_module.resolve_narratron_turn(
                            event, allow_narration=True
                        )
                        if ng_outcome.narration_request is not None:
                            turn.responder_skipped = False
                            turn.narrative_brief = ng_outcome.narration_request.brief
                            ng_decision = self.recording_journal.game_control_decision(
                                event.event_id, stage="narratron_game"
                            )
                            if ng_decision is not None:
                                turn.narration_reason = ng_decision.reason
                    turn.narratron_game_completed = True
                    self.turn_journal.save(turn)
                narrated = [turn for turn in turns if turn.ingress == "game_action" and not turn.responder_skipped]

            owner = spoken[0] if spoken else (narrated[0] if narrated else None)
            logger.debug(
                "[StoryEngine] Batch role selection: spoken=%d, narrated=%d, owner=%s",
                len(spoken),
                len(narrated),
                owner.turn_id if owner is not None else None,
            )
            if owner is not None:
                if owner.response is None:
                    self._require_earlier_cycles_completed(turns)
                    action = "\n".join(turn.action for turn in spoken) if spoken else "Narrate the recorder-established outcome."
                    nudges = [turn.nudge for turn in spoken if turn.nudge]
                    nudges.extend(turn.narrative_brief for turn in narrated if turn.narrative_brief)
                    if spoken and any(turn.ingress == "game_action" for turn in turns):
                        nudges.append("Combine the spoken actions with this cycle's already committed game outcomes. Do not resolve those game actions again.")
                    brief_parts: list[str] = []
                    if spoken and owner.narrative_brief and owner.narrative_brief.strip():
                        brief_parts.append(owner.narrative_brief.strip())
                    for turn in narrated:
                        if turn.narrative_brief and turn.narrative_brief.strip():
                            brief_parts.append(turn.narrative_brief.strip())
                    game_brief = "\n".join(brief_parts)
                    logger.debug(
                        "[StoryEngine] Resolving responder action for owner=%s (game_entry=%s, nudges=%d, has_game_brief=%s)",
                        owner.turn_id,
                        not spoken,
                        len(nudges),
                        bool(game_brief),
                    )
                    if game_brief:
                        result = self.response_module._resolve_user_action(
                            action, nudge="\n".join(nudges), publish=False,
                            game_entry=not spoken, stage_id=owner.turn_id,
                            game_brief=game_brief,
                        )
                    else:
                        result = self.response_module._resolve_user_action(
                            action, nudge="\n".join(nudges), publish=False,
                            game_entry=not spoken, stage_id=owner.turn_id,
                        )
                    if result.get("error"):
                        logger.warning(
                            "[StoryEngine] Responder returned error for owner=%s: %s",
                            owner.turn_id,
                            result.get("error"),
                        )
                        raise RuntimeError(str(result["error"]))
                    owner.response = TypeAdapter(dict[str, JsonValue]).validate_python(result)
                    self.turn_journal.save(owner)
                    self._queue_planning_progress(owner)
                    logger.debug("[StoryEngine] Saved responder output for owner=%s", owner.turn_id)
                if not owner.delivered:
                    logger.debug(
                        "[StoryEngine] Delivering scene reaction for owner=%s at sequence=%d",
                        owner.turn_id,
                        turns[0].position,
                    )
                    self._handle_scene_reaction(owner.response, sequence=turns[0].position)
                    owner.delivered = True
                    self.turn_journal.save(owner)
                    logger.debug("[StoryEngine] Scene reaction delivered for owner=%s", owner.turn_id)
                if spoken and not owner.recorder_completed:
                    logger.debug(
                        "[StoryEngine] Submitting background recorder task for spoken owner=%s",
                        owner.turn_id,
                    )
                    with self._recorder_lock:
                        self._recorder_future = self._recorder_executor.submit(
                            self._run_recording_task, turns, owner
                        )
                else:
                    logger.debug(
                        "[StoryEngine] Running synchronous recording task for owner=%s (spoken=%s, recorder_completed=%s)",
                        owner.turn_id,
                        bool(spoken),
                        owner.recorder_completed,
                    )
                    self._run_recording_task(turns, owner)
            else:
                logger.debug(
                    "[StoryEngine] Running synchronous recording task for narration-skipped game batch %s",
                    [t.turn_id for t in turns],
                )
                self._require_earlier_cycles_completed(turns)
                self._run_recording_task(turns, None)
            return owner.response if owner is not None and owner.response is not None else {
                "status": "completed", "narration_skipped": True, "reason": turns[0].narration_reason,
            }
        except GameEntryNarrationRejected:
            logger.warning("Story cycle %s awaits corrected game-entry narration", turns[0].cycle_id)
            return {"status": "pending", "story_turn_id": turns[0].turn_id}
        except Exception as exc:
            logger.exception(
                "Story cycle %s remains pending (turns=%s): %s",
                turns[0].cycle_id,
                [_turn_summary(t) for t in turns],
                exc,
            )
            result = {"error": str(exc), "story_turn_id": turns[0].turn_id}
            self._notify_scene_reaction(result)
            return result
        finally:
            self._set_user_action_processing(False)

    def _notify_scene_reaction(self, result: dict[str, JsonValue]) -> None:
        if self._on_scene_reaction is not None:
            try:
                self._on_scene_reaction(result)
            except Exception:
                logger.exception("Story result notification failed")

    def _handle_scene_reaction(self, result: dict[str, JsonValue], *, sequence: int | None = None) -> None:
        self.response_module.deliver_response(result, sequence=sequence)
        self.append_story_log_entry({"type": "story_response", "output": result})
        self._notify_scene_reaction(result)

    def _handle_player_game_action(self, action: GameAction, new_state: dict[str, JsonValue]) -> None:
        game = self.canvas_manager.game
        acknowledgements: list[str] = []
        logger.info(
            "[StoryEngine] _handle_player_game_action received: name=%s, revision=%d, story_event_id=%s",
            action.name,
            action.revision,
            new_state.get("story_event_id"),
        )
        with self._intake_lock:
            if self._closed:
                logger.warning(
                    "[StoryEngine] Ignoring player game action %s (revision=%d): engine is closed",
                    action.name,
                    action.revision,
                )
                return
            # Post-commit callbacks can arrive out of order. Drain the durable
            # game outbox in revision order before accepting the callback itself.
            pending = game.pending_story_actions() if game is not None else []
            if not any(receipt == new_state for _, receipt in pending):
                pending.append((action, new_state))
            logger.debug(
                "[StoryEngine] Processing %d pending game outbox item(s): %s",
                len(pending),
                [(a.name, a.revision, r.get("story_event_id")) for a, r in pending],
            )
            for player_action, receipt in sorted(pending, key=lambda item: item[0].revision):
                event_id = str(receipt.get("story_event_id") or f"game:{player_action.revision}")
                turn = self.turn_journal.accept(StoryTurn(
                    turn_id=event_id, ingress="game_action", action="Game panel action",
                    source_revision=self.notepad.revision,
                    game_payload={"action": player_action.model_dump(mode="json"), "receipt": receipt, "actor": "player"},
                ))
                logger.debug("[StoryEngine] Accepted game turn: %s", _turn_summary(turn))
                self._schedule_turn(turn)
                if receipt.get("story_event_id"):
                    acknowledgements.append(event_id)
        if game is not None and acknowledgements:
            logger.debug("[StoryEngine] Acknowledging %d story game action(s): %s", len(acknowledgements), acknowledgements)
            for event_id in acknowledgements:
                game.acknowledge_story_action(event_id)

    def retry_pending_turns(self) -> None:
        turns = self.turn_journal.turns()
        logger.debug("[StoryEngine] retry_pending_turns scanning %d turn(s)", len(turns))
        for turn in turns:
            if not turn.planner_completed:
                self._queue_planning_input(turn)
                self._queue_planning_progress(turn)
            if not turn.completed or (turn.response is not None and not turn.delivered):
                logger.info("[StoryEngine] Re-scheduling incomplete turn: %s", _turn_summary(turn))
                self._schedule_turn(turn)
        self.background_planning.retry()

    def submit_action(self, user_action: str, nudge: str = "", *, require_input: bool = True) -> tuple[str, Future[dict[str, JsonValue]]]:
        logger.debug(
            "[StoryEngine] submit_action called (require_input=%s, action_len=%d, nudge_len=%d)",
            require_input,
            len(user_action),
            len(nudge),
        )
        with self._intake_lock:
            return self._accept_action(user_action, nudge, require_input=require_input)

    def _accept_action(self, user_action: str, nudge: str, *, require_input: bool) -> tuple[str, Future[dict[str, JsonValue]]]:
        if self._closed:
            logger.warning("[StoryEngine] Rejecting action: engine is closed")
            raise ValueError("Story engine is closed.")
        action = user_action.strip()
        if not action:
            raise ValueError("User action cannot be empty.")
        if action == "Narrate the recorder-established outcome.":
            raise ValueError("Game-entry narration is already resolved; do not submit it to process_user_action.")
        if len(action) > 2000 or len(nudge) > 1000:
            raise ValueError("Story action or nudge exceeds its size limit.")
        if not self.response_module.adventure_mode:
            raise ValueError("Adventure Mode is not enabled for this theater.")
        for pending in self.turn_journal.turns():
            # Once narration is delivered, a changed model hint cannot
            # revise it. Retry recording the original action only.
            if (
                not pending.foreground_ready
                and pending.ingress == "communicated_action"
                and pending.action == action
                and (pending.nudge == nudge or pending.delivered)
            ):
                logger.info("[StoryEngine] Reusing existing pending turn for duplicate action: %s", _turn_summary(pending))
                return pending.turn_id, self._schedule_turn(pending)
        if require_input and not self.response_module.consume_user_input():
            logger.debug("[StoryEngine] Rejecting action: no orator input detected")
            raise ValueError("No input from the orator was detected.")
        try:
            turn = self.turn_journal.accept(StoryTurn(
                turn_id=uuid4().hex, ingress="communicated_action", action=action, nudge=nudge,
            ))
        except Exception:
            if require_input:
                self.response_module.record_user_input()
            raise
        logger.info("[StoryEngine] Accepted spoken action turn %s (pos=%d)", turn.turn_id, turn.position)
        return turn.turn_id, self._schedule_turn(turn)

    def resolve_action(self, user_action: str, nudge: str = "", *, drain: bool = False) -> dict[str, JsonValue]:
        logger.debug("[StoryEngine] resolve_action started (drain=%s)", drain)
        turn_id, future = self.submit_action(user_action, nudge, require_input=False)
        self.cycle.flush()
        logger.debug("[StoryEngine] resolve_action waiting for cycle future (turn_id=%s)", turn_id)
        result = future.result(timeout=300)
        logger.debug("[StoryEngine] resolve_action cycle future resolved (turn_id=%s, keys=%s)", turn_id, list(result.keys()))
        rec_err = self._wait_for_previous_recorder(300)
        if rec_err is not None:
            logger.warning("[StoryEngine] resolve_action returning recorder error for turn_id=%s: %s", turn_id, rec_err)
            self._last_recorder_error = None
            return {"error": str(rec_err) or type(rec_err).__name__, "story_turn_id": turn_id}
        if drain:
            self.wait_for_pending_events(300)
        return result

    def process_user_action(self, user_action: str, nudge: str = "", *, require_input: bool = True) -> dict[str, JsonValue]:
        """Submit a communicated action through the canvas cycle's input gate."""
        try:
            turn_id, _ = self.submit_action(user_action, nudge, require_input=require_input)
        except ValueError as exc:
            logger.debug("[StoryEngine] process_user_action rejected: %s", exc)
            return {"error": str(exc)}
        return {"status": "processing", "story_turn_id": turn_id, "message": "Story action queued for the next cycle."}

    def process_system_action(self, user_action: str, message_type: str, nudge: str = "") -> dict[str, JsonValue]:
        """Auto-begin and resume use the same serialized intake as spoken input."""
        try:
            turn_id, _ = self.submit_action(user_action, nudge, require_input=False)
        except ValueError as exc:
            logger.debug("[StoryEngine] process_system_action rejected (%s): %s", message_type, exc)
            return {"error": str(exc)}
        return {"status": "processing", "story_turn_id": turn_id, "message": message_type}

    def wait_for_pending_events(self, timeout: float = 5.0) -> bool:
        logger.debug("[StoryEngine] wait_for_pending_events started (timeout=%.1fs)", timeout)
        deadline = time.monotonic() + timeout
        input_done = self.input_cycle.wait(timeout)
        output_done = self.output_cycle.flush(
            max(0.0, deadline - time.monotonic()),
        )
        rec_err = self._wait_for_previous_recorder(max(0.0, deadline - time.monotonic()))
        planning_done = self.background_planning.wait(max(0.0, deadline - time.monotonic()))
        incomplete_turns = [
            _turn_summary(turn)
            for turn in self.turn_journal.turns()
            if not (turn.completed and (turn.response is None or turn.delivered))
        ]
        all_done = input_done and output_done and planning_done and not incomplete_turns
        if not all_done:
            logger.warning(
                "[StoryEngine] wait_for_pending_events returning False "
                "(input_done=%s, output_done=%s, planning_done=%s, rec_err=%s, incomplete_turns=%s)",
                input_done,
                output_done,
                planning_done,
                rec_err,
                incomplete_turns,
            )
        else:
            logger.debug("[StoryEngine] wait_for_pending_events completed cleanly")
        return all_done

    def wait_for_deep_planning(self, timeout: float = 5.0, target_turn_id: int | None = None) -> bool:
        return self.background_planning.wait(timeout)

    @property
    def is_action_in_flight(self) -> bool:
        return self.cycle.is_active

    def close(self) -> None:
        logger.info("[StoryEngine] Closing StoryEngine (theater=%s)", self.theater.theater_id)
        with self._intake_lock:
            if self._closed:
                return
            self._closed = True
        game = self.canvas_manager.game
        if game is not None and game.on_player_action == self._handle_player_game_action:
            game.on_player_action = None
        self._wait_for_previous_recorder(timeout=5.0)
        self._recorder_executor.shutdown(wait=True)
        self.cycle.close()
        self.output_cycle.close()
        self.background_planning.close()
        self.notepad.on_change = None
        self.story_session.close()
        self.turn_journal.close()
        self.recording_journal.close()
        logger.info("[StoryEngine] Closed StoryEngine (theater=%s)", self.theater.theater_id)

    def __getattr__(self, name: str) -> Callable:
        """Expose the response module's existing public tool surface."""
        response_module = self.__dict__.get("response_module")
        if response_module is not None:
            try:
                return getattr(response_module, name)
            except AttributeError:
                pass
        planning_module = self.__dict__.get("planning_module")
        if planning_module is not None:
            try:
                return getattr(planning_module, name)
            except AttributeError:
                pass
        raise AttributeError(f"'{self.__class__.__name__}' object has no attribute '{name}'")


    @property
    def on_scene_reaction(self) -> Optional[Callable[[dict[str, JsonValue]], None]]:
        return self._on_scene_reaction

    @on_scene_reaction.setter
    def on_scene_reaction(self, callback: Optional[Callable[[dict[str, JsonValue]], None]]) -> None:
        self._on_scene_reaction = callback

    @property
    def on_story_response_completed(self) -> Optional[Callable[[], None]]:
        return self.response_module.on_story_response_completed

    @on_story_response_completed.setter
    def on_story_response_completed(self, callback: Optional[Callable[[], None]]) -> None:
        self.response_module.on_story_response_completed = callback

    @property
    def max_sticky_notes(self) -> int:
        return self.notepad.max_sticky_notes

    @max_sticky_notes.setter
    def max_sticky_notes(self, value: int) -> None:
        self.notepad.max_sticky_notes = max(1, int(value))

    @property
    def max_stickies(self) -> int:
        return self.notepad.max_stickies

    def create_or_update_scene(self, name: str, description: str = "") -> str:
        """Create or update a scene reference visual by name and concept description."""
        return self.response_module.create_or_update_scene(name=name, description=description)

    def update_sticky_note(self, topic: str, info: str) -> str:
        """Insert or replace one sticky note in the current scene."""
        if not self.response_module.adventure_mode:
            return self.notepad.update_sticky_note(topic, info)
        return "Error: Adventure sticky writes belong to the recorder and planner stages."

    def get_present_sticky_notes(self) -> list[dict[str, str]]:
        return self.notepad.get_present_sticky_notes()

    def get_present_elements(self) -> list[dict[str, str]]:
        return self.notepad.get_present_elements()

    def get_present_structured_sticky_notes(self) -> dict[str, JsonValue]:
        return self.notepad.get_present_structured_sticky_notes()

    def get_required_sticky_notes(self) -> list[str]:
        return self.notepad.get_required_sticky_notes()

    def create_snapshot(
        self,
        *,
        stickies: Optional[dict[str, str]] = None,
        player_character: Optional[PlayerCharacterState] = None,
        characters: Optional[dict[str, CharacterState]] = None,
        known_image_names: Optional[set[str]] = None,
        notepad_revision: Optional[int] = None,
    ) -> StoryStateSnapshot:
        """Create a point-in-time snapshot built from StoryState and Notepad together."""
        return create_story_snapshot(
            self.canvas_manager.story,
            self.notepad,
            stickies=stickies,
            player_character=player_character,
            characters=characters,
            known_image_names=known_image_names,
            notepad_revision=notepad_revision,
        )

    def diff(
        self,
        previous: StoryStateSnapshot,
        *,
        current_stickies: Optional[dict[str, str]] = None,
        current_pc: Optional[PlayerCharacterState] = None,
        current_chars: Optional[dict[str, CharacterState]] = None,
        recent_images: Optional[list[ImageRecord]] = None,
        current_notepad_revision: Optional[int] = None,
        current_through_turn: int = 0,
        current_snapshot: Optional[StoryStateSnapshot] = None,
    ) -> StoryStateDiff:
        """Compute diffs between a previous snapshot and current story state + notepad."""
        story = self.canvas_manager.story if self.canvas_manager is not None else None
        return compute_story_diff(
            previous=previous,
            story_state=story,
            notepad=self.notepad,
            current_stickies=current_stickies,
            current_pc=current_pc,
            current_chars=current_chars,
            recent_images=recent_images,
            current_notepad_revision=current_notepad_revision,
            current_through_turn=current_through_turn,
            current_snapshot=current_snapshot,
        )



__all__ = [
    "StoryEngine",
    "StoryLogEntry",
    "StoryResponseOutput",
]
