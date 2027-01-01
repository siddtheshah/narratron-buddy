"""Game-agnostic contract tests: the same runtime also runs a counter."""
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from functools import partial
import json
import logging
from pathlib import Path
from threading import RLock
from typing import Literal
from unittest.mock import Mock, patch

import pytest
from pydantic import JsonValue

from game_engine.game_runtime import (
    MAX_GAME_BYTES,
    Budget,
    BudgetResult,
    Binding,
    GameDefinition,
    GameErrorRecovery,
    GameProgram,
    GameStep,
    GameWorkBudgetExceeded,
    ViewAction,
    ViewNode,
    validate_game_package,
    validate_game_svg,
)
from game_engine.game_state import (
    GameAction,
    GameState,
    SavedGame,
    StaleGameAction,
    UnauthorizedGameAction,
)
from components.canvas.canvas_state_manager import CanvasStateManager
from game_engine.canvas_contract import CanvasAPI, CanvasSnapshot
from game_engine.canvas_host import CanvasHost


from testing.game_fixtures import counter_definition, exchange_definition, make_game


@pytest.mark.parametrize("backend", ["python", "go"])
@pytest.mark.parametrize("canvas_enabled", [False, True])
def test_failed_personalized_view_does_not_expose_previous_viewer(
    tmp_path: Path, backend: Literal["python", "go"], canvas_enabled: bool,
) -> None:
    definition = counter_definition()
    definition.constants = {"secrets": {"alice": "Royal Flush"}}
    assert definition.panel is not None
    definition.panel.parameters = {
        "text": "user.username == '' ? 'Hidden' : constants.secrets[user.username]",
    }
    definition.panel.actions = {}
    host = Mock(spec=CanvasHost)
    host.canvas_lock = RLock()
    host.canvas_observation.return_value = CanvasSnapshot.empty()
    if canvas_enabled:
        definition.canvas_api = CanvasAPI(version=1, effects=[])
    (tmp_path / "game").mkdir()
    (tmp_path / "game/game.json").write_text(definition.model_dump_json(), encoding="utf-8")
    (tmp_path / "game/panel.html").write_text('<p data-panel-text="text"></p>', encoding="utf-8")
    game = GameState(
        tmp_path, Mock(), Mock(), backend=backend,
        canvas_host=host if canvas_enabled else None,
    )
    alice = game.payload(username="alice")
    assert alice is not None
    assert alice["view"][0]["props"]["text"] == "Royal Flush"

    bob = game.payload(username="bob")
    assert bob is not None
    assert bob["error"]
    assert bob["view"] == []
    assert "Royal Flush" not in json.dumps(bob)
    # The failed request must not destroy Alice's cached view.
    assert game.payload(username="alice") == alice


def test_serialize_reuses_unchanged_game(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    game = make_game(tmp_path)
    with caplog.at_level(logging.DEBUG, logger="game_engine.game_state"), patch.object(
        SavedGame, "model_dump", autospec=True, side_effect=SavedGame.model_dump,
    ) as dump:
        before = game.serialize()
        for _ in range(10):
            assert game.serialize() == before
        dump.assert_called_once()
        assert caplog.text.count("Serializing game state (revision=0)") == 1

        game.act(GameAction(name="add", arguments={"amount": 2}, revision=0))
        after = game.serialize()
        assert after["game_state"]["state"] == {"count": 2}
        assert after["game_state"]["revision"] == 1
        assert before["game_state"]["state"] == {"count": 0}
        assert game.serialize() == after
        assert dump.call_count == 2


def test_serialize_cache_isolated_from_callers_and_same_revision_load(tmp_path: Path) -> None:
    game = make_game(tmp_path)
    saved = game.serialize()["game_state"]
    saved["state"]["count"] = 4
    assert game.serialize()["game_state"]["state"] == {"count": 0}
    assert game.state == {"count": 0}

    game.load(saved)
    assert game.revision == 0
    assert game.serialize()["game_state"]["state"] == {"count": 4}
    # Public state can also be edited in place without advancing the revision.
    game.state["count"] = 5
    assert game.serialize()["game_state"]["state"] == {"count": 5}


@pytest.mark.parametrize("fail", [False, True])
def test_serialize_tracks_acknowledgements_and_rollback(tmp_path: Path, fail: bool) -> None:
    game = make_game(tmp_path)
    game.act(GameAction(name="add", arguments={"amount": 1}, revision=0))
    before = game.serialize()
    event_id = next(iter(before["game_state"]["story_commits"]))
    persisted: list[dict[str, JsonValue]] = []

    def persist() -> None:
        persisted.append(game.serialize())
        if fail:
            raise OSError("save failed")

    game._persist = persist
    if fail:
        with pytest.raises(OSError, match="save failed"):
            game.acknowledge_story_action(event_id)
    else:
        game.acknowledge_story_action(event_id)

    assert persisted[0]["game_state"]["story_commits"][event_id]["pending"] is False
    assert before["game_state"]["story_commits"][event_id]["pending"] is True
    assert game.revision == 1
    assert game.serialize()["game_state"]["story_commits"][event_id]["pending"] is fail


def test_serialize_tracks_action_rollback_after_persistence_failure(tmp_path: Path) -> None:
    game = make_game(tmp_path)
    before = game.serialize()
    persisted: list[dict[str, JsonValue]] = []

    def persist() -> None:
        persisted.append(game.serialize())
        raise OSError("save failed")

    game._persist = persist
    with pytest.raises(ValueError, match="undone"):
        game.act(GameAction(name="add", arguments={"amount": 2}, revision=0))
    assert persisted[0]["game_state"]["state"] == {"count": 2}
    assert game.serialize() == before


def test_random_binding_is_drawn_once_and_persisted(tmp_path: Path) -> None:
    definition = counter_definition()
    definition.transitions['clear'].bindings = [Binding(name='roll', expr='random_int(1, 5)')]
    definition.transitions['clear'].result = '{"count": roll + roll}'
    game = make_game(tmp_path, definition, backend='python')
    with patch('game_engine.game_runtime.random.randint', return_value=5) as draw:
        result = game.act(GameAction(name='clear', revision=0))
        assert game.state == {'count': 10}
        assert result['view'][0]['props']['text'] == 'Count: 10'
        draw.assert_called_once_with(1, 5)
        draw.reset_mock()
        restored = make_game(tmp_path, definition)
        restored.load(game.serialize()['game_state'])
        assert restored.payload() == result
        with pytest.raises(StaleGameAction):
            game.act(GameAction(name='clear', revision=0))
        draw.assert_not_called()


def test_random_result_rejected_by_invariant_rolls_back(tmp_path: Path) -> None:
    definition = counter_definition()
    definition.transitions['clear'].result = '{"count": random_int(1, 6)}'
    definition.invariants = ['state.count == 0']
    game = make_game(tmp_path, definition, backend='python')
    before = game.serialize()
    with patch('game_engine.game_runtime.random.randint', return_value=6):
        with pytest.raises(ValueError, match='undone'):
            game.act(GameAction(name='clear', revision=0))
    assert game.serialize() == before
    assert game.payload()['view'][0]['props']['text'] == 'Count: 0'


def test_generic_state_transitions_rendering_and_restore(tmp_path: Path) -> None:
    game = make_game(tmp_path)
    assert game.error == ''
    result = game.act(GameAction(name='add', arguments={'amount': 3}, revision=0))
    assert game.state == {'count': 3}
    assert result['revision'] == 1
    assert result['view'][0]['props']['text'] == 'Count: 3'
    assert 'board' not in json.dumps(result)
    restored = make_game(tmp_path)
    restored.load(game.serialize()['game_state'])
    assert restored.payload() == result
    restored.act(GameAction(name='clear', revision=1))
    assert restored.state == {'count': 0}
    assert restored.revision == 2


@pytest.mark.parametrize('action', [
    GameAction(name='unknown', revision=0),
    GameAction(name='add', arguments={'amount': 11}, revision=0),
    GameAction(name='add', arguments={'amount': '1'}, revision=0),
    GameAction(name='add', arguments={'amount': 1, 'extra': 2}, revision=0),
])
def test_invalid_actions_never_mutate(tmp_path: Path, action: GameAction) -> None:
    game = make_game(tmp_path)
    before = game.serialize()
    with pytest.raises(ValueError):
        game.act(action)
    assert game.serialize() == before


def test_stale_and_concurrent_submissions_commit_once(tmp_path: Path) -> None:
    game = make_game(tmp_path)

    def attempt() -> bool:
        try:
            game.act(GameAction(name='add', arguments={'amount': 1}, revision=0))
            return True
        except StaleGameAction:
            return False

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(attempt) for _ in range(2)]
        assert [future.result() for future in futures].count(True) == 1
    assert game.state == {'count': 1}


def test_local_draft_replays_as_one_durable_player_event(tmp_path: Path) -> None:
    definition = counter_definition()
    definition.local_preview = True
    definition.transitions['add'].triggering = False
    definition.transitions['clear'].result = '{"count": state.count}'
    game = make_game(tmp_path, definition)
    persist, notify, callback = Mock(), Mock(), Mock()
    game._persist, game._notify, game.on_player_action = persist, notify, callback
    action = GameAction(name='clear', revision=0, draft=[
        GameStep(name='add', arguments={'amount': 2}),
        GameStep(name='add', arguments={'amount': 3}),
    ])
    result = game.act(action)
    assert result['revision'] == 1
    assert game.state == {'count': 5}
    persist.assert_called_once()
    notify.assert_called_once()
    callback.assert_called_once()
    assert callback.call_args.args[0] == action
    assert callback.call_args.args[1]['state'] == {'count': 5}
    restored = make_game(tmp_path, definition)
    restored.load(game.serialize()['game_state'])
    assert restored.pending_story_actions()[0][0] == action
    with pytest.raises(StaleGameAction):
        game.act(action)
    callback.assert_called_once()


def test_story_callback_runs_without_holding_game_lock(tmp_path: Path) -> None:
    game = make_game(tmp_path)
    snapshots: list[dict[str, JsonValue] | None] = []
    with ThreadPoolExecutor(max_workers=1) as pool:
        def callback(action: GameAction, receipt: dict[str, JsonValue]) -> None:
            snapshots.append(pool.submit(game.story_snapshot, "narratron").result(timeout=2))

        game.on_player_action = callback
        game.act(GameAction(name="add", arguments={"amount": 1}, revision=0))
    assert len(snapshots) == 1
    assert snapshots[0]["revision"] == 1


@pytest.mark.parametrize('invalid', [
    GameStep(name='add', arguments={'amount': 10}),
    GameStep(name='add', arguments={'amount': '2'}),
    GameStep(name='missing'),
    GameStep(name='clear'),
])
def test_invalid_draft_rolls_back_every_step(tmp_path: Path, invalid: GameStep) -> None:
    definition = counter_definition()
    definition.local_preview = True
    definition.transitions['add'].triggering = False
    game = make_game(tmp_path, definition)
    before = game.serialize()
    callback = Mock()
    game.on_player_action = callback
    with pytest.raises(ValueError):
        game.act(GameAction(name='clear', revision=0, draft=[
            GameStep(name='add', arguments={'amount': 1}), invalid,
        ]))
    assert game.serialize() == before
    assert game.payload()['view'][0]['props']['text'] == 'Count: 0'
    callback.assert_not_called()


def test_draft_cannot_smuggle_orator_action_as_contributor(tmp_path: Path) -> None:
    definition = counter_definition()
    definition.local_preview = True
    definition.transitions['add'].triggering = False
    definition.transitions['clear'].permission = 'contributor'
    game = make_game(tmp_path, definition)
    before = game.serialize()
    with pytest.raises(UnauthorizedGameAction):
        game.act(GameAction(name='clear', revision=0, draft=[
            GameStep(name='add', arguments={'amount': 1}),
        ]), actor='contributor')
    assert game.serialize() == before


def test_draft_cannot_smuggle_narratron_action(tmp_path: Path) -> None:
    definition = counter_definition()
    definition.local_preview = True
    definition.transitions['add'].actor = 'narratron'
    assert definition.panel is not None
    definition.panel.actions = {}
    game = make_game(tmp_path, definition)
    with pytest.raises(ValueError, match='exploratory'):
        game.act(GameAction(name='clear', revision=0, draft=[
            GameStep(name='add', arguments={'amount': 1}),
        ]))
    assert game.state == {'count': 0}


def test_guard_schema_and_invariant_rejections_roll_back(tmp_path: Path) -> None:
    game = make_game(tmp_path)
    game.act(GameAction(name='add', arguments={'amount': 9}, revision=0))
    with pytest.raises(ValueError, match='not permitted'):
        game.act(GameAction(name='add', arguments={'amount': 2}, revision=1))
    assert game.state == {'count': 9}
    definition = counter_definition()
    definition.transitions['add'].result = '{"count": 999}'
    game = make_game(tmp_path, definition)
    with pytest.raises(ValueError):
        game.act(GameAction(name='add', arguments={'amount': 1}, revision=0))
    assert game.state == {'count': 0}
    definition.transitions['add'].result = '{"count": 1}'
    definition.invariants = ['state.count == 0']
    game = make_game(tmp_path, definition)
    with pytest.raises(ValueError, match='undone'):
        game.act(GameAction(name='add', arguments={'amount': 1}, revision=0))
    assert game.revision == 0


def test_view_failure_and_persistence_failure_roll_back(tmp_path: Path) -> None:
    definition = counter_definition()
    assert definition.panel is not None
    definition.panel.parameters['text'] = 'state.count == 0 ? "Ready" : 1 / 0'
    game = make_game(tmp_path, definition)
    before = game.payload()
    with pytest.raises(ValueError):
        game.act(GameAction(name='add', arguments={'amount': 1}, revision=0))
    assert game.payload()['view'] == before['view']
    assert game.revision == before['revision']
    assert game.payload()['error']
    game._notify.assert_called_once_with('latest')
    game = make_game(tmp_path)
    game._persist = Mock(side_effect=OSError('disk full'))
    before = game.payload()
    with pytest.raises(ValueError, match='undone'):
        game.act(GameAction(name='add', arguments={'amount': 1}, revision=0))
    assert game.payload()['view'] == before['view']
    assert game.revision == before['revision']
    assert game.payload()['error']
    game._persist = Mock()
    game.act(GameAction(name='add', arguments={'amount': 1}, revision=0))
    assert game.payload()['error'] == ''


@pytest.mark.parametrize('result,guard,commits', [
    ('{"count": 2}', 'state.count == 0', True),
    ('{"count": 999}', 'true', False),
    ('{"count": 2}', 'false', False),
])
def test_declared_recovery_is_guarded_validated_and_idempotent(
    tmp_path: Path, result: str, guard: str, commits: bool,
) -> None:
    definition = counter_definition()
    definition.transitions['clear'].actor = 'narratron'
    definition.transitions['clear'].result = '{"count": 1 / 0}'
    definition.transitions['clear'].on_error = GameErrorRecovery(guard=guard, result=result)
    game = make_game(tmp_path, definition)
    before = game.serialize()
    action = GameAction(name='clear', revision=0)
    if commits:
        receipt = game.commit_story_action(action, 'recovered')
        assert receipt['revision'] == 1 and game.state == {'count': 2}
        assert game.commit_story_action(action, 'recovered') == receipt
        game._persist.assert_called_once()
    else:
        with pytest.raises(ValueError, match='undone'):
            game.commit_story_action(action, 'recovered')
        assert game.serialize() == before
        game._persist.assert_not_called()


def test_persistence_failure_never_invokes_declared_recovery(tmp_path: Path) -> None:
    definition = counter_definition()
    definition.transitions['add'].on_error = GameErrorRecovery(result='{"count": 2}')
    game = make_game(tmp_path, definition)
    before = game.serialize()
    game._persist = Mock(side_effect=OSError('disk full'))
    with pytest.raises(ValueError, match='undone'):
        game.act(GameAction(name='add', arguments={'amount': 1}, revision=0))
    assert game.serialize() == before
    game._persist.assert_called_once()


@pytest.mark.parametrize('expression', ['unknownFunction(1)', '"x".matches("x")', 'google.api.Request{}'])
def test_unapproved_cel_operations_fail_closed(expression: str) -> None:
    definition = counter_definition()
    definition.transitions['add'].result = expression
    with pytest.raises(ValueError):
        GameProgram(definition)


def test_recursive_functions_are_rejected() -> None:
    data = counter_definition().model_dump()
    data['functions'] = {'recurse': {'parameters': ['x'], 'expr': 'recurse(x)'}}
    with pytest.raises(ValueError, match='Unsupported CEL function'):
        GameProgram(GameDefinition.model_validate(data))


def test_view_cannot_expose_narratron_only_action() -> None:
    definition = counter_definition()
    definition.transitions["add"].actor = "narratron"
    with pytest.raises(ValueError, match="Narratron-only"):
        validate_game_package(definition.model_dump_json().encode("utf-8"))


def test_model_projection_and_available_narratron_actions(tmp_path: Path) -> None:
    definition = counter_definition()
    definition.model_state = '{"summary": "Count " + string(state.count)}'
    definition.transitions['clear'].actor = 'narratron'
    definition.transitions['clear'].available = 'state.count > 0'
    game = make_game(tmp_path, definition)
    assert game.story_snapshot('narratron')['state'] == {'summary': 'Count 0'}
    assert game.story_snapshot('narratron')['actions'] == {}
    game.act(GameAction(name='add', arguments={'amount': 2}, revision=0))
    snapshot = game.story_snapshot('narratron')
    assert snapshot['state'] == {'summary': 'Count 2'}
    assert set(snapshot['actions']) == {'clear'}
    assert game.state == {'count': 2}


@pytest.mark.parametrize('field', ['model_state', 'available'])
def test_model_context_failure_rolls_back_action(tmp_path: Path, field: str) -> None:
    definition = counter_definition()
    definition.transitions['clear'].actor = 'narratron'
    if field == 'model_state':
        definition.model_state = 'state.count == 0 ? state.count : 1 / 0'
    else:
        definition.transitions['clear'].available = 'state.count == 0 ? true : 1 / 0 == 0'
    game = make_game(tmp_path, definition)
    before = game.story_snapshot('narratron')
    with pytest.raises(ValueError):
        game.act(GameAction(name='add', arguments={'amount': 1}, revision=0))
    assert game.story_snapshot('narratron') == before
    assert game.revision == 0


def test_action_availability_cannot_reference_arguments() -> None:
    definition = counter_definition()
    definition.transitions['clear'].available = 'action.item == "x"'
    with pytest.raises(ValueError, match='availability'):
        GameProgram(definition)


def test_nested_macros_share_a_work_budget() -> None:
    data = counter_definition().model_dump()
    data['constants'] = {'values': list(range(30))}
    data['derived'] = [{'name': 'pairs', 'expr': 'constants.values.map(x, constants.values.map(y, x + y))'}]
    execution = GameProgram(GameDefinition.model_validate(data)).execution()
    execution.budget.remaining = 500
    with pytest.raises(ValueError, match='budget'):
        execution.context({'count': 0})


def test_budget_recovery_retries_only_final_action_and_commits_once(tmp_path: Path) -> None:
    definition = counter_definition()
    definition.local_preview = True
    definition.transitions['add'].triggering = False
    definition.transitions['clear'].result = '{"count": state.count}'
    game = make_game(tmp_path, definition, backend='python')
    persist, notify, callback = Mock(), Mock(), Mock()
    game._persist, game._notify, game.on_player_action = persist, notify, callback
    prepare = game._prepare
    attempts: list[JsonValue] = []

    def exhaust_first_preparation(state: dict[str, JsonValue], budget: Budget | None = None) -> list[JsonValue]:
        assert budget is not None
        attempts.append(state['count'])
        if len(attempts) == 1:
            budget.remaining = 0
            budget.charge()
        return prepare(state, budget)

    action = GameAction(name='clear', revision=0, draft=[GameStep(name='add', arguments={'amount': 3})])
    with patch.object(game, '_prepare', side_effect=exhaust_first_preparation), \
            patch.object(game, '_evaluate_step', wraps=game._evaluate_step) as evaluate_step:
        game.act(action)
    assert [call.args[0].name for call in evaluate_step.call_args_list] == ['add', 'clear', 'clear']
    assert attempts == [3, 3]
    assert game.state == {'count': 3}
    assert game.revision == 1 and game.error == ''
    assert len(game.pending_story_actions()) == 1
    persist.assert_called_once()
    notify.assert_called_once()
    callback.assert_called_once()
    with pytest.raises(StaleGameAction):
        game.act(action)


def test_exhausted_recovery_retains_position_and_allows_later_action(tmp_path: Path) -> None:
    game = make_game(tmp_path, backend='python')
    before = game.serialize()
    view = game.payload()['view']
    snapshot = game.story_snapshot('narratron')
    persist, callback = Mock(), Mock()
    game._persist, game.on_player_action = persist, callback
    with patch('game_engine.game_runtime.Budget', return_value=Budget(remaining=0)):
        with pytest.raises(GameWorkBudgetExceeded, match='previous position was retained'):
            game.act(GameAction(name='add', arguments={'amount': 1}, revision=0))
    assert game.serialize() == before
    assert game.payload()['view'] == view
    assert game.story_snapshot('narratron') == snapshot
    assert 'Try another action' in game.error
    persist.assert_not_called()
    callback.assert_not_called()
    game.act(GameAction(name='add', arguments={'amount': 1}, revision=0))
    assert game.state == {'count': 1} and game.error == ''
    persist.assert_called_once()
    callback.assert_called_once()


def test_saved_game_preparation_can_recover(tmp_path: Path) -> None:
    game = make_game(tmp_path)
    game.act(GameAction(name='add', arguments={'amount': 2}, revision=0))
    restored = make_game(tmp_path, backend='python')
    with patch('game_engine.game_runtime.Budget', side_effect=partial(Budget, remaining=0)):
        restored.load(game.serialize()['game_state'])
    assert restored.payload() == game.payload()


@pytest.mark.parametrize('no_op', [False, True])
def test_draft_actions_each_receive_a_fresh_budget(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, no_op: bool,
) -> None:
    definition = counter_definition()
    definition.local_preview = True
    definition.transitions['add'].triggering = False
    definition.transitions['clear'].result = '{"count": state.count}'
    if no_op:
        definition.transitions['add'].result = '{"count": state.count}'
    game = make_game(tmp_path, definition, backend='python')
    action = GameAction(name='clear', revision=0, draft=[
        GameStep(name='add', arguments={'amount': 1}) for _ in range(64 if no_op else 6)
    ])
    with patch('game_engine.game_runtime.Budget', side_effect=partial(Budget, remaining=1000)):
        game.act(action)
    assert 'Retrying with' not in caplog.text
    assert game.state == {'count': 0 if no_op else 6} and game.revision == 1
    assert game.error == '' and len(game.pending_story_actions()) == 1


def test_failed_final_action_rolls_back_all_draft_actions(tmp_path: Path) -> None:
    definition = counter_definition()
    definition.local_preview = True
    definition.transitions['add'].triggering = False
    game = make_game(tmp_path, definition, backend='python')
    before = game.serialize()
    payload = game.payload()
    snapshot = game.story_snapshot('narratron')
    persist, callback = Mock(), Mock()
    game._persist, game.on_player_action = persist, callback
    prepare = game._prepare

    def exhaust_preparation(state: dict[str, JsonValue], budget: Budget | None = None) -> list[JsonValue]:
        assert budget is not None
        assert game.state == {'count': 3}
        budget.remaining = 0
        budget.charge()
        return prepare(state, budget)

    action = GameAction(name='clear', revision=0, draft=[GameStep(name='add', arguments={'amount': 3})])
    with patch.object(game, '_prepare', side_effect=exhaust_preparation) as prepare_step:
        with pytest.raises(GameWorkBudgetExceeded):
            game.act(action)
    assert prepare_step.call_count == 2
    assert game.serialize() == before
    assert game.payload()['view'] == payload['view']
    assert game.story_snapshot('narratron') == snapshot
    persist.assert_not_called()
    callback.assert_not_called()


@pytest.mark.parametrize('schema', [{'$ref': 'https://example.com/schema'}, {'type': 'string', 'pattern': '(a+)+$'}])
def test_schema_network_access_and_regex_are_rejected(schema: dict[str, str]) -> None:
    definition = counter_definition()
    definition.state_schema = schema
    with pytest.raises(ValueError):
        GameProgram(definition)


def test_missing_invalid_and_changed_packages(tmp_path: Path) -> None:
    assert GameState(tmp_path, Mock(), Mock()).payload() is None
    game = make_game(tmp_path)
    saved = game.serialize()['game_state']
    saved['definition_hash'] = 'old'
    game.load(saved)
    assert 'changed' in game.error
    assert game.revision == 0
    (tmp_path / 'game/game.json').write_text('{}', encoding='utf-8')
    broken = GameState(tmp_path, Mock(), Mock())
    assert broken.error
    with pytest.raises(ValueError):
        broken.act(GameAction(name='anything', revision=0))


def test_schema_property_names_are_not_treated_as_schema_keywords() -> None:
    from game_engine.game_runtime import validate_schema

    validator = validate_schema({"type": "object", "properties": {"pattern": {"type": "string"}, "$ref": {"type": "integer"}}})
    validator.validate({"pattern": "any game data", "$ref": 3})


@pytest.mark.parametrize('failure', ['schema', 'render', 'unexpected'])
def test_broken_save_does_not_interrupt_canvas_loading(tmp_path: Path, failure: str) -> None:
    definition = counter_definition()
    if failure == 'render':
        assert definition.panel is not None
        definition.panel.parameters['text'] = 'state.count == 0 ? "Ready" : 1 / 0'
    game = make_game(tmp_path, definition)
    saved = game.serialize()['game_state']
    saved['state'] = {'count': -1 if failure == 'schema' else 1}
    (tmp_path / 'theater.json').write_text(json.dumps({'canvas_state': {
        'game_state': saved, 'chat_messages': ['still here'], 'suggestions': [],
    }}), encoding='utf-8')
    manager = Mock(game=game)
    manager.theater.directory.return_value = tmp_path
    before = game.serialize()
    if failure == 'unexpected':
        with patch.object(game, '_prepare', side_effect=RuntimeError('broken renderer')):
            CanvasStateManager.load_state_from_disk(manager)
    else:
        CanvasStateManager.load_state_from_disk(manager)
    assert game.serialize() == before
    assert 'could not be loaded' in game.payload()['error']
    assert manager.chat.messages == ['still here']
    manager.chat.load_suggestions.assert_called_once_with([])


def test_notification_failure_keeps_committed_action(tmp_path: Path) -> None:
    game = make_game(tmp_path)
    game._notify = Mock(side_effect=RuntimeError('connection closed'))
    result = game.act(GameAction(name='add', arguments={'amount': 1}, revision=0))
    assert result['revision'] == 1
    assert game.state == {'count': 1}
    restored = make_game(tmp_path)
    restored.load(game.serialize()['game_state'])
    assert restored.state == game.state
    with pytest.raises(StaleGameAction):
        game.act(GameAction(name='add', arguments={'amount': 1}, revision=0))


def test_player_actions_wake_story_callback_after_commit(tmp_path: Path) -> None:
    game = make_game(tmp_path)
    callback = Mock(side_effect=RuntimeError("planner unavailable"))
    game.on_player_action = callback
    action = GameAction(name='add', arguments={'amount': 1}, revision=0)
    game.act(action)
    callback.assert_called_once_with(action, game.pending_story_actions()[0][1])
    assert game.state == {'count': 1}
    assert game.revision == 1


def test_player_action_event_preserves_each_committed_state(tmp_path: Path) -> None:
    game = make_game(tmp_path)
    callback = Mock()
    game.on_player_action = callback
    game.act(GameAction(name='add', arguments={'amount': 1}, revision=0))
    game.act(GameAction(name='add', arguments={'amount': 2}, revision=1))
    assert callback.call_args_list[0].args[1]['state'] == {'count': 1}
    assert callback.call_args_list[0].args[1]['revision'] == 1
    assert callback.call_args_list[1].args[1]['state'] == {'count': 3}
    assert callback.call_args_list[1].args[1]['revision'] == 2


def test_game_state_emits_debug_logs(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.DEBUG, logger="game_engine.game_state"):
        game = make_game(tmp_path)
        game.story_snapshot("responder")
        game.serialize()
        game.act(GameAction(name="add", arguments={"amount": 1}, revision=0))
        game.report_error("debug check")
        saved = game.serialize()["game_state"]
        game.load(saved)

    log_text = caplog.text
    assert "[GameState] Loaded game package from" in log_text
    assert "[GameState] Preparing state (revision=0)" in log_text
    assert "[GameState] Prepared state successfully" in log_text
    assert "[GameState] Generating story snapshot for audience 'responder'" in log_text
    assert "[GameState] Serializing game state (revision=0)" in log_text
    assert "[GameState] Executing action 'add' by actor 'player'" in log_text
    assert "[GameState] Action 'add' applied: revision advanced to 1" in log_text
    assert "[GameState] Reporting error (revision=1): debug check" in log_text
    assert "[GameState] Notifying canvas listener at revision=1" in log_text
    assert "[GameState] Loading saved game (current_revision=1)" in log_text
    assert "[GameState] Restored saved game to revision=1" in log_text


def test_non_triggering_player_action_does_not_wake_story_callback(tmp_path: Path) -> None:
    definition = counter_definition()
    definition.transitions["add"].triggering = False
    game = make_game(tmp_path, definition)
    callback = Mock()
    game.on_player_action = callback
    game.act(GameAction(name="add", arguments={"amount": 1}, revision=0))
    callback.assert_not_called()
    assert game.state == {"count": 1}
    assert game.revision == 1


def test_example_adventure_checkers_narratron_interaction(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    def evaluate_interactive(operation: Callable[[Budget], BudgetResult]) -> BudgetResult:
        # Bound algorithmic work independently of host speed. The old per-square
        # move scans exceeded this ceiling during initial rendering alone.
        return operation(Budget(remaining=100_000, seconds=60))

    monkeypatch.setattr("game_engine.game_runtime.evaluate_with_recovery", evaluate_interactive)
    monkeypatch.setattr("game_engine.game_state.evaluate_with_recovery", evaluate_interactive)
    monkeypatch.setattr("game_engine.canvas_evaluation.evaluate_with_recovery", evaluate_interactive)
    from testing.game_fixtures import make_example_canvas

    game = make_example_canvas(tmp_path).game
    assert game.error == ""
    callback = Mock()
    game.on_player_action = callback

    # Initial state is Red's turn (turn == 1). Narratron actions should be empty.
    snap = game.story_snapshot("narratron")
    assert snap is not None
    assert snap["instructions"] != ""
    state_dict = snap["state"]
    assert type(state_dict) is dict
    assert state_dict["turn"] == 1
    assert state_dict["turn_name"] == "Red"
    assert state_dict["red_count"] == 12
    assert state_dict["ivory_count"] == 12
    assert snap["actions"] == {}

    # Player selects a piece (triggering: false). Callback must NOT be invoked.
    game.act(GameAction(name="select", arguments={"index": 40}, revision=0), actor="player")
    callback.assert_not_called()
    assert game.state["selected"] == 40
    assert game.revision == 1

    # Player moves piece (triggering: true). Callback MUST be invoked.
    game.act(GameAction(name="move", arguments={"source": 40, "target": 33}, revision=1), actor="player")
    callback.assert_called_once()
    assert game.state["turn"] == -1
    assert game.revision == 2

    # Now it is Ivory's turn (turn == -1). Narratron snapshot should include narratron_move.
    snap_after_move = game.story_snapshot("narratron")
    assert snap_after_move is not None
    actions_dict = snap_after_move["actions"]
    assert type(actions_dict) is dict
    assert "narratron_move" in actions_dict

    # Narratron executes an Ivory move.
    game.act(GameAction(name="narratron_move", arguments={"source": 17, "target": 26}, revision=2), actor="narratron")
    assert game.state["turn"] == 1
    assert game.revision == 3


def test_game_package_size_limit_is_128kb(tmp_path: Path) -> None:
    assert MAX_GAME_BYTES == 131_072
    definition = counter_definition()
    # Build a ~95 KiB package (above the old 64 KiB limit, within 128 KiB).
    definition.constants = {"lore_table": ["x" * 900 for _ in range(95)]}
    raw = definition.model_dump_json().encode("utf-8")
    assert 65_536 < len(raw) <= MAX_GAME_BYTES
    game = make_game(tmp_path, definition)
    assert game.error == ""
    assert game.state == {"count": 0}

    oversized = b" " * (MAX_GAME_BYTES + 1)
    with pytest.raises(ValueError, match="size limit"):
        validate_game_package(oversized)


def test_svg_graphics_from_game_folder_render_and_validate(tmp_path: Path) -> None:
    game_dir = tmp_path / "game"
    game_dir.mkdir(parents=True, exist_ok=True)
    svg_text = (
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64">'
        '<g fill="#eab308" stroke="#1e293b" stroke-width="2">'
        '<path d="M12 52 L52 52 L44 20 L20 20 Z"/>'
        '<circle cx="32" cy="14" r="6"/>'
        '</g>'
        '</svg>'
    )
    (game_dir / "crown.svg").write_text(svg_text, encoding="utf-8")

    definition = counter_definition()
    definition.panel = None
    definition.rendered_canvas = ViewNode(
        kind="svg",
        props={"src": '"crown.svg"', "width": '"48"', "id": '"crown-graphic"'},
    )
    (game_dir / "game.json").write_text(definition.model_dump_json(), encoding="utf-8")

    game = GameState(tmp_path, Mock(), Mock())
    assert game.error == ""
    payload = game.payload()
    assert payload is not None
    svg_node = payload["rendered_canvas"]
    assert type(svg_node) is dict
    assert svg_node["kind"] == "svg"
    assert svg_node["props"]["viewBox"] == "0 0 64 64"
    assert svg_node["props"]["width"] == "48"
    assert svg_node["props"]["src"] == "crown.svg"
    svg_children = svg_node["children"]
    assert type(svg_children) is list
    assert len(svg_children) == 1
    g_node = svg_children[0]
    assert type(g_node) is dict
    assert g_node["kind"] == "g"
    assert g_node["props"]["fill"] == "#eab308"
    assert len(g_node["children"]) == 2
    assert g_node["children"][0]["kind"] == "path"
    assert g_node["children"][1]["kind"] == "circle"


@pytest.mark.parametrize(
    "bad_svg",
    [
        '<svg><script>alert(1)</script></svg>',
        '<svg onload="alert(1)"><circle cx="5" cy="5" r="4"/></svg>',
        '<!DOCTYPE svg [<!ENTITY xxe "bad">]><svg/>',
        '<svg><foreignObject><div>html</div></foreignObject></svg>',
        '<svg><rect fill="url(https://evil.test/x)"/></svg>',
    ],
)
def test_unsafe_svg_graphics_are_rejected(bad_svg: str) -> None:
    with pytest.raises(ValueError):
        validate_game_svg(bad_svg.encode("utf-8"))


def test_contributor_permission_actions_and_narration(tmp_path: Path) -> None:
    definition = counter_definition()
    definition.transitions["add"].permission = "contributor"
    # 'clear' remains default permission ('orator')
    assert definition.panel is not None
    definition.panel.actions["clear"] = ViewAction(name='"clear"', arguments="{}")
    game = make_game(tmp_path, definition)
    callback = Mock()
    game.on_player_action = callback

    payload = game.payload()
    assert payload is not None
    children = payload["view"][0]["children"]
    add_btn = children[0]
    clear_btn = children[1]
    assert add_btn["action"]["permission"] == "contributor"
    assert clear_btn["action"]["permission"] == "orator"

    # Contributor can take 'add' action and trigger narration callback
    action = GameAction(name="add", arguments={"amount": 2}, revision=0)
    game.act(action, actor="contributor")
    assert game.state == {"count": 2}
    assert game.revision == 1
    callback.assert_called_once_with(action, game.pending_story_actions()[0][1])

    # Contributor cannot take orator-only 'clear' action
    with pytest.raises(UnauthorizedGameAction, match="Only the active orator"):
        game.act(GameAction(name="clear", revision=1), actor="contributor")
    assert game.state == {"count": 2}
    assert game.revision == 1


@pytest.mark.parametrize("backend", ["python", "go"])
def test_username_in_transitions_and_per_user_views(tmp_path: Path, backend: str) -> None:
    definition = GameDefinition.model_validate({
        "version": 2,
        "local_preview": True,
        "initial": {
            "last_actor": "",
            "secrets": {"alice": "Royal Flush", "bob": "Two Pair"},
        },
        "state_schema": {
            "type": "object",
            "required": ["last_actor", "secrets"],
            "additionalProperties": False,
            "properties": {
                "last_actor": {"type": "string"},
                "secrets": {
                    "type": "object",
                    "additionalProperties": {"type": "string"},
                },
            },
        },
        "derived": [
            {
                "name": "viewer_secret",
                "expr": "user.username in state.secrets ? state.secrets[user.username] : 'Hidden'",
            }
        ],
        "transitions": {
            "claim": {
                "actor": "player",
                "parameters": {
                    "type": "object",
                    "required": ["note"],
                    "additionalProperties": False,
                    "properties": {"note": {"type": "string"}},
                },
                "bindings": [{"name": "who", "expr": "user.username"}],
                "guard": "user.username != '' && user.username in state.secrets",
                "result": '{"last_actor": who, "secrets": state.secrets}',
            }
        },
        "panel": {
            "parameters": {"secret": "viewer_secret", "can_claim": "user.username == 'alice'"},
            "actions": {
                "claim": {"name": '"claim"', "arguments": '{"note": "ready"}', "permission": "contributor"},
            },
        },
    })
    path = tmp_path / backend
    (path / "game").mkdir(parents=True)
    (path / "game" / "game.json").write_text(definition.model_dump_json(), encoding="utf-8")
    (path / "game" / "panel.html").write_text('<p data-panel-text="secret"></p><button data-panel-action="claim">Claim</button>', encoding="utf-8")
    game = GameState(path, Mock(), Mock(), backend=backend)
    assert game.program is not None
    assert game.program.uses_user is True

    # Because the game depends on user.username, local_preview client export and raw state are suppressed.
    anon_payload = game.payload()
    assert anon_payload is not None
    assert "client" not in anon_payload
    assert "state" not in anon_payload
    assert anon_payload["view"][0]["props"]["secret"] == "Hidden"
    assert anon_payload["view"][0]["props"]["can_claim"] is False

    # Alice sees her secret and can_claim=True; Bob sees only his secret.
    alice_payload = game.payload(username="alice")
    assert alice_payload is not None
    assert alice_payload["view"][0]["props"]["secret"] == "Royal Flush"
    assert alice_payload["view"][0]["props"]["can_claim"] is True

    bob_payload = game.payload(username="bob")
    assert bob_payload is not None
    assert bob_payload["view"][0]["props"]["secret"] == "Two Pair"
    assert bob_payload["view"][0]["props"]["can_claim"] is False

    # Alice can invoke her action, and user.username is recorded on the action and state.
    callback = Mock()
    game.on_player_action = callback
    act_res = game.act(
        GameAction(name="claim", arguments={"note": "ready"}, revision=0),
        actor="contributor",
        username="alice",
    )
    assert act_res is not None
    assert game.state["last_actor"] == "alice"
    pending = game.pending_story_actions()
    assert len(pending) == 1
    assert pending[0][0].username == "alice"
    callback.assert_called_once()
    assert callback.call_args[0][0].username == "alice"


@pytest.mark.parametrize("backend", ["python", "go"])
def test_headless_game_runs_without_panel_and_serves_story_snapshots(
    tmp_path: Path, backend: Literal["python", "go"],
) -> None:
    definition = GameDefinition.model_validate({
        "version": 2,
        "headless": True,
        "instructions": "Advance the hidden counter when events happen.",
        "model_state": '{"count": state.count, "done": state.count >= 2}',
        "initial": {"count": 0},
        "state_schema": {
            "type": "object",
            "required": ["count"],
            "additionalProperties": False,
            "properties": {"count": {"type": "integer", "minimum": 0, "maximum": 5}},
        },
        "transitions": {
            "tick": {
                "actor": "narratron",
                "description": "Increment counter.",
                "available": "state.count < 5",
                "parameters": {"type": "object", "additionalProperties": False},
                "guard": "state.count < 5",
                "result": '{"count": state.count + 1}',
            },
        },
    })
    path = tmp_path / f"headless-{backend}"
    (path / "game").mkdir(parents=True)
    (path / "game" / "game.json").write_text(definition.model_dump_json(), encoding="utf-8")

    game = GameState(path, Mock(), Mock(), backend=backend)
    assert game.error == ""
    assert game.program is not None
    assert game.program.definition.headless is True
    assert game.program.panel_html is None

    payload = game.payload()
    assert payload is not None
    assert payload["headless"] is True
    assert payload["view"] == []
    assert "panel_html" not in payload
    assert "rendered_canvas" not in payload

    responder_snap = game.story_snapshot("responder")
    assert responder_snap == {"revision": 0, "state": {"count": 0, "done": False}}
    narratron_snap = game.story_snapshot("narratron")
    assert narratron_snap is not None
    assert narratron_snap["state"] == {"count": 0, "done": False}
    assert narratron_snap["instructions"] == "Advance the hidden counter when events happen."
    assert "tick" in narratron_snap["actions"]

    game.act(GameAction(name="tick", arguments={}, revision=0), actor="narratron")
    assert game.revision == 1
    assert game.state == {"count": 1}
    assert game.story_snapshot("responder") == {"revision": 1, "state": {"count": 1, "done": False}}


def test_headless_validation_rejects_invalid_combinations() -> None:
    base: dict[str, JsonValue] = {
        "version": 2,
        "initial": {"count": 0},
        "state_schema": {
            "type": "object",
            "required": ["count"],
            "additionalProperties": False,
            "properties": {"count": {"type": "integer"}},
        },
        "transitions": {
            "noop": {
                "actor": "narratron",
                "parameters": {"type": "object", "additionalProperties": False},
                "result": "state",
            },
        },
    }
    with pytest.raises(ValueError, match="exactly one"):
        GameDefinition.model_validate(base)
    with pytest.raises(ValueError, match="exactly one"):
        GameDefinition.model_validate({**base, "headless": True, "panel": {"parameters": {}}})
    with pytest.raises(ValueError, match="exactly one"):
        GameDefinition.model_validate({**base, "headless": True, "rendered_canvas": {"kind": "svg"}})
    with pytest.raises(ValueError, match="local_preview"):
        GameDefinition.model_validate({**base, "headless": True, "local_preview": True})
    with pytest.raises(ValueError, match="keyboard"):
        GameDefinition.model_validate({
            **base,
            "headless": True,
            "canvas_api": {"version": 1, "effects": []},
            "keyboard": {
                "enabled": "true",
                "bindings": [{
                    "id": "step",
                    "key": "ArrowRight",
                    "label": "Step",
                    "action": {"name": '"noop"', "arguments": "{}"},
                }],
            },
        })


@pytest.mark.parametrize("backend", ["python", "go"])
def test_story_snapshot_isolates_player_narratron_and_responder_audiences(
    tmp_path: Path, backend: Literal["python", "go"],
) -> None:
    definition = GameDefinition.model_validate({
        "version": 2,
        "headless": True,
        "instructions": "Explore the dungeon after initialization.",
        "initial": {"initialized": False, "room": "threshold"},
        "state_schema": {
            "type": "object",
            "required": ["initialized", "room"],
            "additionalProperties": False,
            "properties": {
                "initialized": {"type": "boolean"},
                "room": {"type": "string"},
            },
        },
        "transitions": {
            "init_map": {
                "actor": "narratron",
                "description": "Initialize dungeon state.",
                "available": "!state.initialized",
                "parameters": {"type": "object", "additionalProperties": False},
                "guard": "!state.initialized",
                "result": '{"initialized": true, "room": state.room}',
            },
            "move": {
                "actor": "player",
                "description": "Move to another chamber.",
                "available": "state.initialized",
                "parameters": {
                    "type": "object",
                    "properties": {"dest": {"type": "string"}},
                    "required": ["dest"],
                    "additionalProperties": False,
                },
                "guard": "state.initialized",
                "result": '{"initialized": state.initialized, "room": action.dest}',
            },
            "seal_room": {
                "actor": "narratron",
                "description": "Seal a chamber exit.",
                "available": "state.initialized",
                "parameters": {"type": "object", "additionalProperties": False},
                "guard": "state.initialized",
                "result": '{"initialized": state.initialized, "room": state.room}',
            },
        },
    })
    game = make_game(tmp_path / f"snapshot-{backend}", definition, backend=backend)
    assert game.error == ""

    # Before init_map: player has no available actions; narratron sees only init_map.
    player_before = game.story_snapshot("player")
    narratron_before = game.story_snapshot("narratron")
    responder_before = game.story_snapshot("responder")
    assert player_before is not None and narratron_before is not None and responder_before is not None
    assert player_before["actions"] == {}
    assert player_before["instructions"] == "Explore the dungeon after initialization."
    assert set(narratron_before["actions"]) == {"init_map"}
    assert "actions" not in responder_before
    assert "instructions" not in responder_before

    # After init_map: player sees ONLY move; narratron sees ONLY seal_room.
    game.act(GameAction(name="init_map", arguments={}, revision=0), actor="narratron")
    player_after = game.story_snapshot("player")
    narratron_after = game.story_snapshot("narratron")
    assert player_after is not None and narratron_after is not None
    assert set(player_after["actions"]) == {"move"}
    assert "seal_room" not in player_after["actions"]
    assert "init_map" not in player_after["actions"]
    assert set(narratron_after["actions"]) == {"seal_room"}
    assert "move" not in narratron_after["actions"]


@pytest.mark.parametrize("backend", ["python", "go"])
def test_commit_story_action_supports_player_actor_without_triggering_ui_callback(
    tmp_path: Path, backend: Literal["python", "go"],
) -> None:
    game = make_game(tmp_path / f"player-commit-{backend}", exchange_definition(), backend=backend)
    callback = Mock()
    game.on_player_action = callback

    action = GameAction(name="player_place", arguments={"item": "red"}, revision=0)
    receipt = game.commit_story_action(action, "turn-1:recording:player:0", actor="player")
    assert game.revision == 1
    assert game.state["player_offer"] == ["red"]
    callback.assert_not_called()
    assert game.pending_story_actions() == []
    assert receipt["revision"] == 1
    assert "narratron_place" not in receipt.get("actions", {})
    assert "player_place" in receipt.get("actions", {})

    # Idempotent replay returns exact receipt; conflicting content fails loudly.
    assert game.commit_story_action(action, "turn-1:recording:player:0", actor="player") == receipt
    assert game.revision == 1
    with pytest.raises(ValueError, match="different content"):
        game.commit_story_action(
            GameAction(name="player_place", arguments={"item": "blue"}, revision=0),
            "turn-1:recording:player:0",
            actor="player",
        )

    # Cross-actor enforcement rejects mismatched actors with zero state change.
    with pytest.raises(ValueError, match="This actor cannot take that game action"):
        game.commit_story_action(
            GameAction(name="narratron_place", arguments={"item": "green"}, revision=1),
            "turn-1:recording:player:1",
            actor="player",
        )
    with pytest.raises(ValueError, match="This actor cannot take that game action"):
        game.commit_story_action(
            GameAction(name="player_place", arguments={"item": "blue"}, revision=1),
            "turn-1:recording:narratron:1",
            actor="narratron",
        )
    assert game.revision == 1


@pytest.mark.parametrize("backend", ["python", "go"])
def test_bootstrap_action_initializes_once_and_persists_across_restarts(
    tmp_path: Path, backend: Literal["python", "go"],
) -> None:
    definition = GameDefinition.model_validate({
        "version": 2,
        "headless": True,
        "bootstrap_action": "init_dungeon",
        "initial": {"initialized": False, "seed": 0},
        "state_schema": {
            "type": "object",
            "required": ["initialized", "seed"],
            "additionalProperties": False,
            "properties": {
                "initialized": {"type": "boolean"},
                "seed": {"type": "integer", "minimum": 0, "maximum": 100},
            },
        },
        "transitions": {
            "init_dungeon": {
                "actor": "narratron",
                "description": "Randomize dungeon seed once before Turn 1.",
                "available": "!state.initialized",
                "parameters": {"type": "object", "additionalProperties": False},
                "guard": "!state.initialized",
                "result": '{"initialized": true, "seed": random_int(1, 100)}',
            },
        },
    })
    path = tmp_path / f"bootstrap-{backend}"
    game = make_game(path, definition, backend=backend)
    callback = Mock()
    game.on_player_action = callback
    assert game.revision == 0
    assert game.state["initialized"] is False

    receipt = game.bootstrap_if_needed()
    assert receipt is not None
    assert game.revision == 1
    assert game.state["initialized"] is True
    assert type(game.state["seed"]) is int and 1 <= game.state["seed"] <= 100
    callback.assert_not_called()
    assert game.pending_story_actions() == []

    # Second call is a no-op.
    seed_after_first = game.state["seed"]
    assert game.bootstrap_if_needed() is None
    assert game.revision == 1
    assert game.state["seed"] == seed_after_first

    # Reloaded save preserves initialized state and does not re-bootstrap.
    saved = game.serialize()["game_state"]
    restored = make_game(path, definition, backend=backend)
    restored.load(saved)
    assert restored.bootstrap_if_needed() is None
    assert restored.revision == 1
    assert restored.state == game.state


def test_bootstrap_action_validation_rejects_invalid_targets(tmp_path: Path) -> None:
    base: dict[str, JsonValue] = {
        "version": 2,
        "headless": True,
        "initial": {"ready": False},
        "state_schema": {
            "type": "object",
            "required": ["ready"],
            "additionalProperties": False,
            "properties": {"ready": {"type": "boolean"}},
        },
        "transitions": {
            "player_init": {
                "actor": "player",
                "parameters": {"type": "object", "additionalProperties": False},
                "result": '{"ready": true}',
            },
            "param_init": {
                "actor": "narratron",
                "parameters": {
                    "type": "object",
                    "properties": {"note": {"type": "string"}},
                    "required": ["note"],
                    "additionalProperties": False,
                },
                "result": '{"ready": true}',
            },
        },
    }
    for bad_target in ("missing_action", "player_init", "param_init"):
        definition = GameDefinition.model_validate({**base, "bootstrap_action": bad_target})
        game = make_game(tmp_path / bad_target, definition, backend="python")
        assert game.program is None
        assert game.error != ""
