"""Discover directly editable settings from the shared theater defaults."""

from dataclasses import dataclass
from functools import cache
from inspect import isclass
import math
from typing import Literal, get_args, get_origin

from pydantic import BaseModel, ConfigDict, Field, JsonValue
from pydantic.fields import FieldInfo
import yaml
from yaml.nodes import MappingNode, ScalarNode

from services.theater_config_updater import (
    OPERATIONAL_ROOT_KEYS,
    TheaterConfigSchema,
    TheaterConfigUpdateError,
    parse_theater_config_yaml,
    validate_theater_config_mapping,
)
from utils.config_loader import THEATER_DEFAULT_PATH, apply_app_config, deep_merge, get_theater_default_config


SettingKind = Literal["toggle", "text", "multiline", "number", "choice"]
SettingValue = str | bool | int | float | None

_SCALAR_KINDS: dict[str, SettingKind] = {
    "bool": "toggle",
    "str": "text",
    "int": "number",
    "float": "number",
}


@dataclass(frozen=True)
class SettingDefinition:
    path: str
    group: str
    title: str
    kind: SettingKind
    description: str
    choices: tuple[str, ...]
    schema_validated: bool
    integer_only: bool


class TheaterSetting(BaseModel):
    path: str
    title: str
    group: str
    kind: SettingKind
    description: str
    choices: tuple[str, ...]
    value: SettingValue


class SettingUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False)

    path: str = Field(max_length=100)
    value: SettingValue
    previous_value: SettingValue


class SettingConflictError(ValueError):
    pass


def _schema_field(path: tuple[str, ...]) -> FieldInfo | None:
    """Find existing constraints when the field also has a typed config model."""
    model: type[BaseModel] = TheaterConfigSchema
    for section in path[:-1]:
        field = model.model_fields.get(section)
        if field is None:
            return None
        nested = next(
            (variant for variant in (field.annotation, *get_args(field.annotation))
             if isclass(variant) and issubclass(variant, BaseModel)),
            None,
        )
        if nested is None:
            return None
        model = nested
    return model.model_fields.get(path[-1])


def _choices(field: FieldInfo | None) -> tuple[str, ...]:
    if field is None:
        return ()
    return tuple(
        value for variant in (field.annotation, *get_args(field.annotation))
        if get_origin(variant) is Literal for value in get_args(variant) if type(value) is str
    )


def _field_comments(key: ScalarNode, lines: list[str]) -> tuple[dict[str, str], str]:
    """Read comments immediately above a key, including optional display directives."""
    prefix = " " * key.start_mark.column + "#"
    comments: list[str] = []
    for row in range(key.start_mark.line - 1, -1, -1):
        if not lines[row].startswith(prefix):
            break
        comments.append(lines[row][len(prefix):].strip())

    directives: dict[str, str] = {}
    description: list[str] = []
    for comment in reversed(comments):
        if comment.startswith("@"):
            name, _, value = comment[1:].partition(" ")
            directives[name] = value
        elif comment:
            description.append(comment)
    return directives, " ".join(description)


def _discover(
    node: MappingNode, lines: list[str], path: tuple[str, ...] = (), group: str = "",
) -> list[SettingDefinition]:
    definitions: list[SettingDefinition] = []
    for key, value in node.value:
        if type(key) is not ScalarNode or (not path and key.value in OPERATIONAL_ROOT_KEYS):
            continue
        directives, description = _field_comments(key, lines)
        if "hide" in directives:
            continue
        setting_path = (*path, key.value)
        default_title = key.value.replace("_", " ").capitalize()
        setting_group = directives.get("group", group or default_title)
        if type(value) is MappingNode:
            definitions.extend(_discover(value, lines, setting_path, setting_group))
        elif type(value) is ScalarNode:
            scalar_type = value.tag.rsplit(":", 1)[-1]
            field = _schema_field(setting_path)
            choices = _choices(field) if scalar_type in ("str", "null") else ()
            field_types = (field.annotation, *get_args(field.annotation)) if field is not None else ()
            numeric_constraints = (scalar_type == "int" and int in field_types) or (
                scalar_type in ("int", "float") and float in field_types
            )
            kind = _SCALAR_KINDS.get(scalar_type)
            if choices:
                kind = "choice"
            elif kind == "text" and value.style in ("|", ">"):
                kind = "multiline"
            if kind is not None:
                definitions.append(SettingDefinition(
                    path=".".join(setting_path),
                    group=setting_group,
                    title=directives.get("title", default_title),
                    kind=kind,
                    description=directives.get("description", description),
                    choices=choices,
                    schema_validated=numeric_constraints,
                    integer_only=scalar_type == "int" and float not in field_types,
                ))
    return definitions


def settings_from_defaults(default_yaml: str) -> list[SettingDefinition]:
    """Use YAML structure and scalar types for discovery, with optional display comments."""
    node = yaml.compose(default_yaml, Loader=yaml.SafeLoader)
    if type(node) is not MappingNode:
        raise TheaterConfigUpdateError("The theater defaults must be a YAML mapping.")
    return _discover(node, default_yaml.splitlines())


@cache
def _settings_catalog() -> dict[str, SettingDefinition]:
    return {
        definition.path: definition
        for definition in settings_from_defaults(THEATER_DEFAULT_PATH.read_text(encoding="utf-8"))
    }


def _lookup(config: dict[str, JsonValue], path: str) -> tuple[bool, JsonValue]:
    value: JsonValue = config
    for segment in path.split("."):
        if type(value) is not dict or segment not in value:
            return False, None
        value = value[segment]
    return True, value


def _entry(definition: SettingDefinition, config: dict[str, JsonValue]) -> TheaterSetting | None:
    _, value = _lookup(config, definition.path)
    if type(value) in (dict, list) or (type(value) is float and not math.isfinite(value)):
        return None
    return TheaterSetting(
        path=definition.path, title=definition.title, group=definition.group, kind=definition.kind,
        description=definition.description, choices=definition.choices, value=value,
    )


def searchable_settings(
    current: dict[str, JsonValue], app_config: dict[str, JsonValue],
) -> list[TheaterSetting]:
    effective = get_theater_default_config()
    deep_merge(effective, current)
    overrides = apply_app_config({}, app_config)
    entries: list[TheaterSetting] = []
    for definition in _settings_catalog().values():
        if not _lookup(overrides, definition.path)[0]:
            entry = _entry(definition, effective)
            if entry is not None:
                entries.append(entry)
    return entries


def _setting_patch(path: str, value: SettingValue) -> dict[str, JsonValue]:
    parts = path.split(".")
    patch: dict[str, JsonValue] = {parts[-1]: value}
    for segment in reversed(parts[:-1]):
        patch = {segment: patch}
    return patch


def patch_saved_setting_yaml(previous_yaml: str, setting: TheaterSetting) -> str:
    """Apply an already validated setting to the saved copy of the theater."""
    previous = parse_theater_config_yaml(previous_yaml, allow_empty=True)
    deep_merge(previous, _setting_patch(setting.path, setting.value))
    return yaml.safe_dump(previous, sort_keys=False, allow_unicode=True)


def update_setting(
    current: dict[str, JsonValue], app_config: dict[str, JsonValue], update: SettingUpdate,
) -> tuple[TheaterSetting, str | None]:
    """Validate and serialize a patch to one YAML default, keeping other keys intact."""
    definition = _settings_catalog().get(update.path)
    if definition is None or _lookup(apply_app_config({}, app_config), update.path)[0]:
        raise TheaterConfigUpdateError("This setting cannot be edited in the app.")

    effective = get_theater_default_config()
    deep_merge(effective, current)
    entry = _entry(definition, effective)
    if entry is None:
        raise TheaterConfigUpdateError(f"Unsupported value for {definition.title}.")
    value = update.value

    if definition.kind == "toggle":
        valid = type(value) is bool
    elif definition.kind == "number":
        valid = type(value) is int or (type(value) is float and not definition.integer_only)
    elif definition.kind == "choice":
        valid = value is None or (type(value) is str and value in definition.choices)
    else:
        valid = type(value) is str and len(value) <= 10_000
    if not valid:
        raise TheaterConfigUpdateError(f"Enter a valid value for {definition.title}.")

    patch = _setting_patch(update.path, value)
    if definition.schema_validated:
        validate_theater_config_mapping(patch)

    if value == entry.value and (type(value) is bool) == (type(entry.value) is bool):
        return entry, None
    if update.previous_value != entry.value or (type(update.previous_value) is bool) != (type(entry.value) is bool):
        raise SettingConflictError("This setting changed. Reload settings and try again.")

    deep_merge(current, patch)
    return entry.model_copy(update={"value": value}), yaml.safe_dump(current, sort_keys=False, allow_unicode=True)
