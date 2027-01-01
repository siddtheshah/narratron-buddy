"""Resolve enabled panel.html controls and form fields against rendered game view state.

Mirrors the binding semantics of ``frontend/game/game-panel-bridge.ts`` and
``frontend/game/game-renderer.ts`` so headless callers (such as the playtest
harness) can inspect and invoke panel-bound game actions without a browser.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from html.parser import HTMLParser
import json
import math
from typing import Literal

from pydantic import BaseModel, Field, JsonValue

from game_engine.game_runtime import RenderedAction, RenderedNode

MAX_REPEAT_ITEMS = 256
MAX_REPEAT_TOTAL = 1024
MAX_REPEAT_DEPTH = 4
MAX_ACTION_ARGS = 16
MAX_STRING_LEN = 1000

VOID_TAGS = frozenset({"img", "input", "br", "hr"})
FORBIDDEN_KEYS = frozenset({"__proto__", "constructor", "prototype"})
ALLOWED_HTML_DYNAMIC_ATTRS = frozenset(
    {"value", "min", "max", "aria-label", "aria-pressed", "title", "alt", "placeholder"}
)


class PanelFormField(BaseModel):
    """Describes an enabled input field inside a ``[data-panel-form]`` container."""

    name: str
    kind: Literal["text", "checkbox", "radio"]
    required: bool = False
    as_int: bool = False
    label: str = ""
    placeholder: str = ""
    max_length: int | None = None
    default_value: str | int | bool | None = None
    options: list[str | int] = Field(default_factory=list)


class ResolvedPanelControl(BaseModel):
    """An enabled, user-clickable control resolved from ``panel.html`` and view state."""

    action_id: str
    label: str
    action_name: str
    arguments: dict[str, JsonValue] = Field(default_factory=dict)
    form_fields: list[PanelFormField] = Field(default_factory=list)


@dataclass
class _DomNode:
    tag: str
    attrs: dict[str, str | None] = field(default_factory=dict)
    children: list[_DomNode] = field(default_factory=list)
    text: str = ""


@dataclass
class _EvalNode:
    tag: str
    attrs: dict[str, str | None] = field(default_factory=dict)
    children: list[_EvalNode] = field(default_factory=list)
    text: str = ""
    hidden: bool = False
    disabled: bool = False
    action_id: str | None = None
    action_args: dict[str, JsonValue] | None = None


@dataclass(frozen=True)
class _ScopeFrame:
    item: JsonValue
    index: int | None


class _PanelDomParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.root = _DomNode(tag="#root")
        self._stack: list[_DomNode] = [self.root]

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        lowered = tag.lower()
        node = _DomNode(tag=lowered, attrs={name.lower(): value for name, value in attrs})
        self._stack[-1].children.append(node)
        if lowered not in VOID_TAGS:
            self._stack.append(node)

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        lowered = tag.lower()
        node = _DomNode(tag=lowered, attrs={name.lower(): value for name, value in attrs})
        self._stack[-1].children.append(node)

    def handle_endtag(self, tag: str) -> None:
        lowered = tag.lower()
        for idx in range(len(self._stack) - 1, 0, -1):
            if self._stack[idx].tag == lowered:
                del self._stack[idx:]
                return

    def handle_data(self, data: str) -> None:
        if not data:
            return
        if self._stack[-1].tag == "style":
            return
        self._stack[-1].children.append(_DomNode(tag="#text", text=data))


def _parse_non_negative_index(segment: str, length: int) -> int | None:
    if not segment.isdigit():
        return None
    idx = int(segment)
    if str(idx) != segment or idx < 0 or idx >= length:
        return None
    return idx


def _read_segments(root: JsonValue, parts: list[str]) -> JsonValue:
    cur: JsonValue = root
    for part in parts:
        if type(cur) is list:
            idx = _parse_non_negative_index(part, len(cur))
            if idx is None:
                return None
            cur = cur[idx]
        elif type(cur) is dict:
            if part not in cur:
                return None
            cur = cur[part]
        else:
            return None
    return cur


def _resolve_path(
    raw_path: str,
    scopes: list[_ScopeFrame],
    root_parameters: dict[str, JsonValue],
) -> JsonValue:
    path = raw_path.strip()
    if not path:
        return None
    if path in (".", "$item"):
        return scopes[0].item if scopes else None
    if path == "$index":
        return scopes[0].index if scopes else None
    if path == "$root":
        return root_parameters
    if path.startswith("$root."):
        return _read_segments(root_parameters, path[6:].split("."))
    parts = path.split(".")
    head = parts[0]
    for frame in scopes:
        container = frame.item
        if type(container) is list:
            idx = _parse_non_negative_index(head, len(container))
            if idx is not None:
                return _read_segments(container, parts)
        elif type(container) is dict and head in container:
            return _read_segments(container, parts)
    return None


def _stringify_text(val: JsonValue) -> str:
    if val is None:
        return ""
    if type(val) is bool:
        return "true" if val else "false"
    if type(val) is dict or type(val) is list:
        return json.dumps(val, ensure_ascii=False)
    return str(val)


def _is_scalar_arg(val: JsonValue) -> bool:
    if val is None or type(val) is bool or type(val) is int:
        return True
    if type(val) is float:
        return math.isfinite(val)
    if type(val) is str:
        return len(val) <= MAX_STRING_LEN
    return False


def _evaluate_node(
    node: _DomNode,
    scopes: list[_ScopeFrame],
    root_parameters: dict[str, JsonValue],
    panel_actions: dict[str, RenderedAction],
    depth: int,
    budget: list[int],
) -> list[_EvalNode]:
    if node.tag == "#text":
        return [_EvalNode(tag="#text", text=node.text)]

    if node.tag == "template" and "data-panel-repeat" in node.attrs:
        if depth >= MAX_REPEAT_DEPTH:
            return []
        proto: _DomNode | None = None
        for child in node.children:
            if child.tag != "#text":
                proto = child
                break
        if proto is None:
            return []
        if proto.tag == "template" and "data-panel-repeat" in proto.attrs:
            return []
        repeat_path = node.attrs.get("data-panel-repeat") or ""
        raw_list = _resolve_path(repeat_path, scopes, root_parameters)
        if type(raw_list) is not list:
            return []
        cap = max(0, min(len(raw_list), MAX_REPEAT_ITEMS, budget[0]))
        expanded: list[_EvalNode] = []
        for idx in range(cap):
            budget[0] -= 1
            child_scopes = [_ScopeFrame(item=raw_list[idx], index=idx), *scopes]
            expanded.extend(
                _evaluate_node(proto, child_scopes, root_parameters, panel_actions, depth + 1, budget)
            )
        return expanded

    attrs = dict(node.attrs)

    hidden_path = attrs.get("data-panel-hidden")
    if hidden_path is not None:
        hidden = bool(_resolve_path(hidden_path, scopes, root_parameters))
    else:
        hidden = "hidden" in attrs

    if hidden:
        return []

    action_args: dict[str, JsonValue] | None = None
    arg_count = 0
    args_path = attrs.get("data-panel-args")
    if args_path is not None:
        raw_args = _resolve_path(args_path, scopes, root_parameters)
        if type(raw_args) is dict:
            built: dict[str, JsonValue] = {}
            for key, val in raw_args.items():
                if arg_count >= MAX_ACTION_ARGS:
                    break
                if key in FORBIDDEN_KEYS or not _is_scalar_arg(val):
                    continue
                built[key] = val
                arg_count += 1
            action_args = built

    for attr_name, attr_val in list(attrs.items()):
        if attr_val is None or not attr_name.startswith("data-panel-"):
            continue
        if attr_name.startswith("data-panel-attr-"):
            target = attr_name[16:]
            if target not in ALLOWED_HTML_DYNAMIC_ATTRS:
                continue
            raw_val = _resolve_path(attr_val, scopes, root_parameters)
            if raw_val is None:
                attrs.pop(target, None)
                continue
            if target == "aria-pressed" and type(raw_val) is bool:
                str_val = "true" if raw_val else "false"
            else:
                str_val = _stringify_text(raw_val)
            if len(str_val) <= MAX_STRING_LEN:
                attrs[target] = str_val
        elif attr_name.startswith("data-panel-arg-"):
            arg_name = attr_name[15:]
            if not arg_name or arg_name in FORBIDDEN_KEYS:
                continue
            already_set = action_args is not None and arg_name in action_args
            if not already_set and arg_count >= MAX_ACTION_ARGS:
                continue
            raw_val = _resolve_path(attr_val, scopes, root_parameters)
            if not _is_scalar_arg(raw_val):
                continue
            if action_args is None:
                action_args = {}
            if not already_set:
                arg_count += 1
            action_args[arg_name] = raw_val

    action_bind_path = attrs.get("data-panel-action-bind")
    static_action_id = attrs.get("data-panel-action")
    disabled_path = attrs.get("data-panel-disabled")

    resolved_action_id: str | None = None
    disabled = "disabled" in attrs
    if action_bind_path is not None or static_action_id is not None:
        resolved_id = static_action_id or ""
        if action_bind_path is not None:
            raw_id = _resolve_path(action_bind_path, scopes, root_parameters)
            resolved_id = raw_id if type(raw_id) is str else ""
        resolved_action_id = resolved_id
        disabled = (
            not resolved_id
            or resolved_id not in panel_actions
            or bool(disabled_path is not None and _resolve_path(disabled_path, scopes, root_parameters))
            or (disabled_path is None and "disabled" in attrs)
        )
    elif node.tag == "input" and disabled_path is not None:
        disabled = bool(_resolve_path(disabled_path, scopes, root_parameters))

    text_path = attrs.get("data-panel-text")
    eval_children: list[_EvalNode] = []
    if text_path is not None:
        resolved_text = _stringify_text(_resolve_path(text_path, scopes, root_parameters))
        if resolved_text:
            eval_children.append(_EvalNode(tag="#text", text=resolved_text))
    else:
        for child in node.children:
            eval_children.extend(
                _evaluate_node(child, scopes, root_parameters, panel_actions, depth, budget)
            )

    return [
        _EvalNode(
            tag=node.tag,
            attrs=attrs,
            children=eval_children,
            hidden=hidden,
            disabled=disabled,
            action_id=resolved_action_id,
            action_args=action_args,
        )
    ]


def _extract_visible_text(node: _EvalNode) -> str:
    if node.hidden or node.attrs.get("aria-hidden") == "true":
        return ""
    if node.tag == "#text":
        return node.text
    parts: list[str] = []
    for child in node.children:
        piece = _extract_visible_text(child)
        if piece:
            parts.append(piece)
    return " ".join(" ".join(parts).split())


def _collect_form_inputs(node: _EvalNode, out: list[_EvalNode]) -> None:
    if node.hidden:
        return
    if node.tag == "input" and not node.disabled:
        name = (node.attrs.get("name") or "").strip()
        if name and name not in FORBIDDEN_KEYS:
            out.append(node)
    for child in node.children:
        _collect_form_inputs(child, out)


def _parse_optional_int(raw: str | None) -> int | None:
    if raw is None:
        return None
    stripped = raw.strip()
    if not stripped:
        return None
    try:
        return int(stripped, 10)
    except ValueError:
        return None


def _collect_form_fields(form_node: _EvalNode) -> list[PanelFormField]:
    inputs: list[_EvalNode] = []
    _collect_form_inputs(form_node, inputs)
    fields: list[PanelFormField] = []
    radio_groups: dict[str, PanelFormField] = {}

    for inp in inputs:
        name = (inp.attrs.get("name") or "").strip()
        input_type = (inp.attrs.get("type") or "text").lower()
        label = (inp.attrs.get("aria-label") or inp.attrs.get("title") or "").strip()
        if input_type == "text":
            max_len = _parse_optional_int(inp.attrs.get("maxlength"))
            if max_len is not None and max_len <= 0:
                max_len = None
            raw_default = inp.attrs.get("value")
            fields.append(
                PanelFormField(
                    name=name,
                    kind="text",
                    required="required" in inp.attrs,
                    label=label,
                    placeholder=(inp.attrs.get("placeholder") or "").strip(),
                    max_length=min(MAX_STRING_LEN, max_len) if max_len is not None else MAX_STRING_LEN,
                    default_value=raw_default if raw_default else None,
                )
            )
        elif input_type == "checkbox":
            fields.append(
                PanelFormField(
                    name=name,
                    kind="checkbox",
                    required=False,
                    label=label,
                    default_value="checked" in inp.attrs,
                )
            )
        elif input_type == "radio":
            as_int = "data-panel-int" in inp.attrs
            raw_value = inp.attrs.get("value") or ""
            option_val: str | int | None = raw_value
            if as_int:
                option_val = _parse_optional_int(raw_value)
            group = radio_groups.get(name)
            if group is None:
                group = PanelFormField(
                    name=name,
                    kind="radio",
                    required="required" in inp.attrs,
                    as_int=as_int,
                    label=label,
                )
                radio_groups[name] = group
                fields.append(group)
            else:
                if "required" in inp.attrs:
                    group.required = True
                if as_int:
                    group.as_int = True
                if not group.label and label:
                    group.label = label
            if option_val is not None:
                if option_val not in group.options:
                    group.options.append(option_val)
                if "checked" in inp.attrs:
                    group.default_value = option_val

    return fields


def _walk_controls(
    node: _EvalNode,
    panel_actions: dict[str, RenderedAction],
    form_stack: list[_EvalNode],
    controls: list[ResolvedPanelControl],
) -> None:
    if node.hidden:
        return
    is_form = "data-panel-form" in node.attrs
    if is_form:
        form_stack.append(node)

    if node.action_id and not node.disabled and node.action_id in panel_actions:
        template_action = panel_actions[node.action_id]
        merged_args: dict[str, JsonValue] = dict(template_action.arguments)
        if node.action_args is not None:
            for key, val in node.action_args.items():
                merged_args[key] = val

        form_fields: list[PanelFormField] = []
        if form_stack:
            nearest_form = form_stack[-1]
            if (nearest_form.attrs.get("data-panel-form") or "") == node.action_id:
                form_fields = _collect_form_fields(nearest_form)

        aria_label = (node.attrs.get("aria-label") or "").strip()
        inner_text = _extract_visible_text(node)
        title = (node.attrs.get("title") or "").strip()
        label = aria_label or inner_text or title or node.action_id

        controls.append(
            ResolvedPanelControl(
                action_id=node.action_id,
                label=label,
                action_name=template_action.name,
                arguments=merged_args,
                form_fields=form_fields,
            )
        )

    for child in node.children:
        _walk_controls(child, panel_actions, form_stack, controls)

    if is_form:
        form_stack.pop()


def resolve_panel_controls(
    panel_html: str,
    view: list[RenderedNode],
) -> list[ResolvedPanelControl]:
    """Resolve enabled clickable/form-backed controls from a panel HTML document and view."""
    if not panel_html or not view:
        return []

    root_node = view[0]
    parameters: dict[str, JsonValue] = dict(root_node.props)
    panel_actions: dict[str, RenderedAction] = {}
    for child in root_node.children:
        action_id = child.props.get("id")
        if child.action is not None and type(action_id) is str:
            panel_actions[action_id] = child.action

    if not panel_actions:
        return []

    parser = _PanelDomParser()
    parser.feed(panel_html)
    parser.close()

    budget = [MAX_REPEAT_TOTAL]
    evaluated_roots = _evaluate_node(
        parser.root,
        scopes=[_ScopeFrame(item=parameters, index=None)],
        root_parameters=parameters,
        panel_actions=panel_actions,
        depth=0,
        budget=budget,
    )

    controls: list[ResolvedPanelControl] = []
    for eval_root in evaluated_roots:
        _walk_controls(eval_root, panel_actions, [], controls)
    return controls
