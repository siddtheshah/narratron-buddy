"""API tests for Theater Deployer, Join Splash, and Authentication endpoints in FastAPI application."""

import io
import os
from pathlib import Path
import shutil
import tempfile
import unittest
import zipfile
from types import SimpleNamespace

import pytest
import yaml
from fastapi import HTTPException
from fastapi.testclient import TestClient

from testing.base import BaseTestCase
from api_server.app import app
import object_registry
import api_server.theaters as theaters
from testing.reference_images import mp3_bytes, png_bytes, wav_bytes
from services.adventure_service import AdventureAssets
from utils.config_loader import get_theater_default_config
from unittest.mock import AsyncMock, MagicMock, patch


def test_story_log_output_is_fresh_after_append(tmp_path: Path) -> None:
    from components.theater_manager import TheaterManager

    manager = TheaterManager(base_theaters_dir=tmp_path / "theaters")
    theater = manager.theater("story-log-test")
    theater.append_output_file("story_log.jsonl", '{"type":"user_action","action":"First"}\n')
    url = "/theaters/story-log-test/output/story_log.jsonl"
    with patch.object(object_registry, "theater_manager", manager), \
         patch.object(theaters, "_require_canvas_access_async", AsyncMock()), \
         TestClient(app) as client:
        first = client.get(url)
        assert first.status_code == 200
        assert first.headers["Cache-Control"] == "no-store"
        theater.append_output_file("story_log.jsonl", '{"type":"user_action","action":"Second"}\n')
        updated = client.get(url, headers={"If-Modified-Since": first.headers["last-modified"]})
        assert updated.status_code == 200
        assert '"Second"' in updated.text
        assert updated.headers["Cache-Control"] == "no-store"

        image = theater.output_dir() / "scene.jpg"
        image.write_bytes(b"scene")
        assert client.get("/theaters/story-log-test/output/scene.jpg").headers["Cache-Control"] == "private, max-age=3600"


@pytest.mark.parametrize("source", ["adventure", "folder", "zip"])
@pytest.mark.parametrize("game_filename", ["game.yaml", "game.yml", "game.json"])
@pytest.mark.parametrize("html_panel", [False, True])
def test_deployment_preserves_character_folders_and_game(tmp_path: Path, source: str, game_filename: str, html_panel: bool) -> None:
    from absl.testing import flagsaver
    from PIL import Image
    from components.theater_manager import TheaterManager
    from services.adventure_service import AdventureService
    from game_engine.game_state import GameAction, GameState
    from testing.game_fixtures import counter_definition, panel_definition

    manager = TheaterManager(base_theaters_dir=tmp_path / "theaters")
    adventures_root = tmp_path / "adventures"
    adventure_dir = adventures_root / "portrait-quest"
    image = png_bytes()
    second_portrait = io.BytesIO()
    Image.new("RGB", (1, 1), color="blue").save(second_portrait, format="PNG")
    assets = {
        "references/characters/Arthur Modella/1.png": image,
        "references/characters/Arthur Modella/2.png": second_portrait.getvalue(),
        "references/characters/Grim Vallos/1.png": image,
        "references/locations/forest.png": image,
        "lore/characters/arthur.txt": b"Arthur guards the forest.",
        "theater.yaml": b"live_agent:\n  special_instructions: Guide the quest.\n",
    }
    definition = panel_definition() if html_panel else counter_definition()
    assets["game/panel.html"] = b'<p data-panel-text="count"></p><button data-panel-action="increment">Add</button>'
    game_content = (
        definition.model_dump_json() if game_filename == "game.json"
        else yaml.safe_dump(definition.model_dump(mode="json"))
    )
    assets[f"game/{game_filename}"] = game_content.encode("utf-8")
    for relative_path, content in assets.items():
        destination = adventure_dir / relative_path
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_bytes(content)

    form = {"name": "Portrait Quest", "creation_mode": "adventure" if source == "adventure" else "folder"}
    files: list[tuple[str, tuple[str, bytes, str]]] = []
    if source == "adventure":
        form["preset_adventure_id"] = "portrait-quest"
    elif source == "folder":
        form["folder_theater_config_yaml"] = assets["theater.yaml"].decode("utf-8")
        files = [("asset_folder_files", (f"Portrait Quest/{path}", content, "application/octet-stream"))
                 for path, content in assets.items()]
    else:
        archive = io.BytesIO()
        with zipfile.ZipFile(archive, "w") as package:
            for path, content in assets.items():
                package.writestr(f"Portrait Quest/{path}", content)
        files = [("asset_zip", ("Portrait Quest.zip", archive.getvalue(), "application/zip"))]

    with flagsaver.flagsaver(testing_use_local=True), \
         patch.object(theaters, "get_current_user_async", AsyncMock(return_value={"id": 42})), \
         patch.object(object_registry, "theater_manager", manager), \
         patch.object(object_registry, "db", MagicMock()), \
         patch.object(theaters, "_export_canvas_theater_async", AsyncMock()), \
         patch.object(object_registry, "adventure_service", AdventureService(adventures_root)), \
         TestClient(app) as client:
        response = client.post("/api/theaters/create-and-deploy", data=form, files=files)

    assert response.status_code == 200, response.text
    theater_id = response.json()["theater_id"]
    deployed_dir = manager.theater(theater_id).directory()
    for path, content in assets.items():
        if path != "theater.yaml":
            assert (deployed_dir / path).read_bytes() == content
    assert response.json()["theater"]["status"] == "deployed"
    assert not (deployed_dir / "references/1.png").exists()
    assert not (deployed_dir / "references/2.png").exists()
    game = GameState(deployed_dir, MagicMock(), MagicMock())
    game.act(GameAction(name="add", arguments={"amount": 2}, revision=0))
    assert game.state == {"count": 2}


@pytest.mark.asyncio
async def test_theater_stamps_require_access_and_serve_nested_images(tmp_path: Path) -> None:
    from starlette.requests import Request
    from components.theater_manager import TheaterManager

    manager = TheaterManager(base_theaters_dir=tmp_path)
    manager.create_theater("Stamps", "stage", reference_files=[("stamps/tokens/hero.png", b"image")])
    request = Request({"type": "http", "headers": []})
    access = AsyncMock()
    with patch.object(theaters, "_require_canvas_access_async", access), patch.object(object_registry, "theater_manager", manager):
        stamps = await theaters.list_theater_stamps(request, "stage", join_key="KEY")
        assert stamps[0]["id"] == "theater:stage:tokens/hero.png"
        response = await theaters.serve_theater_stamp(request, "stage", "tokens/hero.png", join_key="KEY")
        assert Path(response.path).read_bytes() == b"image"
        access.assert_awaited_with(request, "stage", join_key="KEY")
        with pytest.raises(HTTPException) as invalid:
            await theaters.serve_theater_stamp(request, "stage", "../theater.json")
        assert invalid.value.status_code == 400
        with pytest.raises(HTTPException) as missing:
            await theaters.serve_theater_stamp(request, "stage", "missing.png")
        assert missing.value.status_code == 404
        access.side_effect = HTTPException(status_code=403, detail="Access denied")
        with pytest.raises(HTTPException) as denied:
            await theaters.list_theater_stamps(request, "stage")
        assert denied.value.status_code == 403
        with pytest.raises(HTTPException) as denied_image:
            await theaters.serve_theater_stamp(request, "stage", "tokens/hero.png")
        assert denied_image.value.status_code == 403


def test_theater_stamp_http_caching_and_revalidation(tmp_path: Path) -> None:
    from absl.testing import flagsaver
    from components.theater_manager import TheaterManager

    manager = TheaterManager(base_theaters_dir=tmp_path)
    manager.create_theater("Stamps", "cached-stage", reference_files=[("stamps/shovel.png", b"stamp-image")])
    url = "/theaters/cached-stage/stamps/shovel.png"
    access = AsyncMock()
    with flagsaver.flagsaver(testing_use_local=True), \
         patch.object(theaters, "_require_canvas_access_async", access), \
         patch.object(object_registry, "theater_manager", manager), TestClient(app) as client:
        initial = client.get(url)
        assert initial.status_code == 200
        assert initial.content == b"stamp-image"
        assert initial.headers["cache-control"] == "private, max-age=3600"
        assert initial.headers["vary"] == "Cookie"
        etag = initial.headers["etag"]
        last_modified = initial.headers["last-modified"]
        for headers in ({"If-None-Match": etag}, {"If-None-Match": f'"other", W/{etag}'}, {"If-Modified-Since": last_modified}):
            cached = client.get(url, headers=headers)
            assert cached.status_code == 304
            assert cached.content == b""
            assert cached.headers["cache-control"] == "private, max-age=3600"
            assert cached.headers["etag"] == etag
            assert cached.headers["vary"] == "Cookie"

        image = manager.theater("cached-stage").stamps_dir() / "shovel.png"
        image.write_bytes(b"updated-stamp-image")
        updated = client.get(url, headers={"If-None-Match": etag, "If-Modified-Since": last_modified})
        assert updated.status_code == 200
        assert updated.content == b"updated-stamp-image"
        assert updated.headers["etag"] != etag

        access.side_effect = HTTPException(status_code=403, detail="Access denied")
        denied = client.get(url, headers={"If-None-Match": updated.headers["etag"]})
        assert denied.status_code == 403


class TestTheaterAPI(BaseTestCase):

    def setUp(self):
        super().setUp()
        object_registry.FLAGS.allow_mock_payments = True
        object_registry.FLAGS.testing_use_local = True
        self._original_db_is_live = object_registry.db.is_live
        self._original_db_path = object_registry.db.db_path
        self.test_dir = tempfile.mkdtemp()
        object_registry.theater_manager.base_dir = Path(self.test_dir).resolve()
        object_registry.theater_manager.base_dir.mkdir(parents=True, exist_ok=True)
        self._original_repo_dir = object_registry.theater_repository._base_dir
        object_registry.theater_repository._base_dir = (Path(self.test_dir) / "repository").resolve()
        object_registry.theater_repository._base_dir.mkdir(parents=True, exist_ok=True)
        # The app module is already imported when these tests run, so switch its
        # shared manager to the local database selected by the testing flag.
        object_registry.db.is_live = False
        object_registry.db.db_path = Path(self.test_dir) / "test_api_deployer.db"
        object_registry.db._init_db()
        self.client = TestClient(app)

    def tearDown(self):
        object_registry.FLAGS.allow_mock_payments = False
        object_registry.FLAGS.testing_use_local = False
        object_registry.db.close()
        object_registry.db.is_live = self._original_db_is_live
        object_registry.db.db_path = self._original_db_path
        object_registry.theater_repository._base_dir = self._original_repo_dir
        shutil.rmtree(self.test_dir, ignore_errors=True)

    def test_root_and_join_serves_splash_page(self) -> None:
        response = self.client.get("/")
        self.assertEqual(response.status_code, 200)
        self.assertIn("Join a Live Story Theater", response.text)
        self.assertIn("Narratron", response.text)
        self.assertIn("Start an adventure", response.text)

        join_response = self.client.get("/join")
        self.assertEqual(join_response.status_code, 200)
        self.assertIn("Join a Live Story Theater", join_response.text)
        self.assertIn('href="/docs"', join_response.text)
        self.assertIn('id="userAccountBar"', join_response.text)
        self.assertIn("openAuthModal('login')", join_response.text)
        self.assertIn("auth-flow.js", join_response.text)

    def test_deploy_page(self) -> None:
        response = self.client.get("/deploy")
        self.assertEqual(response.status_code, 200)
        self.assertIn("Theater Deployer", response.text)
        self.assertIn("Deploy Theater", response.text)
        self.assertIn("Fresh Canvas", response.text)
        self.assertIn("New Adventure", response.text)
        self.assertIn("Enter Theater Builder", response.text)
        self.assertNotIn("Folder Package", response.text)
        self.assertNotIn("Configure with Assets", response.text)
        self.assertNotIn('id="pathCardIndividual"', response.text)
        self.assertNotIn('id="refFileInput"', response.text)
        self.assertIn('id="pathCardAdventure"', response.text)
        self.assertIn('id="cfgAdventureMode"', response.text)
        self.assertIn('id="theaterNameConfig"', response.text)
        self.assertIn('id="theaterName"', response.text)
        self.assertIn('/static/generated/pages/theater-creation.js', response.text)
        self.assertNotIn("<th>Status</th>", response.text)
        self.assertIn('href="/docs"', response.text)
        self.assertIn("pricingModal", response.text)
        self.assertIn("openPricingModal", response.text)

    def test_pricing_api_route(self):
        # Basic rates lookup
        response = self.client.get("/api/pricing")
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertIn("voice_credit_rate", data)
        self.assertIn("image_credit_rate", data)
        self.assertIn("storage_gb_daily_rate", data)
        self.assertIn("credits_per_usd", data)
        self.assertIn("usd_per_credit", data)
        self.assertEqual(data["credits_per_usd"], 20.0)

        # Calculation query params
        calc_res = self.client.get("/api/pricing?voice_minutes=30&images_created=10&gb_amount=2&days=30&usd_amount=10")
        self.assertEqual(calc_res.status_code, 200)
        calc_data = calc_res.json()
        self.assertIn("calculation", calc_data)
        calc = calc_data["calculation"]
        self.assertEqual(calc["usage_credits"], 40.0)
        self.assertAlmostEqual(calc["storage_credits"], 1.98, places=2)
        self.assertEqual(calc["usd_credits"], 200.0)

        calls_res = self.client.get("/api/pricing?live_agent_tool_calls=100")
        self.assertEqual(calls_res.status_code, 200)
        self.assertEqual(calls_res.json()["live_agent_tool_call_credit_rate"], 0.15)
        self.assertAlmostEqual(calls_res.json()["calculation"]["usage_credits"], 15.0)
        self.assertEqual(self.client.get("/api/pricing?live_agent_tool_calls=-1").status_code, 400)

        # Negative query param validation
        bad_res = self.client.get("/api/pricing?voice_minutes=-5")
        self.assertEqual(bad_res.status_code, 400)
        self.assertIn("voice_minutes must be non-negative", bad_res.json()["detail"])

    def test_docs_about_page_renders_about_markdown(self):
        response = self.client.get("/docs/about")
        self.assertEqual(response.status_code, 200)
        self.assertIn("Narratron Information Page", response.text)
        self.assertIn("Frequently Asked Questions", response.text)
        self.assertIn("About the (Original) Developer", response.text)
        self.assertIn("Sidd", response.text)

    def test_canvas_page(self):
        owner = object_registry.db.register_user("canvas_owner", "canvas-owner@example.com", "Password123")
        object_registry.db.add_user_credits(owner["id"], 50.0, 2.5)
        self.assertTrue(object_registry.db.record_deployment("test_theater", owner["id"], "KEY-CANVAS", cost=5.0))

        response = self.client.get("/canvas?theater_id=test_theater")
        self.assertEqual(response.status_code, 403)

        response = self.client.get(
            "/canvas?theater_id=test_theater&join_key=KEY-CANVAS",
            follow_redirects=False,
        )
        self.assertEqual(response.status_code, 303)
        self.assertNotIn("join_key", response.headers["location"])

        response = self.client.get("/canvas?theater_id=test_theater")
        self.assertEqual(response.status_code, 200)
        self.assertIn("Narratron Canvas", response.text)

    def test_canvas_data_endpoints_require_canvas_access(self):
        owner = object_registry.db.register_user("canvas_api_owner", "canvas-api-owner@example.com", "Password123")
        object_registry.db.add_user_credits(owner["id"], 50.0, 2.5)
        self.assertTrue(object_registry.db.record_deployment("protected_theater", owner["id"], "KEY-PROTECTED", cost=5.0))

        self.assertEqual(
            self.client.get("/api/latest?theater_id=protected_theater").status_code,
            403,
        )
        self.client.get(
            "/canvas?theater_id=protected_theater&join_key=KEY-PROTECTED",
            follow_redirects=False,
        )
        self.assertEqual(
            self.client.get("/api/latest?theater_id=protected_theater").status_code,
            200,
        )

    def test_theater_config_api_get_and_post(self) -> None:
        owner = object_registry.db.register_user("config_owner", "config-owner@example.com", "Password123")
        object_registry.db.add_user_credits(owner["id"], 50.0, 2.5)
        self.assertTrue(object_registry.db.record_deployment("config_theater", owner["id"], "KEY-CONFIG", cost=5.0))

        # Access canvas to grant canvas_access cookie
        self.client.get(
            "/canvas?theater_id=config_theater&join_key=KEY-CONFIG",
            follow_redirects=False,
        )

        # 1. GET config
        get_res = self.client.get("/api/theaters/config_theater/config")
        self.assertEqual(get_res.status_code, 200)
        data = get_res.json()
        self.assertIn("config_yaml", data)
        self.assertEqual(data["theater_id"], "config_theater")

        # 1b. Join-key-only POST is rejected; saving config requires owner auth
        unauth_post = self.client.post(
            "/api/theaters/config_theater/config",
            json={"config_yaml": "agent:\n  name: Unauthorized\n"},
        )
        self.assertEqual(unauth_post.status_code, 401)

        login_res = self.client.post(
            "/api/auth/login",
            json={"username_or_email": "config_owner", "password": "Password123"},
        )
        self.assertEqual(login_res.status_code, 200)

        # 2. POST invalid YAML
        bad_post = self.client.post(
            "/api/theaters/config_theater/config",
            json={"config_yaml": "invalid: yaml: : :"}
        )
        self.assertEqual(bad_post.status_code, 400)

        # 3. POST valid YAML
        new_yaml = """agent:
  name: TestAgent
  cooldown: 5
"""
        post_res = self.client.post(
            "/api/theaters/config_theater/config",
            json={"config_yaml": new_yaml}
        )
        self.assertEqual(post_res.status_code, 200)
        res_json = post_res.json()
        self.assertEqual(res_json["status"], "ok")
        self.assertIn("Restart to apply configs", res_json["message"])

        # 4. Verify file on disk
        yaml_disk_path = object_registry.theater_manager.base_dir / "config_theater" / "theater.yaml"
        self.assertTrue(yaml_disk_path.exists())
        self.assertEqual(yaml_disk_path.read_text(encoding="utf-8"), new_yaml)

        # 5. Test format-yaml endpoint
        fmt_valid = self.client.post("/api/theaters/format-yaml", json={"config_yaml": "agent:\n  name: FormatTest\n"})
        self.assertEqual(fmt_valid.status_code, 200)
        self.assertIn("formatted_yaml", fmt_valid.json())

        fmt_invalid = self.client.post("/api/theaters/format-yaml", json={"config_yaml": "invalid: yaml: :"})
        self.assertEqual(fmt_invalid.status_code, 400)

    def test_retitle_theater(self):
        owner = object_registry.db.register_user("retitle_owner", "retitle-owner@example.com", "Password123")
        _other = object_registry.db.register_user("other_user", "other-user@example.com", "Password123")
        object_registry.db.add_user_credits(owner["id"], 50.0, 2.5)

        # Login as owner
        login_res = self.client.post("/api/auth/login", json={"username_or_email": "retitle_owner", "password": "Password123"})
        self.assertEqual(login_res.status_code, 200)

        # Deploy a theater as owner
        deploy_res = self.client.post(
            "/api/theaters/create-and-deploy",
            data={"name": "Original Theater Title", "creation_mode": "blank"}
        )
        self.assertEqual(deploy_res.status_code, 200)
        tid = deploy_res.json()["theater_id"]

        # 1. Owner retitles theater
        retitle_res = self.client.post(f"/api/theaters/{tid}/retitle", json={"name": "Renamed Epic Theater"})
        self.assertEqual(retitle_res.status_code, 200)
        self.assertEqual(retitle_res.json()["name"], "Renamed Epic Theater")

        # Verify disk metadata updated
        meta = object_registry.theater_manager.get_theater(tid)
        self.assertIsNotNone(meta)
        self.assertEqual(meta.name, "Renamed Epic Theater")

        # 2. Retitle with empty name should fail (400)
        bad_retitle = self.client.post(f"/api/theaters/{tid}/retitle", json={"name": "  "})
        self.assertEqual(bad_retitle.status_code, 400)

        # 3. Non-owner cannot retitle
        self.client.post("/api/auth/login", json={"username_or_email": "other_user", "password": "Password123"})
        forbidden_res = self.client.post(f"/api/theaters/{tid}/retitle", json={"name": "Hacked Title"})
        self.assertEqual(forbidden_res.status_code, 403)

    def test_default_config_exposes_agent_defaults(self):
        response = self.client.get("/api/theaters/default-config")
        self.assertEqual(response.status_code, 200)
        config = yaml.safe_load(response.json()["config_yaml"])
        self.assertEqual(config["visuals"]["style"], get_theater_default_config()["visuals"]["style"])
        self.assertEqual(
            config["live_agent"]["special_instructions"],
            get_theater_default_config()["live_agent"]["special_instructions"],
        )

    def test_auth_registration_and_login_flow(self):
        # Register
        reg_res = self.client.post("/api/auth/register", json={
            "age_attested": True,
            "username": "api_user",
            "email": "api@example.com",
            "password": "Password123"
        })
        self.assertEqual(reg_res.status_code, 200)
        self.assertIn("auth_token", reg_res.cookies)

        # Check /api/auth/me
        me_res = self.client.get("/api/auth/me")
        self.assertEqual(me_res.status_code, 200)
        self.assertTrue(me_res.json()["authenticated"])
        self.assertEqual(me_res.json()["user"]["username"], "api_user")

    def test_create_and_deploy_theater_with_join_key(self):
        # Register and log in
        reg_res = self.client.post("/api/auth/register", json={
            "age_attested": True,
            "username": "creator_user",
            "email": "creator@example.com",
            "password": "Password123"
        })
        self.assertEqual(reg_res.status_code, 200)

        ref_file = ("hero.png", io.BytesIO(png_bytes()), "image/png")
        track_file = ("ambient_01.mp3", io.BytesIO(mp3_bytes()), "audio/mpeg")

        response = self.client.post(
            "/api/theaters/create-and-deploy",
            data={"name": "Integration Test Theater", "agent_style": "storybook watercolor", "agent_special_instructions": "Be concise."},
            files=[
                ("reference_files", ref_file),
                ("playlist_ambient", track_file),
            ],
        )

        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data["status"], "ok")
        theater_id = data["theater_id"]
        join_key = data["theater"]["join_key"]
        self.assertIsNotNone(theater_id)
        self.assertIsNotNone(join_key)
        config = object_registry.theater_manager.theater(theater_id).config()
        self.assertEqual(config["image_generation"]["style"], "storybook watercolor")
        self.assertEqual(config["live_agent"]["special_instructions"], "Be concise.")

        # Test resolving join key
        res_key = self.client.post("/api/theaters/resolve-join-key", json={"join_key": join_key})
        self.assertEqual(res_key.status_code, 200)
        self.assertEqual(res_key.json()["theater_id"], theater_id)

        # Test destroying theater by owner
        del_res = self.client.delete(f"/api/theaters/{theater_id}")
        self.assertEqual(del_res.status_code, 200)
        self.assertEqual(del_res.json()["status"], "ok")

    def test_get_theater_reuses_access_validation_deployment(self):
        """The metadata endpoint must not look up its deployment twice."""
        reg_res = self.client.post("/api/auth/register", json={
            "age_attested": True,
            "username": "single_lookup_owner",
            "email": "single-lookup@example.com",
            "password": "Password123",
        })
        self.assertEqual(reg_res.status_code, 200)
        create_res = self.client.post(
            "/api/theaters/create-and-deploy",
            data={"name": "Single Lookup Theater"},
        )
        self.assertEqual(create_res.status_code, 200)
        theater_id = create_res.json()["theater_id"]

        theaters.theater_access_cache.clear()
        with patch.object(
            object_registry.db, "get_deployment", wraps=object_registry.db.get_deployment
        ) as get_deployment:
            response = self.client.get(f"/api/theaters/{theater_id}")

        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()["metadata"]["is_owner"])
        get_deployment.assert_called_once_with(theater_id)

    def test_feature_flags_forwarded_to_theater_config(self):
        self.client.post("/api/auth/register", json={
            "age_attested": True,
            "username": "flags_user",
            "email": "flags@example.com",
            "password": "Password123",
        })
        response = self.client.post(
            "/api/theaters/create-and-deploy",
            data={
                "name": "Feature Flags Theater",
                "use_generated_music": "true",
                "enable_sound_effects": "true",
                "enable_scene_animations": "true",
                "enable_interactive_canvas": "true",
                "enable_adventure_mode": "true",
            },
        )
        self.assertEqual(response.status_code, 200)
        theater_id = response.json()["theater_id"]
        config = object_registry.theater_manager.theater(theater_id).config()
        self.assertTrue(config["music"]["use_generated_music"])
        self.assertTrue(config["sound_effects"]["enabled"])
        self.assertTrue(config["animation"]["generation_enabled"])
        self.assertTrue(config["interactive_canvas"]["enabled"])
        self.assertTrue(config["story_planning"]["adventure_mode"])

    def test_image_generation_can_be_disabled_while_creating_a_theater(self):
        self.client.post("/api/auth/register", json={
            "age_attested": True,
            "username": "asset_coordinator",
            "email": "asset-coordinator@example.com",
            "password": "Password123",
        })
        response = self.client.post(
            "/api/theaters/create-and-deploy",
            data={
                "name": "Preplanned Assets Theater",
                "enable_image_generation": "false",
            },
        )
        self.assertEqual(response.status_code, 200)
        theater_id = response.json()["theater_id"]
        config = object_registry.theater_manager.theater(theater_id).config()
        self.assertFalse(config["image_generation"]["enabled"])

    def test_feature_flags_default_to_false_when_omitted(self):
        self.client.post("/api/auth/register", json={
            "age_attested": True,
            "username": "flags_default_user",
            "email": "flags-default@example.com",
            "password": "Password123",
        })
        response = self.client.post(
            "/api/theaters/create-and-deploy",
            data={"name": "No Flags Theater"},
        )
        self.assertEqual(response.status_code, 200)
        theater_id = response.json()["theater_id"]
        config = object_registry.theater_manager.theater(theater_id).config()
        self.assertFalse(config["music"]["use_generated_music"])
        self.assertFalse(config["sound_effects"]["enabled"])
        self.assertFalse(config["animation"]["generation_enabled"])
        self.assertFalse(config["interactive_canvas"]["enabled"])
        self.assertFalse(config["story_planning"]["adventure_mode"])
        self.assertTrue(config["image_generation"]["enabled"])

    def test_story_planning_style_is_saved_for_adventure_mode(self):
        self.client.post("/api/auth/register", json={
            "age_attested": True,
            "username": "style_user",
            "email": "style@example.com",
            "password": "Password123",
        })
        response = self.client.post(
            "/api/theaters/create-and-deploy",
            data={
                "name": "Hard Adventure",
                "creation_mode": "adventure",
                "story_planning_style": "harsh and unforgiving, but never arbitrary",
            },
        )
        self.assertEqual(response.status_code, 200)
        theater_id = response.json()["theater_id"]
        config = object_registry.theater_manager.theater(theater_id).config()
        self.assertEqual(config["story_planning"]["style"], "harsh and unforgiving, but never arbitrary")

    def test_folder_upload_requires_theater_yaml(self):
        self.client.post("/api/auth/register", json={
            "age_attested": True,
            "username": "folder_config_user",
            "email": "folder-config@example.com",
            "password": "Password123",
        })
        response = self.client.post(
            "/api/theaters/create-and-deploy",
            data={"name": "Incomplete Folder", "creation_mode": "folder"},
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn("theater.yaml", response.json()["detail"])

    def test_quick_deploy_adds_default_story_track(self):
        self.client.post("/api/auth/register", json={
            "age_attested": True,
            "username": "quick_deploy_user",
            "email": "quick-deploy@example.com",
            "password": "Password123",
        })
        response = self.client.post(
            "/api/theaters/create-and-deploy",
            data={"name": "Quick Theater", "creation_mode": "blank"},
        )
        self.assertEqual(response.status_code, 200)
        theater_id = response.json()["theater_id"]
        track = object_registry.theater_manager.theater(theater_id).playlists_dir() / "default" / "new_story.mp3"
        self.assertTrue(track.is_file())

    def test_created_theater_yaml_does_not_contain_app_yaml_fields(self):
        self.client.post("/api/auth/register", json={
            "age_attested": True,
            "username": "clean_config_user",
            "email": "clean-config@example.com",
            "password": "Password123",
        })
        response = self.client.post(
            "/api/theaters/create-and-deploy",
            data={"name": "Clean Config Theater", "creation_mode": "blank"},
        )
        self.assertEqual(response.status_code, 200)
        theater_id = response.json()["theater_id"]
        yaml_disk_path = object_registry.theater_manager.theater(theater_id).directory() / "theater.yaml"
        self.assertTrue(yaml_disk_path.is_file())
        saved_yaml_data = yaml.safe_load(yaml_disk_path.read_text(encoding="utf-8"))
        # Operational app.yaml fields should not be saved in theater.yaml
        self.assertNotIn("model", saved_yaml_data.get("visuals", {}))
        self.assertNotIn("model_id", saved_yaml_data.get("live_agent", {}))
        self.assertNotIn("live_tool_budget", saved_yaml_data.get("live_agent", {}))
        self.assertNotIn("text_model", saved_yaml_data.get("animation", {}))

    def test_adventure_creation_mode_enables_adventure_story_planning(self):
        self.client.post("/api/auth/register", json={
            "age_attested": True,
            "username": "adventure_user",
            "email": "adventure@example.com",
            "password": "Password123",
        })
        response = self.client.post(
            "/api/theaters/create-and-deploy",
            data={"name": "Adventure Theater", "creation_mode": "adventure"},
        )
        self.assertEqual(response.status_code, 200)
        theater_id = response.json()["theater_id"]
        theater = object_registry.theater_manager.theater(theater_id)
        config = theater.config()
        self.assertTrue(config["story_planning"]["adventure_mode"])
        self.assertFalse((theater.directory() / "playlists" / "default" / "new_story.mp3").is_file())

    def test_launch_adventure_from_adventures_page_or_deploy_does_not_attach_default_playlist(self):
        self.client.post("/api/auth/register", json={
            "age_attested": True,
            "username": "adv_launcher",
            "email": "adv_launcher@example.com",
            "password": "Password123",
        })
        # Simulate launching from adventures/ page
        response = self.client.post(
            "/api/theaters/create-and-deploy",
            data={
                "name": "Overlords Assistant",
                "creation_mode": "adventure",
                "preset_adventure_id": "the-overlords-assistant",
                "enable_adventure_mode": "true",
            },
        )
        self.assertEqual(response.status_code, 200)
        theater_id = response.json()["theater_id"]
        theater = object_registry.theater_manager.theater(theater_id)
        self.assertFalse((theater.playlists_dir() / "default").exists())
        self.assertEqual(theater.manager.get_theater_playlists(theater_id), {})

        # Simulate launching from deploy/ page with adventure path
        response_deploy = self.client.post(
            "/api/theaters/create-and-deploy",
            data={
                "name": "Custom Deploy Adventure",
                "creation_mode": "adventure",
                "enable_adventure_mode": "true",
            },
        )
        self.assertEqual(response_deploy.status_code, 200)
        deploy_theater_id = response_deploy.json()["theater_id"]
        deploy_theater = object_registry.theater_manager.theater(deploy_theater_id)
        self.assertFalse((deploy_theater.playlists_dir() / "default").exists())

    def test_adventure_preset_theater_yaml_not_overridden_by_defaults(self):
        from services.adventure_service import AdventureService
        adv_service = AdventureService(Path(__file__).parent.parent / "adventures")
        with patch.object(object_registry, "adventure_service", adv_service):
            self.client.post("/api/auth/register", json={
                "age_attested": True,
                "username": "archive_player",
                "email": "archive_player@example.com",
                "password": "Password123",
            })
            # Simulate quick-launch from /adventures page (omits use_generated_music)
            response = self.client.post(
                "/api/theaters/create-and-deploy",
                data={
                    "name": "The Clockwork Archive",
                    "creation_mode": "adventure",
                    "preset_adventure_id": "example-adventure",
                    "enable_adventure_mode": "true",
                },
            )
            self.assertEqual(response.status_code, 200)
            theater_id = response.json()["theater_id"]
            config = object_registry.theater_manager.theater(theater_id).config()

            # theater_default.yaml has music: use_generated_music: false, but example-adventure has true
            self.assertTrue(config["music"]["use_generated_music"])
            # theater_default.yaml has visuals: cycle_length: 9, but example-adventure has 6
            self.assertEqual(config["visuals"]["cycle_length"], 6)
            # theater_default.yaml has image_generation: cooldown_duration: 9, but example-adventure has 10
            self.assertEqual(config["image_generation"]["cooldown_duration"], 10)

            details = self.client.get(f"/api/theaters/{theater_id}")
            self.assertEqual(
                details.json()["metadata"]["config"]["avatar"],
                {"enabled": True, "package": "light-cube"},
            )
            avatar_url = f"/theaters/{theater_id}/avatars/light-cube"
            manifest = self.client.get(f"{avatar_url}/avatar.json")
            self.assertEqual(manifest.json()["actions"][0]["clip"], "SlowTurn")
            model = self.client.get(f"{avatar_url}/model.glb")
            self.assertEqual(model.headers["content-type"], "model/gltf-binary")
            self.assertEqual(model.content[:4], b"glTF")
            self.assertEqual(self.client.get(f"{avatar_url}/preview.webp").headers["content-type"], "image/webp")
            dust_vert = self.client.get(f"{avatar_url}/shaders/dust.vert")
            self.assertEqual(dust_vert.status_code, 200)
            self.assertIn("text/plain", dust_vert.headers["content-type"])
            self.assertIn("viewDirection", dust_vert.text)
            dust_frag = self.client.get(f"{avatar_url}/shaders/dust.frag")
            self.assertEqual(dust_frag.status_code, 200)
            self.assertIn("sparkStrength", dust_frag.text)
            self.assertEqual(self.client.get(f"{avatar_url}/shaders/other.js").status_code, 404)
            self.assertEqual(self.client.get(f"{avatar_url}/theater.yaml").status_code, 404)
            self.assertIn(TestClient(app).get(f"{avatar_url}/model.glb").status_code, (401, 403, 404))

            # Simulate deploying from /deploy page where hidden form toggles send "false"
            response_deploy = self.client.post(
                "/api/theaters/create-and-deploy",
                data={
                    "name": "The Clockwork Archive via Deploy",
                    "creation_mode": "adventure",
                    "preset_adventure_id": "example-adventure",
                    "enable_adventure_mode": "true",
                    "use_generated_music": "false",
                    "enable_image_generation": "false",
                },
            )
            self.assertEqual(response_deploy.status_code, 200)
            deploy_theater_id = response_deploy.json()["theater_id"]
            deploy_config = object_registry.theater_manager.theater(deploy_theater_id).config()
            self.assertTrue(deploy_config["music"]["use_generated_music"])
            self.assertEqual(deploy_config["visuals"]["cycle_length"], 6)
            self.assertEqual(deploy_config["image_generation"]["cooldown_duration"], 10)

    def test_create_and_deploy_theater_with_advanced_config_direct(self):
        self.client.post("/api/auth/register", json={
            "age_attested": True,
            "username": "adv_config_user",
            "email": "adv_config@example.com",
            "password": "Password123",
        })
        custom_yaml = """
live_agent:
  style: cyberpunk noir detective
  special_instructions: speak in terse radio jargon
music:
  use_generated_music: true
"""
        response = self.client.post(
            "/api/theaters/create-and-deploy",
            data={
                "name": "Advanced Config Theater",
                "advanced_config": custom_yaml,
            },
        )
        self.assertEqual(response.status_code, 200)
        theater_id = response.json()["theater_id"]
        config = object_registry.theater_manager.theater(theater_id).config()
        self.assertEqual(config["live_agent"]["style"], "cyberpunk noir detective")
        self.assertEqual(config["live_agent"]["special_instructions"], "speak in terse radio jargon")
        self.assertTrue(config["music"]["use_generated_music"])

    def test_create_and_deploy_theater_with_invalid_advanced_config(self):
        self.client.post("/api/auth/register", json={
            "age_attested": True,
            "username": "bad_adv_user",
            "email": "bad_adv@example.com",
            "password": "Password123",
        })
        response = self.client.post(
            "/api/theaters/create-and-deploy",
            data={
                "name": "Bad Config Theater",
                "advanced_config": "not_valid_yaml: [unclosed list",
            },
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn("Invalid theater configuration", response.json()["detail"])

    def test_theater_output_route_uses_theater_bound_output_directory(self):
        reg_res = self.client.post("/api/auth/register", json={
            "age_attested": True,
            "username": "output_tester",
            "email": "output@example.com",
            "password": "Password123",
        })
        self.assertEqual(reg_res.status_code, 200)

        create_res = self.client.post(
            "/api/theaters/create-and-deploy",
            data={"name": "Output Route Test Theater"},
        )
        self.assertEqual(create_res.status_code, 200)
        theater_id = create_res.json()["theater_id"]
        output_file = object_registry.theater_manager.theater(theater_id).output_dir() / "test-image.jpg"
        output_file.write_bytes(b"test-image")

        response = self.client.get(f"/theaters/{theater_id}/output/test-image.jpg")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.content, b"test-image")

    def test_serve_theater_output_webp_lower_quality(self) -> None:
        from PIL import Image

        reg_res = self.client.post("/api/auth/register", json={
            "age_attested": True,
            "username": "webp_qual_tester",
            "email": "webp_qual@example.com",
            "password": "Password123",
        })
        self.assertEqual(reg_res.status_code, 200)

        create_res = self.client.post(
            "/api/theaters/create-and-deploy",
            data={"name": "WebP Quality Route Test Theater"},
        )
        self.assertEqual(create_res.status_code, 200)
        theater_id = create_res.json()["theater_id"]

        # Create a detailed image and save as high-quality WebP
        th = object_registry.theater_manager.theater(theater_id)
        output_file = th.output_dir() / "scene.webp"
        im = Image.new("RGB", (100, 100))
        for x in range(100):
            for y in range(100):
                im.putpixel((x, y), ((x * 7) % 256, (y * 11) % 256, ((x + y) * 13) % 256))
        im.save(output_file, format="WEBP", quality=95)
        high_quality_size = output_file.stat().st_size

        # 1. Fetching without quality returns full quality
        resp_full = self.client.get(f"/theaters/{theater_id}/output/scene.webp")
        self.assertEqual(resp_full.status_code, 200)
        self.assertEqual(len(resp_full.content), high_quality_size)

        # 2. Fetching with quality=low returns lower quality (smaller payload)
        resp_low = self.client.get(f"/theaters/{theater_id}/output/scene.webp?quality=low")
        self.assertEqual(resp_low.status_code, 200)
        self.assertLess(len(resp_low.content), high_quality_size)
        self.assertEqual(resp_low.headers.get("content-type"), "image/webp")

        # 3. Cache directory contains the low quality WebP file
        cache_files = list((th.artifacts_dir() / "cache" / "images").glob("*.webp"))
        self.assertGreaterEqual(len(cache_files), 1)

        # 4. Reference route also supports quality=low
        ref_file = th.references_dir() / "ref.webp"
        ref_file.parent.mkdir(parents=True, exist_ok=True)
        im.save(ref_file, format="WEBP", quality=95)
        resp_ref_low = self.client.get(f"/theaters/{theater_id}/references/ref.webp?quality=low")
        self.assertEqual(resp_ref_low.status_code, 200)
        self.assertLess(len(resp_ref_low.content), ref_file.stat().st_size)


    def test_theater_owner_can_toggle_viewer_collaboration(self):
        reg_res = self.client.post("/api/auth/register", json={
            "age_attested": True,
            "username": "collab_owner",
            "email": "collab@example.com",
            "password": "Password123",
        })
        self.assertEqual(reg_res.status_code, 200)

        create_res = self.client.post(
            "/api/theaters/create-and-deploy",
            data={"name": "Collaboration Test Theater"},
        )
        self.assertEqual(create_res.status_code, 200)
        theater_id = create_res.json()["theater_id"]

        response = self.client.post(
            f"/api/theaters/{theater_id}/collab",
            json={"enabled": True},
        )
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()["viewer_collab_enabled"])
        self.assertTrue(object_registry.canvas_states.get(theater_id).ui.viewer_collab_enabled)

    def test_active_orator_baton_holder_can_toggle_collaboration_but_owner_cannot_after_handover(self) -> None:
        owner_client = self.client
        reg_res = owner_client.post("/api/auth/register", json={
            "age_attested": True,
            "username": "baton_owner",
            "email": "baton_owner@example.com",
            "password": "Password123",
        })
        self.assertEqual(reg_res.status_code, 200)

        create_res = owner_client.post(
            "/api/theaters/create-and-deploy",
            data={"name": "Collaboration Baton Theater"},
        )
        self.assertEqual(create_res.status_code, 200)
        theater_id = create_res.json()["theater_id"]

        # Owner is initial active orator
        response = owner_client.post(
            f"/api/theaters/{theater_id}/collab",
            json={"enabled": True},
        )
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()["viewer_collab_enabled"])

        # Register a second user (collaborator)
        orator_client = TestClient(app)
        reg_orator = orator_client.post("/api/auth/register", json={
            "age_attested": True,
            "username": "baton_orator",
            "email": "baton_orator@example.com",
            "password": "Password123",
        })
        self.assertEqual(reg_orator.status_code, 200)
        orator_id = reg_orator.json()["user"]["id"]

        # Owner adds contributor and hands over the baton
        add_contrib_res = owner_client.post(
            f"/api/theaters/{theater_id}/baton/contributors",
            json={"target_user_id": orator_id},
        )
        self.assertEqual(add_contrib_res.status_code, 200)

        req_baton_res = owner_client.post(
            f"/api/theaters/{theater_id}/baton/request",
            json={"target_user_id": orator_id},
        )
        self.assertEqual(req_baton_res.status_code, 200)

        accept_res = orator_client.post(
            f"/api/theaters/{theater_id}/baton/accept",
        )
        self.assertEqual(accept_res.status_code, 200)

        # Baton holder is now the active orator and can toggle collaboration
        collab_toggle_res = orator_client.post(
            f"/api/theaters/{theater_id}/collab",
            json={"enabled": False},
        )
        self.assertEqual(collab_toggle_res.status_code, 200)
        self.assertFalse(collab_toggle_res.json()["viewer_collab_enabled"])
        self.assertFalse(object_registry.canvas_states.get(theater_id).ui.viewer_collab_enabled)

        # Owner is no longer active orator and gets 403 Forbidden
        owner_toggle_res = owner_client.post(
            f"/api/theaters/{theater_id}/collab",
            json={"enabled": True},
        )
        self.assertEqual(owner_toggle_res.status_code, 403)
        self.assertEqual(owner_toggle_res.json()["detail"], "Only the active orator can change collaboration mode.")

        # Owner takes back the baton
        takeback_res = owner_client.post(
            f"/api/theaters/{theater_id}/baton/takeback",
        )
        self.assertEqual(takeback_res.status_code, 200)

        # Owner is active orator again and can toggle collaboration
        owner_toggle_res2 = owner_client.post(
            f"/api/theaters/{theater_id}/collab",
            json={"enabled": True},
        )
        self.assertEqual(owner_toggle_res2.status_code, 200)
        self.assertTrue(owner_toggle_res2.json()["viewer_collab_enabled"])
        self.assertTrue(object_registry.canvas_states.get(theater_id).ui.viewer_collab_enabled)

        # Former active orator now gets 403 Forbidden
        orator_toggle_res2 = orator_client.post(
            f"/api/theaters/{theater_id}/collab",
            json={"enabled": False},
        )
        self.assertEqual(orator_toggle_res2.status_code, 403)
        self.assertEqual(orator_toggle_res2.json()["detail"], "Only the active orator can change collaboration mode.")

    def test_destroy_theater_not_on_disk(self):
        reg_res = self.client.post("/api/auth/register", json={
            "age_attested": True,
            "username": "db_delete_user",
            "email": "db_delete@example.com",
            "password": "Password123"
        })
        self.assertEqual(reg_res.status_code, 200)

        response = self.client.post(
            "/api/theaters/create-and-deploy",
            data={"name": "DB Only Theater", "style": "cyberpunk"},
        )
        self.assertEqual(response.status_code, 200)
        theater_id = response.json()["theater_id"]

        # Simulate theater not being on disk (e.g. not launched recently / cold server)
        import shutil
        t_dir = object_registry.theater_manager.theater(theater_id).directory()
        if t_dir.exists():
            shutil.rmtree(t_dir)

        self.assertFalse(t_dir.exists())

        # Attempt deleting theater
        del_res = self.client.delete(f"/api/theaters/{theater_id}")
        self.assertEqual(del_res.status_code, 200)
        self.assertEqual(del_res.json()["status"], "ok")

        # Verify deployment is removed from DB
        self.assertIsNone(object_registry.db.get_deployment(theater_id))

    def test_destroy_theater_stops_agent_session_first(self) -> None:
        reg_res = self.client.post("/api/auth/register", json={
            "age_attested": True,
            "username": "stop_agent_user",
            "email": "stop_agent@example.com",
            "password": "Password123"
        })
        self.assertEqual(reg_res.status_code, 200)

        response = self.client.post(
            "/api/theaters/create-and-deploy",
            data={"name": "Stop Session Test Theater", "style": "cyberpunk"},
        )
        self.assertEqual(response.status_code, 200)
        theater_id = response.json()["theater_id"]

        call_order: list[str] = []
        original_stop_session = object_registry.live_agent_manager.stop_session
        original_destroy_theater = object_registry.theater_manager.destroy_theater

        def spy_stop_session(theater_id: str) -> bool:
            call_order.append("stop_session")
            return original_stop_session(theater_id=theater_id)

        def spy_destroy_theater(theater_id: str) -> bool:
            call_order.append("destroy_theater")
            return original_destroy_theater(theater_id)

        with patch.object(object_registry.live_agent_manager, "stop_session", side_effect=spy_stop_session) as mock_stop, \
             patch.object(object_registry.theater_manager, "destroy_theater", side_effect=spy_destroy_theater) as mock_destroy:
            del_res = self.client.delete(f"/api/theaters/{theater_id}")
            self.assertEqual(del_res.status_code, 200)
            mock_stop.assert_called_once_with(theater_id=theater_id)
            mock_destroy.assert_called_once_with(theater_id)
            self.assertEqual(call_order, ["stop_session", "destroy_theater"])

    def test_destroy_theater_rejects_encoded_dot_segments(self):
        reg_res = self.client.post("/api/auth/register", json={
            "age_attested": True,
            "username": "dot_user",
            "email": "dot_user@example.com",
            "password": "Password123"
        })
        self.assertEqual(reg_res.status_code, 200)

        with patch("shutil.rmtree") as mock_rmtree:
            res1 = self.client.delete("/api/theaters/%2e%2e")
            self.assertEqual(res1.status_code, 400)

            res2 = self.client.delete("/api/theaters/%252e%252e")
            self.assertEqual(res2.status_code, 400)

            mock_rmtree.assert_not_called()

    def test_destroy_theater_rejects_windows_separators_and_drives(self):
        reg_res = self.client.post("/api/auth/register", json={
            "age_attested": True,
            "username": "win_sep_user",
            "email": "win_sep@example.com",
            "password": "Password123"
        })
        self.assertEqual(reg_res.status_code, 200)

        with patch("shutil.rmtree") as mock_rmtree:
            res1 = self.client.delete("/api/theaters/C:outside")
            self.assertEqual(res1.status_code, 400)

            res2 = self.client.delete("/api/theaters/nested%5cname")
            self.assertEqual(res2.status_code, 400)

            res3 = self.client.delete("/api/theaters/..%5coutside")
            self.assertEqual(res3.status_code, 400)

            # Slashes in path segment are rejected by routing (404) or handler (400)
            res4 = self.client.delete("/api/theaters/nested%2fname")
            self.assertIn(res4.status_code, (400, 404))

            mock_rmtree.assert_not_called()

    def test_destroy_theater_rejects_missing_deployment(self):
        reg_res = self.client.post("/api/auth/register", json={
            "age_attested": True,
            "username": "missing_dep_user",
            "email": "missing_dep@example.com",
            "password": "Password123"
        })
        self.assertEqual(reg_res.status_code, 200)

        with patch("shutil.rmtree") as mock_rmtree:
            res = self.client.delete("/api/theaters/nonexistent-theater")
            self.assertEqual(res.status_code, 404)
            mock_rmtree.assert_not_called()

    def test_destroy_theater_rejects_other_owners_theater(self):
        # Register user A and create theater
        reg_a = self.client.post("/api/auth/register", json={
            "age_attested": True,
            "username": "owner_a",
            "email": "owner_a@example.com",
            "password": "Password123"
        })
        self.assertEqual(reg_a.status_code, 200)

        create_res = self.client.post(
            "/api/theaters/create-and-deploy",
            data={"name": "Owner A Theater", "style": "cyberpunk"},
        )
        self.assertEqual(create_res.status_code, 200)
        theater_id = create_res.json()["theater_id"]

        # Register and login user B
        reg_b = self.client.post("/api/auth/register", json={
            "age_attested": True,
            "username": "attacker_b",
            "email": "attacker_b@example.com",
            "password": "Password123"
        })
        self.assertEqual(reg_b.status_code, 200)

        with patch("shutil.rmtree") as mock_rmtree:
            del_res = self.client.delete(f"/api/theaters/{theater_id}")
            self.assertEqual(del_res.status_code, 403)
            mock_rmtree.assert_not_called()

        # Verify theater and deployment still exist
        self.assertIsNotNone(object_registry.db.get_deployment(theater_id))
        self.assertTrue(object_registry.theater_manager.theater(theater_id).directory().exists())

    def test_destroy_theater_deletes_ephemeral_and_repository_dirs(self) -> None:
        reg_res = self.client.post("/api/auth/register", json={
            "age_attested": True,
            "username": "delete_check_user",
            "email": "delete_check@example.com",
            "password": "Password123",
        })
        self.assertEqual(reg_res.status_code, 200)

        response = self.client.post(
            "/api/theaters/create-and-deploy",
            data={"name": "Delete Target Theater", "style": "cyberpunk"},
        )
        self.assertEqual(response.status_code, 200)
        theater_id: str = response.json()["theater_id"]

        ephemeral_dir: Path = object_registry.theater_manager.theater(theater_id).directory()
        self.assertTrue(ephemeral_dir.exists())

        # Ensure the theater is also present in TheaterRepository
        repo_dir: Path = object_registry.theater_repository.theater_path(theater_id)
        object_registry.theater_repository.export_theater(theater_id, ephemeral_dir)
        self.assertTrue(repo_dir.exists())

        # Issue DELETE request matching frontend destroyTheater action
        del_res = self.client.delete(f"/api/theaters/{theater_id}")
        self.assertEqual(del_res.status_code, 200)
        self.assertEqual(del_res.json()["status"], "ok")

        # Ephemeral dir must be deleted
        self.assertFalse(ephemeral_dir.exists())
        # Repository dir must also be deleted
        self.assertFalse(repo_dir.exists())
        # Deployment record must be removed
        self.assertIsNone(object_registry.db.get_deployment(theater_id))

    def test_deploy_existing_theater_rejects_deleted_theater_with_retained_package(self) -> None:
        reg_a = self.client.post("/api/auth/register", json={
            "age_attested": True,
            "username": "s16_owner",
            "email": "s16_owner@example.com",
            "password": "Password123",
        })
        self.assertEqual(reg_a.status_code, 200)
        owner_id = int(reg_a.json()["user"]["id"])

        create_res = self.client.post(
            "/api/theaters/create-and-deploy",
            data={"name": "Owner Private Stage", "style": "noir"},
        )
        self.assertEqual(create_res.status_code, 200)
        theater_id: str = create_res.json()["theater_id"]

        # Preserve a copy of the durable package to simulate a retained archive after deletion.
        repo_dir: Path = object_registry.theater_repository.theater_path(theater_id)
        ephemeral_dir: Path = object_registry.theater_manager.theater(theater_id).directory()
        saved_meta_text = (repo_dir / "theater.json").read_text(encoding="utf-8")
        saved_yaml_text = (repo_dir / "theater.yaml").read_text(encoding="utf-8")

        # Delete the owner's account (full lifecycle cleanup + persistent deletion tombstone).
        del_acc_res = self.client.delete("/api/users/me")
        self.assertEqual(del_acc_res.status_code, 200)
        self.assertFalse(ephemeral_dir.exists())
        self.assertFalse(repo_dir.exists())

        # Re-plant the durable package in repository storage to simulate a retained/quarantined package.
        repo_dir.mkdir(parents=True, exist_ok=True)
        (repo_dir / "theater.json").write_text(saved_meta_text, encoding="utf-8")
        (repo_dir / "theater.yaml").write_text(saved_yaml_text, encoding="utf-8")

        # Another authenticated account knowing theater_id attempts to reclaim via deploy_existing_theater.
        reg_b = self.client.post("/api/auth/register", json={
            "age_attested": True,
            "username": "s16_attacker",
            "email": "s16_attacker@example.com",
            "password": "Password123",
        })
        self.assertEqual(reg_b.status_code, 200)

        with patch.object(
            object_registry.theater_repository,
            "reconstruct_theater",
            wraps=object_registry.theater_repository.reconstruct_theater,
        ) as spy_reconstruct:
            hijack_res = self.client.post(f"/api/theaters/{theater_id}/deploy")

        self.assertEqual(hijack_res.status_code, 404)
        spy_reconstruct.assert_not_called()
        self.assertFalse(ephemeral_dir.exists())
        self.assertIsNone(object_registry.db.get_deployment(theater_id))
        ownership = object_registry.db.get_theater_ownership(theater_id)
        self.assertIsNotNone(ownership)
        assert ownership is not None
        self.assertEqual(ownership["owner_user_id"], owner_id)
        self.assertEqual(ownership["status"], "deleted")

    def test_deploy_existing_theater_rejects_unowned_orphan_package_without_deployment_row(self) -> None:
        orphan_id = "orphan_pkg_999"
        repo_dir: Path = object_registry.theater_repository.theater_path(orphan_id)
        repo_dir.mkdir(parents=True, exist_ok=True)
        (repo_dir / "theater.json").write_text(
            '{"theater_id":"orphan_pkg_999","name":"Orphan","join_key":"ORPHAN1","status":"stopped","config":{}}',
            encoding="utf-8",
        )
        (repo_dir / "theater.yaml").write_text("live_agent: {}\n", encoding="utf-8")

        reg_res = self.client.post("/api/auth/register", json={
            "age_attested": True,
            "username": "orphan_claimer",
            "email": "orphan_claimer@example.com",
            "password": "Password123",
        })
        self.assertEqual(reg_res.status_code, 200)

        with patch.object(
            object_registry.theater_repository,
            "reconstruct_theater",
            wraps=object_registry.theater_repository.reconstruct_theater,
        ) as spy_reconstruct:
            res = self.client.post(f"/api/theaters/{orphan_id}/deploy")

        self.assertEqual(res.status_code, 404)
        spy_reconstruct.assert_not_called()
        self.assertIsNone(object_registry.db.get_deployment(orphan_id))
        self.assertFalse(object_registry.theater_manager.theater(orphan_id).directory().exists())

    def test_deploy_existing_theater_allows_owner_and_blocks_other_user(self) -> None:
        reg_owner = self.client.post("/api/auth/register", json={
            "age_attested": True,
            "username": "redeploy_owner",
            "email": "redeploy_owner@example.com",
            "password": "Password123",
        })
        self.assertEqual(reg_owner.status_code, 200)
        owner_cookies = dict(self.client.cookies)

        create_res = self.client.post(
            "/api/theaters/create-and-deploy",
            data={"name": "Owner Redeploy Stage", "style": "fantasy"},
        )
        self.assertEqual(create_res.status_code, 200)
        theater_id: str = create_res.json()["theater_id"]

        # Simulate cold local working copy so owner must reconstruct from repository.
        import shutil
        ephemeral_dir = object_registry.theater_manager.theater(theater_id).directory()
        shutil.rmtree(ephemeral_dir)
        self.assertFalse(ephemeral_dir.exists())

        # Another authenticated account receives 403 and does not trigger reconstruction.
        reg_other = self.client.post("/api/auth/register", json={
            "age_attested": True,
            "username": "redeploy_other",
            "email": "redeploy_other@example.com",
            "password": "Password123",
        })
        self.assertEqual(reg_other.status_code, 200)
        other_res = self.client.post(f"/api/theaters/{theater_id}/deploy")
        self.assertEqual(other_res.status_code, 403)
        self.assertFalse(ephemeral_dir.exists())

        # Original owner can still deploy their own active theater cleanly.
        self.client.cookies.clear()
        self.client.cookies.update(owner_cookies)
        owner_res = self.client.post(f"/api/theaters/{theater_id}/deploy")
        self.assertEqual(owner_res.status_code, 200)
        self.assertEqual(owner_res.json()["status"], "ok")
        self.assertTrue(ephemeral_dir.exists())

    def test_export_assets_no_duplication(self):
        import zipfile


        # Register and log in
        reg_res = self.client.post("/api/auth/register", json={
            "age_attested": True,
            "username": "export_tester",
            "email": "export_tester@example.com",
            "password": "Password123"
        })
        self.assertEqual(reg_res.status_code, 200)

        # Create theater
        response = self.client.post(
            "/api/theaters/create-and-deploy",
            data={"name": "Export Test Theater"}
        )
        self.assertEqual(response.status_code, 200)
        theater_id = response.json()["theater_id"]

        theater_dir = object_registry.theater_manager.theater(theater_id).directory()
        out_dir = theater_dir / "output"
        images_dir = out_dir / "images"
        images_dir.mkdir(parents=True, exist_ok=True)

        # Create image inside output/images/
        img_path = images_dir / "scene_01.jpg"
        img_path.write_bytes(b"fake_jpeg_data")
        (out_dir / "story.sqlite").write_bytes(b"private story data")
        (out_dir / "story_adk.sqlite").write_bytes(b"private planner transcript")

        # Simulate a visual component update and history addition.
        cs = object_registry.canvas_states.get(theater_id)
        cs.visual.show_image(str(img_path), url_for_path=cs.theater.get_url_for_path)

        # Also save theater to DB
        self.client.post(f"/api/theaters/{theater_id}/save")

        # Export assets
        export_res = self.client.get(f"/api/theaters/{theater_id}/export-assets")
        self.assertEqual(export_res.status_code, 200)

        zip_bytes = export_res.content
        with zipfile.ZipFile(io.BytesIO(zip_bytes)) as zf:
            filenames = zf.namelist()
            self.assertNotIn("output/story.sqlite", filenames)
            self.assertNotIn("output/story_adk.sqlite", filenames)
            base_names = [Path(f).name for f in filenames if f.endswith((".jpg", ".png", ".jpeg", ".webp"))]
            self.assertIn("scene_01.jpg", base_names)
            # Ensure no file path entry is duplicated in the ZIP export
            self.assertEqual(len(filenames), len(set(filenames)), f"Duplicate zip file entries found: {filenames}")

    def test_password_reset_api_flow(self) -> None:
        # 1. Register user
        reg_res = self.client.post("/api/auth/register", json={
            "age_attested": True,
            "username": "pw_reset_user",
            "email": "pwreset@example.com",
            "password": "OldPassword123"
        })
        self.assertEqual(reg_res.status_code, 200)

        # 2. Request forgot password
        with (
            patch.dict(os.environ, {"PUBLIC_BASE_URL": "https://narratron.example"}),
            patch("api_server.auth.send_password_reset_email", return_value={"sent": True, "method": "smtp"}) as mock_send_email,
        ):
            forgot_res = self.client.post("/api/auth/forgot-password", json={
                "username_or_email": "pwreset@example.com"
            })
        self.assertEqual(forgot_res.status_code, 200)
        data = forgot_res.json()
        self.assertEqual(data["status"], "ok")
        # reset_link must NOT be leaked in the API response
        self.assertNotIn("reset_link", data)

        # Extract token directly from DB (simulates receiving it via email)
        with object_registry.db._get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute(
                "SELECT token FROM password_reset_tokens ORDER BY rowid DESC LIMIT 1"
            )
            token = cursor.fetchone()["token"]
        self.assertTrue(len(token) > 10)
        mock_send_email.assert_called_once_with(
            "pwreset@example.com",
            "pw_reset_user",
            f"https://narratron.example/deploy?reset_token={token}",
        )

        # 3. Validate token
        val_res = self.client.get(f"/api/auth/reset-password/validate?token={token}")
        self.assertEqual(val_res.status_code, 200)
        self.assertTrue(val_res.json()["valid"])
        self.assertEqual(val_res.json()["username"], "pw_reset_user")

        # 4. Reset password
        reset_res = self.client.post("/api/auth/reset-password", json={
            "token": token,
            "new_password": "BrandNewPassword123"
        })
        self.assertEqual(reset_res.status_code, 200)
        self.assertEqual(reset_res.json()["status"], "ok")

        # 5. Try login with old password -> 401
        old_login = self.client.post("/api/auth/login", json={
            "username_or_email": "pw_reset_user",
            "password": "OldPassword123"
        })
        self.assertEqual(old_login.status_code, 401)

        # 6. Try login with new password -> 200
        new_login = self.client.post("/api/auth/login", json={
            "username_or_email": "pw_reset_user",
            "password": "BrandNewPassword123"
        })
        self.assertEqual(new_login.status_code, 200)
        self.assertEqual(new_login.json()["user"]["username"], "pw_reset_user")

    def test_buy_credits_api_flow(self):
        # 1. Unauthenticated request -> 401
        unauth_res = self.client.post("/api/payments/buy-credits", json={"package_id": "starter"})
        self.assertEqual(unauth_res.status_code, 401)

        # 2. Register & log in
        reg_res = self.client.post("/api/auth/register", json={
            "age_attested": True,
            "username": "buyer_user",
            "email": "buyer@example.com",
            "password": "Password123"
        })
        self.assertEqual(reg_res.status_code, 200)

        # Initial balance (0.0)
        me_res = self.client.get("/api/auth/me")
        self.assertEqual(me_res.json()["user"]["credits"], 0.0)

        # 3. Invalid / missing card -> 400 Bad Request
        bad_card_res = self.client.post("/api/payments/buy-credits", json={
            "package_id": "pro",
            "card_number": "1234"
        })
        self.assertEqual(bad_card_res.status_code, 400)
        self.assertIn("Invalid credit card number format", bad_card_res.json()["detail"])

        # 4. Declined card test -> 400
        decline_card_res = self.client.post("/api/payments/buy-credits", json={
            "package_id": "pro",
            "card_number": "4000000000000002",
            "card_exp": "12/28",
            "card_cvc": "123"
        })
        self.assertEqual(decline_card_res.status_code, 400)
        self.assertIn("declined", decline_card_res.json()["detail"])

        # 5. Buy Pro package with valid card details
        buy_res = self.client.post("/api/payments/buy-credits", json={
            "package_id": "pro",
            "card_number": "4242424242424242",
            "card_exp": "12/28",
            "card_cvc": "123",
            "card_name": "Valid User"
        })
        self.assertEqual(buy_res.status_code, 200)
        buy_data = buy_res.json()
        self.assertEqual(buy_data["status"], "ok")
        self.assertEqual(buy_data["credits_added"], 400.0)
        self.assertEqual(buy_data["user"]["credits"], 400.0)

        # 6. Check payment history endpoint
        hist_res = self.client.get("/api/payments/history")
        self.assertEqual(hist_res.status_code, 200)
        hist_data = hist_res.json()
        self.assertEqual(hist_data["status"], "ok")
        self.assertEqual(len(hist_data["transactions"]), 1)
        self.assertEqual(hist_data["transactions"][0]["credits_added"], 400.0)
        self.assertEqual(hist_data["transactions"][0]["amount_usd"], 18.00)

        # 8. Service unavailable when gateway unconfigured
        orig_key = os.environ.pop("STRIPE_SECRET_KEY", None)
        orig_local_db_flag = object_registry.FLAGS.testing_use_local
        try:
            object_registry.FLAGS.allow_mock_payments = False
            object_registry.FLAGS.testing_use_local = False
            unavail_res = self.client.post("/api/payments/buy-credits", json={
                "package_id": "starter",
                "card_number": "4242424242424242",
                "card_exp": "12/28",
                "card_cvc": "123"
            })
            self.assertEqual(unavail_res.status_code, 503)
            self.assertEqual(unavail_res.json()["detail"], "Payment service unavailable")
        finally:
            object_registry.FLAGS.testing_use_local = orig_local_db_flag
            if orig_key is not None:
                os.environ["STRIPE_SECRET_KEY"] = orig_key


if __name__ == "__main__":
    unittest.main()


def test_list_theaters_reads_disk_and_database_metadata_from_registry():
    metadata = MagicMock()
    metadata.theater_id = "disk-stage"
    metadata.model_dump.return_value = {"theater_id": "disk-stage", "join_key": "DISK"}
    manager = MagicMock()
    manager.get_theater.side_effect = lambda theater_id: metadata if theater_id == "disk-stage" else None
    registry_db = MagicMock()
    registry_db.get_user_theater_records.return_value = [
        {"theater_id": "disk-stage", "metadata": {"theater_id": "disk-stage", "join_key": "DISK"}, "last_used_at": "2026-01-01"},
        {"theater_id": "db-stage", "metadata": {"theater_id": "db-stage", "join_key": "DB"}, "last_used_at": "2026-01-02"},
    ]

    with patch.object(object_registry, "theater_manager", manager), patch.object(object_registry, "db", registry_db), patch.object(theaters, "get_current_user", return_value={"id": 1}):
        result = theaters.list_theaters(MagicMock())

    by_id = {item["theater_id"]: item for item in result}
    assert by_id["disk-stage"]["is_owner"] is True
    assert by_id["db-stage"]["join_key"] == "DB"
    registry_db.get_user_theater_records.assert_called_once_with(1)


def test_resolve_join_key_uses_registry_database_and_grants_verified_access():
    registry_db = MagicMock()
    registry_db.get_theater_by_join_key.return_value = {"theater_id": "stage", "join_key": "JOIN", "user_id": 2}
    manager = MagicMock()
    metadata = type("Metadata", (), {"theater_id": "stage", "name": "Mock Theater"})()
    manager.get_theater.return_value = metadata
    response = MagicMock()
    with patch.object(object_registry, "db", registry_db), patch.object(object_registry, "theater_manager", manager), patch.object(theaters, "_grant_canvas_access") as grant:
        result = theaters.resolve_join_key(theaters.ResolveJoinKeyRequest(join_key="JOIN"), MagicMock(), response)
    assert result == {"status": "ok", "theater_id": "stage", "name": "Mock Theater", "user_id": 2}
    grant.assert_called_once_with(response, __import__("unittest.mock").mock.ANY, "stage", "JOIN")


@pytest.mark.asyncio
async def test_save_theater_requires_the_registry_deployment_owner():
    registry_db = MagicMock()
    registry_db.get_deployment.return_value = {"user_id": 2}
    with patch.object(object_registry, "db", registry_db), patch.object(theaters, "get_current_user_async", new=AsyncMock(return_value={"id": 3})), pytest.raises(HTTPException) as error:
        await theaters.save_theater_to_db("stage", MagicMock())
    assert error.value.status_code == 403


@pytest.mark.parametrize("save_result", [True, False, RuntimeError("Repository unavailable")])
def test_canvas_save_reports_repository_result(save_result: bool | RuntimeError) -> None:
    registry_db = MagicMock()
    registry_db.get_deployment.return_value = {"user_id": 2}
    export = MagicMock(side_effect=[save_result])
    with patch.object(object_registry, "db", registry_db), \
         patch.object(object_registry, "theater_manager", MagicMock()), \
         patch.object(object_registry, "canvas_states", MagicMock()) as states, \
         patch.object(theaters, "get_current_user_async", AsyncMock(return_value={"id": 2})), \
         patch.object(theaters, "save_theater_checkout", export):
        response = TestClient(app).post("/api/theaters/stage/save")

    states.get.return_value.save_local_theater_data.assert_called_once()
    export.assert_called_once()
    if save_result is True:
        assert response.status_code == 200
        assert response.json() == {"status": "saved", "theater_id": "stage"}
    else:
        assert response.status_code == 500
        assert response.json() == {"detail": "Failed to save theater to the repository. Please try again."}


@pytest.mark.asyncio
@pytest.mark.parametrize("saved", [False, True])
async def test_initial_catalog_export_uses_direct_repository_save(saved: bool, tmp_path: Path) -> None:
    manager = MagicMock()
    manager.theater.return_value.directory.return_value = tmp_path
    repository = MagicMock()
    repository.export_catalog_theater.return_value = saved
    catalog_assets = {"checksum": MagicMock(spec=theaters.storage.Blob)}
    with (
        patch.object(object_registry, "theater_manager", manager),
        patch.object(object_registry, "theater_repository", repository),
        patch.object(object_registry, "canvas_states", MagicMock()) as states,
        patch.object(object_registry, "db", MagicMock()),
        patch.object(theaters, "save_theater_checkout", side_effect=AssertionError("No mounted export")),
    ):
        assert await theaters._export_canvas_theater_async("catalog-quest", catalog_assets) is saved
    repository.export_catalog_theater.assert_called_once_with("catalog-quest", tmp_path, catalog_assets)
    states.get.return_value.save_local_theater_data.assert_called_once_with(theater_dir=tmp_path)


def test_export_theater_requires_the_registry_deployment_owner():
    registry_db = MagicMock()
    registry_db.get_deployment.return_value = {"user_id": 2}
    with patch.object(object_registry, "db", registry_db), patch.object(theaters, "get_current_user", return_value={"id": 3}), pytest.raises(HTTPException) as error:
        theaters.export_theater_assets("stage", MagicMock())
    assert error.value.status_code == 403


@pytest.mark.asyncio
async def test_get_theater_suggestions_endpoint():
    mock_agent_mgr = MagicMock()
    mock_notepad = MagicMock()
    mock_notepad.get_present_elements.return_value = [
        {"name": "hero", "content": "Mara, a bold cartographer"}
    ]
    mock_session = SimpleNamespace(notepad=mock_notepad)
    mock_agent_mgr.get_session.return_value = mock_session

    mock_suggestion_svc = MagicMock()
    mock_suggestion_res = MagicMock()
    mock_item = MagicMock()
    mock_item.model_dump.return_value = {
        "title": "Explore Ruins",
        "description": "Find an ancient map.",
        "category": "Action"
    }
    mock_suggestion_res.suggestions = [mock_item]
    mock_suggestion_svc.generate_suggestions.return_value = (mock_suggestion_res, "mock_fp")

    with patch.object(theaters, "_require_canvas_access_async", new=AsyncMock()), \
         patch.object(theaters, "_safe_path_param"), \
         patch.object(object_registry, "live_agent_manager", mock_agent_mgr), \
         patch.object(object_registry, "suggestion_service", mock_suggestion_svc):

        request = MagicMock()
        res = await theaters.get_theater_suggestions("stage", request)

        assert "suggestions" in res
        assert len(res["suggestions"]) == 1
        assert res["suggestions"][0]["title"] == "Explore Ruins"
        assert res["elements_fingerprint"] == "mock_fp"


@pytest.mark.asyncio
async def test_get_theater_sticky_notes_endpoint():
    mock_agent_mgr = MagicMock()
    mock_notepad = MagicMock()
    mock_notepad.get_hidden_sticky_notes.return_value = []
    mock_notepad.get_present_sticky_notes.return_value = [
        {"topic": "Ancient Key", "info": "Rust-covered bronze key found under floorboards."}
    ]
    mock_session = SimpleNamespace(notepad=mock_notepad)
    mock_agent_mgr.get_session.return_value = mock_session

    mock_tm = MagicMock()
    mock_tm.get_theater_config.return_value = {}

    with patch.object(theaters, "_require_canvas_access_async", new=AsyncMock()), \
         patch.object(theaters, "_safe_path_param"), \
         patch.object(object_registry, "live_agent_manager", mock_agent_mgr), \
         patch.object(object_registry, "theater_manager", mock_tm):

        request = MagicMock()
        res = await theaters.get_theater_sticky_notes("stage", request)

        assert "sticky_notes" in res
        assert len(res["sticky_notes"]) == 1
        assert res["sticky_notes"][0]["topic"] == "Ancient Key"
        assert res["count"] == 1
        assert "hidden_stickies" in res
        assert res["hidden_stickies"] == []


@pytest.mark.asyncio
async def test_get_theater_sticky_notes_with_hidden_stickies() -> None:
    mock_agent_mgr = MagicMock()
    mock_notepad = MagicMock()
    mock_notepad.get_hidden_sticky_notes.return_value = ["Secret Letter", "Planner Audit"]
    mock_notepad.get_present_sticky_notes.return_value = [
        {"topic": "Ancient Key", "info": "Rust-covered bronze key."},
        {"topic": "Secret Letter", "info": "Treasonous correspondence."},
    ]
    mock_session = SimpleNamespace(notepad=mock_notepad)
    mock_agent_mgr.get_session.return_value = mock_session

    with patch.object(theaters, "_require_canvas_access_async", new=AsyncMock()), \
         patch.object(theaters, "_safe_path_param"), \
         patch.object(object_registry, "live_agent_manager", mock_agent_mgr):

        request = MagicMock()
        res = await theaters.get_theater_sticky_notes("stage", request)

        assert res["hidden_stickies"] == ["Secret Letter", "Planner Audit"]
        assert len(res["sticky_notes"]) == 2


@pytest.mark.asyncio
async def test_get_theater_sticky_notes_fallback_to_canvas_state_notepad():
    mock_agent_mgr = MagicMock()
    mock_agent_mgr.get_session.return_value = None

    mock_canvas_states = MagicMock()
    mock_canvas_states.get.return_value.notepad.get_hidden_sticky_notes.return_value = []
    mock_canvas_states.get.return_value.notepad.get_present_sticky_notes.return_value = [
        {"topic": "Fallback Key", "info": "Cached sticky from notepad state."}
    ]

    mock_tm = MagicMock()
    mock_tm.get_theater_config.return_value = {}

    with patch.object(theaters, "_require_canvas_access_async", new=AsyncMock()), \
         patch.object(theaters, "_safe_path_param"), \
         patch.object(object_registry, "live_agent_manager", mock_agent_mgr), \
         patch.object(object_registry, "canvas_states", mock_canvas_states), \
         patch.object(object_registry, "theater_manager", mock_tm):

        request = MagicMock()
        res = await theaters.get_theater_sticky_notes("stage", request)

        assert res["sticky_notes"] == [{"topic": "Fallback Key", "info": "Cached sticky from notepad state."}]
        assert res["count"] == 1



def test_list_adventures_endpoint() -> None:
    mock_adventures = [
        {"id": "adv-1", "title": "Adventure 1", "created_at": "2026-08-18T10:00:00Z"},
        {"id": "adv-2", "title": "Adventure 2", "created_at": "2026-08-17T10:00:00Z"},
    ]
    mock_service = MagicMock()
    mock_service.list_adventures.return_value = mock_adventures
    with (
        patch.object(object_registry, "adventure_service", mock_service),
        patch.object(object_registry, "db") as db,
        patch.object(theaters, "get_current_user", return_value={"id": 7}) as auth,
        TestClient(app) as client,
    ):
        db.adventure_scores.return_value = {
            "adv-1": {"score": 4, "upvotes": 5, "total_votes": 6, "my_vote": 1}
        }
        response = client.get("/api/adventures")
        assert response.json() == [
            {**mock_adventures[0], "score": 4, "upvotes": 5, "total_votes": 6, "my_vote": 1},
            {**mock_adventures[1], "score": 0, "upvotes": 0, "total_votes": 0, "my_vote": 0},
        ]
        assert "my_vote" not in mock_adventures[0]
        db.adventure_scores.assert_called_once_with(7)
        auth.return_value = None
        db.adventure_scores.return_value = {
            "adv-1": {"score": 4, "upvotes": 5, "total_votes": 6, "my_vote": 0}
        }
        assert client.get("/api/adventures").json()[0]["my_vote"] == 0
        db.adventure_scores.assert_called_with(None)


def test_adventure_vote_requires_account_valid_direction_and_adventure() -> None:
    with (
        patch.object(object_registry, "adventure_service") as service,
        patch.object(object_registry, "db") as db,
        patch.object(theaters, "get_current_user", return_value=None) as auth,
        TestClient(app) as client,
    ):
        url = "/api/adventures/castle/vote"
        assert client.post(url, json={"direction": "up"}).status_code == 401
        auth.return_value = {"id": 7}
        assert client.post(url, json={"direction": "other"}).status_code == 422
        service.get_adventure.return_value = None
        assert client.post(url, json={"direction": "up"}).status_code == 404
        db.vote_on_adventure.assert_not_called()
        service.get_adventure.return_value = {"id": "castle"}
        db.vote_on_adventure.return_value = {
            "score": -2,
            "upvotes": 1,
            "total_votes": 4,
            "my_vote": -1,
        }
        response = client.post(url, json={"direction": "down", "user_id": 3})
        assert response.json() == {"score": -2, "upvotes": 1, "total_votes": 4, "my_vote": -1}
        db.vote_on_adventure.assert_called_once_with("castle", 7, -1)


def test_get_adventure_endpoint_success_and_404():
    mock_adv = {"id": "adv-1", "title": "Adventure 1"}
    mock_service = MagicMock()
    mock_service.get_adventure.side_effect = lambda adv_id: mock_adv if adv_id == "adv-1" else None
    with patch.object(object_registry, "adventure_service", mock_service):
        res = theaters.get_adventure_endpoint("adv-1")
        assert res["title"] == "Adventure 1"

        with pytest.raises(HTTPException) as exc:
            theaters.get_adventure_endpoint("nonexistent")
        assert exc.value.status_code == 404


def test_get_adventure_cover_endpoint_success_and_404():
    mock_service = MagicMock()
    mock_service.get_adventure_cover.side_effect = lambda adv_id: (b"imagedata", "image/png") if adv_id == "adv-1" else None
    with patch.object(object_registry, "adventure_service", mock_service):
        res = theaters.get_adventure_cover_endpoint("adv-1")
        assert res.body == b"imagedata"
        assert res.media_type == "image/png"

        with pytest.raises(HTTPException) as exc:
            theaters.get_adventure_cover_endpoint("nonexistent")
        assert exc.value.status_code == 404


@pytest.mark.asyncio
@pytest.mark.parametrize("cloud_catalog", [False, True])
async def test_create_and_deploy_theater_with_preset_adventure(cloud_catalog: bool) -> None:
    mock_user = {"id": 42, "email": "test@narratron.com"}
    mock_deployed = MagicMock()
    mock_deployed.theater_id = "theater_preset123"
    mock_deployed.join_key = "KEY-TEST1"
    mock_deployed.name = "Lesovik Station"
    mock_deployed.model_dump.return_value = {"theater_id": "theater_preset123", "name": "Lesovik Station"}

    mock_manager = MagicMock()
    mock_manager.create_theater.return_value = mock_deployed
    mock_manager.deploy_theater.return_value = mock_deployed

    mock_db = MagicMock()
    mock_db.persist_canvas_theater_async = AsyncMock()

    mock_adv_refs = [("references/cover.jpg", b"fakejpg")]
    mock_adv_playlists = {"arctic": [("wind.mp3", b"fakemp3")]}
    mock_adv_lore = [("lore/station.txt", b"Arctic station lore")]
    mock_adv_config = {"live_agent": {"style": "eerie"}}

    from starlette.datastructures import FormData

    request = MagicMock()
    request.form = AsyncMock(return_value=FormData([
        ("name", "Lesovik Station"),
        ("creation_mode", "adventure"),
        ("preset_adventure_id", "lesovik-station"),
        ("enable_adventure_mode", "true"),
    ]))

    mock_adv_meta = {"id": "lesovik-station", "title": "Lesovik Station", "cover_image": "references/cover.jpg"}
    mock_adv_service = MagicMock()
    mock_adv_service.get_adventure.return_value = mock_adv_meta
    mock_adv_service.load_adventure_assets.return_value = (mock_adv_refs, mock_adv_playlists, mock_adv_lore, mock_adv_config)
    catalog_blob = MagicMock(spec=theaters.storage.Blob)

    def load_assets(
        adventure_id: str, *, catalog_assets: dict[str, theaters.storage.Blob],
    ) -> AdventureAssets:
        assert adventure_id == "lesovik-station"
        if cloud_catalog:
            catalog_assets["checksum"] = catalog_blob
        return mock_adv_refs, mock_adv_playlists, mock_adv_lore, mock_adv_config

    mock_adv_service.load_adventure_assets.side_effect = load_assets

    with patch.object(theaters, "get_current_user_async", AsyncMock(return_value=mock_user)), \
         patch.object(object_registry, "theater_manager", mock_manager), \
         patch.object(object_registry, "db", mock_db), \
         patch.object(theaters, "_export_canvas_theater_async", AsyncMock(return_value=True)) as mock_export, \
         patch.object(object_registry, "adventure_service", mock_adv_service):

        res = await theaters.create_and_deploy_theater(request)

        assert res["status"] == "ok"
        assert res["theater_id"] == "theater_preset123"
        mock_manager.create_theater.assert_called_once()
        create_args = mock_manager.create_theater.call_args[1]
        assert create_args["reference_files"] == mock_adv_refs
        assert create_args["lore_files"] == mock_adv_lore
        assert "arctic" in create_args["playlists_data"]
        assert create_args["theater_config"]["live_agent"]["style"] == "eerie"
        assert create_args["theater_config"]["story_planning"]["adventure_mode"] is True
        assert create_args["metadata_json"] == mock_adv_meta
        if cloud_catalog:
            mock_export.assert_awaited_once_with("theater_preset123", {"checksum": catalog_blob})
        else:
            mock_export.assert_awaited_once_with("theater_preset123")
        mock_db.record_deployment.assert_called_once_with(
            "theater_preset123", 42, "KEY-TEST1", cost=0.0, name="Lesovik Station"
        )


def test_serve_theater_output_passes_join_key_to_require_canvas_access_async(tmp_path):
    output_dir = tmp_path / "output"
    output_dir.mkdir(parents=True, exist_ok=True)
    img_file = output_dir / "test.png"
    img_file.write_text("dummy", encoding="utf-8")

    theater = MagicMock()
    theater.output_dir.return_value = output_dir
    tm = MagicMock()
    tm.theater.return_value = theater

    req = MagicMock()
    with patch.object(theaters, "_require_canvas_access_async", AsyncMock()) as mock_require, \
         patch.object(object_registry, "theater_manager", tm), \
         patch.object(theaters, "_safe_path_param"):
        import asyncio
        response = asyncio.run(theaters.serve_theater_output(req, "stage", "test.png", join_key="KEY-123"))

    mock_require.assert_called_once_with(req, "stage", join_key="KEY-123")
    assert response.status_code == 200


@pytest.mark.asyncio
async def test_theater_scenes_and_characters_require_active_orator(tmp_path: Path) -> None:
    from starlette.requests import Request
    from components.theater_manager import TheaterManager

    manager = TheaterManager(base_theaters_dir=tmp_path)
    manager.create_theater("Stage", "scenes-stage", reference_files=[
        ("references/scenes/The Desk of Origins/1.png", png_bytes()),
        ("references/scenes/The Desk of Origins/scene.yaml", b"description: Ancient cedar drafting table.\n"),
        ("references/characters/The Caretaker/1.png", png_bytes()),
        ("references/characters/The Caretaker/character.yaml", b"description: Cloaked archivist\npersonality: Soft-spoken\nvoice_tags:\n  - whisper\n"),
    ])
    request = Request({"type": "http", "headers": []})
    access = AsyncMock()
    user_orator = {"id": 1, "username": "orator"}
    user_viewer = {"id": 2, "username": "viewer"}
    deployment = {"theater_id": "scenes-stage", "user_id": 1, "active_orator_id": 1}

    with patch.object(theaters, "_require_canvas_access_async", access), \
         patch.object(object_registry, "theater_manager", manager), \
         patch.object(object_registry.db, "get_deployment", return_value=deployment):

        # Active orator access
        with patch.object(theaters, "get_current_user_async", return_value=user_orator):
            scenes = await theaters.list_theater_scenes(request, "scenes-stage")
            assert len(scenes) == 1
            assert scenes[0]["name"] == "The Desk of Origins"
            assert scenes[0]["description"] == "Ancient cedar drafting table."

            characters = await theaters.list_theater_characters(request, "scenes-stage")
            assert len(characters) == 1
            assert characters[0]["name"] == "The Caretaker"
            assert characters[0]["description"] == "Cloaked archivist"

        # Non-orator access is denied (403)
        with patch.object(theaters, "get_current_user_async", return_value=user_viewer):
            with pytest.raises(HTTPException) as exc_scenes:
                await theaters.list_theater_scenes(request, "scenes-stage")
            assert exc_scenes.value.status_code == 403

            with pytest.raises(HTTPException) as exc_chars:
                await theaters.list_theater_characters(request, "scenes-stage")
            assert exc_chars.value.status_code == 403


@pytest.mark.asyncio
async def test_theater_push_scene_to_canvas(tmp_path: Path) -> None:
    from starlette.requests import Request
    from components.theater_manager import TheaterManager
    from api_server.theaters import PushSceneRequest

    manager = TheaterManager(base_theaters_dir=tmp_path)
    manager.create_theater("Stage", "push-stage", reference_files=[
        ("references/scenes/The Desk of Origins/1.png", png_bytes()),
        ("references/scenes/The Desk of Origins/scene.yaml", b"description: Ancient cedar drafting table.\n"),
    ])
    request = Request({"type": "http", "headers": []})
    access = AsyncMock()
    user_orator = {"id": 10, "username": "orator"}
    user_viewer = {"id": 20, "username": "viewer"}
    deployment = {"theater_id": "push-stage", "user_id": 10, "active_orator_id": 10}

    with patch.object(theaters, "_require_canvas_access_async", access), \
         patch.object(object_registry, "theater_manager", manager), \
         patch.object(object_registry.db, "get_deployment", return_value=deployment):

        # Non-orator cannot push scene
        with patch.object(theaters, "get_current_user_async", return_value=user_viewer):
            with pytest.raises(HTTPException) as exc_push:
                await theaters.push_theater_scene(PushSceneRequest(name="The Desk of Origins"), request, "push-stage")
            assert exc_push.value.status_code == 403

        # Active orator can push scene
        mock_session = MagicMock()
        mock_session.is_alive = True
        with patch.object(theaters, "get_current_user_async", return_value=user_orator), \
             patch.object(object_registry.live_agent_manager, "get_session", return_value=mock_session):
            result = await theaters.push_theater_scene(PushSceneRequest(name="The Desk of Origins"), request, "push-stage")
            assert result["status"] == "ok"
            assert result["scene_name"] == "The Desk of Origins"
            mock_session.send_content.assert_called_once()
            call_content, = mock_session.send_content.call_args.args
            assert call_content.role == "system"
            assert "[Orator Action] The active orator changed the scene to 'The Desk of Origins'." in call_content.parts[0].text
            assert mock_session.send_content.call_args.kwargs.get("partial") is True

            # Canvas visual state should have the new scene
            state = object_registry.canvas_states.get("push-stage")
            assert state.visual.shown_image_path is not None
            assert state.visual.shown_image_prompt == "Ancient cedar drafting table."
            assert state.visual.shown_image_path.endswith("1.webp") or "1" in state.visual.shown_image_path

            # Missing scene raises 404
            with pytest.raises(HTTPException) as exc_missing:
                await theaters.push_theater_scene(PushSceneRequest(name="Nonexistent Realm"), request, "push-stage")
            assert exc_missing.value.status_code == 404


@pytest.mark.asyncio
async def test_theater_push_subsequent_scenes_with_shared_stem_succeeds(tmp_path: Path) -> None:
    from starlette.requests import Request
    from components.theater_manager import TheaterManager
    from api_server.theaters import PushSceneRequest

    manager = TheaterManager(base_theaters_dir=tmp_path)
    manager.create_theater("Stage", "multi-scene-stage", reference_files=[
        ("references/scenes/The Desk of Origins/1.png", png_bytes()),
        ("references/scenes/The Desk of Origins/scene.yaml", b"description: Ancient cedar drafting table.\n"),
        ("references/scenes/Grand Ballroom/1.png", png_bytes()),
        ("references/scenes/Grand Ballroom/scene.yaml", b"description: Sparkling crystal chandeliers.\n"),
    ])
    request = Request({"type": "http", "headers": []})
    access = AsyncMock()
    user_orator = {"id": 10, "username": "orator"}
    deployment = {"theater_id": "multi-scene-stage", "user_id": 10, "active_orator_id": 10}

    with patch.object(theaters, "_require_canvas_access_async", access), \
         patch.object(object_registry, "theater_manager", manager), \
         patch.object(object_registry.db, "get_deployment", return_value=deployment):

        mock_session = MagicMock()
        mock_session.is_alive = True
        with patch.object(theaters, "get_current_user_async", return_value=user_orator), \
             patch.object(object_registry.live_agent_manager, "get_session", return_value=mock_session):

            # Push first scene
            res1 = await theaters.push_theater_scene(PushSceneRequest(name="The Desk of Origins"), request, "multi-scene-stage")
            assert res1["status"] == "ok"
            state = object_registry.canvas_states.get("multi-scene-stage")
            path1 = state.visual.shown_image_path
            time1 = state.visual.shown_image_time
            payload1 = state.get_latest_state()
            assert path1 is not None
            assert state.visual.shown_image_prompt == "Ancient cedar drafting table."

            # Push second scene (both have image file named '1.png' in their respective scene folders)
            res2 = await theaters.push_theater_scene(PushSceneRequest(name="Grand Ballroom"), request, "multi-scene-stage")
            assert res2["status"] == "ok"
            path2 = state.visual.shown_image_path
            time2 = state.visual.shown_image_time
            payload2 = state.get_latest_state()

            # Second push must produce distinct display path, updated time, and changed latest state
            assert path2 is not None
            assert path1 != path2
            assert time2 > time1
            assert payload1["latest"] != payload2["latest"]
            assert state.visual.shown_image_prompt == "Sparkling crystal chandeliers."


@pytest.mark.asyncio
async def test_theater_push_character_to_canvas(tmp_path: Path) -> None:
    from starlette.requests import Request
    from components.theater_manager import TheaterManager
    from api_server.theaters import PushCharacterRequest

    manager = TheaterManager(base_theaters_dir=tmp_path)
    manager.create_theater("Stage", "char-push-stage", reference_files=[
        ("references/characters/Elena Vance/1.png", png_bytes()),
        ("references/characters/Elena Vance/character.yaml", b"description: A daring archaeologist.\n"),
        ("references/characters/Ghost Without Portrait/character.yaml", b"description: Invisible presence.\n"),
    ])
    request = Request({"type": "http", "headers": []})
    access = AsyncMock()
    user_orator = {"id": 10, "username": "orator"}
    user_viewer = {"id": 20, "username": "viewer"}
    deployment = {"theater_id": "char-push-stage", "user_id": 10, "active_orator_id": 10}

    with patch.object(theaters, "_require_canvas_access_async", access), \
         patch.object(object_registry, "theater_manager", manager), \
         patch.object(object_registry.db, "get_deployment", return_value=deployment):

        # Non-orator cannot push character
        with patch.object(theaters, "get_current_user_async", return_value=user_viewer):
            with pytest.raises(HTTPException) as exc_push:
                await theaters.push_theater_character(PushCharacterRequest(name="Elena Vance"), request, "char-push-stage")
            assert exc_push.value.status_code == 403

        # Active orator can push character
        mock_session = MagicMock()
        mock_session.is_alive = True
        with patch.object(theaters, "get_current_user_async", return_value=user_orator), \
             patch.object(object_registry.live_agent_manager, "get_session", return_value=mock_session):
            result = await theaters.push_theater_character(PushCharacterRequest(name="Elena Vance"), request, "char-push-stage")
            assert result["status"] == "ok"
            assert result["character_name"] == "Elena Vance"
            mock_session.send_content.assert_called_once()
            call_content, = mock_session.send_content.call_args.args
            assert call_content.role == "system"
            assert "[Orator Action] The active orator showed character 'Elena Vance'." in call_content.parts[0].text
            assert mock_session.send_content.call_args.kwargs.get("partial") is True

            # Canvas visual state should have the character
            state = object_registry.canvas_states.get("char-push-stage")
            assert state.visual.shown_image_path is not None
            assert state.visual.shown_image_prompt == "A daring archaeologist."
            assert state.visual.shown_image_path.endswith("1.webp") or "1" in state.visual.shown_image_path

            # Missing character raises 404
            with pytest.raises(HTTPException) as exc_missing:
                await theaters.push_theater_character(PushCharacterRequest(name="Nonexistent Character"), request, "char-push-stage")
            assert exc_missing.value.status_code == 404

            # Character without image raises 400
            with pytest.raises(HTTPException) as exc_no_img:
                await theaters.push_theater_character(PushCharacterRequest(name="Ghost Without Portrait"), request, "char-push-stage")
            assert exc_no_img.value.status_code == 400
            assert "has no image to display" in exc_no_img.value.detail


@pytest.mark.parametrize(
    ("field", "filename", "payload"),
    [
        ("playlist_ambient", "attack.html", b"<script>alert(document.domain)</script>"),
        ("playlist_ambient", "attack.svg", b'<svg xmlns="http://www.w3.org/2000/svg"><script>alert(1)</script></svg>'),
        ("playlist_ambient", "disguised.mp3", b"<html><body><script>alert(1)</script></body></html>"),
        ("asset_folder_files", "playlists/ambient/attack.html", b"<script>alert(1)</script>"),
        ("asset_folder_files", "playlists/ambient/attack.svg", b"<svg onload=alert(1)></svg>"),
        ("asset_folder_files", "playlists/ambient/disguised.mp3", b"<html><script>alert(1)</script></html>"),
        ("asset_zip", "playlists/ambient/attack.html", b"<script>alert(1)</script>"),
        ("asset_zip", "playlists/ambient/attack.svg", b"<svg onload=alert(1)></svg>"),
        ("asset_zip", "playlists/ambient/disguised.mp3", b"<!doctype html><script>alert(1)</script>"),
    ],
)
def test_playlist_upload_rejects_active_or_disguised_documents_across_all_paths(
    tmp_path: Path, field: str, filename: str, payload: bytes
) -> None:
    from components.theater_manager import TheaterManager

    upload_filename = filename
    upload_bytes = payload
    if field == "asset_zip":
        archive = io.BytesIO()
        with zipfile.ZipFile(archive, "w") as package:
            package.writestr(filename, payload)
        upload_filename = "attack.zip"
        upload_bytes = archive.getvalue()

    manager = TheaterManager(tmp_path)
    with patch.object(object_registry, "theater_manager", manager), \
         patch.object(theaters, "get_current_user_async", AsyncMock(return_value={"id": 1})), \
         TestClient(app) as client:
        response = client.post(
            "/api/theaters/create-and-deploy",
            files={field: (upload_filename, upload_bytes)},
        )
    assert response.status_code == 400
    assert list(tmp_path.iterdir()) == []


def test_playlist_serving_route_serves_valid_audio_and_quarantines_legacy_or_disguised_files(
    tmp_path: Path,
) -> None:
    from components.theater_manager import TheaterManager

    manager = TheaterManager(tmp_path)
    mp3_track = mp3_bytes()
    wav_track = wav_bytes()
    manager.create_theater(
        "Stage",
        "stage",
        playlists_data={"ambient": [("theme.mp3", mp3_track), ("chime.wav", wav_track)]},
    )
    playlist_dir = manager.theater("stage").playlists_dir() / "ambient"
    (playlist_dir / "attack.html").write_bytes(b"<script>alert(1)</script>")
    (playlist_dir / "attack.svg").write_bytes(b"<svg onload=alert(1)></svg>")
    (playlist_dir / "disguised.mp3").write_bytes(b"<html><script>alert(1)</script></html>")

    with patch.object(object_registry, "theater_manager", manager), \
         patch.object(theaters, "_require_canvas_access_async", AsyncMock()), \
         TestClient(app) as client:
        for bad_name in ("attack.html", "attack.svg", "disguised.mp3"):
            quarantined = client.get(f"/theaters/stage/playlists/ambient/{bad_name}")
            assert quarantined.status_code == 200
            assert quarantined.headers["content-type"] == "application/octet-stream"
            assert quarantined.headers["content-disposition"].startswith("attachment;")
            assert quarantined.headers["x-content-type-options"] == "nosniff"
            assert quarantined.headers["content-security-policy"] == "sandbox; default-src 'none'"

        mp3_res = client.get("/theaters/stage/playlists/ambient/theme.mp3")
        assert mp3_res.status_code == 200
        assert mp3_res.headers["content-type"] == "audio/mpeg"
        assert mp3_res.headers["x-content-type-options"] == "nosniff"
        assert "sandbox" in mp3_res.headers["content-security-policy"]
        assert "content-disposition" not in mp3_res.headers
        assert mp3_res.content == mp3_track

        wav_res = client.get("/theaters/stage/playlists/ambient/chime.wav")
        assert wav_res.status_code == 200
        assert wav_res.headers["content-type"] == "audio/wav"
        assert wav_res.headers["x-content-type-options"] == "nosniff"
        assert wav_res.content == wav_track


def test_create_and_deploy_theater_rejects_file_over_10mb(tmp_path: Path) -> None:
    from components.theater_manager import TheaterManager

    manager = TheaterManager(tmp_path)
    oversized_bytes = b"X" * (10 * 1024 * 1024 + 10)
    with patch.object(object_registry, "theater_manager", manager), \
         patch.object(theaters, "get_current_user_async", AsyncMock(return_value={"id": 1})), \
         TestClient(app) as client:
        response = client.post(
            "/api/theaters/create-and-deploy",
            files={"reference_files": ("oversized.png", oversized_bytes)},
        )
    assert response.status_code == 400
    assert "exceeds maximum allowed size of 10MB" in response.json()["detail"]


def test_create_and_deploy_theater_rejects_when_user_storage_cap_exceeded(tmp_path: Path) -> None:
    from components.theater_manager import TheaterManager

    manager = TheaterManager(tmp_path)
    small_bytes = b"X" * 1024
    with patch.object(object_registry, "theater_manager", manager), \
         patch.object(theaters, "get_current_user_async", AsyncMock(return_value={"id": 1})), \
         patch("api_server.theaters.check_user_theaters_storage_allowance", side_effect=ValueError("User theater storage limit of 500MB exceeded")), \
         TestClient(app) as client:
        response = client.post(
            "/api/theaters/create-and-deploy",
            files={"reference_files": ("small.png", small_bytes)},
        )
    assert response.status_code == 400
    assert "500MB exceeded" in response.json()["detail"]


def test_quick_deploy_attaches_and_serves_narratron_avatar(tmp_path: Path) -> None:
    from components.canvas.avatar_state import AvatarState
    from components.theater_manager import TheaterManager

    example_dir = theaters.PROJECT_ROOT / "example_theater"
    avatar_dir = example_dir / "avatars" / "narratron"
    track = example_dir / "playlists" / "default" / "new story.mp3"
    expected_bytes = track.stat().st_size + sum(
        asset.stat().st_size for asset in avatar_dir.rglob("*") if asset.is_file()
    )

    manager = TheaterManager(tmp_path / "theaters")
    with (
        patch.object(object_registry, "theater_manager", manager),
        patch.object(theaters, "get_current_user_async", AsyncMock(return_value={"id": 1})),
        patch.object(theaters, "check_user_theaters_storage_allowance") as mock_quota,
        patch.object(theaters, "_require_canvas_access_async", AsyncMock()),
        patch.object(object_registry.db, "record_deployment"),
        patch.object(theaters, "_export_canvas_theater_async", AsyncMock()),
        TestClient(app) as client,
    ):
        response = client.post(
            "/api/theaters/create-and-deploy",
            data={"name": "Blank Avatar Theater", "creation_mode": "blank"},
        )
        assert response.status_code == 200
        theater_id = response.json()["theater_id"]
        avatar = AvatarState(manager.theater(theater_id), MagicMock())
        assert avatar.enabled
        assert avatar.package == "narratron"
        assert mock_quota.call_args.args[1] == expected_bytes

        avatar_url = f"/theaters/{theater_id}/avatars/narratron"
        assert client.get(f"{avatar_url}/avatar.json").json()["id"] == "narratron"
        model = client.get(f"{avatar_url}/model.glb")
        assert model.status_code == 200
        assert model.headers["content-type"] == "model/gltf-binary"
        assert model.content[:4] == b"glTF"
        assert client.get(f"{avatar_url}/preview.webp").headers["content-type"] == "image/webp"
        for shader in ("dust.vert", "dust.frag", "spark.frag"):
            response = client.get(f"{avatar_url}/shaders/{shader}")
            assert response.status_code == 200
            assert "void main()" in response.text
        assert client.get(f"/theaters/{theater_id}/avatars/example_avatar/avatar.json").status_code == 404


def test_adventures_without_avatar_do_not_attach_default_narratron_avatar(tmp_path: Path) -> None:
    from components.canvas.avatar_state import AvatarState
    from components.theater_manager import TheaterManager

    fake_root = tmp_path / "repo"
    example_dir = fake_root / "example_theater"
    (example_dir / "references").mkdir(parents=True)
    (example_dir / "references" / "narratron_avatar.webp").write_bytes(png_bytes())
    avatar_dir = example_dir / "avatars" / "narratron"
    (avatar_dir / "shaders").mkdir(parents=True)
    (avatar_dir / "avatar.json").write_bytes(b'{"id":"narratron","model":"model.glb"}')
    (avatar_dir / "model.glb").write_bytes(b"glTF\x02\x00\x00\x00")
    (avatar_dir / "preview.webp").write_bytes(b"RIFF\x00\x00\x00\x00WEBP")

    mock_adv_service = MagicMock()
    mock_adv_service.load_adventure_assets.return_value = (
        [],
        {},
        [("lore/world.md", b"# Dark Castle")],
        {"live_agent": {"special_instructions": "Stay immersive."}},
    )
    mock_adv_service.get_adventure.return_value = {"id": "dark-castle", "title": "Dark Castle"}

    manager = TheaterManager(tmp_path / "theaters")
    with patch.object(object_registry, "theater_manager", manager), \
         patch.object(object_registry, "adventure_service", mock_adv_service), \
         patch.object(theaters, "PROJECT_ROOT", fake_root), \
         patch("components.theater_manager.PROJECT_ROOT", fake_root), \
         patch.object(theaters, "get_current_user_async", AsyncMock(return_value={"id": 1})), \
         patch.object(theaters, "check_user_theaters_storage_allowance") as mock_quota, \
         patch.object(theaters, "_require_canvas_access_async", AsyncMock()), \
         patch.object(object_registry.db, "record_deployment"), \
         patch.object(theaters, "_export_canvas_theater_async", AsyncMock()), \
         TestClient(app) as client:
        # 1. Preset adventure without an avatar
        preset_res = client.post(
            "/api/theaters/create-and-deploy",
            data={
                "name": "Dark Castle",
                "creation_mode": "adventure",
                "preset_adventure_id": "dark-castle",
                "enable_adventure_mode": "true",
            },
        )
        assert preset_res.status_code == 200
        preset_id = preset_res.json()["theater_id"]
        preset_theater = manager.theater(preset_id)
        assert not (preset_theater.directory() / "avatars").exists()
        assert "avatar" not in preset_theater.config()
        assert AvatarState(preset_theater, lambda *_: None).enabled is False
        assert client.get(f"/theaters/{preset_id}/avatars/narratron/avatar.json").status_code == 404
        # Storage quota excludes default avatar bytes
        assert mock_quota.call_args.args[1] < len(b"glTF\x02\x00\x00\x00") + 200

        # 2. Custom adventure without a preset
        custom_adv_res = client.post(
            "/api/theaters/create-and-deploy",
            data={
                "name": "Custom Adventure",
                "creation_mode": "adventure",
                "enable_adventure_mode": "true",
            },
        )
        assert custom_adv_res.status_code == 200
        custom_adv_theater = manager.theater(custom_adv_res.json()["theater_id"])
        assert not (custom_adv_theater.directory() / "avatars").exists()
        assert "avatar" not in custom_adv_theater.config()
        assert AvatarState(custom_adv_theater, lambda *_: None).enabled is False

        # 3. Blank creation mode with Adventure Mode enabled
        blank_adv_res = client.post(
            "/api/theaters/create-and-deploy",
            data={
                "name": "Blank Adventure Mode",
                "creation_mode": "blank",
                "enable_adventure_mode": "true",
            },
        )
        assert blank_adv_res.status_code == 200
        blank_adv_theater = manager.theater(blank_adv_res.json()["theater_id"])
        assert not (blank_adv_theater.directory() / "avatars").exists()
        assert "avatar" not in blank_adv_theater.config()
        assert AvatarState(blank_adv_theater, lambda *_: None).enabled is False

        # 4. Folder upload without avatar
        folder_res = client.post(
            "/api/theaters/create-and-deploy",
            data={
                "name": "Folder Adventure",
                "creation_mode": "folder",
                "folder_theater_config_yaml": "story_planning:\n  adventure_mode: true\n",
            },
        )
        assert folder_res.status_code == 200
        folder_theater = manager.theater(folder_res.json()["theater_id"])
        assert not (folder_theater.directory() / "avatars").exists()
        assert "avatar" not in folder_theater.config()
        assert AvatarState(folder_theater, lambda *_: None).enabled is False


def test_adventure_with_custom_avatar_does_not_copy_default_narratron_avatar(tmp_path: Path) -> None:
    from services.adventure_service import AdventureService
    from components.theater_manager import TheaterManager

    manager = TheaterManager(tmp_path / "theaters")
    adv_service = AdventureService(Path(__file__).parent.parent / "adventures")
    with patch.object(object_registry, "theater_manager", manager), \
         patch.object(object_registry, "adventure_service", adv_service), \
         patch.object(theaters, "get_current_user_async", AsyncMock(return_value={"id": 1})), \
         patch.object(theaters, "check_user_theaters_storage_allowance"), \
         patch.object(theaters, "_require_canvas_access_async", AsyncMock()), \
         patch.object(object_registry.db, "record_deployment"), \
         patch.object(theaters, "_export_canvas_theater_async", AsyncMock()), \
         TestClient(app) as client:
        response = client.post(
            "/api/theaters/create-and-deploy",
            data={
                "name": "The Clockwork Archive",
                "creation_mode": "adventure",
                "preset_adventure_id": "example-adventure",
                "enable_adventure_mode": "true",
            },
        )
        assert response.status_code == 200
        theater_id = response.json()["theater_id"]
        theater_dir = manager.theater(theater_id).directory()
        assert (theater_dir / "avatars" / "light-cube" / "avatar.json").is_file()
        assert not (theater_dir / "avatars" / "example_avatar").exists()
        assert not (theater_dir / "avatars" / "narratron").exists()


def test_adventure_deploy_saves_to_durable_theater_repository_immediately(tmp_path: Path) -> None:
    import json
    from absl.testing import flagsaver
    from components.canvas.canvas_state_service import CanvasStateService
    from components.theater_manager import TheaterManager
    from services.adventure_service import AdventureService
    from storage.local_theater_repository import LocalTheaterRepository
    from testing.reference_images import png_bytes

    adventures_root = tmp_path / "adventures"
    adventure_dir = adventures_root / "clockwork-vault"
    (adventure_dir / "references").mkdir(parents=True, exist_ok=True)
    (adventure_dir / "lore").mkdir(parents=True, exist_ok=True)
    (adventure_dir / "playlists" / "ambient").mkdir(parents=True, exist_ok=True)

    cover_bytes = png_bytes()
    lore_bytes = b"The brass gears never stop turning."
    track_bytes = mp3_bytes()
    (adventure_dir / "metadata.json").write_text(
        json.dumps({"id": "clockwork-vault", "title": "Clockwork Vault"}),
        encoding="utf-8",
    )
    (adventure_dir / "theater.yaml").write_text(
        "story_planning:\n  adventure_mode: true\n",
        encoding="utf-8",
    )
    (adventure_dir / "references" / "cover.png").write_bytes(cover_bytes)
    (adventure_dir / "lore" / "intro.txt").write_bytes(lore_bytes)
    (adventure_dir / "playlists" / "ambient" / "gears.mp3").write_bytes(track_bytes)

    manager = TheaterManager(tmp_path / "ephemeral")
    repository = LocalTheaterRepository(tmp_path / "repository")
    canvas_service = CanvasStateService(manager)
    mock_db = MagicMock()
    mock_db.record_deployment.return_value = True

    with flagsaver.flagsaver(testing_use_local=True), \
         patch.object(theaters, "get_current_user_async", AsyncMock(return_value={"id": 42})), \
         patch.object(object_registry, "theater_manager", manager), \
         patch.object(object_registry, "theater_repository", repository), \
         patch.object(object_registry, "canvas_states", canvas_service), \
         patch.object(object_registry, "db", mock_db), \
         patch.object(object_registry, "adventure_service", AdventureService(adventures_root)):
        client = TestClient(app)
        response = client.post(
            "/api/theaters/create-and-deploy",
            data={
                "name": "Clockwork Vault",
                "creation_mode": "adventure",
                "preset_adventure_id": "clockwork-vault",
                "enable_adventure_mode": "true",
            },
        )

    assert response.status_code == 200, response.text
    theater_id = response.json()["theater_id"]
    assert repository.theater_exists(theater_id)
    repo_dir = repository.theater_path(theater_id)
    assert (repo_dir / "theater.json").is_file()
    assert (repo_dir / "theater.yaml").is_file()
    assert (repo_dir / "metadata.json").is_file()
    assert (repo_dir / "references" / "cover.png").read_bytes() == cover_bytes
    assert (repo_dir / "lore" / "intro.txt").read_bytes() == lore_bytes
    assert (repo_dir / "playlists" / "ambient" / "gears.mp3").read_bytes() == track_bytes
    mock_db.record_deployment.assert_called_once()


def test_adventure_deploy_fails_and_cleans_up_when_repository_save_fails(tmp_path: Path) -> None:
    import json
    from absl.testing import flagsaver
    from components.canvas.canvas_state_service import CanvasStateService
    from components.theater_manager import TheaterManager
    from services.adventure_service import AdventureService
    from storage.local_theater_repository import LocalTheaterRepository

    adventures_root = tmp_path / "adventures"
    adventure_dir = adventures_root / "clockwork-vault"
    adventure_dir.mkdir(parents=True, exist_ok=True)
    (adventure_dir / "metadata.json").write_text(
        json.dumps({"id": "clockwork-vault", "title": "Clockwork Vault"}),
        encoding="utf-8",
    )
    (adventure_dir / "theater.yaml").write_text(
        "story_planning:\n  adventure_mode: true\n",
        encoding="utf-8",
    )

    manager = TheaterManager(tmp_path / "ephemeral")
    repository = LocalTheaterRepository(tmp_path / "repository")
    canvas_service = CanvasStateService(manager)
    mock_db = MagicMock()
    mock_db.record_deployment.return_value = True

    with flagsaver.flagsaver(testing_use_local=True), \
         patch.object(theaters, "get_current_user_async", AsyncMock(return_value={"id": 42})), \
         patch.object(object_registry, "theater_manager", manager), \
         patch.object(object_registry, "theater_repository", repository), \
         patch.object(object_registry, "canvas_states", canvas_service), \
         patch.object(object_registry, "db", mock_db), \
         patch.object(repository, "export_theater", return_value=False), \
         patch.object(object_registry, "adventure_service", AdventureService(adventures_root)):
        client = TestClient(app)
        response = client.post(
            "/api/theaters/create-and-deploy",
            data={
                "name": "Clockwork Vault",
                "creation_mode": "adventure",
                "preset_adventure_id": "clockwork-vault",
                "enable_adventure_mode": "true",
            },
        )

    assert response.status_code == 503
    assert list((tmp_path / "ephemeral").iterdir()) == []
    assert list((tmp_path / "repository").iterdir()) == []
    mock_db.delete_deployment.assert_called_once()









