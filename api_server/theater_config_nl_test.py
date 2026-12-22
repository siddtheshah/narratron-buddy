"""API tests for POST /api/theaters/{theater_id}/config/natural-language."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

from fastapi.testclient import TestClient
import pytest
import yaml

import api_server.theaters as theaters
from api_server.app import app
from components.theater_manager import TheaterManager
import object_registry
from services.theater_config_updater import (
    ConfigFieldChange,
    TheaterConfigUpdateError,
    TheaterConfigUpdateResult,
)
from storage.database import LocalDatabaseManager
from utils.auth_cache import auth_session_cache


class _FakeUpdater:
    def __init__(
        self,
        result: TheaterConfigUpdateResult | None = None,
        error: Exception | None = None,
    ) -> None:
        self._result = result
        self._error = error
        self.calls: list[tuple[str, str]] = []

    def propose_update(self, current_yaml: str, user_request: str) -> TheaterConfigUpdateResult:
        self.calls.append((current_yaml, user_request))
        if self._error is not None:
            raise self._error
        assert self._result is not None
        return self._result


def _setup_env(tmp_path: Path) -> tuple[LocalDatabaseManager, TheaterManager, dict[str, str | int | float]]:
    db = LocalDatabaseManager(
        db_path=str(tmp_path / "test.db"),
        pricing_controller=object_registry.pricing_controller,
    )
    manager = TheaterManager(base_theaters_dir=tmp_path / "theaters")
    owner = db.register_user("nl_owner", "nl-owner@example.com", "Password123")
    db.add_user_credits(int(owner["id"]), 5.0, 0.25)
    assert db.record_deployment("nl_theater", int(owner["id"]), "KEY-NL1", cost=0.0, name="NL Stage")
    theater_dir = manager.theater("nl_theater").directory()
    theater_dir.mkdir(parents=True, exist_ok=True)
    (theater_dir / "theater.yaml").write_text(
        "visuals:\n  style: charming\n  cycle_length: 8\n",
        encoding="utf-8",
    )
    auth_session_cache.clear()
    return db, manager, owner


def _login(client: TestClient, username: str, password: str) -> None:
    res = client.post("/api/auth/login", json={"username_or_email": username, "password": password})
    assert res.status_code == 200


def test_nl_config_requires_owner_auth(tmp_path: Path) -> None:
    db, manager, _ = _setup_env(tmp_path)
    other = db.register_user("other_user", "other@example.com", "Password123")
    db.add_user_credits(int(other["id"]), 5.0, 0.25)

    with (
        patch.object(object_registry, "db", db),
        patch.object(object_registry, "theater_manager", manager),
        patch.object(object_registry, "ensure_canvas_assets_built"),
        TestClient(app) as client,
    ):
        unauth = client.post("/api/theaters/nl_theater/config/natural-language", json={"prompt": "Use noir style"})
        assert unauth.status_code == 401

        _login(client, "other_user", "Password123")
        forbidden = client.post("/api/theaters/nl_theater/config/natural-language", json={"prompt": "Use noir style"})
        assert forbidden.status_code == 403

        missing = client.post("/api/theaters/does_not_exist/config/natural-language", json={"prompt": "Use noir style"})
        assert missing.status_code == 404
    db.close()


def test_nl_config_rejects_blank_prompt_and_insufficient_credits(tmp_path: Path) -> None:
    db, manager, owner = _setup_env(tmp_path)
    # Drain owner credits below 0.1
    db.record_user_usage(int(owner["id"]), credit_cost=4.95, idempotency_key="drain:nl")
    fake_updater = _FakeUpdater(
        result=TheaterConfigUpdateResult(
            summary="Should not run",
            config_yaml="visuals:\n  style: noir\n",
            changes=[],
            changed=False,
        )
    )

    with (
        patch.object(object_registry, "db", db),
        patch.object(object_registry, "theater_manager", manager),
        patch.object(theaters, "build_default_theater_config_updater", return_value=fake_updater),
        patch.object(object_registry, "ensure_canvas_assets_built"),
        TestClient(app) as client,
    ):
        _login(client, "nl_owner", "Password123")

        blank = client.post("/api/theaters/nl_theater/config/natural-language", json={"prompt": "   "})
        assert blank.status_code == 400

        broke = client.post("/api/theaters/nl_theater/config/natural-language", json={"prompt": "Use noir style"})
        assert broke.status_code == 402
        assert fake_updater.calls == []
    db.close()


def test_nl_config_applies_saves_reloads_and_bills_credits(tmp_path: Path) -> None:
    db, manager, owner = _setup_env(tmp_path)
    updated_yaml = "visuals:\n  style: gothic ink\n  cycle_length: 12\n"
    fake_updater = _FakeUpdater(
        result=TheaterConfigUpdateResult(
            summary="Updated visual style to gothic ink and cycle length to 12 seconds.",
            config_yaml=updated_yaml,
            changes=[
                ConfigFieldChange(path="visuals.style", old_value="charming", new_value="gothic ink"),
                ConfigFieldChange(path="visuals.cycle_length", old_value=8, new_value=12),
            ],
            changed=True,
        )
    )
    mock_stop = MagicMock()
    mock_reload = MagicMock()
    mock_export = AsyncMock(return_value=True)

    with (
        patch.object(object_registry, "db", db),
        patch.object(object_registry, "theater_manager", manager),
        patch.object(object_registry.live_agent_manager, "stop_session", mock_stop),
        patch.object(object_registry.canvas_states, "reload_package", mock_reload),
        patch.object(theaters, "_export_canvas_theater_async", mock_export),
        patch.object(theaters, "build_default_theater_config_updater", return_value=fake_updater),
        patch.object(object_registry, "ensure_canvas_assets_built"),
        TestClient(app) as client,
    ):
        _login(client, "nl_owner", "Password123")
        res = client.post(
            "/api/theaters/nl_theater/config/natural-language",
            json={"prompt": "Switch visuals to gothic ink with 12s cycle"},
        )
        assert res.status_code == 200
        body = res.json()
        assert body["status"] == "saved"
        assert body["changed"] is True
        assert body["theater_id"] == "nl_theater"
        assert "gothic ink" in body["summary"]
        assert len(body["changes"]) == 2
        assert body["credits_charged"] == pytest.approx(0.1)
        assert body["credits"] == pytest.approx(4.9)

        saved_disk = yaml.safe_load((manager.theater("nl_theater").directory() / "theater.yaml").read_text(encoding="utf-8"))
        assert saved_disk["visuals"]["style"] == "gothic ink"
        assert saved_disk["visuals"]["cycle_length"] == 12
        mock_stop.assert_called_once_with("nl_theater")
        mock_reload.assert_called_once_with("nl_theater")
        mock_export.assert_awaited_once_with("nl_theater", lock_held=True)

        refreshed_user = db.get_user_by_id(int(owner["id"]))
        assert refreshed_user is not None
        assert float(refreshed_user["credits"]) == pytest.approx(4.9)
    db.close()


def test_nl_config_unchanged_skips_save_and_billing(tmp_path: Path) -> None:
    db, manager, owner = _setup_env(tmp_path)
    original_yaml = "visuals:\n  style: charming\n  cycle_length: 8\n"
    fake_updater = _FakeUpdater(
        result=TheaterConfigUpdateResult(
            summary="Visual style is already charming.",
            config_yaml=original_yaml,
            changes=[],
            changed=False,
        )
    )
    mock_stop = MagicMock()
    mock_export = AsyncMock(return_value=True)

    with (
        patch.object(object_registry, "db", db),
        patch.object(object_registry, "theater_manager", manager),
        patch.object(object_registry.live_agent_manager, "stop_session", mock_stop),
        patch.object(theaters, "_export_canvas_theater_async", mock_export),
        patch.object(theaters, "build_default_theater_config_updater", return_value=fake_updater),
        patch.object(object_registry, "ensure_canvas_assets_built"),
        TestClient(app) as client,
    ):
        _login(client, "nl_owner", "Password123")
        res = client.post(
            "/api/theaters/nl_theater/config/natural-language",
            json={"prompt": "Keep visuals charming"},
        )
        assert res.status_code == 200
        body = res.json()
        assert body["status"] == "unchanged"
        assert body["changed"] is False
        assert body["credits_charged"] == 0.0
        assert body["credits"] == pytest.approx(5.0)
        mock_stop.assert_not_called()
        mock_export.assert_not_awaited()

        refreshed_user = db.get_user_by_id(int(owner["id"]))
        assert refreshed_user is not None
        assert float(refreshed_user["credits"]) == pytest.approx(5.0)
    db.close()


def test_nl_config_validation_error_returns_502_without_charging(tmp_path: Path) -> None:
    db, manager, owner = _setup_env(tmp_path)
    fake_updater = _FakeUpdater(error=TheaterConfigUpdateError("Unknown theater configuration key: 'visuals.bad_key'."))

    with (
        patch.object(object_registry, "db", db),
        patch.object(object_registry, "theater_manager", manager),
        patch.object(theaters, "build_default_theater_config_updater", return_value=fake_updater),
        patch.object(object_registry, "ensure_canvas_assets_built"),
        TestClient(app) as client,
    ):
        _login(client, "nl_owner", "Password123")
        res = client.post(
            "/api/theaters/nl_theater/config/natural-language",
            json={"prompt": "Set bad_key to true"},
        )
        assert res.status_code == 502
        assert "No credits were charged" in res.json()["detail"]

        refreshed_user = db.get_user_by_id(int(owner["id"]))
        assert refreshed_user is not None
        assert float(refreshed_user["credits"]) == pytest.approx(5.0)
    db.close()


def test_nl_config_rolls_back_when_export_fails(tmp_path: Path) -> None:
    db, manager, owner = _setup_env(tmp_path)
    updated_yaml = "visuals:\n  style: watercolor\n  cycle_length: 8\n"
    fake_updater = _FakeUpdater(
        result=TheaterConfigUpdateResult(
            summary="Changed style to watercolor.",
            config_yaml=updated_yaml,
            changes=[ConfigFieldChange(path="visuals.style", old_value="charming", new_value="watercolor")],
            changed=True,
        )
    )
    mock_export = AsyncMock(return_value=False)

    with (
        patch.object(object_registry, "db", db),
        patch.object(object_registry, "theater_manager", manager),
        patch.object(theaters, "_export_canvas_theater_async", mock_export),
        patch.object(theaters, "build_default_theater_config_updater", return_value=fake_updater),
        patch.object(object_registry, "ensure_canvas_assets_built"),
        TestClient(app) as client,
    ):
        _login(client, "nl_owner", "Password123")
        res = client.post(
            "/api/theaters/nl_theater/config/natural-language",
            json={"prompt": "Change style to watercolor"},
        )
        assert res.status_code == 503
        assert "No credits were charged" in res.json()["detail"]

        # Verify rollback restored previous theater.yaml
        restored = yaml.safe_load((manager.theater("nl_theater").directory() / "theater.yaml").read_text(encoding="utf-8"))
        assert restored["visuals"]["style"] == "charming"

        refreshed_user = db.get_user_by_id(int(owner["id"]))
        assert refreshed_user is not None
        assert float(refreshed_user["credits"]) == pytest.approx(5.0)
    db.close()
