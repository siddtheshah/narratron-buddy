"""Bounded, ordered, durable history contains completed story events only."""

from pathlib import Path
import sqlite3

import pytest

from components.notepad import NoteSnapshot
from components.story.story_handoffs import CommittedGameReceipt, GameControlDecision
from components.story.story_recording_journal import RecordingEvent, StoryHistoryEvent, StoryRecordingJournal
from components.story.story_turn_journal import StoryTurn
from game_engine.game_runtime import GameAction


def output(index: int) -> StoryHistoryEvent:
    return StoryHistoryEvent(
        event_id=f"output-{index}", action_id=f"action-{index}", kind="story_output",
        payload={"narration": f"Outcome {index}"},
    )


def test_recent_completions_are_bounded_ordered_and_survive_restart(tmp_path: Path) -> None:
    path = tmp_path / "story.sqlite"
    journal = StoryRecordingJournal(path)
    try:
        journal.complete_history([output(index) for index in range(25)])
        assert journal.recent_history() == [output(index) for index in range(5, 25)]
        assert journal.recent_history(2) == [output(23), output(24)]
        assert journal.recent_history(0) == []
        with pytest.raises(ValueError, match="negative"):
            journal.recent_history(-1)
        journal.complete_history([output(23), output(24)])
        assert len(journal.recent_history(100)) == 25
    finally:
        journal.close()
    restored = StoryRecordingJournal(path)
    try:
        assert restored.recent_history(2) == [output(23), output(24)]
    finally:
        restored.close()


def test_conflicting_completion_rolls_back_the_whole_stage(tmp_path: Path) -> None:
    journal = StoryRecordingJournal(tmp_path / "story.sqlite")
    try:
        journal.complete_history([output(1)])
        conflict = output(1).model_copy(update={"payload": {"narration": "Contradiction"}})
        with pytest.raises(ValueError, match="different content"):
            journal.complete_history([output(2), conflict])
        assert journal.recent_history() == [output(1)]
    finally:
        journal.close()


def test_game_history_preserves_responder_isolation(tmp_path: Path) -> None:
    journal = StoryRecordingJournal(tmp_path / "story.sqlite")
    try:
        event = RecordingEvent(
            event_id="game-1", action_id="game-1", kind="committed_game_action",
            payload={"actor": "player", "action": {"name": "trade"}, "receipt": {"state": {"PRIVATE_GAME_SECRET": 42}}},
        )
        journal.enqueue(event)
        journal.commit(event.event_id, NoteSnapshot(revision=0, schema_token="", notes={}, structured_notes={}))
        journal.complete_history([StoryHistoryEvent(
            event_id="game-1", action_id="game-1", kind="game_action",
            narrative_brief="The merchant hands over the key.", payload=event.payload,
        )])
        context = journal.prompt_context("responder", 20, 10)
        assert "The merchant hands over the key" in context
        assert "PRIVATE_GAME_SECRET" not in context
        assert "PRIVATE_GAME_SECRET" in journal.prompt_context("recorder", 20, 10)
        assert "PRIVATE_GAME_SECRET" in journal.prompt_context("planner", 20, 10)
    finally:
        journal.close()


def test_history_reuses_canonical_response_and_filters_views(tmp_path: Path) -> None:
    path = tmp_path / "story.sqlite"
    journal = StoryRecordingJournal(path)
    event = RecordingEvent(
        event_id="turn:recording", action_id="turn", kind="completed_response",
        source_revision=3, payload={"narration": "A resolved outcome"},
    )
    history = StoryHistoryEvent(
        event_id=event.event_id, action_id=event.action_id, kind="story_output", payload=event.payload,
    )
    snapshot = NoteSnapshot(revision=4, schema_token="schema", notes={}, structured_notes={})
    try:
        journal.enqueue(event)
        with pytest.raises(ValueError, match="factual recording"):
            journal.complete_history([history])
        assert journal.pending() == [event]
        assert journal.recent_history() == []
        journal.commit(event.event_id, snapshot)
        journal.complete_history([history])
        journal.record_lore_read("responder", "rules.txt", "Lore document: rules.txt\n\nA reusable rule")
        journal.complete_history([history])
        journal.enqueue(event)
        assert journal.pending() == []
        assert journal.latest_snapshot() == snapshot
        assert journal.recorded_revision(event.event_id) == 4
        assert journal.recent_history(kinds=("story_output",)) == [history]
        assert len(journal.recent_history(kinds=("lore_read",))) == 1
        assert journal.recent_history(kinds=()) == []
        with sqlite3.connect(path) as connection:
            rows = connection.execute(
                "SELECT event_json FROM recording_events WHERE event_id = ?", (event.event_id,),
            ).fetchall()
            assert len(rows) == 1
            assert RecordingEvent.model_validate_json(rows[0][0]) == event
            tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
            assert not tables & {"story_completions", "story_lore_reads", "story_context_events"}
    finally:
        journal.close()


def test_stage_namespaced_decisions_atomic_player_commit_and_legacy_migrations(tmp_path: Path) -> None:
    # 1. StoryTurn migrates legacy game_completed saves cleanly.
    legacy_turn = StoryTurn.model_validate({
        "turn_id": "legacy-1",
        "ingress": "game_action",
        "action": "Move",
        "game_completed": True,
    })
    assert legacy_turn.player_game_completed is True
    assert legacy_turn.narratron_game_completed is True

    # Legacy save where Responder already finished (response != None) with game_completed=False
    # must mark player_game_completed=True so recovery never re-runs PlayerGameModule post-response.
    legacy_post_resp = StoryTurn.model_validate({
        "turn_id": "legacy-2",
        "ingress": "communicated_action",
        "action": "Open the door",
        "response": {"narration": "The door opens."},
        "game_completed": False,
    })
    assert legacy_post_resp.player_game_completed is True
    assert legacy_post_resp.narratron_game_completed is False

    # 2. Legacy SQLite game_control_decisions table (without stage column) migrates automatically.
    db_path = tmp_path / "legacy.sqlite"
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            """CREATE TABLE game_control_decisions (
                parent_event_id TEXT PRIMARY KEY,
                decision_json TEXT NOT NULL,
                completed INTEGER NOT NULL DEFAULT 0
            )"""
        )
        conn.execute(
            "INSERT INTO game_control_decisions (parent_event_id, decision_json, completed) VALUES (?, ?, 1)",
            ("old-evt", GameControlDecision(reason="Legacy narratron decision.").model_dump_json()),
        )
    migrated = StoryRecordingJournal(db_path)
    try:
        loaded = migrated.game_control_decision("old-evt", stage="narratron_game")
        assert loaded is not None and loaded.reason == "Legacy narratron decision."
        assert migrated.is_game_control_completed("old-evt", stage="narratron_game") is True
        assert migrated.game_control_decision("old-evt", stage="player_game") is None

        # 3. Both player_game and narratron_game decisions and receipts coexist on the same event_id.
        p_receipt = CommittedGameReceipt(
            event_id="turn-1:recording:player:0",
            parent_event_id="turn-1:recording",
            action_id="turn-1",
            actor="player",
            source_revision=0,
            action=GameAction(name="move", arguments={"dir": "d"}, revision=0),
            receipt={"revision": 1, "state": {"level": 1}, "actions": {"move": {}}},
        )
        migrated.record_player_receipt(p_receipt)
        migrated.save_game_control_decision(
            "turn-1:recording",
            GameControlDecision(narrative_brief="Descended to level 1.", reason="Player moved."),
            stage="player_game",
        )
        # Finalizing player_game MUST NOT block narratron_game receipts on the same parent_event_id!
        n_receipt = CommittedGameReceipt(
            event_id="turn-1:recording:narratron:1",
            parent_event_id="turn-1:recording",
            action_id="turn-1",
            actor="narratron",
            source_revision=0,
            action=GameAction(name="set_exit", arguments={"up_open": False}, revision=1),
            receipt={"revision": 2, "state": {"level": 1, "up_open": False}, "actions": {"set_exit": {}}},
        )
        parent = RecordingEvent(
            event_id="turn-1:recording",
            action_id="turn-1",
            kind="completed_response",
            payload={"narration": "You descend and seal the stair."},
        )
        migrated.enqueue(parent)
        migrated.record_narratron_receipt(n_receipt)
        migrated.save_game_control_decision(
            "turn-1:recording",
            GameControlDecision(reason="Sealed stair."),
            stage="narratron_game",
        )

        # Unrelated later turn CANNOT bypass turn-1:recording:player:0!
        other = RecordingEvent(
            event_id="turn-2:recording",
            action_id="turn-2",
            kind="completed_response",
            payload={"narration": "Unrelated turn."},
        )
        migrated.enqueue(other)
        snap = NoteSnapshot(revision=1, schema_token="", notes={}, structured_notes={})
        with pytest.raises(ValueError, match="oldest pending event"):
            migrated.commit("turn-2:recording", snap)

        # Committing turn-1:recording atomically marks BOTH preceding player receipts and
        # later narratron child receipts recorded in one transaction, even when turn-2 was enqueued in between.
        migrated.commit("turn-1:recording", snap)
        assert migrated.recorded_revision("turn-1:recording") == 1
        assert migrated.recorded_revision("turn-1:recording:player:0") == 1
        assert migrated.recorded_revision("turn-1:recording:narratron:1") == 1
        migrated.complete_game_control("turn-1:recording")
        assert migrated.is_game_control_completed("turn-1:recording") is True

        # Defense-in-depth: a multi-move UI batch [g1, g2] where g1 commits a narratron receipt
        # AFTER g2 is enqueued must commit cleanly without FIFO deadlock.
        migrated.commit("turn-2:recording", snap)
        g1 = RecordingEvent(
            event_id="ui-1:recording",
            action_id="ui-1",
            kind="committed_game_action",
            payload={"actor": "player", "action": {"name": "player_place"}},
        )
        g2 = RecordingEvent(
            event_id="ui-2:recording",
            action_id="ui-2",
            kind="committed_game_action",
            payload={"actor": "player", "action": {"name": "player_place"}},
        )
        migrated.enqueue(g1)
        migrated.enqueue(g2)
        g1_child = CommittedGameReceipt(
            event_id="ui-1:recording:narratron:1",
            parent_event_id="ui-1:recording",
            action_id="ui-1",
            actor="narratron",
            source_revision=0,
            action=GameAction(name="narratron_place", arguments={"item": "green"}, revision=1),
            receipt={"revision": 2, "state": {"ok": True}},
        )
        migrated.record_narratron_receipt(g1_child)
        # g1 commits atomically alongside g1_child (pos 3), bypassing g2 (pos 2) cleanly.
        migrated.commit("ui-1:recording", snap)
        assert migrated.recorded_revision("ui-1:recording") == 1
        assert migrated.recorded_revision("ui-1:recording:narratron:1") == 1
        # Even if a late child receipt were recorded after its parent was already committed,
        # committing that child directly uses the parent's FIFO position rather than deadlocking on g2.
        late_child = CommittedGameReceipt(
            event_id="ui-1:recording:narratron:2",
            parent_event_id="ui-1:recording",
            action_id="ui-1",
            actor="narratron",
            source_revision=0,
            action=GameAction(name="narratron_finalize", arguments={}, revision=2),
            receipt={"revision": 3, "state": {"ok": True}},
        )
        migrated.record_narratron_receipt(late_child)
        migrated.commit("ui-1:recording:narratron:2", snap)
        assert migrated.recorded_revision("ui-1:recording:narratron:2") == 1
        migrated.commit("ui-2:recording", snap)
        assert migrated.recorded_revision("ui-2:recording") == 1

        # 4. Role history views isolate player_game and narratron_game from cross-actor action schemas.
        migrated.complete_history([
            StoryHistoryEvent(
                event_id=p_receipt.event_id,
                action_id="turn-1",
                kind="game_action",
                payload=migrated.receipt_recording_event(p_receipt).payload,
            ),
            StoryHistoryEvent(
                event_id=n_receipt.event_id,
                action_id="turn-1",
                kind="game_action",
                payload=migrated.receipt_recording_event(n_receipt).payload,
            ),
        ])
        player_ctx = migrated.prompt_context("player_game", 20, 10)
        narratron_ctx = migrated.prompt_context("narratron_game", 20, 10)
        assert "set_exit" not in player_ctx
        assert '"actions"' not in player_ctx
        assert "set_exit" in narratron_ctx
        assert '"actions"' not in narratron_ctx
    finally:
        migrated.close()
