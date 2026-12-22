"""Exercise direct settings edits through the owner-only theater API."""

from collections.abc import Iterator
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient
import pytest
import yaml

from api_server.app import app
from components.canvas.canvas_state_service import CanvasStateService
from components.theater_manager import TheaterManager
import object_registry
from services.theater_builder import DraftInfo, TheaterBuilderStore
from services.theater_settings import SettingUpdate, settings_from_defaults, update_setting
from storage.database import LocalDatabaseManager
from storage.local_theater_repository import LocalTheaterRepository


SETTINGS_URL = "/api/theaters/settings_stage/config/settings"
INITIAL_YAML = """visuals:
  style: watercolor
  cycle_length: 8
  legacy_style_option: unchanged
legacy_package:
  custom_setting: kept
"""


def test_defaults_discover_new_settings_without_a_separate_schema() -> None:
    defaults = """# @group Display
appearance:
  # Whether to highlight the scene border.
  highlight_border: true
  border_width: 2
  # @hide
  internal_style: classic
"""
    definitions = {entry.path: entry for entry in settings_from_defaults(defaults)}
    assert set(definitions) == {"appearance.highlight_border", "appearance.border_width"}
    highlight = definitions["appearance.highlight_border"]
    assert highlight.title == "Highlight border"
    assert highlight.group == "Display"
    assert highlight.kind == "toggle"
    assert highlight.description == "Whether to highlight the scene border."

    with patch("services.theater_settings._settings_catalog", return_value=definitions):
        setting, updated_yaml = update_setting(yaml.safe_load(defaults), {}, SettingUpdate(
            path="appearance.highlight_border", value=False, previous_value=True,
        ))
    assert setting.value is False
    assert yaml.safe_load(updated_yaml)["appearance"] == {
        "highlight_border": False, "border_width": 2, "internal_style": "classic",
    }


@pytest.fixture
def settings_stage(tmp_path: Path) -> Iterator[tuple[TestClient, Path, Path]]:
    db = LocalDatabaseManager(tmp_path / "settings.db", pricing_controller=object_registry.pricing_controller)
    manager = TheaterManager(base_theaters_dir=tmp_path / "working")
    repository = LocalTheaterRepository(tmp_path / "saved")
    owner = db.register_user("settings_owner", "settings-owner@example.com", "Password123")
    db.register_user("settings_viewer", "settings-viewer@example.com", "Password123")
    assert db.record_deployment("settings_stage", int(owner["id"]), "KEY1", cost=0.0, name="Settings Stage")
    config_path = manager.theater("settings_stage").directory() / "theater.yaml"
    config_path.parent.mkdir(parents=True)
    config_path.write_text(INITIAL_YAML, encoding="utf-8")
    assert repository.export_theater("settings_stage", config_path.parent)

    with (
        patch.object(object_registry, "db", db),
        patch.object(object_registry, "theater_manager", manager),
        patch.object(object_registry, "theater_repository", repository),
        patch.object(object_registry, "canvas_states", CanvasStateService(manager)),
        patch.object(object_registry, "ensure_canvas_assets_built"),
        TestClient(app) as client,
    ):
        yield client, config_path, repository.theater_path("settings_stage") / "theater.yaml"


def _login(client: TestClient, username: str) -> None:
    response = client.post("/api/auth/login", json={"username_or_email": username, "password": "Password123"})
    assert response.status_code == 200


def test_settings_are_owner_only(settings_stage: tuple[TestClient, Path, Path]) -> None:
    client, _, _ = settings_stage
    update = {"path": "visuals.style", "value": "ink", "previous_value": "watercolor"}
    assert client.get(SETTINGS_URL).status_code == 401
    assert client.patch(SETTINGS_URL, json=update).status_code == 401

    _login(client, "settings_viewer")
    assert client.get(SETTINGS_URL).status_code == 403
    assert client.patch(SETTINGS_URL, json=update).status_code == 403


def test_each_setting_persists_without_replacing_other_fields(settings_stage: tuple[TestClient, Path, Path]) -> None:
    client, working, saved = settings_stage
    _login(client, "settings_owner")
    response = client.get(SETTINGS_URL)
    assert response.status_code == 200
    entries = {entry["path"]: entry for entry in response.json()}
    assert entries["visuals.style"]["value"] == "watercolor"
    assert entries["image_generation.enabled"]["value"] is True
    assert "visuals.model" not in entries
    assert "legacy_package.custom_setting" not in entries

    first = {"path": "visuals.style", "value": "ink", "previous_value": "watercolor"}
    second = {"path": "visuals.cycle_length", "value": 12, "previous_value": 8}
    assert client.patch(SETTINGS_URL, json=first).json()["value"] == "ink"
    assert yaml.safe_load(saved.read_text(encoding="utf-8"))["visuals"]["cycle_length"] == 8
    assert client.patch(SETTINGS_URL, json=second).json()["value"] == 12

    expected = yaml.safe_load(INITIAL_YAML)
    expected["visuals"].update(style="ink", cycle_length=12)
    assert yaml.safe_load(working.read_text(encoding="utf-8")) == expected
    assert yaml.safe_load(saved.read_text(encoding="utf-8")) == expected
    assert client.patch(SETTINGS_URL, json=first).status_code == 200
    assert client.patch(SETTINGS_URL, json={**first, "value": "stale"}).status_code == 409
    assert yaml.safe_load(saved.read_text(encoding="utf-8")) == expected


def test_settings_validate_and_roll_back_failed_saves(settings_stage: tuple[TestClient, Path, Path]) -> None:
    client, working, saved = settings_stage
    _login(client, "settings_owner")
    bad_value = {"path": "visuals.cycle_length", "value": -1, "previous_value": 8}
    bad_path = {"path": "visuals.model", "value": "other", "previous_value": None}
    assert client.patch(SETTINGS_URL, json=bad_value).status_code == 422
    assert client.patch(SETTINGS_URL, json=bad_path).status_code == 422

    update = {"path": "visuals.style", "value": "ink", "previous_value": "watercolor"}
    with patch.object(object_registry.theater_repository, "update_theater_config", side_effect=OSError):
        assert client.patch(SETTINGS_URL, json=update).status_code == 503
    assert working.read_text(encoding="utf-8") == INITIAL_YAML
    assert saved.read_text(encoding="utf-8") == INITIAL_YAML
    assert client.patch(SETTINGS_URL, json=update).status_code == 200


def test_settings_respect_unpublished_drafts_and_defer_active_canvas_reload(
    settings_stage: tuple[TestClient, Path, Path],
) -> None:
    client, working, saved = settings_stage
    _login(client, "settings_owner")
    db = object_registry.db
    manager = object_registry.theater_manager
    owner = db.get_user_by_username("settings_owner")
    assert owner is not None
    builder = TheaterBuilderStore(manager.base_dir, db)
    builder.save_info(DraftInfo(theater_id="settings_stage", owner_id=int(owner["id"]), name="Settings Stage",
                                revision=3, saved_revision=2))
    working.write_text(INITIAL_YAML.replace("cycle_length: 8", "cycle_length: 20"), encoding="utf-8")
    (working.parent / "draft.md").write_text("Unpublished notes", encoding="utf-8")
    canvas = object_registry.canvas_states.get("settings_stage")
    old_story = canvas.story

    update = {"path": "visuals.style", "value": "ink", "previous_value": "watercolor"}
    assert client.patch(SETTINGS_URL, json=update).status_code == 200
    assert yaml.safe_load(working.read_text(encoding="utf-8"))["visuals"]["cycle_length"] == 20
    assert yaml.safe_load(saved.read_text(encoding="utf-8"))["visuals"]["cycle_length"] == 8
    assert not (saved.parent / "draft.md").exists()
    draft = builder.load("settings_stage")
    assert draft is not None
    assert draft.revision == 4
    assert draft.saved_revision == 2
    assert canvas.story is old_story

    object_registry.canvas_states.apply_pending_package_reload("settings_stage")
    assert canvas.visual.theater_config["visuals"]["style"] == "ink"
