"""Unit tests for PlayerGameModule and NarratronGameModule."""

from pathlib import Path
from unittest.mock import Mock

import pytest

from components.canvas_state import CanvasStateManager
from components.lore_library import LoreLibrary
from components.notepad import Notepad, NoteSnapshot
from components.story.story_game_module import (
    GameActorBoundaryError,
    MAX_GAME_DECISION_ATTEMPTS,
    MAX_GAME_READ_LORE_CALLS_PER_RUN,
    MAX_GAME_SEARCH_LORE_CALLS_PER_RUN,
    NarratronGameModule,
    PlayerGameModule,
    SubmitGameAction,
)
from components.story.story_handoffs import GameControlDecision, NarrationRequest
from components.story.story_recorder_module import StoryRecorderModule
from components.story.story_recording_journal import RecordingEvent, StoryRecordingJournal
from components.theater_manager import Theater
from game_engine.game_runtime import GameAction
from game_engine.game_state import GameState
from providers.decision_provider import (
    ChoiceAnswer,
    DecisionProvider,
    DecisionRequest,
    DecisionResult,
    PredicateAnswer,
    ScoreAnswer,
)
from providers.text_response_provider import (
    TextResponseProvider,
    TextResponseRequest,
    TextResponseResult,
)
from testing.game_fixtures import exchange_definition, make_example_canvas, make_game


@pytest.fixture
def pad(tmp_path: Path) -> Notepad:
    theater = Mock(spec=Theater)
    theater.theater_id = "test-theater"
    theater.config.return_value = {"story_planning": {"adventure_mode": True, "enforce_structured": False}}
    theater.directory.return_value = tmp_path
    theater.read_planning_schema.return_value = {
        "Location": {"owner": "recorder", "initial": "Gate"},
        "Inventory": {"owner": "recorder", "initial": "Key"},
        "Ambush": {"owner": "planner", "initial": "Wait"},
    }
    return Notepad(theater, canvas_manager=Mock(spec=CanvasStateManager))


def completed_response(event_id: str = "response-1") -> RecordingEvent:
    return RecordingEvent(
        event_id=event_id,
        action_id=f"action-{event_id}",
        source_revision=0,
        kind="completed_response",
        payload={"narration": "The key breaks in the courtyard."},
    )


def spoken_action(event_id: str = "spoken-1", text: str = "Place the red relic.") -> RecordingEvent:
    return RecordingEvent(
        event_id=event_id,
        action_id=f"action-{event_id}",
        source_revision=0,
        kind="player_action",
        payload={"action": text, "nudge": ""},
    )


def ui_move(event_id: str = "game-1") -> RecordingEvent:
    return RecordingEvent(
        event_id=event_id,
        action_id=f"player-{event_id}",
        kind="committed_game_action",
        source_revision=0,
        payload={
            "actor": "player",
            "action": {"name": "player_place", "arguments": {"item": "red"}, "revision": 0},
            "receipt": {
                "revision": 1,
                "state": {"player_offer": ["red"]},
                "actions": {"narratron_place": {"description": "Should be stripped for player module"}},
            },
        },
    )


def test_retrying_projection_preserves_narratron_narration_handoff(
    pad: Notepad, tmp_path: Path,
) -> None:
    journal = StoryRecordingJournal(tmp_path / "recording.sqlite")
    game_state = Mock(spec=GameState)
    game_state.program = None
    game_state.story_action_commits.return_value = []
    game_state.commit_story_action.return_value = {"revision": 2, "state": {"tile": "B2"}}
    player_event = ui_move("game-1")
    narratron_action = GameAction(name="counter", arguments={"tile": "B2"}, revision=1)
    reconcile = Mock(
        side_effect=[
            RuntimeError("Transient projection failure"),
            {"Location": "Square B2"},
        ]
    )

    def control(
        event: RecordingEvent, snapshot: NoteSnapshot, submit: SubmitGameAction,
    ) -> GameControlDecision:
        receipt = submit(narratron_action)
        assert receipt == {"revision": 2, "state": {"tile": "B2"}}
        return GameControlDecision(
            narration_request=NarrationRequest(
                user_action="The warden blocks the corridor at B2.",
                nudge="Describe the counter-move.",
                brief="The warden blocks B2.",
            )
        )

    control_mock = Mock(side_effect=control)
    narratron_module = NarratronGameModule(
        pad, journal, game_state=game_state, control_game=control_mock,
    )
    recorder = StoryRecorderModule(pad, journal, reconcile)
    try:
        outcome = narratron_module.resolve_narratron_turn(player_event, allow_narration=True)
        assert len(outcome.narratron_receipts) == 1
        assert outcome.narration_request is not None
        assert outcome.narration_triggered is False
        game_state.commit_story_action.assert_called_once_with(
            narratron_action, "game-1:narratron:1", actor="narratron",
        )

        with pytest.raises(RuntimeError, match="Transient projection failure"):
            recorder.record(player_event)
        assert not journal.is_game_control_completed("game-1")

        assert recorder.record(player_event) == 1
        assert pad.snapshot().notes["Location"] == "Square B2"
        assert journal.is_game_control_completed("game-1")
        assert journal.pending() == []
        game_state.commit_story_action.assert_called_once()
        control_mock.assert_called_once()
        assert reconcile.call_count == 2

        repeated = narratron_module.resolve_narratron_turn(player_event, allow_narration=True)
        assert repeated.narration_request == outcome.narration_request
        assert repeated.narratron_receipts == outcome.narratron_receipts
        control_mock.assert_called_once()
    finally:
        journal.close()


def test_interrupted_controller_reuses_committed_receipt_and_rejects_conflicting_action(
    pad: Notepad, tmp_path: Path,
) -> None:
    journal = StoryRecordingJournal(tmp_path / "recording.sqlite")
    game_state = Mock(spec=GameState)
    game_state.program = None
    game_state.story_action_commits.return_value = []
    game_state.commit_story_action.return_value = {"revision": 2, "state": {"tile": "B2"}}
    player_event = ui_move("game-1")
    first_action = GameAction(name="counter", arguments={"tile": "B2"}, revision=1)
    conflicting_action = GameAction(name="counter", arguments={"tile": "C3"}, revision=1)
    attempts = 0

    def control(
        event: RecordingEvent, snapshot: NoteSnapshot, submit: SubmitGameAction,
    ) -> GameControlDecision:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            submit(first_action)
            raise RuntimeError("Controller interrupted after committing game action")
        if attempts == 2:
            submit(conflicting_action)
            return GameControlDecision()
        assert submit(first_action) == {"revision": 2, "state": {"tile": "B2"}}
        return GameControlDecision()

    narratron_module = NarratronGameModule(
        pad, journal, game_state=game_state, control_game=control,
    )
    recorder = StoryRecorderModule(pad, journal, Mock(return_value={}))
    try:
        with pytest.raises(RuntimeError, match="Controller interrupted"):
            narratron_module.resolve_narratron_turn(player_event, allow_narration=True)
        game_state.commit_story_action.assert_called_once_with(
            first_action, "game-1:narratron:1", actor="narratron",
        )

        with pytest.raises(ValueError, match="different committed Narratron action"):
            narratron_module.resolve_narratron_turn(player_event, allow_narration=True)
        game_state.commit_story_action.assert_called_once()

        outcome = narratron_module.resolve_narratron_turn(player_event, allow_narration=True)
        assert len(outcome.narratron_receipts) == 1
        recorder.record(player_event)
        assert journal.pending() == []
        game_state.commit_story_action.assert_called_once()
    finally:
        journal.close()


def test_wrong_event_kinds_and_narratron_receipts_are_rejected(
    pad: Notepad, tmp_path: Path,
) -> None:
    journal = StoryRecordingJournal(tmp_path / "recording.sqlite")
    player_module = PlayerGameModule(pad, journal)
    narratron_module = NarratronGameModule(pad, journal)
    narratron_event = RecordingEvent(
        event_id="game-1:narratron:1",
        action_id="player-1",
        source_event_ids=("game-1",),
        kind="committed_game_action",
        source_revision=0,
        payload={"actor": "narratron", "action": {"name": "counter"}, "receipt": {"revision": 2}},
    )
    try:
        with pytest.raises(ValueError, match="committed_game_action"):
            player_module.evaluate_ui_action(completed_response())
        with pytest.raises(ValueError, match="Narratron game receipts cannot recursively"):
            player_module.evaluate_ui_action(narratron_event)
        with pytest.raises(ValueError, match="player_action"):
            player_module.resolve_spoken_action(completed_response())
        with pytest.raises(ValueError, match="Narratron game receipts cannot recursively"):
            narratron_module.resolve_narratron_turn(narratron_event)
    finally:
        journal.close()


def test_both_game_modules_share_pinned_game_md_and_hide_other_role_docs(
    pad: Notepad, tmp_path: Path,
) -> None:
    theater = Mock(spec=Theater)
    theater.theater_id = "game-test"
    theater.lore_documents.return_value = [
        "GAME.md",
        "RECORDER.md",
        "RESPONDER.md",
        "PLANNER.md",
        "rules/checkers.txt",
    ]
    contents = {
        "GAME.md": "GAME PRIORITY: play Ivory pieces and narrate double jumps.",
        "RECORDER.md": "RECORDER PRIORITY: verify brass key usage against archive rules.",
        "RESPONDER.md": "RESPONDER PRIORITY: narrate sensory details.",
        "PLANNER.md": "PLANNER SECRET: archivist counter-plan.",
        "rules/checkers.txt": "Mandatory jumps apply to both players.",
    }
    theater.read_lore_document.side_effect = contents.__getitem__
    lore_library = LoreLibrary(theater)
    game = make_game(tmp_path / "exchange", exchange_definition())
    journal = StoryRecordingJournal(tmp_path / "recording.sqlite")
    player_module = PlayerGameModule(
        pad, journal, lore_library=lore_library, game_state=game, style="grounded mystery",
    )
    narratron_module = NarratronGameModule(
        pad, journal, lore_library=lore_library, game_state=game, style="grounded mystery",
    )
    try:
        for module in (player_module, narratron_module):
            instruction = module._build_instruction()
            assert "# Role & Mission" in instruction
            assert "grounded mystery" in instruction
            assert "# Pinned Game Instructions (GAME.md)" in instruction
            assert contents["GAME.md"] in instruction
            assert contents["RECORDER.md"] not in instruction
            assert contents["RESPONDER.md"] not in instruction
            assert contents["PLANNER.md"] not in instruction
            assert "private" in module.read_lore("RESPONDER.md")
            assert "private" in module.read_lore("PLANNER.md")
            assert "private" in module.read_lore("RECORDER.md")
            assert contents["GAME.md"] in module.read_lore("GAME.md")

        player_prompt = player_module._build_turn_prompt(
            spoken_action(), pad.snapshot(), phase="spoken_action",
        )
        assert "# Player Game Work (spoken_action)" in player_prompt
        assert "player_place" in player_prompt
        assert "narratron_place" not in player_prompt
        assert "- [recorder] Location: Gate" in player_prompt
        assert "- [planner] Ambush: Wait" in player_prompt

        ui_prompt = player_module._build_turn_prompt(
            ui_move(), pad.snapshot(), phase="ui_action",
        )
        assert "# Player Game Work (ui_action)" in ui_prompt
        assert "narratron_place" not in ui_prompt

        narratron_prompt = narratron_module._build_turn_prompt(
            completed_response(), pad.snapshot(), phase="post_response",
        )
        assert "# Narratron Game Work (post_response)" in narratron_prompt
        assert "narratron_place" in narratron_prompt
        assert "player_place" not in narratron_prompt
    finally:
        journal.close()


def test_game_lore_budgets_and_reset(pad: Notepad, tmp_path: Path) -> None:
    theater = Mock(spec=Theater)
    theater.theater_id = "game-budget"
    theater.lore_documents.return_value = ["rules.txt"]
    theater.read_lore_document.return_value = " Checkers rules."
    lore_library = LoreLibrary(theater)
    journal = StoryRecordingJournal(tmp_path / "recording.sqlite")
    player_module = PlayerGameModule(pad, journal, lore_library=lore_library)
    try:
        for _ in range(MAX_GAME_READ_LORE_CALLS_PER_RUN):
            assert "Checkers rules." in player_module.read_lore("rules.txt")
        assert "Maximum game read_lore limit" in player_module.read_lore("rules.txt")

        for _ in range(MAX_GAME_SEARCH_LORE_CALLS_PER_RUN):
            assert "rules.txt" in player_module.search_lore("Checkers")
        assert "Maximum game search_lore limit" in player_module.search_lore("Checkers")

        player_module.reset_lore_call_counts()
        assert "Checkers rules." in player_module.read_lore("rules.txt")
        assert "rules.txt" in player_module.search_lore("Checkers")
    finally:
        journal.close()


def test_evaluate_ui_action_with_decision_provider_thresholds(
    pad: Notepad, tmp_path: Path,
) -> None:
    journal = StoryRecordingJournal(tmp_path / "recording.sqlite")
    mock_provider = Mock(spec=DecisionProvider)
    mock_provider.decide.side_effect = [
        DecisionResult(
            provider="mock",
            model="fast-decide",
            answers={
                "should_narrate_move": PredicateAnswer(name="should_narrate_move", probability=0.85),
                "drama_level": ScoreAnswer(name="drama_level", score=1.5),
                "narrator_reaction_tone": ChoiceAnswer(name="narrator_reaction_tone", choice="rattled"),
            },
        ),
        DecisionResult(
            provider="mock",
            model="fast-decide",
            answers={
                "should_narrate_move": PredicateAnswer(name="should_narrate_move", probability=0.40),
                "drama_level": ScoreAnswer(name="drama_level", score=2.5),
                "narrator_reaction_tone": ChoiceAnswer(name="narrator_reaction_tone", choice="impressed"),
            },
        ),
        DecisionResult(
            provider="mock",
            model="fast-decide",
            answers={
                "should_narrate_move": PredicateAnswer(name="should_narrate_move", probability=0.20),
                "drama_level": ScoreAnswer(name="drama_level", score=0.8),
                "narrator_reaction_tone": ChoiceAnswer(name="narrator_reaction_tone", choice="unbothered"),
            },
        ),
    ]
    player_module = PlayerGameModule(pad, journal, decision_provider=mock_provider)
    try:
        ev1 = RecordingEvent(
            event_id="game-1", action_id="p-1", kind="committed_game_action",
            payload={"summary": "Double jump captures two kings."},
        )
        out1 = player_module.evaluate_ui_action(ev1)
        assert out1.narration_triggered is True
        assert out1.narration_request is not None
        assert out1.narration_request.brief == "Dramatic game move: drama=1.50, tone=rattled."
        assert journal.game_control_decision("game-1", stage="player_game") is not None
        # Repeated call reuses saved decision without re-invoking DecisionProvider.
        assert player_module.evaluate_ui_action(ev1) == out1
        assert mock_provider.decide.call_count == 1

        ev2 = RecordingEvent(
            event_id="game-2", action_id="p-2", kind="committed_game_action",
            payload={"action": "Queen sacrifice for checkmate sequence"},
        )
        out2 = player_module.evaluate_ui_action(ev2)
        assert out2.narration_triggered is True
        assert out2.narration_request is not None
        assert out2.narration_request.nudge == "React in character with a impressed tone."

        ev3 = RecordingEvent(
            event_id="game-3", action_id="p-3", kind="committed_game_action",
            payload={"name": "Pawn moves e2 to e3"},
        )
        out3 = player_module.evaluate_ui_action(ev3)
        assert out3.narration_triggered is False
        assert out3.narration_request is None
    finally:
        journal.close()


@pytest.mark.parametrize("probability,expected", [(0.80, True), (0.20, False)])
def test_player_and_narratron_decision_gates_use_actor_scoped_snapshots(
    pad: Notepad, tmp_path: Path, probability: float, expected: bool,
) -> None:
    theater = Mock(spec=Theater)
    theater.theater_id = "game-decision-test"
    theater.lore_documents.return_value = ["GAME.md"]
    theater.read_lore_document.return_value = "Rules for player and narratron actions."
    lore_library = LoreLibrary(theater)
    game = make_game(tmp_path / "exchange", exchange_definition())
    mock_provider = Mock(spec=DecisionProvider)
    mock_provider.decide.side_effect = [
        DecisionResult(
            provider="mock",
            model="fast-decide",
            answers={
                "should_take_player_game_action": PredicateAnswer(
                    name="should_take_player_game_action", probability=probability
                ),
            },
        ),
        DecisionResult(
            provider="mock",
            model="fast-decide",
            answers={
                "should_take_narratron_game_action": PredicateAnswer(
                    name="should_take_narratron_game_action", probability=probability
                ),
            },
        ),
    ]
    journal = StoryRecordingJournal(tmp_path / "recording.sqlite")
    player_module = PlayerGameModule(
        pad, journal, lore_library=lore_library, game_state=game, decision_provider=mock_provider,
    )
    narratron_module = NarratronGameModule(
        pad, journal, lore_library=lore_library, game_state=game, decision_provider=mock_provider,
    )
    try:
        assert player_module.should_apply_player_action(spoken_action()) is expected
        p_req: DecisionRequest = mock_provider.decide.call_args_list[0][0][0]
        assert p_req.questions[0].name == "should_take_player_game_action"
        assert "player_place" in p_req.input_text
        assert "narratron_place" not in p_req.input_text

        assert narratron_module.should_apply_narratron_action(completed_response()) is expected
        n_req: DecisionRequest = mock_provider.decide.call_args_list[1][0][0]
        assert n_req.questions[0].name == "should_take_narratron_game_action"
        assert "narratron_place" in n_req.input_text
        assert "player_place" not in n_req.input_text
    finally:
        journal.close()


def test_actor_isolation_fails_loudly_without_retry_on_cross_actor_actions(
    pad: Notepad, tmp_path: Path,
) -> None:
    game = make_game(tmp_path / "exchange", exchange_definition())
    journal = StoryRecordingJournal(tmp_path / "recording.sqlite")

    player_provider = Mock(spec=TextResponseProvider)
    player_provider.generate.return_value = TextResponseResult(
        text=GameControlDecision(
            game_actions=(GameAction(name="narratron_place", arguments={"item": "green"}, revision=0),),
            narrative_brief="Attempted cross-actor action.",
            reason="Should fail immediately.",
        ).model_dump_json(),
        provider="mock",
        model="fast-game",
    )
    player_module = PlayerGameModule(
        pad, journal, game_state=game, text_response_provider=player_provider,
    )

    narratron_provider = Mock(spec=TextResponseProvider)
    narratron_provider.generate.return_value = TextResponseResult(
        text=GameControlDecision(
            game_actions=(GameAction(name="player_place", arguments={"item": "red"}, revision=0),),
            reason="Should fail immediately.",
        ).model_dump_json(),
        provider="mock",
        model="fast-game",
    )
    narratron_module = NarratronGameModule(
        pad, journal, game_state=game, text_response_provider=narratron_provider,
    )

    try:
        with pytest.raises(GameActorBoundaryError, match="cannot take that game action"):
            player_module.resolve_spoken_action(spoken_action("spoken-cross"))
        # Cross-actor violation must fail loudly on attempt 1 (zero retries, zero mutations).
        assert player_provider.generate.call_count == 1
        assert game.revision == 0

        with pytest.raises(GameActorBoundaryError, match="cannot take that game action"):
            narratron_module.resolve_narratron_turn(completed_response("resp-cross"))
        assert narratron_provider.generate.call_count == 1
        assert game.revision == 0
    finally:
        journal.close()


def test_collect_relevant_lore_ranks_with_tfidf_and_includes_okf_frontmatter(
    pad: Notepad, tmp_path: Path,
) -> None:
    theater = Mock(spec=Theater)
    theater.theater_id = "game-okf-lore"
    target_doc = "rules/zzz_checkers_endgame.md"
    theater.lore_documents.return_value = [
        "GAME.md",
        *(f"filler/{index:03}.md" for index in range(254)),
        target_doc,
    ]
    contents = {
        "GAME.md": "Game guide.",
        target_doc: (
            "---\n"
            "type: Rules\n"
            "title: Checkers Endgame\n"
            "description: Rules for kinging and obsidian crown concessions.\n"
            "tags:\n"
            "  - checkers\n"
            "  - concession\n"
            "---\n"
            "Conceding yields the match immediately."
        ),
    }
    theater.read_lore_document.side_effect = lambda doc: contents.get(doc, "Routine filler note.")
    lore_library = LoreLibrary(theater)
    decision_provider = Mock(spec=DecisionProvider)
    decision_provider.decide.return_value = DecisionResult(
        provider="mock",
        model="fast-decide",
        answers={
            "primary_lore_document": ChoiceAnswer(
                name="primary_lore_document", choice=target_doc
            ),
            "secondary_lore_document": ChoiceAnswer(
                name="secondary_lore_document", choice="none"
            ),
        },
    )
    journal = StoryRecordingJournal(tmp_path / "recording.sqlite")
    narratron_module = NarratronGameModule(
        pad,
        journal,
        lore_library=lore_library,
        game_state=Mock(spec=GameState),
        text_response_provider=Mock(spec=TextResponseProvider),
        decision_provider=decision_provider,
    )
    try:
        event = RecordingEvent(
            event_id="game-okf-1",
            action_id="player-1",
            kind="committed_game_action",
            source_revision=0,
            payload={"action": {"name": "narratron_concede"}, "note": "conceding immediately"},
        )
        lore = narratron_module.collect_relevant_lore(event)
        req: DecisionRequest = decision_provider.decide.call_args[0][0]
        assert req.questions[0].to_wire_dict()["choices"][1] == {"value": target_doc}
        assert "TF-IDF Lore Matches for Committed Event:" in req.input_text
        assert "Metadata: [Rules] Checkers Endgame — Rules for kinging and obsidian crown concessions." in req.input_text
        assert "Lore Document Catalog (OKF Frontmatter):" in req.input_text
        assert f"## Lore Document: {target_doc}" in lore
        assert "Conceding yields the match immediately." in lore
    finally:
        journal.close()


def test_rejected_same_actor_actions_retry_and_persistently_rejected_escalates(
    pad: Notepad, tmp_path: Path,
) -> None:
    game = make_game(tmp_path / "exchange", exchange_definition())
    journal = StoryRecordingJournal(tmp_path / "recording.sqlite")
    illegal = GameAction(name="narratron_place", arguments={"item": "missing"}, revision=0)
    legal = GameAction(name="narratron_place", arguments={"item": "green"}, revision=0)

    text_provider = Mock(spec=TextResponseProvider)
    text_provider.generate.side_effect = [
        TextResponseResult(
            text=GameControlDecision(game_actions=(illegal,), reason="Try missing.").model_dump_json(),
            provider="mock",
            model="fast-game",
        ),
        TextResponseResult(
            text=GameControlDecision(game_actions=(legal,), reason="Place green.").model_dump_json(),
            provider="mock",
            model="fast-game",
        ),
    ]
    narratron_module = NarratronGameModule(
        pad, journal, game_state=game, text_response_provider=text_provider,
    )
    try:
        ev1 = completed_response("resp-retry-1")
        outcome = narratron_module.resolve_narratron_turn(ev1)
        assert text_provider.generate.call_count == 2
        retry_prompt: str = text_provider.generate.call_args_list[1][0][0].prompt
        assert "# Rejected Narratron game actions" in retry_prompt
        assert [r.action for r in outcome.narratron_receipts] == [legal]
        assert game.revision == 1

        # Persistently rejected action escalates without saving decision.
        always_bad = Mock(spec=TextResponseProvider)
        bad_action = GameAction(name="narratron_place", arguments={"item": "missing"}, revision=1)
        always_bad.generate.side_effect = [
            TextResponseResult(
                text=GameControlDecision(game_actions=(bad_action,), reason="Bad.").model_dump_json(),
                provider="mock",
                model="fast-game",
            )
            for _ in range(MAX_GAME_DECISION_ATTEMPTS)
        ]
        failing_module = NarratronGameModule(
            pad, journal, game_state=game, text_response_provider=always_bad,
        )
        ev2 = completed_response("resp-retry-2")
        with pytest.raises(ValueError, match="rejected"):
            failing_module.resolve_narratron_turn(ev2)
        assert always_bad.generate.call_count == MAX_GAME_DECISION_ATTEMPTS
        assert journal.game_control_decision(ev2.event_id, stage="narratron_game") is None
        assert journal.narratron_receipts(ev2.event_id) == []
    finally:
        journal.close()


def test_example_adventure_narratron_module_uses_concrete_action_schemas_and_retries_missing_args(
    pad: Notepad, tmp_path: Path,
) -> None:
    canvas = make_example_canvas(tmp_path / "theater")
    game = canvas.game
    assert game is not None
    game.act(
        GameAction(
            name="move",
            arguments={"source": 40, "target": 33},
            revision=0,
            canvas_revision=canvas.canvas_observation().revision,
        ),
        actor="player",
    )
    assert game.revision == 1

    bad_move = GameAction(name="narratron_move", arguments={}, revision=1)
    good_move = GameAction(name="narratron_move", arguments={"source": 17, "target": 26}, revision=1)
    text_provider = Mock(spec=TextResponseProvider)
    text_provider.generate.side_effect = [
        TextResponseResult(
            text=GameControlDecision(game_actions=(bad_move,), reason="Missing args.").model_dump_json(),
            provider="mock",
            model="fast-game",
        ),
        TextResponseResult(
            text=GameControlDecision(game_actions=(good_move,), reason="Ivory b6 to c5.").model_dump_json(),
            provider="mock",
            model="fast-game",
        ),
    ]
    journal = StoryRecordingJournal(tmp_path / "recording.sqlite")
    narratron_module = NarratronGameModule(
        pad, journal, game_state=game, text_response_provider=text_provider,
    )
    try:
        player_event = RecordingEvent(
            event_id="player:checkers:1:recording",
            action_id="player:checkers:1",
            kind="committed_game_action",
            source_revision=0,
            payload={
                "action": {"name": "move", "arguments": {"source": 40, "target": 33}, "revision": 0},
                "receipt": game.story_snapshot("narratron") or {},
            },
        )
        outcome = narratron_module.resolve_narratron_turn(player_event, allow_narration=True)
        assert text_provider.generate.call_count == 2
        first_req: TextResponseRequest = text_provider.generate.call_args_list[0][0][0]
        assert first_req.response_schema is None
        assert first_req.response_json_schema is not None
        game_actions_schema = first_req.response_json_schema["properties"]["game_actions"]
        variants = game_actions_schema["items"]["anyOf"]
        move_variant = next(variant for variant in variants if variant["properties"]["name"]["enum"] == ["narratron_move"])
        assert move_variant["properties"]["arguments"]["required"] == ["source", "target"]
        assert "source" in move_variant["properties"]["arguments"]["properties"]
        assert "target" in move_variant["properties"]["arguments"]["properties"]

        retry_req: TextResponseRequest = text_provider.generate.call_args_list[1][0][0]
        assert "'source' is a required property" in retry_req.prompt
        assert [receipt.action.arguments for receipt in outcome.narratron_receipts] == [{"source": 17, "target": 26}]
        assert game.revision == 2
    finally:
        journal.close()


def test_empty_narratron_actions_constrains_game_actions_and_short_circuits_gate(
    pad: Notepad, tmp_path: Path,
) -> None:
    canvas = make_example_canvas(tmp_path / "theater")
    game = canvas.game
    assert game is not None
    # Revision 0 is Red's turn, so no Narratron actions are available.
    decision_provider = Mock(spec=DecisionProvider)
    text_provider = Mock(spec=TextResponseProvider)
    text_provider.generate.return_value = TextResponseResult(
        text=GameControlDecision(reason="Red's turn.").model_dump_json(),
        provider="mock",
        model="fast-game",
    )
    journal = StoryRecordingJournal(tmp_path / "recording.sqlite")
    narratron_module = NarratronGameModule(
        pad, journal, game_state=game, text_response_provider=text_provider,
        decision_provider=decision_provider,
    )
    try:
        player_event = RecordingEvent(
            event_id="player:checkers:0:recording",
            action_id="player:checkers:0",
            kind="committed_game_action",
            source_revision=0,
            payload={"action": {"name": "reset", "arguments": {}, "revision": 0}, "receipt": {}},
        )
        # Gate short-circuits False without calling DecisionProvider when narratron actions == {}.
        assert narratron_module.should_apply_narratron_action(player_event) is False
        decision_provider.decide.assert_not_called()

        narratron_module.resolve_narratron_turn(player_event, allow_narration=True)
        req: TextResponseRequest = text_provider.generate.call_args[0][0]
        assert req.response_schema is None
        assert req.response_json_schema is not None
        assert req.response_json_schema["properties"]["game_actions"]["maxItems"] == 0
    finally:
        journal.close()


def test_chained_cross_actor_action_rejects_without_partial_commit(
    pad: Notepad, tmp_path: Path,
) -> None:
    game = make_game(tmp_path / "exchange-partial", exchange_definition())
    journal = StoryRecordingJournal(tmp_path / "recording.sqlite")
    player_provider = Mock(spec=TextResponseProvider)
    player_provider.generate.return_value = TextResponseResult(
        text=GameControlDecision(
            game_actions=(
                GameAction(name="player_place", arguments={"item": "red"}, revision=0),
                GameAction(name="narratron_place", arguments={"item": "green"}, revision=1),
            ),
            narrative_brief="Attempted chained cross-actor batch.",
            reason="Should fail atomically before committing anything.",
        ).model_dump_json(),
        provider="mock",
        model="fast-game",
    )
    player_module = PlayerGameModule(
        pad, journal, game_state=game, text_response_provider=player_provider,
    )
    try:
        with pytest.raises(GameActorBoundaryError):
            player_module.resolve_spoken_action(spoken_action())
        assert player_provider.generate.call_count == 1
        assert game.revision == 0
        assert game.state["player_offer"] == []
        assert journal.player_receipts("turn-1:recording") == []
    finally:
        journal.close()


def test_empty_narration_brief_retries_before_committing_and_post_response_schema_omits_narration(
    pad: Notepad, tmp_path: Path,
) -> None:
    game = make_game(tmp_path / "exchange-brief", exchange_definition())
    journal = StoryRecordingJournal(tmp_path / "recording.sqlite")
    game.act(GameAction(name="player_place", arguments={"item": "red"}, revision=0))
    text_provider = Mock(spec=TextResponseProvider)
    text_provider.generate.side_effect = [
        # Attempt 1: valid action + narration_request with empty brief -> rejected BEFORE commit!
        TextResponseResult(
            text=GameControlDecision(
                game_actions=(GameAction(name="narratron_place", arguments={"item": "green"}, revision=1),),
                narration_request=NarrationRequest(user_action="Keeper answers.", brief=""),
                reason="Missing brief.",
            ).model_dump_json(),
            provider="mock",
            model="fast-game",
        ),
        # Attempt 2: supplies non-empty brief and commits cleanly at revision 1.
        TextResponseResult(
            text=GameControlDecision(
                game_actions=(GameAction(name="narratron_place", arguments={"item": "green"}, revision=1),),
                narration_request=NarrationRequest(
                    user_action="Keeper answers.",
                    brief="The Keeper lays down the emerald stone.",
                ),
                reason="Valid brief supplied.",
            ).model_dump_json(),
            provider="mock",
            model="fast-game",
        ),
        # Post-response call to verify schema omits narration_request.
        TextResponseResult(
            text=GameControlDecision(reason="No post-response action.").model_dump_json(),
            provider="mock",
            model="fast-game",
        ),
    ]
    narratron_module = NarratronGameModule(
        pad, journal, game_state=game, text_response_provider=text_provider,
    )
    try:
        ui_ev = RecordingEvent(
            event_id="ui-brief:recording",
            action_id="ui-brief",
            kind="committed_game_action",
            source_revision=0,
            payload={"actor": "player", "action": {"name": "player_place", "arguments": {"item": "red"}, "revision": 0}},
        )
        outcome = narratron_module.resolve_narratron_turn(ui_ev, allow_narration=True)
        assert text_provider.generate.call_count == 2
        assert game.revision == 2
        assert len(outcome.narratron_receipts) == 1
        assert outcome.narration_request is not None
        assert outcome.narration_request.brief == "The Keeper lays down the emerald stone."

        ui_req: TextResponseRequest = text_provider.generate.call_args_list[0][0][0]
        assert ui_req.cache_key == "narratron_game:test-theater"
        assert ui_req.response_json_schema is not None
        ui_props = ui_req.response_json_schema["properties"]
        assert "narration_request" in ui_props
        narration_variant = ui_props["narration_request"]["anyOf"][0]
        assert narration_variant["properties"]["brief"]["minLength"] == 1
        assert "brief" in narration_variant["required"]

        narratron_module.resolve_narratron_turn(completed_response(), allow_narration=False)
        post_req: TextResponseRequest = text_provider.generate.call_args_list[2][0][0]
        assert post_req.cache_key == "narratron_game:test-theater"
        assert post_req.response_json_schema is not None
        assert "narration_request" not in post_req.response_json_schema["properties"]
    finally:
        journal.close()


def test_player_game_module_sets_role_cache_key_and_history_prefix(
    pad: Notepad, tmp_path: Path,
) -> None:
    game = make_game(tmp_path / "exchange-cache", exchange_definition())
    journal = StoryRecordingJournal(tmp_path / "recording.sqlite")
    player_provider = Mock(spec=TextResponseProvider)
    player_provider.generate.return_value = TextResponseResult(
        text=GameControlDecision(
            game_actions=(GameAction(name="player_place", arguments={"item": "red"}, revision=0),),
            narrative_brief="Placed the red stone.",
            reason="Spoken placement.",
        ).model_dump_json(),
        provider="mock",
        model="fast-game",
    )
    player_module = PlayerGameModule(
        pad, journal, game_state=game, text_response_provider=player_provider,
    )
    try:
        player_module.resolve_spoken_action(spoken_action())
        req: TextResponseRequest = player_provider.generate.call_args[0][0]
        assert req.cache_key == "player_game:test-theater"
        assert req.cache_prefix is not None
        assert req.prompt.startswith(req.cache_prefix)
    finally:
        journal.close()
