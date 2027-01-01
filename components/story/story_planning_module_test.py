"""Unit tests for the single-pass StoryPlanningModule and PlannerBatch."""

import json
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from components.lore_library import LoreLibrary, LoreMatch
from components.notepad import Notepad, StaleNoteSnapshot
from components.reference_manager import ReferenceManager
from components.story.background_planning import BackgroundPlanning
from components.story.planner_batch import PlannerBatch, PlannerDecision
from components.story.recorder_batch import FieldPatch, NotePatch
from components.story.story_handoffs import CanonicalReferenceUpdate
from components.story.story_planning_module import (
    MAX_DEEP_READ_LORE_CALLS_PER_RUN,
    MAX_PLANNER_ATTEMPTS,
    PlannerProviders,
    StoryPlanningModule,
    build_planner_instructions,
)
from components.story.story_recording_journal import StoryRecordingJournal
from components.theater_manager import Theater
from providers.decision_provider import DecisionProvider, DecisionRequest, DecisionResult, PredicateAnswer
from providers.text_response_provider import TextResponseProvider, TextResponseRequest, TextResponseResult


def _make_theater(tmp_path: Path, config: dict[str, object] | None = None) -> MagicMock:
    theater = MagicMock(spec=Theater)
    theater.theater_id = "test_theater"
    theater.config.return_value = config or {
        "story_planning": {
            "adventure_mode": True,
            "enforce_structured": True,
            "planner_model": "test-planner-model",
            "style": "Taut gothic mystery.",
        }
    }
    theater.output_dir.return_value = tmp_path
    theater.read_planning_schema.return_value = {
        "Nemesis Plan": {
            "owner": "planner",
            "description": "Long-horizon threat tracking.",
            "fields": {
                "state": {"description": "Current stage", "initial": "Dormant"},
                "concept": {"description": "Threat idea", "initial": "Unformed"},
            },
            "required": ["state"],
        },
        "Player Inventory": {
            "owner": "recorder",
            "description": "Carried items.",
            "fields": {"items": {"description": "Item list", "initial": "Lantern"}},
        },
        "Arc Notes": {
            "owner": "planner",
            "description": "Single-value arc guidance.",
        },
    }
    return theater


def _make_notepad(theater: MagicMock) -> Notepad:
    canvas = MagicMock()
    canvas.session_state = {}
    return Notepad(theater, canvas_manager=canvas)


def _make_lore_library() -> MagicMock:
    lore = MagicMock(spec=LoreLibrary)
    lore.get_lore_context.return_value = "PLANNER_GUIDE: Track omens.\n- lore/factions.md"
    lore._visible_documents.return_value = ["lore/factions.md", "lore/history.md", "PLANNER.md"]
    lore.match_lore.return_value = [
        LoreMatch(document="lore/factions.md", score=0.9, hit_rate=1.0, snippet="Cult motives"),
    ]
    lore.read_lore.side_effect = lambda doc, role="planner": f"CONTENT({role}:{doc})"
    return lore


def _make_reference_manager() -> MagicMock:
    refs = MagicMock(spec=ReferenceManager)
    refs.available_scene_images.return_value = ["vault_door"]
    refs.get_reference_description.return_value = "A heavy iron vault door."
    refs.find_image_names.return_value = [{"alias": "vault_door", "name": "vault_door.png"}]
    character_context = MagicMock()
    character_context.player = None
    character_context.characters = []
    lookup = MagicMock()
    lookup.for_model_context.return_value = character_context
    lookup.model_dump.return_value = {"characters": []}
    refs.lookup_character.return_value = lookup
    return refs


def _make_decision_provider(selected: str = "") -> MagicMock:
    provider = MagicMock(spec=DecisionProvider)

    def _decide(request: DecisionRequest) -> DecisionResult:
        answers = {
            q.name: PredicateAnswer(
                name=q.name,
                probability=0.9 if selected and selected in q.instructions else 0.0,
            )
            for q in request.questions
        }
        return DecisionResult(answers=answers, provider="test", model="test")

    provider.decide.side_effect = _decide
    return provider


def _make_module(
    tmp_path: Path,
    *,
    text_provider: TextResponseProvider,
    decision_provider: DecisionProvider | None = None,
    config: dict[str, object] | None = None,
    journal: StoryRecordingJournal | None = None,
) -> tuple[StoryPlanningModule, Notepad]:
    theater = _make_theater(tmp_path, config=config)
    notepad = _make_notepad(theater)
    notepad.publish_role_updates(
        "planner",
        {
            "Nemesis Plan": json.dumps({"state": "Dormant", "concept": "Unformed"}),
            "Arc Notes": "Act 1",
        },
        source=notepad.snapshot(),
    )
    notepad.publish_role_updates(
        "recorder",
        {"Player Inventory": json.dumps({"items": "Lantern"})},
        source=notepad.snapshot(),
    )
    module = StoryPlanningModule(
        theater=theater,
        notepad=notepad,
        lore_library=_make_lore_library(),
        reference_manager=_make_reference_manager(),
        providers=PlannerProviders(
            text=text_provider,
            decisions=decision_provider or _make_decision_provider("lore lore/factions.md"),
        ),
        recording_journal=journal,
    )
    return module, notepad


def test_planner_batch_merges_fields_and_preserves_optional_scratchpad(tmp_path: Path) -> None:
    notepad = _make_notepad(_make_theater(tmp_path))
    notepad.publish_role_updates(
        "planner",
        {"Nemesis Plan": json.dumps({"state": "Dormant", "concept": "Mimic"})},
        source=notepad.snapshot(),
    )
    snapshot = notepad.snapshot()
    batch = PlannerBatch(notepad, snapshot, scratchpad_character_limit=100)

    decision = PlannerDecision(
        updates=[
            NotePatch(topic="Nemesis Plan", fields=[FieldPatch(name="state", value="Active")]),
            NotePatch(topic="Arc Notes", text="Act 2 escalation"),
        ],
        scratchpad=None,
    )
    updates = batch.validate(decision)
    assert json.loads(updates["Nemesis Plan"]) == {"state": "Active", "concept": "Mimic"}
    assert updates["Arc Notes"] == "Act 2 escalation"
    assert batch.scratchpad_accepted is False
    assert batch.scratchpad is None


def test_planner_batch_rejects_recorder_topic_and_oversized_scratchpad(tmp_path: Path) -> None:
    notepad = _make_notepad(_make_theater(tmp_path))
    snapshot = notepad.snapshot()
    batch = PlannerBatch(notepad, snapshot, scratchpad_character_limit=10)

    bad = PlannerDecision(
        updates=[NotePatch(topic="Player Inventory", fields=[FieldPatch(name="items", value="Sword")])],
        scratchpad="x" * 20,
    )
    with pytest.raises(ValueError) as exc_info:
        batch.validate(bad)
    payload = json.loads(str(exc_info.value))
    assert "Player Inventory" in payload
    assert "__scratchpad__" in payload

    # Repair drops the unauthorized recorder topic and supplies a short scratchpad.
    good = PlannerDecision(updates=[], scratchpad="short plan")
    assert batch.validate(good) == {}
    assert batch.scratchpad_accepted is True
    assert batch.scratchpad == "short plan"


def test_planner_instruction_contains_only_planner_schemas() -> None:
    instruction = build_planner_instructions(
        style="Gothic.",
        sticky_schema_json='{"Nemesis Plan":{"owner":"planner"}}',
        lore_context="PLANNER_GUIDE",
        has_game=True,
        allow_freeform=False,
    )
    assert "Nemesis Plan" in instruction
    assert "PLANNER_GUIDE" in instruction
    assert "Current Game State" in instruction
    assert "check_schema" not in instruction


def test_plan_story_updates_single_pass_prompt_order_and_scratchpad(tmp_path: Path) -> None:
    captured: list[TextResponseRequest] = []
    text_provider = MagicMock(spec=TextResponseProvider)

    def _generate(request: TextResponseRequest) -> TextResponseResult:
        captured.append(request)
        return TextResponseResult(
            text="",
            provider="test",
            parsed=PlannerDecision(
                updates=[NotePatch(topic="Nemesis Plan", fields=[FieldPatch(name="state", value="Stirring")])],
                scratchpad="Keep watching the iron bell.",
            ),
            model="test-planner-model",
            usage={"prompt_token_count": 1000, "candidates_token_count": 80},
        )

    text_provider.generate.side_effect = _generate
    decisions = _make_decision_provider("lore lore/factions.md")
    module, notepad = _make_module(tmp_path, text_provider=text_provider, decision_provider=decisions)
    snapshot = notepad.snapshot()

    updates = module.plan_story_updates(
        {"story_updates": [{"kind": "user_action", "user_action": "Strike the bell"}], "game_state": None},
        snapshot,
        scratchpad="Previous plan notes.",
    )

    assert len(captured) == 1
    assert decisions.decide.call_count == 1
    req = captured[0]
    assert req.model == "test-planner-model"
    assert req.response_schema is PlannerDecision
    assert "Nemesis Plan" in (req.system_instruction or "")
    assert "Player Inventory" not in (req.system_instruction or "")

    # Verify cache-friendly ordering: selected background < sticky notes < scratchpad < incoming updates.
    idx_bg = req.prompt.index("# Selected background")
    idx_notes = req.prompt.index("# Current Sticky Notes")
    idx_pad = req.prompt.index("# Private Planning Scratchpad")
    idx_updates = req.prompt.index("# Incoming Story Updates")
    assert idx_bg < idx_notes < idx_pad < idx_updates
    assert "Previous plan notes." in req.prompt
    assert "CONTENT(planner:lore/factions.md)" in req.prompt

    assert json.loads(updates["Nemesis Plan"]) == {"state": "Stirring", "concept": "Unformed"}
    assert module.staged_scratchpad == "Keep watching the iron bell."


def test_plan_story_updates_retains_accepted_topics_and_reuses_selection_on_repair(tmp_path: Path) -> None:
    text_provider = MagicMock(spec=TextResponseProvider)
    responses = [
        TextResponseResult(
            text="",
            provider="test",
            parsed=PlannerDecision(
                updates=[
                    NotePatch(topic="Arc Notes", text="Act 1 -> omen heard"),
                    NotePatch(topic="Player Inventory", fields=[FieldPatch(name="items", value="Hack")]),
                ],
                scratchpad="Draft scratchpad",
            ),
            model="test-planner-model",
            usage={},
        ),
        TextResponseResult(
            text="",
            provider="test",
            parsed=PlannerDecision(updates=[], scratchpad=None),
            model="test-planner-model",
            usage={},
        ),
    ]
    text_provider.generate.side_effect = responses
    decisions = _make_decision_provider("lore lore/factions.md")
    module, notepad = _make_module(tmp_path, text_provider=text_provider, decision_provider=decisions)

    updates = module.plan_story_updates(
        {"story_updates": [{"kind": "user_action", "user_action": "Listen"}]},
        notepad.snapshot(),
        scratchpad="Existing plan",
    )

    assert text_provider.generate.call_count == 2
    assert decisions.decide.call_count == 1
    assert updates == {"Arc Notes": "Act 1 -> omen heard"}
    assert module.staged_scratchpad == "Draft scratchpad"
    repair_prompt = text_provider.generate.call_args_list[1].args[0].prompt
    assert "# Repair the rejected output" in repair_prompt
    assert "Arc Notes" in repair_prompt


def test_plan_story_updates_exhausts_attempts_on_persistent_error(tmp_path: Path) -> None:
    text_provider = MagicMock(spec=TextResponseProvider)
    text_provider.generate.return_value = TextResponseResult(
        text="",
        provider="test",
        parsed=PlannerDecision(
            updates=[NotePatch(topic="Nemesis Plan", fields=[FieldPatch(name="bogus_field", value="x")])],
        ),
        model="test-planner-model",
        usage={},
    )
    module, notepad = _make_module(tmp_path, text_provider=text_provider)

    with pytest.raises(ValueError):
        module.plan_story_updates({"story_updates": [{"kind": "user_action", "user_action": "Wait"}]}, notepad.snapshot())
    assert text_provider.generate.call_count == MAX_PLANNER_ATTEMPTS


def test_zero_token_budget_skips_planning(tmp_path: Path) -> None:
    text_provider = MagicMock(spec=TextResponseProvider)
    decisions = _make_decision_provider()
    config = {"story_planning": {"adventure_mode": True, "token_budget_per_event": 0}}
    module, notepad = _make_module(
        tmp_path, text_provider=text_provider, decision_provider=decisions, config=config,
    )

    assert module.plan_story_updates({"story_updates": []}, notepad.snapshot()) == {}
    text_provider.generate.assert_not_called()
    decisions.decide.assert_not_called()


def test_deep_read_lore_enforces_per_run_limit(tmp_path: Path) -> None:
    module, _ = _make_module(tmp_path, text_provider=MagicMock(spec=TextResponseProvider))
    for _ in range(MAX_DEEP_READ_LORE_CALLS_PER_RUN):
        assert module.deep_read_lore("lore/factions.md") == "CONTENT(planner:lore/factions.md)"
    with pytest.raises(ValueError, match="limit"):
        module.deep_read_lore("lore/factions.md")


def test_planner_depth_rejects_non_positive_values(tmp_path: Path) -> None:
    config = {"story_planning": {"adventure_mode": True, "deep_planning": {"depth": 0}}}
    with pytest.raises(ValueError, match="depth must be at least 1"):
        _make_module(tmp_path, text_provider=MagicMock(spec=TextResponseProvider), config=config)


def test_planner_depth_runs_multiple_internal_turns_and_stops_when_done(tmp_path: Path) -> None:
    captured: list[TextResponseRequest] = []
    text_provider = MagicMock(spec=TextResponseProvider)
    responses = [
        TextResponseResult(
            text="",
            provider="test",
            parsed=PlannerDecision(
                updates=[NotePatch(topic="Nemesis Plan", fields=[FieldPatch(name="state", value="Stirring")])],
                scratchpad="Draft 1",
                done=False,
            ),
            model="test-planner-model",
            usage={},
        ),
        TextResponseResult(
            text="",
            provider="test",
            parsed=PlannerDecision(
                updates=[NotePatch(topic="Arc Notes", text="Act 2 omen")],
                scratchpad="Draft 2",
                done=True,
            ),
            model="test-planner-model",
            usage={},
        ),
    ]

    def _generate(request: TextResponseRequest) -> TextResponseResult:
        captured.append(request)
        return responses[len(captured) - 1]

    text_provider.generate.side_effect = _generate
    config = {
        "story_planning": {
            "adventure_mode": True,
            "enforce_structured": True,
            "planner_model": "test-planner-model",
            "deep_planning": {"depth": 3},
        }
    }
    module, notepad = _make_module(tmp_path, text_provider=text_provider, config=config)
    updates = module.plan_story_updates(
        {"story_updates": [{"kind": "recorded_outcome", "action": "Listen"}]},
        notepad.snapshot(),
        scratchpad="Initial",
    )

    assert len(captured) == 2
    assert "done" in (captured[0].system_instruction or "")
    assert "Internal Planning Turn 2/3" in captured[1].prompt
    assert "Draft 1" in captured[1].prompt
    assert json.loads(updates["Nemesis Plan"]) == {"state": "Stirring", "concept": "Unformed"}
    assert updates["Arc Notes"] == "Act 2 omen"
    assert module.staged_scratchpad == "Draft 2"


def test_planner_depth_interrupts_when_newer_recorder_update_arrives(tmp_path: Path) -> None:
    text_provider = MagicMock(spec=TextResponseProvider)
    text_provider.generate.return_value = TextResponseResult(
        text="",
        provider="test",
        parsed=PlannerDecision(
            updates=[NotePatch(topic="Arc Notes", text="Stale draft")],
            scratchpad="Stale pad",
            done=False,
        ),
        model="test-planner-model",
        usage={},
    )
    config = {
        "story_planning": {
            "adventure_mode": True,
            "enforce_structured": True,
            "planner_model": "test-planner-model",
            "deep_planning": {"depth": 3},
        }
    }
    module, notepad = _make_module(tmp_path, text_provider=text_provider, config=config)
    checks = iter([False, True])
    with pytest.raises(StaleNoteSnapshot):
        module.plan_story_updates(
            {"story_updates": [{"kind": "recorded_outcome", "action": "Listen"}]},
            notepad.snapshot(),
            should_interrupt=lambda: next(checks),
        )
    assert text_provider.generate.call_count == 1
    assert module.staged_scratchpad is None


def test_planner_depth_fetches_requested_lore_for_next_turn(tmp_path: Path) -> None:
    captured: list[TextResponseRequest] = []
    text_provider = MagicMock(spec=TextResponseProvider)
    responses = [
        TextResponseResult(
            text="",
            provider="test",
            parsed=PlannerDecision(
                read_lore=["lore/history.md"],
                search_lore=["inquisitor journal"],
                done=True,
            ),
            model="test-planner-model",
            usage={},
        ),
        TextResponseResult(
            text="",
            provider="test",
            parsed=PlannerDecision(
                updates=[NotePatch(topic="Arc Notes", text="Grounded in history.md")],
                done=True,
            ),
            model="test-planner-model",
            usage={},
        ),
    ]

    def _generate(request: TextResponseRequest) -> TextResponseResult:
        captured.append(request)
        return responses[len(captured) - 1]

    text_provider.generate.side_effect = _generate
    config = {
        "story_planning": {
            "adventure_mode": True,
            "enforce_structured": True,
            "planner_model": "test-planner-model",
            "deep_planning": {"depth": 2},
        }
    }
    module, notepad = _make_module(tmp_path, text_provider=text_provider, config=config)
    updates = module.plan_story_updates(
        {"story_updates": [{"kind": "recorded_outcome", "action": "Search the archives"}]},
        notepad.snapshot(),
    )

    assert len(captured) == 2
    assert "read_lore" in (captured[0].system_instruction or "")
    assert "# Requested Lore" in captured[1].prompt
    assert "CONTENT(planner:lore/history.md)" in captured[1].prompt
    assert "search `inquisitor journal`" in captured[1].prompt
    assert updates == {"Arc Notes": "Grounded in history.md"}


def test_planner_instruction_documents_reference_updates_focus() -> None:
    instruction = build_planner_instructions(style="Gothic.")
    assert "reference_updates" in instruction
    assert "how they feel" in instruction
    assert "impressions" in instruction
    assert "appearance has not been defined yet" in instruction


def test_planner_batch_validates_and_retains_reference_updates_across_repairs(tmp_path: Path) -> None:
    notepad = _make_notepad(_make_theater(tmp_path))
    snapshot = notepad.snapshot()
    batch = PlannerBatch(notepad, snapshot, scratchpad_character_limit=200)

    # Rejects empty character/scene updates and duplicate (kind, name) in one attempt.
    bad = PlannerDecision(
        reference_updates=[
            CanonicalReferenceUpdate(kind="character", name="Vex"),
            CanonicalReferenceUpdate(kind="scene", name="Bell Tower"),
            CanonicalReferenceUpdate(kind="character", name="Mira", personality="Suspicious of the player"),
            CanonicalReferenceUpdate(kind="character", name="mira", motivation="Track the player's contacts"),
        ],
    )
    with pytest.raises(ValueError) as exc_info:
        batch.validate(bad)
    errors = json.loads(str(exc_info.value))
    assert "reference:character:Vex" in errors
    assert "reference:scene:Bell Tower" in errors
    assert "reference:character:Mira" in errors or "reference:character:mira" in errors

    # Accepts valid character + scene updates alongside a rejected recorder topic, then retains them on repair.
    partial = PlannerDecision(
        updates=[NotePatch(topic="Player Inventory", fields=[FieldPatch(name="items", value="Hack")])],
        reference_updates=[
            CanonicalReferenceUpdate(
                kind="character",
                name="Mira",
                personality="Wary and impressed by the player's nerve",
                motivation="Test whether the player can be trusted with the vault secret",
            ),
            CanonicalReferenceUpdate(
                kind="scene",
                name="Bell Tower",
                description="Lanterns have been doused and iron grates lowered across the stairs",
            ),
        ],
    )
    with pytest.raises(ValueError) as partial_exc:
        batch.validate(partial)
    assert "Player Inventory" in json.loads(str(partial_exc.value))

    repaired = PlannerDecision(updates=[], reference_updates=[])
    assert batch.validate(repaired) == {}
    staged = batch.staged_reference_updates()
    assert len(staged) == 2
    assert staged[0].kind == "character"
    assert staged[0].name == "Mira"
    assert staged[0].personality == "Wary and impressed by the player's nerve"
    assert staged[1].kind == "scene"
    assert staged[1].name == "Bell Tower"


def test_plan_story_updates_stages_and_applies_reference_updates(tmp_path: Path) -> None:
    text_provider = MagicMock(spec=TextResponseProvider)
    char_update = CanonicalReferenceUpdate(
        kind="character",
        name="The Caretaker",
        personality="Quietly unsettled by the player's questions about the bell",
        motivation="Move the ledger before the player returns",
        description="Now wears a heavy oilskin cloak and carries a hooded brass lantern",
    )
    scene_update = CanonicalReferenceUpdate(
        kind="scene",
        name="Vault Antechamber",
        description="Ward-candles now line the obsidian floor around the sealed door",
    )
    player_update = CanonicalReferenceUpdate(
        kind="player",
        name="Valen",
        description="Wears a dust-streaked trench coat with an ash mark on the collar",
    )
    text_provider.generate.return_value = TextResponseResult(
        text="",
        provider="test",
        parsed=PlannerDecision(
            updates=[NotePatch(topic="Arc Notes", text="Caretaker prepares to relocate the ledger.")],
            reference_updates=[char_update, scene_update, player_update],
            scratchpad="Caretaker suspects the player read the registry.",
        ),
        model="test-planner-model",
        usage={},
    )
    module, notepad = _make_module(tmp_path, text_provider=text_provider)

    updates = module.plan_story_updates(
        {"story_updates": [{"kind": "recorded_outcome", "action": "Ask about the bell"}]},
        notepad.snapshot(),
    )

    assert updates == {"Arc Notes": "Caretaker prepares to relocate the ledger."}
    assert module.staged_reference_updates == (char_update, scene_update, player_update)
    # Staging alone must not mutate ReferenceManager before commit.
    module.reference_manager.create_or_update_character.assert_not_called()
    module.reference_manager.create_or_update_scene.assert_not_called()
    module.reference_manager.update_player_character.assert_not_called()

    module.apply_reference_updates(module.staged_reference_updates)
    module.reference_manager.create_or_update_character.assert_called_once_with(
        name="The Caretaker",
        description="Now wears a heavy oilskin cloak and carries a hooded brass lantern",
        personality="Quietly unsettled by the player's questions about the bell",
        motivation="Move the ledger before the player returns",
        quirk="",
        gender=None,
        voice_tags=[],
    )
    module.reference_manager.create_or_update_scene.assert_called_once_with(
        name="Vault Antechamber",
        description="Ward-candles now line the obsidian floor around the sealed door",
    )
    module.reference_manager.update_player_character.assert_called_once_with(
        name="Valen",
        image_description="Wears a dust-streaked trench coat with an ash mark on the collar",
    )


def test_planner_depth_merges_reference_updates_and_interrupt_discards(tmp_path: Path) -> None:
    captured: list[TextResponseRequest] = []
    text_provider = MagicMock(spec=TextResponseProvider)
    responses = [
        TextResponseResult(
            text="",
            provider="test",
            parsed=PlannerDecision(
                reference_updates=[
                    CanonicalReferenceUpdate(
                        kind="character",
                        name="Lady Corvus",
                        personality="Intrigued yet guarded after the masquerade exchange",
                    ),
                ],
                done=False,
            ),
            model="test-planner-model",
            usage={},
        ),
        TextResponseResult(
            text="",
            provider="test",
            parsed=PlannerDecision(
                reference_updates=[
                    CanonicalReferenceUpdate(
                        kind="character",
                        name="lady corvus",
                        description="Plans to arrive at the harbor in a dark traveling coat and silver mask",
                        motivation="Intercept the courier before dawn",
                    ),
                ],
                done=True,
            ),
            model="test-planner-model",
            usage={},
        ),
    ]

    def _generate(request: TextResponseRequest) -> TextResponseResult:
        captured.append(request)
        return responses[len(captured) - 1]

    text_provider.generate.side_effect = _generate
    config = {
        "story_planning": {
            "adventure_mode": True,
            "enforce_structured": True,
            "planner_model": "test-planner-model",
            "deep_planning": {"depth": 2},
        }
    }
    module, notepad = _make_module(tmp_path, text_provider=text_provider, config=config)
    module.plan_story_updates(
        {"story_updates": [{"kind": "recorded_outcome", "action": "Speak with Lady Corvus"}]},
        notepad.snapshot(),
    )

    assert len(captured) == 2
    assert "Updated references:" in captured[1].prompt
    assert len(module.staged_reference_updates) == 1
    merged = module.staged_reference_updates[0]
    assert merged.kind == "character"
    assert merged.name == "Lady Corvus"
    assert merged.personality == "Intrigued yet guarded after the masquerade exchange"
    assert merged.motivation == "Intercept the courier before dawn"
    assert merged.description == "Plans to arrive at the harbor in a dark traveling coat and silver mask"

    # Interruption between depth turns must discard staged reference updates.
    captured.clear()
    checks = iter([False, True])
    with pytest.raises(StaleNoteSnapshot):
        module.plan_story_updates(
            {"story_updates": [{"kind": "recorded_outcome", "action": "Speak again"}]},
            notepad.snapshot(),
            should_interrupt=lambda: next(checks),
        )
    assert module.staged_reference_updates == ()


def test_background_planning_applies_reference_updates_on_commit(tmp_path: Path) -> None:
    text_provider = MagicMock(spec=TextResponseProvider)
    text_provider.generate.return_value = TextResponseResult(
        text="",
        provider="test",
        parsed=PlannerDecision(
            updates=[NotePatch(topic="Arc Notes", text="Archivist grows suspicious")],
            reference_updates=[
                CanonicalReferenceUpdate(
                    kind="character",
                    name="Archivist",
                    personality="Deeply suspicious of the player's forged seal",
                    motivation="Alert the watch captain if the player enters the vault",
                ),
                CanonicalReferenceUpdate(
                    kind="scene",
                    name="Archive Hall",
                    description="Extra guards now stand by the brass railings",
                ),
            ],
        ),
        model="test-planner-model",
        usage={},
    )
    module, notepad = _make_module(tmp_path, text_provider=text_provider)
    journal_path = tmp_path / "story.sqlite"
    StoryRecordingJournal(journal_path)
    synced: list[str] = []
    bg = BackgroundPlanning(
        journal_path,
        module,
        notepad,
        lambda: None,
        on_reference_updates=lambda: synced.append("synced"),
    )
    try:
        bg.enqueue("turn-1:recorded", {"kind": "recorded_outcome", "action": "Show forged seal"})
        assert bg.wait(5.0)
    finally:
        bg.close()

    module.reference_manager.create_or_update_character.assert_called_once_with(
        name="Archivist",
        description="",
        personality="Deeply suspicious of the player's forged seal",
        motivation="Alert the watch captain if the player enters the vault",
        quirk="",
        gender=None,
        voice_tags=[],
    )
    module.reference_manager.create_or_update_scene.assert_called_once_with(
        name="Archive Hall",
        description="Extra guards now stand by the brass railings",
    )
    assert synced == ["synced"]
