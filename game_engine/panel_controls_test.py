"""Tests for resolving enabled panel.html controls and form fields."""
from __future__ import annotations

from pathlib import Path

from pydantic import JsonValue

from game_engine.game_runtime import RenderedNode
from game_engine.game_state import GameState
from game_engine.panel_controls import resolve_panel_controls

REPO_ROOT = Path(__file__).resolve().parents[1]


def _noop_persist(_saved: dict[str, JsonValue]) -> None:
    return None


def _noop_notify(_kind: str) -> None:
    return None


def test_resolve_panel_controls_checkers_select_and_move() -> None:
    state = GameState(
        REPO_ROOT / "adventures" / "example_adventure",
        persist=_noop_persist,
        notify=_noop_notify,
    )

    payload = state.payload()
    assert payload is not None
    panel_html = payload["panel_html"]
    assert type(panel_html) is str
    raw_view = payload["view"]
    assert type(raw_view) is list
    view = [RenderedNode.model_validate(item) for item in raw_view]

    controls = resolve_panel_controls(panel_html, view)
    select_controls = [c for c in controls if c.action_name == "select"]
    # Initial Checkers position has 4 movable Red pieces on row 5 (indices 40, 42, 44, 46).
    assert sorted(c.arguments["index"] for c in select_controls) == [40, 42, 44, 46]
    assert all(c.label.endswith("Red piece") for c in select_controls)
    assert any(c.action_name == "reset" for c in controls)

    # Select square 40 (a3) and confirm destination square 33 (b4) resolves to move(40 -> 33).
    selected_state = dict(state.state)
    selected_state["selected"] = 40
    state.load(
        {
            "definition_hash": state.definition_hash,
            "state": selected_state,
            "revision": state.revision + 1,
        }
    )
    next_payload = state.payload()
    assert next_payload is not None
    next_raw_view = next_payload["view"]
    assert type(next_raw_view) is list
    next_view = [RenderedNode.model_validate(item) for item in next_raw_view]
    next_controls = resolve_panel_controls(panel_html, next_view)

    move_controls = [c for c in next_controls if c.action_name == "move"]
    assert len(move_controls) == 1
    assert move_controls[0].arguments == {"source": 40, "target": 33}


def test_resolve_panel_controls_repeat_templates_and_sr_only_labels() -> None:
    state = GameState(
        REPO_ROOT / "games" / "example_game",
        persist=_noop_persist,
        notify=_noop_notify,
    )

    payload = state.payload()
    assert payload is not None
    panel_html = payload["panel_html"]
    assert type(panel_html) is str
    raw_view = payload["view"]
    assert type(raw_view) is list
    view = [RenderedNode.model_validate(item) for item in raw_view]

    controls = resolve_panel_controls(panel_html, view)
    move_controls = [c for c in controls if c.action_name == "move"]
    assert [c.arguments["index"] for c in move_controls] == list(range(9))
    assert move_controls[0].label == "Square (0, 0) empty"


def test_resolve_panel_controls_forms_hidden_and_arg_overrides() -> None:
    panel_html = """<!doctype html>
<html><body>
  <div data-panel-hidden="hide_banner">
    <button data-panel-action="send_text">Hidden Button</button>
  </div>
  <div data-panel-form="send_text">
    <input type="text" name="body" maxlength="120" required data-panel-attr-placeholder="composer.placeholder">
    <input type="checkbox" name="urgent" checked>
    <input type="radio" name="priority" value="1" data-panel-int required>
    <input type="radio" name="priority" value="2" data-panel-int checked>
    <button
      data-panel-action="send_text"
      data-panel-args="composer.base_args"
      data-panel-arg-contact="composer.contact"
      data-panel-attr-aria-label="composer.button_label"
    >Send</button>
  </div>
  <button data-panel-action="send_text" data-panel-disabled="always_disabled">Disabled</button>
</body></html>"""
    view = [
        RenderedNode.model_validate(
            {
                "kind": "column",
                "props": {
                    "hide_banner": True,
                    "always_disabled": True,
                    "composer": {
                        "placeholder": "Say hello...",
                        "base_args": {"contact": "old", "channel": "dm"},
                        "contact": "aphrodite",
                        "button_label": "Send to Aphrodite",
                    },
                },
                "children": [
                    {
                        "kind": "button",
                        "props": {"id": "send_text"},
                        "action": {"name": "send_text", "arguments": {"source": "panel"}},
                    }
                ],
            }
        )
    ]

    controls = resolve_panel_controls(panel_html, view)
    assert len(controls) == 1
    ctrl = controls[0]
    assert ctrl.label == "Send to Aphrodite"
    assert ctrl.action_name == "send_text"
    assert ctrl.arguments == {"source": "panel", "contact": "aphrodite", "channel": "dm"}
    assert len(ctrl.form_fields) == 3

    body_field = ctrl.form_fields[0]
    assert body_field.name == "body"
    assert body_field.kind == "text"
    assert body_field.required is True
    assert body_field.placeholder == "Say hello..."
    assert body_field.max_length == 120

    urgent_field = ctrl.form_fields[1]
    assert urgent_field.name == "urgent"
    assert urgent_field.kind == "checkbox"
    assert urgent_field.default_value is True

    priority_field = ctrl.form_fields[2]
    assert priority_field.name == "priority"
    assert priority_field.kind == "radio"
    assert priority_field.required is True
    assert priority_field.as_int is True
    assert priority_field.options == [1, 2]
    assert priority_field.default_value == 2
