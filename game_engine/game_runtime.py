"""Generic data, CEL and declarative-view contracts for theater games."""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
import json
import logging
from pathlib import Path, PurePosixPath
import random
import re
from time import monotonic
from typing import Annotated, Literal, TypeVar, Union
import xml.etree.ElementTree as ET

from celpy import Environment, Runner, celtypes
from celpy.adapter import json_to_cel
from celpy.evaluation import Activation, CELEvalError, Evaluator, Result, bool_eq, bool_ne
from jsonschema import Draft202012Validator, ValidationError as SchemaValidationError
from lark import Token, Tree
from pydantic import BaseModel, ConfigDict, Field, JsonValue, StringConstraints, TypeAdapter, ValidationError, field_validator, model_validator
from typing_extensions import Self, TypeAliasType
from game_engine.canvas_contract import CanvasAPI, CanvasSnapshot, canonical_key
from game_engine.game_values import MAX_VALUE_BYTES, checked_json
from game_engine.game_source import game_source_json

MAX_GAME_BYTES = 131_072
MAX_STEPS = 500_000
RECOVERY_MAX_STEPS = 2_000_000
MAX_SECONDS = 5.0
RECOVERY_MAX_SECONDS = 10.0
BudgetResult = TypeVar("BudgetResult")
logger = logging.getLogger(__name__)
MAX_MODEL_STATE_BYTES = 16_384
MAX_SVG_NODES = 512
MAX_SVG_DEPTH = 12
MAX_SVG_ASSETS = 64
MAX_SVG_ASSET_BYTES = 1_048_576
BOOL_ADAPTER = TypeAdapter(bool)
STRING_ADAPTER = TypeAdapter(str)
MAP_ADAPTER = TypeAdapter(dict[str, JsonValue])
LIST_ADAPTER = TypeAdapter(list[JsonValue])
MAX_ACTION_STRING_LENGTH = 1000
ActionString = Annotated[str, StringConstraints(max_length=MAX_ACTION_STRING_LENGTH)]
BoundedActionValue = TypeAliasType(
    "BoundedActionValue",
    Union[ActionString, int, float, bool, None, list["BoundedActionValue"], dict[ActionString, "BoundedActionValue"]],
)
ACTION_ARGUMENTS_ADAPTER = TypeAdapter(dict[ActionString, BoundedActionValue])

SVG_NAMESPACE = "http://www.w3.org/2000/svg"
ALLOWED_SVG_TAGS = {
    "svg", "g", "path", "rect", "circle", "ellipse", "line", "polyline",
    "polygon", "text", "tspan", "defs", "linearGradient", "radialGradient",
    "stop", "clipPath", "mask", "symbol",
}
IGNORED_SVG_TAGS = {"title", "desc", "metadata"}
CANVAS_SCENE_NODE_KINDS = (ALLOWED_SVG_TAGS - {"text"}) | {"image", "svg_text"}
ALLOWED_SVG_ATTRIBUTES = {
    "id", "viewBox", "preserveAspectRatio", "x", "y", "width", "height",
    "cx", "cy", "r", "rx", "ry", "x1", "y1", "x2", "y2", "d", "points",
    "dx", "dy", "rotate", "pathLength", "transform", "transform-origin",
    "fill", "fill-opacity", "fill-rule", "stroke", "stroke-width",
    "stroke-opacity", "stroke-linecap", "stroke-linejoin", "stroke-miterlimit",
    "stroke-dasharray", "stroke-dashoffset", "opacity", "color", "stop-color",
    "stop-opacity", "offset", "gradientUnits", "gradientTransform",
    "spreadMethod", "fx", "fy", "fr", "clipPathUnits", "maskUnits",
    "maskContentUnits", "clip-rule", "text-anchor", "dominant-baseline",
    "font-size", "fontSize", "font-weight", "fontWeight", "font-family",
    "font-style", "letter-spacing", "vector-effect", "paint-order",
    "shape-rendering", "display", "visibility",
}
UNSAFE_SVG_VALUE_RE = re.compile(r"url\s*\(|expression\s*\(|javascript\s*:|data\s*:|[<>{}\\]", re.IGNORECASE)


class GameModel(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False)


class Binding(GameModel):
    name: str = Field(pattern=r"^[a-zA-Z][a-zA-Z0-9_]{0,39}$")
    expr: str = Field(min_length=1, max_length=4000)


class FunctionDefinition(GameModel):
    parameters: list[str] = Field(max_length=12)
    expr: str = Field(min_length=1, max_length=4000)


class GameErrorRecovery(GameModel):
    guard: str = Field(default="true", max_length=4000)
    result: str = Field(min_length=1, max_length=4000)


class TransitionDefinition(GameModel):
    actor: Literal["player", "contributor", "narratron"] = "player"
    permission: Literal["orator", "contributor"] = "orator"
    description: str = Field(default="", max_length=500)
    available: str = Field(default="true", max_length=4000)
    parameters: dict[str, JsonValue]
    guard: str = Field(default="true", max_length=4000)
    bindings: list[Binding] = Field(default_factory=list, max_length=32)
    result: str = Field(min_length=1, max_length=4000)
    canvas_effects: str | None = Field(default=None, min_length=1, max_length=4000)
    triggering: bool = Field(default=True)
    preview: bool = False
    on_error: GameErrorRecovery | None = None

    @property
    def is_player_actor(self) -> bool:
        return self.actor in ("player", "contributor")

    @property
    def allows_contributor(self) -> bool:
        return self.actor == "contributor" or self.permission == "contributor"


class ViewAction(GameModel):
    name: str = Field(max_length=4000)
    arguments: str = Field(default="{}", max_length=4000)
    confirmation: str = Field(default="", max_length=200)
    permission: Literal["orator", "contributor"] | None = None


class KeyboardBinding(GameModel):
    id: str = Field(min_length=1, max_length=128)
    key: str
    label: str = Field(min_length=1, max_length=128)
    enabled: str = Field(default="true", min_length=1, max_length=4000)
    action: ViewAction

    @field_validator("key")
    @classmethod
    def normalize_key(cls, value: str) -> str:
        return canonical_key(value)


class KeyboardDefinition(GameModel):
    enabled: str = Field(default="true", min_length=1, max_length=4000)
    bindings: list[KeyboardBinding] = Field(max_length=64)

    @model_validator(mode="after")
    def unique_bindings(self) -> Self:
        if len({binding.id for binding in self.bindings}) != len(self.bindings):
            raise ValueError("Keyboard binding IDs must be unique.")
        if len({binding.key for binding in self.bindings}) != len(self.bindings):
            raise ValueError("Keyboard binding keys must be unique after normalization.")
        return self


class ViewNode(GameModel):
    kind: Literal[
        "column", "row", "grid", "tabs", "text", "button", "form", "input",
        "svg", "g", "path", "rect", "circle", "ellipse", "line", "polyline", "polygon", "svg_text", "image",
    ]
    props: dict[str, str] = Field(default_factory=dict, max_length=24)
    repeat: str | None = Field(default=None, max_length=4000)
    binding: str = Field(default="item", pattern=r"^[a-zA-Z][a-zA-Z0-9_]{0,39}$")
    children: list[ViewNode] = Field(default_factory=list, max_length=64)
    action: ViewAction | None = None


class PanelDefinition(GameModel):
    """CEL parameters and named actions consumed by game/panel.html."""

    parameters: dict[str, str] = Field(default_factory=dict, max_length=24)
    actions: dict[str, ViewAction] = Field(default_factory=dict, max_length=64)

    def as_view(self) -> ViewNode:
        return ViewNode(kind="column", props=self.parameters, children=[
            ViewNode(kind="button", props={"id": json.dumps(name)}, action=action)
            for name, action in self.actions.items()
        ])


def _omit_absent_view(view: ViewNode | None) -> bool:
    return view is None


def _omit_absent_str(value: str | None) -> bool:
    return value is None


def _omit_false(value: bool) -> bool:
    return not value


class GameDefinition(GameModel):
    version: Literal[2]
    headless: bool = Field(default=False, exclude_if=_omit_false)
    local_preview: bool = False
    canvas_api: CanvasAPI | None = None
    keyboard: KeyboardDefinition | None = None
    instructions: str = Field(default="", max_length=4000)
    bootstrap_action: str | None = Field(default=None, min_length=1, max_length=80, exclude_if=_omit_absent_str)
    model_state: str | None = Field(default=None, min_length=1, max_length=4000)
    initial: dict[str, JsonValue]
    state_schema: dict[str, JsonValue]
    constants: dict[str, JsonValue] = Field(default_factory=dict)
    functions: dict[str, FunctionDefinition] = Field(default_factory=dict, max_length=24)
    derived: list[Binding] = Field(default_factory=list, max_length=24)
    invariants: list[str] = Field(default_factory=list, max_length=16)
    transitions: dict[str, TransitionDefinition] = Field(min_length=1, max_length=32)
    panel: PanelDefinition | None = None
    rendered_canvas: ViewNode | None = Field(default=None, exclude_if=_omit_absent_view)

    @field_validator("rendered_canvas")
    @classmethod
    def validate_rendered_canvas(cls, scene: ViewNode | None) -> ViewNode | None:
        if scene is None:
            return None
        if scene.kind != "svg" or scene.repeat is not None:
            raise ValueError("A canvas scene requires a single, non-repeating SVG root.")
        pending = [scene]
        while pending:
            node = pending.pop()
            if node.kind not in CANVAS_SCENE_NODE_KINDS or node.action is not None:
                raise ValueError("Canvas scenes accept only SVG nodes without actions.")
            pending.extend(node.children)
        return scene

    @model_validator(mode="after")
    def one_presentation(self) -> Self:
        presentations = sum(
            [self.panel is not None, self.rendered_canvas is not None, self.headless]
        )
        if presentations != 1:
            raise ValueError("Specify exactly one of panel, rendered_canvas, or headless: true.")
        if self.headless:
            if self.keyboard is not None:
                raise ValueError("Headless games cannot declare keyboard shortcuts.")
            if self.local_preview:
                raise ValueError("Headless games cannot enable local_preview.")
        return self

    @property
    def presentation(self) -> ViewNode | None:
        if self.panel is not None:
            return self.panel.as_view()
        if self.rendered_canvas is not None:
            return self.rendered_canvas
        return None


class GameStep(GameModel):
    name: str = Field(min_length=1, max_length=80)
    arguments: dict[str, JsonValue] = Field(default_factory=dict)

    @field_validator("arguments")
    @classmethod
    def bound_argument_strings(cls, value: dict[str, JsonValue]) -> dict[str, JsonValue]:
        """Bound every input string, including nested values and mapping keys."""
        ACTION_ARGUMENTS_ADAPTER.validate_python(value, strict=True)
        return value


class GameAction(GameStep):
    revision: int = Field(ge=0)
    draft: list[GameStep] = Field(default_factory=list, max_length=64)
    canvas_revision: int | None = Field(default=None, ge=0)
    username: str = Field(default="", max_length=MAX_ACTION_STRING_LENGTH)
    binding_id: str | None = Field(default=None, min_length=1, max_length=128)
    definition_hash: str | None = Field(default=None, min_length=64, max_length=64)


class RenderedAction(GameModel):
    name: str
    arguments: dict[str, JsonValue]
    confirmation: str = ""
    permission: Literal["orator", "contributor"] = "orator"


class RenderedNode(GameModel):
    kind: str
    props: dict[str, JsonValue]
    children: list[RenderedNode] = Field(default_factory=list)
    action: RenderedAction | None = None


def normalize_game_svg_path(raw_path: str) -> str:
    """Normalize a relative SVG path under game/ and reject traversal or invalid suffixes."""
    cleaned = raw_path.strip()
    if not cleaned or "\\" in cleaned or cleaned.startswith("/"):
        raise ValueError(f"Invalid game SVG path: {raw_path!r}")
    parts = [part for part in cleaned.split("/") if part]
    if parts and parts[0] == "game":
        parts = parts[1:]
    if not parts or any(part in {".", ".."} or re.search(r'[<>:"|?*\x00-\x1f]', part) or part.endswith((".", " ")) for part in parts):
        raise ValueError(f"Invalid game SVG path: {raw_path!r}")
    normalized = "/".join(parts)
    if PurePosixPath(normalized).suffix.lower() != ".svg":
        raise ValueError(f"Game graphic must be an .svg file: {raw_path!r}")
    return normalized


def _validate_svg_attr(name: str, value: str) -> None:
    if name not in ALLOWED_SVG_ATTRIBUTES:
        raise ValueError(f"Unsupported SVG attribute: {name}")
    max_len = 10_000 if name in {"d", "points"} else 200
    if len(value) > max_len or UNSAFE_SVG_VALUE_RE.search(value):
        raise ValueError(f"Invalid SVG attribute value for {name}.")


def _strip_xml_namespace(tag_or_attr: str) -> tuple[str, str]:
    if tag_or_attr.startswith("{"):
        uri, _, local = tag_or_attr[1:].partition("}")
        return uri, local
    return "", tag_or_attr


def _parse_svg_element(element: ET.Element, counter: list[int], depth: int) -> RenderedNode | None:
    if depth > MAX_SVG_DEPTH:
        raise ValueError("SVG element nesting exceeds its budget.")
    uri, tag = _strip_xml_namespace(element.tag)
    if uri not in ("", SVG_NAMESPACE):
        raise ValueError("Unsupported XML namespace in SVG.")
    if tag in IGNORED_SVG_TAGS:
        return None
    if tag not in ALLOWED_SVG_TAGS:
        raise ValueError(f"Unsupported SVG tag: {tag}")
    counter[0] += 1
    if counter[0] > MAX_SVG_NODES:
        raise ValueError("SVG asset exceeds its element budget.")
    props: dict[str, JsonValue] = {}
    for raw_attr, raw_val in element.attrib.items():
        attr_uri, attr_name = _strip_xml_namespace(raw_attr)
        if attr_uri or attr_name == "xmlns" or attr_name.startswith(("xmlns:", "xml:")):
            continue
        if attr_name.lower().startswith("on"):
            raise ValueError(f"Event handler attributes are not permitted in SVG: {attr_name}")
        if attr_name == "style":
            for decl in raw_val.split(";"):
                decl_clean = decl.strip()
                if not decl_clean:
                    continue
                prop_name, sep, prop_val = decl_clean.partition(":")
                if not sep:
                    raise ValueError("Malformed style attribute in SVG.")
                key = prop_name.strip()
                val = prop_val.strip()
                _validate_svg_attr(key, val)
                if key not in props:
                    props[key] = val
            continue
        _validate_svg_attr(attr_name, raw_val)
        props[attr_name] = raw_val
    if tag in {"text", "tspan"} and element.text and element.text.strip():
        text_content = element.text.strip()
        if len(text_content) > 500:
            raise ValueError("SVG text content exceeds size budget.")
        props["text"] = text_content
    children: list[RenderedNode] = []
    for child_elem in element:
        parsed_child = _parse_svg_element(child_elem, counter, depth + 1)
        if parsed_child is not None:
            children.append(parsed_child)
    node_kind = "svg_text" if tag == "text" else tag
    return RenderedNode(kind=node_kind, props=props, children=children)


def validate_game_svg(content: bytes) -> RenderedNode:
    """Parse and validate a static SVG asset from the adventure's game/ directory."""
    if len(content) > MAX_GAME_BYTES:
        raise ValueError("Game SVG exceeds size limit.")
    try:
        text = content.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ValueError("Game SVG must be UTF-8 encoded.") from exc
    if re.search(r"<!\s*(DOCTYPE|ENTITY)\b", text, re.IGNORECASE):
        raise ValueError("SVG DTDs and entities are not permitted.")
    try:
        root = ET.fromstring(text)
    except ET.ParseError as exc:
        raise ValueError(f"Malformed SVG XML: {str(exc)[:180]}") from exc
    uri, root_tag = _strip_xml_namespace(root.tag)
    if uri not in ("", SVG_NAMESPACE) or root_tag != "svg":
        raise ValueError("Root element of game graphic must be <svg>.")
    parsed = _parse_svg_element(root, [0], 0)
    if parsed is None:
        raise ValueError("Empty SVG document.")
    if "viewBox" not in parsed.props:
        width = parsed.props.get("width")
        height = parsed.props.get("height")
        if type(width) is str and type(height) is str:
            w_match = re.fullmatch(r"\s*([0-9]+(?:\.[0-9]+)?)\s*(?:px)?\s*", width)
            h_match = re.fullmatch(r"\s*([0-9]+(?:\.[0-9]+)?)\s*(?:px)?\s*", height)
            if w_match and h_match:
                parsed.props["viewBox"] = f"0 0 {w_match.group(1)} {h_match.group(1)}"
    return parsed


def load_game_svg_assets(game_dir: Path | None) -> dict[str, RenderedNode]:
    """Load and validate all .svg files located under game_dir."""
    assets: dict[str, RenderedNode] = {}
    if game_dir is None or not game_dir.is_dir():
        return assets
    resolved_dir = game_dir.resolve()
    paths: list[Path] = []
    total_bytes = 0
    for path in game_dir.rglob("*"):
        if not path.is_file() or path.suffix.lower() != ".svg":
            continue
        size = path.stat().st_size
        if not path.resolve().is_relative_to(resolved_dir) or size > MAX_GAME_BYTES:
            raise ValueError(f"Game SVG path or size is invalid: {path.name}")
        paths.append(path)
        total_bytes += size
        if len(paths) > MAX_SVG_ASSETS or total_bytes > MAX_SVG_ASSET_BYTES:
            raise ValueError("Game SVG assets exceed their count or total size budget.")
    # Preflight the complete package before parsing even its first XML document.
    contents: dict[str, bytes] = {}
    total_bytes = 0
    for path in sorted(paths):
        rel = normalize_game_svg_path(path.relative_to(game_dir).as_posix())
        with path.open("rb") as stream:
            content = stream.read(min(MAX_GAME_BYTES, MAX_SVG_ASSET_BYTES - total_bytes) + 1)
        total_bytes += len(content)
        if len(content) > MAX_GAME_BYTES or total_bytes > MAX_SVG_ASSET_BYTES:
            raise ValueError("Game SVG assets exceed their total size budget.")
        contents[rel] = content
    for rel, content in contents.items():
        assets[rel] = validate_game_svg(content)
    return assets


class GameWorkBudgetExceeded(ValueError):
    """A resource limit, distinct from an invalid CEL expression or game action."""


@dataclass
class Budget:
    remaining: int = MAX_STEPS
    seconds: float = MAX_SECONDS
    deadline: float = field(init=False)
    nodes: int = 0
    exhausted: str = field(default="", init=False)

    def __post_init__(self) -> None:
        self.deadline = monotonic() + self.seconds

    def check(self) -> None:
        if self.exhausted:
            raise GameWorkBudgetExceeded(self.exhausted)

    def charge(self) -> None:
        self.check()
        self.remaining -= 1
        if self.remaining < 0:
            self.exhausted = "Game evaluation exceeded its work budget (step limit)."
        elif self.remaining % 256 == 0 and monotonic() > self.deadline:
            self.exhausted = "Game evaluation exceeded its work budget (time limit)."
        self.check()


def evaluate_with_recovery(operation: Callable[[Budget], BudgetResult]) -> BudgetResult:
    """Retry resource exhaustion once; callers must discard partial evaluation state."""
    try:
        return operation(Budget())
    except GameWorkBudgetExceeded as exc:
        logger.warning("%s Retrying with %d steps and %.1f seconds.", exc, RECOVERY_MAX_STEPS, RECOVERY_MAX_SECONDS)
    return operation(Budget(remaining=RECOVERY_MAX_STEPS, seconds=RECOVERY_MAX_SECONDS))


class BoundedEvaluator(Evaluator):
    def __init__(self, ast: Tree[Token], activation: Activation, budget: Budget) -> None:
        super().__init__(ast, activation)
        self.budget = budget

    def _visit_tree(self, tree: Tree[Token]) -> Result:
        self.budget.charge()
        return super()._visit_tree(tree)

    def sub_evaluator(self, ast: Tree[Token]) -> BoundedEvaluator:
        return BoundedEvaluator(ast, self.activation, self.budget)


def validate_schema(schema: dict[str, JsonValue]) -> Draft202012Validator:
    # External references could cause network access; local recursive references
    # could defeat the bounded data model. Neither is supported in this version.
    Draft202012Validator.check_schema(schema)
    check_schema_features(schema)
    return Draft202012Validator(schema)


def check_schema_features(schema: JsonValue) -> None:
    """Inspect schema keywords, not application property names or enum values."""
    try:
        node = MAP_ADAPTER.validate_python(schema, strict=True)
    except ValidationError:
        BOOL_ADAPTER.validate_python(schema, strict=True)
        return
    if any(key in node for key in ("$ref", "$dynamicRef")):
        raise ValueError("Game schemas cannot contain references.")
    if any(key in node for key in ("pattern", "patternProperties")):
        raise ValueError("Game schemas cannot contain regular expressions.")
    for keyword in ("properties", "$defs", "definitions", "dependentSchemas"):
        for child in MAP_ADAPTER.validate_python(node.get(keyword, {}), strict=True).values():
            check_schema_features(child)
    for keyword in ("allOf", "anyOf", "oneOf", "prefixItems"):
        for child in LIST_ADAPTER.validate_python(node.get(keyword, []), strict=True):
            check_schema_features(child)
    for keyword in ("items", "contains", "not", "if", "then", "else", "additionalProperties", "unevaluatedProperties", "unevaluatedItems", "propertyNames"):
        if keyword in node:
            check_schema_features(node[keyword])


def random_int(lower: celtypes.IntType, upper: celtypes.IntType) -> celtypes.IntType:
    """Draw a CEL integer uniformly from the inclusive bounds."""
    if type(lower) is not celtypes.IntType or type(upper) is not celtypes.IntType:
        raise TypeError("random_int requires two integer bounds.")
    if lower > upper:
        raise ValueError("random_int lower bound must not exceed its upper bound.")
    return celtypes.IntType(random.randint(int(lower), int(upper)))


class GameProgram:
    """Compile a package once. No game names, field names or move types live here."""

    def __init__(
        self,
        definition: GameDefinition,
        svg_assets: dict[str, RenderedNode] | None = None,
        panel_html: str | None = None,
        panel_assets: dict[str, str] | None = None,
    ) -> None:
        self.definition = definition
        self.panel_html = panel_html
        self.panel_assets: dict[str, str] = panel_assets if panel_assets is not None else {}
        self.svg_assets = svg_assets
        self.environment = Environment()
        self.programs: dict[str, Runner] = {}
        self.dependencies: dict[str, list[str]] = {}
        self.random_expressions: set[str] = set()
        self.random_functions: set[str] = {"random_int"}
        self.initial_view: list[JsonValue] = []
        self.initial_model_state: JsonValue = definition.initial
        self.initial_narratron_actions: dict[str, JsonValue] = {}
        self.initial_player_actions: dict[str, JsonValue] = {}
        self.state_validator = validate_schema(definition.state_schema)
        self.action_validators = {name: validate_schema(transition.parameters) for name, transition in definition.transitions.items()}
        self.state_validator.validate(definition.initial)
        if definition.bootstrap_action is not None:
            bootstrap = definition.transitions.get(definition.bootstrap_action)
            if bootstrap is None:
                raise ValueError("bootstrap_action must reference a declared transition.")
            if bootstrap.actor != "narratron":
                raise ValueError("bootstrap_action must target a narratron transition.")
            try:
                self.action_validators[definition.bootstrap_action].validate({})
            except SchemaValidationError as exc:
                raise ValueError("bootstrap_action must accept empty arguments ({}).") from exc
        allowed_functions = {"size", "string", "int", "bool", "random_int"}
        for name, function in definition.functions.items():
            if not re.fullmatch(r"[a-zA-Z][a-zA-Z0-9_]{0,39}", name) or name in allowed_functions:
                raise ValueError("Invalid or duplicate function name.")
            if len(set(function.parameters)) != len(function.parameters) or any(not re.fullmatch(r"[a-zA-Z][a-zA-Z0-9_]{0,39}", param) for param in function.parameters):
                raise ValueError("Invalid function parameters.")
            self.compile(function.expr, allowed_functions)
            if definition.canvas_api is not None:
                for reserved in ("canvas", "next_state"):
                    if reserved in self.dependencies[function.expr] and reserved not in function.parameters:
                        raise ValueError(f"Author functions require an explicit {reserved} parameter.")
            if function.expr in self.random_expressions:
                self.random_functions.add(name)
            allowed_functions.add(name)
        for binding in definition.derived:
            self.check_binding_name(binding.name)
            self.compile_scoped(binding.expr, allowed_functions)
        for expression in definition.invariants:
            self.compile_scoped(expression, allowed_functions)
        if definition.model_state is not None:
            self.compile_scoped(definition.model_state, allowed_functions)
        for transition in definition.transitions.values():
            if transition.actor == "narratron" and transition.permission != "orator":
                raise ValueError("Narratron transitions cannot declare contributor permission.")
            self.compile_scoped(transition.available, allowed_functions, canvas=True)
            if "action" in self.dependencies[transition.available]:
                raise ValueError("Action availability cannot depend on action arguments.")
            self.compile_scoped(transition.guard, allowed_functions, canvas=True)
            self.compile_scoped(transition.result, allowed_functions, canvas=True)
            if transition.canvas_effects is not None:
                if definition.canvas_api is None:
                    raise ValueError("canvas_effects requires a canvas_api declaration.")
                self.compile_scoped(transition.canvas_effects, allowed_functions, canvas=True, next_state=True)
            if transition.on_error is not None:
                self.compile_scoped(transition.on_error.guard, allowed_functions)
                self.compile_scoped(transition.on_error.result, allowed_functions)
            for binding in transition.bindings:
                self.check_binding_name(binding.name)
                self.compile_scoped(binding.expr, allowed_functions, canvas=True)
        if definition.keyboard is not None:
            if definition.canvas_api is None:
                raise ValueError("Keyboard shortcuts require a canvas_api declaration.")
            self.compile_scoped(definition.keyboard.enabled, allowed_functions, canvas=True)
            for shortcut in definition.keyboard.bindings:
                self.compile_scoped(shortcut.enabled, allowed_functions, canvas=True)
                self.compile_scoped(shortcut.action.name, allowed_functions, canvas=True)
                self.compile_scoped(shortcut.action.arguments, allowed_functions, canvas=True)
        self.presentation: ViewNode | None = definition.presentation
        if self.presentation is not None:
            self.compile_view(self.presentation, allowed_functions, 0)
        self.uses_user: bool = any("user" in deps for deps in self.dependencies.values())

    def validate_canvas_size(self, presentation: list[JsonValue]) -> None:
        if self.definition.rendered_canvas is not None:
            scene_bytes = len(json.dumps(presentation[0], ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
            if scene_bytes > MAX_VALUE_BYTES:
                raise ValueError("Rendered canvas scene exceeds its size budget.")

    def check_binding_name(self, name: str) -> None:
        if self.definition.canvas_api is not None and name in {"canvas", "next_state"}:
            raise ValueError(f"Package bindings cannot shadow reserved {name}.")

    def compile_scoped(
        self, source: str, functions: set[str], *, canvas: bool = False, next_state: bool = False,
    ) -> None:
        self.compile(source, functions)
        if self.definition.canvas_api is not None:
            dependencies = self.dependencies[source]
            if not canvas and "canvas" in dependencies:
                raise ValueError("This expression must remain independent of canvas.")
            if not next_state and "next_state" in dependencies:
                raise ValueError("next_state is available only in canvas_effects.")

    def compile(self, source: str, functions: set[str]) -> None:
        if len(source) > 4000:
            raise ValueError("CEL source exceeds its size budget.")
        tree = self.environment.compile(source)
        nodes = list(tree.iter_subtrees())
        if len(nodes) > 1000:
            raise ValueError("CEL expression exceeds its AST budget.")
        for node in nodes:
            if node.data in {"member_object", "dot_ident", "dot_ident_arg"}:
                raise ValueError("CEL object construction and root lookup are not supported.")
            if node.data == "ident_arg" and str(node.children[0]) not in functions:
                raise ValueError(f"Unsupported CEL function: {node.children[0]}")
            if node.data == "member_dot_arg" and str(node.children[1]) not in {"map", "filter", "exists", "all", "size"}:
                raise ValueError(f"Unsupported CEL method: {node.children[1]}")
        self.programs[source] = self.environment.program(tree)
        self.dependencies[source] = sorted({str(node.children[0]) for node in nodes if node.data == "ident"})
        if any(node.data == "ident_arg" and str(node.children[0]) in self.random_functions for node in nodes):
            self.random_expressions.add(source)

    def compile_view(self, node: ViewNode, functions: set[str], depth: int) -> None:
        if depth > 12:
            raise ValueError("View nesting exceeds its budget.")
        for source in node.props.values():
            self.compile_scoped(source, functions, canvas=True)
        if node.repeat is not None:
            self.check_binding_name(node.binding)
            self.compile_scoped(node.repeat, functions, canvas=True)
        if node.action is not None:
            self.compile_scoped(node.action.name, functions, canvas=True)
            self.compile_scoped(node.action.arguments, functions, canvas=True)
        for child in node.children:
            self.compile_view(child, functions, depth + 1)

    def execution(self, *, username: str = "") -> Execution:
        return Execution(self, username=username)


def nullable_equal(left: celtypes.Value, right: celtypes.Value) -> Result:
    """CEL's JSON null is comparable to an explicitly optional map/list value."""
    if left is None or right is None:
        try:
            return celtypes.BoolType(checked_json(left) is None and checked_json(right) is None)
        except ValueError as exc:
            # Preserve CEL errors as values so a false && / true || may mask them.
            return CELEvalError("Invalid null comparison operand", ValueError, exc.args)
    return bool_eq(left, right)


def nullable_not_equal(left: celtypes.Value, right: celtypes.Value) -> Result:
    if left is None or right is None:
        try:
            return celtypes.BoolType(not (checked_json(left) is None and checked_json(right) is None))
        except ValueError as exc:
            return CELEvalError("Invalid null comparison operand", ValueError, exc.args)
    return bool_ne(left, right)


class Execution:
    def __init__(self, program: GameProgram, *, username: str = "") -> None:
        self.program = program

        self.username: str = username
        self.user: dict[str, JsonValue] = {"username": username}

        self.budget = Budget()
        self.svg_expanded_bytes: int = 0
        self._values: dict[int, tuple[JsonValue, celtypes.Value]] = {}
        self._results: dict[tuple[str, tuple[tuple[str, int], ...]], JsonValue] = {}
        self.functions: dict[str, Callable[..., Result]] = {
            "random_int": random_int, "_==_": nullable_equal, "_!=_": nullable_not_equal,
        }
        for name, definition in program.definition.functions.items():
            self.functions[name] = self.function(definition)

    def function(self, definition: FunctionDefinition) -> Callable[..., celtypes.Value]:
        def invoke(*arguments: celtypes.Value) -> celtypes.Value:
            if len(arguments) != len(definition.parameters):
                raise ValueError("Incorrect function argument count.")
            context = {name: checked_json(value) for name, value in zip(definition.parameters, arguments)}
            context["constants"] = self.program.definition.constants
            context.setdefault("user", self.user)
            result = self.evaluate(definition.expr, context)
            return json_to_cel(result)
        return invoke

    def evaluate(self, source: str, context: dict[str, JsonValue]) -> JsonValue:
        self.budget.check()
        dependencies = self.program.dependencies[source]
        key = (source, tuple((name, id(context[name])) for name in dependencies if name in context))
        cacheable = source not in self.program.random_expressions
        if cacheable and key in self._results:
            return self._results[key]
        runner = self.program.programs[source]
        activation = Activation(vars={key: self.convert(value) for key, value in context.items()}, functions=self.functions)
        try:
            result = BoundedEvaluator(runner.ast, activation, self.budget).evaluate()
            # A CEL boolean branch may suppress a nested evaluation error. Work
            # exhaustion must still reject the whole evaluation.
            self.budget.charge()
            value = checked_json(result)
            if cacheable:
                self._results[key] = value
            return value
        except Exception as exc:
            # CEL can wrap or mask exceptions thrown by author functions.
            # Preserve resource failures so only these qualify for recovery.
            self.budget.check()
            raise ValueError(f"CEL evaluation failed: {str(exc)[:180]}") from exc

    def convert(self, value: JsonValue) -> celtypes.Value:
        key = id(value)
        if key not in self._values:
            self._values[key] = (value, json_to_cel(value))
        return self._values[key][1]

    def bindings(self, bindings: list[Binding], context: dict[str, JsonValue]) -> None:
        for binding in bindings:
            if binding.name in context:
                raise ValueError(f"Binding shadows an existing name: {binding.name}")
            context[binding.name] = self.evaluate(binding.expr, context)

    def context(self, state: dict[str, JsonValue], *, username: str | None = None) -> dict[str, JsonValue]:
        user_value: dict[str, JsonValue] = self.user if username is None else {"username": username}
        context: dict[str, JsonValue] = {"state": state, "constants": self.program.definition.constants, "initial": self.program.definition.initial, "user": user_value}
        self.bindings(self.program.definition.derived, context)


        return context

    def validate(self, state: dict[str, JsonValue], context: dict[str, JsonValue]) -> None:
        self.program.state_validator.validate(state)
        for expression in self.program.definition.invariants:
            if not BOOL_ADAPTER.validate_python(self.evaluate(expression, context), strict=True):
                raise ValueError("Game state invariant failed.")

    def model_context(
        self, context: dict[str, JsonValue], canvas: CanvasSnapshot | None = None,
    ) -> tuple[JsonValue, dict[str, JsonValue], dict[str, JsonValue]]:
        """Render package-selected model facts and currently available Narratron and Player actions."""
        definition = self.program.definition
        model_state = (
            self.evaluate(definition.model_state, context)
            if definition.model_state is not None else context["state"]
        )
        if definition.model_state is not None and len(json.dumps(model_state, ensure_ascii=False).encode("utf-8")) > MAX_MODEL_STATE_BYTES:
            raise ValueError("Model-facing game state exceeds its size budget.")
        narratron_actions: dict[str, JsonValue] = {}
        player_actions: dict[str, JsonValue] = {}
        action_context = context if canvas is None else {**context, "canvas": canvas.model_dump(mode="json")}
        for name, transition in definition.transitions.items():
            if BOOL_ADAPTER.validate_python(self.evaluate(transition.available, action_context), strict=True):
                entry: dict[str, JsonValue] = {"description": transition.description, "parameters": transition.parameters}
                if transition.actor == "narratron":
                    narratron_actions[name] = entry
                else:
                    player_actions[name] = entry
        if len(json.dumps(narratron_actions, ensure_ascii=False).encode("utf-8")) > MAX_VALUE_BYTES:
            raise ValueError("Model-facing game actions exceed their size budget.")
        if len(json.dumps(player_actions, ensure_ascii=False).encode("utf-8")) > MAX_VALUE_BYTES:
            raise ValueError("Model-facing player game actions exceed their size budget.")
        return model_state, narratron_actions, player_actions

    def render_presentation(self, context: dict[str, JsonValue]) -> list[JsonValue]:
        if self.program.presentation is None:
            return []
        presentation: list[JsonValue] = [
            node.model_dump(mode="json") for node in self.render(self.program.presentation, context)
        ]
        self.program.validate_canvas_size(presentation)
        return presentation

    def render(self, node: ViewNode, context: dict[str, JsonValue]) -> list[RenderedNode]:
        contexts = [context]
        if node.repeat is not None:
            values = LIST_ADAPTER.validate_python(self.evaluate(node.repeat, context), strict=True)
            if len(values) > 256 or node.binding in context:
                raise ValueError("Invalid view repetition.")
            contexts = [{**context, node.binding: value} for value in values]
        rendered: list[RenderedNode] = []
        for scope in contexts:
            self.budget.nodes += 1
            if self.budget.nodes > 1024:
                raise ValueError("Rendered view exceeds its node budget.")
            props = {name: self.evaluate(expr, scope) for name, expr in node.props.items()}
            action = None
            if node.action is not None:
                name = STRING_ADAPTER.validate_python(self.evaluate(node.action.name, scope), strict=True)
                if name not in self.program.definition.transitions:
                    raise ValueError("View references an unknown transition.")
                transition = self.program.definition.transitions[name]
                if not transition.is_player_actor:
                    raise ValueError("View cannot expose a Narratron-only transition.")
                effective_permission: Literal["orator", "contributor"] = (
                    node.action.permission
                    if node.action.permission is not None
                    else ("contributor" if transition.allows_contributor else "orator")
                )
                action = RenderedAction(
                    name=name,
                    arguments=MAP_ADAPTER.validate_python(self.evaluate(node.action.arguments, scope), strict=True),
                    confirmation=node.action.confirmation,
                    permission=effective_permission,
                )
            children = [child for template in node.children for child in self.render(template, scope)]
            node_kind = "svg" if node.kind == "image" else node.kind
            if node.kind in ("svg", "image"):
                src_key = next((key for key in ("src", "href", "asset") if key in props), None)
                if src_key is not None:
                    raw_src = props.pop(src_key)
                    if raw_src is not None and raw_src != "":
                        src_str = STRING_ADAPTER.validate_python(raw_src, strict=True)
                        normalized_src = normalize_game_svg_path(src_str)
                        props["src"] = normalized_src
                        if self.program.svg_assets is not None:
                            if normalized_src not in self.program.svg_assets:
                                raise ValueError(f"Unknown game SVG asset: {normalized_src}")
                            asset = self.program.svg_assets[normalized_src]
                            props = {**asset.props, **props}
                            children = [*asset.children, *children]
                            self.svg_expanded_bytes += len(
                                json.dumps([child.model_dump(mode="json") for child in asset.children]).encode("utf-8")
                            )
            rendered.append(RenderedNode(kind=node_kind, props=props, children=children, action=action))
        return rendered


def validate_game_package(
    content: bytes,
    *,
    filename: str = "game.json",
    game_dir: Path | None = None,
    svg_assets: dict[str, RenderedNode] | None = None,
) -> GameProgram:
    if len(content) > MAX_GAME_BYTES:
        raise ValueError("Game definition exceeds size limit.")
    try:
        resolved_svgs = svg_assets if svg_assets is not None else (load_game_svg_assets(game_dir) if game_dir is not None else None)
        normalized = game_source_json(content, filename)
        if len(normalized) > MAX_GAME_BYTES:
            raise ValueError("Game definition exceeds size limit after decoding.")
        definition = GameDefinition.model_validate_json(normalized)
        from game_engine.panel_html import load_panel_bundle

        panel_html: str | None = None
        panel_assets: dict[str, str] = {}
        if definition.panel is not None and game_dir is not None:
            panel_html, panel_assets = load_panel_bundle(game_dir, resolved_svgs)
        program = GameProgram(
            definition, svg_assets=resolved_svgs, panel_html=panel_html, panel_assets=panel_assets,
        )

        def prepare_initial(budget: Budget) -> None:
            execution = program.execution()
            execution.budget = budget
            context = execution.context(definition.initial)
            execution.validate(definition.initial, context)
            canvas = CanvasSnapshot.empty() if definition.canvas_api is not None else None
            view_context = context if canvas is None else {**context, "canvas": canvas.model_dump(mode="json")}
            view = execution.render_presentation(view_context)
            model_state, actions, player_actions = execution.model_context(context, canvas)
            if canvas is not None:
                from game_engine.canvas_evaluation import CanvasEvaluation, check_evaluation_limits, resolve_shortcuts

                shortcuts = resolve_shortcuts(execution, view_context)
                check_evaluation_limits(CanvasEvaluation(
                    state=definition.initial, view=view, model_state=model_state,
                    actions=actions, player_actions=player_actions, shortcuts=shortcuts,
                ), execution.svg_expanded_bytes)
            if len(json.dumps(view).encode("utf-8")) - execution.svg_expanded_bytes > MAX_VALUE_BYTES:
                raise ValueError("Rendered view exceeds its size budget.")
            program.initial_view = view
            program.initial_model_state = model_state
            program.initial_narratron_actions = actions
            program.initial_player_actions = player_actions

        evaluate_with_recovery(prepare_initial)
        return program
    except Exception as exc:
        raise ValueError(f"Invalid game package: {str(exc)[:250]}") from exc
