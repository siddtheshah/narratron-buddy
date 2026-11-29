"""Tests for user blocking persistence, endpoints, UGC filtering, and moderation."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi.testclient import TestClient

import api_server
import api_server.canvas as canvas_routes
import object_registry
from api_server.theater_access_cache import theater_access_cache
from components.canvas.canvas_state_manager import CanvasStateManager
from components.theater_manager import TheaterManager
from pricing.pricing_controller import PricingController
from storage.database import LocalDatabaseManager


def _make_database(tmp_path: Path) -> LocalDatabaseManager:
    return LocalDatabaseManager(
        str(tmp_path / "blocking.db"),
        pricing_controller=PricingController(),
    )


def _auth_headers(database: LocalDatabaseManager, user_id: int) -> dict[str, str]:
    token = database.create_auth_session(user_id)
    return {"Authorization": f"Bearer {token}"}


def test_database_user_blocking_lifecycle_and_cascade_cleanup(tmp_path: Path) -> None:
    database = _make_database(tmp_path)
    try:
        alice = database.register_user("Alice", "alice@example.com", "password123")
        bob = database.register_user("Bob", "bob@example.com", "password123")
        charlie = database.register_user("Charlie", "charlie@example.com", "password123")

        alice_id = int(alice["id"])
        bob_id = int(bob["id"])
        charlie_id = int(charlie["id"])

        # Cannot block self.
        with pytest.raises(ValueError, match="cannot block yourself"):
            database.block_user(alice_id, "alice")
        with pytest.raises(ValueError, match="cannot block yourself"):
            database.block_user_by_id(alice_id, alice_id)

        # Unknown user raises LookupError.
        with pytest.raises(LookupError, match="User not found"):
            database.block_user(alice_id, "nobody")

        # Establish friendship + theater first; blocking must break friendship and hide friend theater.
        database.friend_action(alice_id, "Bob", "request")
        database.friend_action(bob_id, "Alice", "accept")
        database.record_deployment("bob_stage", bob_id, "BOBKEY", name="Bob Stage")
        assert len(database.get_friend_theaters(alice_id)) == 1

        # Case-insensitive block is idempotent.
        first = database.block_user(alice_id, "bOb")
        second = database.block_user(alice_id, "BOB")
        assert first["user_id"] == bob_id
        assert first["username"] == "Bob"
        assert second["blocked_at"] == first["blocked_at"]
        assert database.is_user_blocked(alice_id, bob_id) is True
        assert database.is_user_blocked(bob_id, alice_id) is False
        assert database.get_blocked_usernames(alice_id) == frozenset({"bob"})
        assert database.get_friendships(alice_id) == []
        assert database.get_friend_theaters(alice_id) == []

        # Friending while a block is active is rejected in both directions.
        with pytest.raises(ValueError, match="user block is active"):
            database.friend_action(bob_id, "Alice", "request")
        with pytest.raises(ValueError, match="user block is active"):
            database.friend_action(alice_id, "Bob", "request")

        # Block a second user by ID and verify cascade cleanup on account deletion.
        database.block_user_by_id(alice_id, charlie_id)
        blocked_list = database.list_blocked_users(alice_id)
        assert {entry["username"] for entry in blocked_list} == {"Bob", "Charlie"}

        # Deleting the blocked account cascades away their block row.
        assert database.delete_user(charlie_id) is True
        assert [entry["username"] for entry in database.list_blocked_users(alice_id)] == ["Bob"]

        # Unblocking is idempotent.
        assert database.unblock_user(alice_id, "bob") is True
        assert database.unblock_user(alice_id, "bob") is False
        assert database.list_blocked_users(alice_id) == []

        # Deleting the blocker account cascades away their outgoing block rows.
        database.block_user(alice_id, "Bob")
        assert database.delete_user(alice_id) is True
        assert database.is_user_blocked(alice_id, bob_id) is False
    finally:
        database.close()


def test_blocking_endpoints_and_chat_suggestion_filtering(tmp_path: Path) -> None:
    database = _make_database(tmp_path)
    theater_manager = TheaterManager(base_theaters_dir=tmp_path / "theaters")
    states_registry = MagicMock()
    canvas_state = CanvasStateManager(
        theater=theater_manager.theater("shared_stage"),
    )
    states_registry.states = {"shared_stage": canvas_state}
    states_registry.get.return_value = canvas_state
    theater_access_cache.clear()
    try:
        owner = database.register_user("host_owner", "owner@example.com", "password123")
        viewer = database.register_user("viewer_alice", "alice@example.com", "password123")
        troll = database.register_user("troll_bob", "bob@example.com", "password123")
        database.record_deployment("shared_stage", int(owner["id"]), "JOIN-123", name="Shared Stage")

        viewer_headers = _auth_headers(database, int(viewer["id"]))
        troll_headers = _auth_headers(database, int(troll["id"]))
        owner_headers = _auth_headers(database, int(owner["id"]))

        with patch.object(object_registry, "db", database), \
             patch.object(object_registry, "canvas_states", states_registry):
            client = TestClient(api_server.app)

            # Auth required for blocking endpoints.
            assert client.get("/api/users/me/blocks").status_code == 401
            assert client.post("/api/users/me/blocks", json={"username": "troll_bob"}).status_code == 401
            assert client.delete("/api/users/me/blocks/troll_bob").status_code == 401

            # Validation errors.
            assert client.post("/api/users/me/blocks", json={}, headers=viewer_headers).status_code == 422
            assert client.post(
                "/api/users/me/blocks", json={"username": "viewer_alice"}, headers=viewer_headers
            ).status_code == 400
            assert client.post(
                "/api/users/me/blocks", json={"username": "does_not_exist"}, headers=viewer_headers
            ).status_code == 404

            # Post normal chat & suggestion from both owner and troll.
            assert client.post(
                "/api/chat?theater_id=shared_stage&join_key=JOIN-123",
                json={"author": "host_owner", "text": "Welcome adventurers!"},
                headers=owner_headers,
            ).status_code == 200
            assert client.post(
                "/api/chat?theater_id=shared_stage&join_key=JOIN-123",
                json={"author": "troll_bob", "text": "Spamming the chat"},
                headers=troll_headers,
            ).status_code == 200
            assert client.post(
                "/api/chat?theater_id=shared_stage&join_key=JOIN-123",
                json={"author": "troll_bob", "text": "/suggest Ruin the quest"},
                headers=troll_headers,
            ).status_code == 200
            assert client.post(
                "/api/chat?theater_id=shared_stage&join_key=JOIN-123",
                json={"author": "host_owner", "text": "/suggest Search the crypt"},
                headers=owner_headers,
            ).status_code == 200

            # Before blocking, viewer sees all messages and suggestions.
            before_chat = client.get(
                "/api/chat?theater_id=shared_stage&join_key=JOIN-123",
                headers=viewer_headers,
            )
            assert before_chat.status_code == 200
            assert len(before_chat.json()) == 4

            # Viewer blocks troll_bob.
            block_res = client.post(
                "/api/users/me/blocks",
                json={"username": "troll_bob"},
                headers=viewer_headers,
            )
            assert block_res.status_code == 200
            assert block_res.json()["blocked_user"]["username"] == "troll_bob"

            list_res = client.get("/api/users/me/blocks", headers=viewer_headers)
            assert list_res.status_code == 200
            assert list_res.headers.get("cache-control") == "no-store"
            assert [u["username"] for u in list_res.json()["blocked_users"]] == ["troll_bob"]

            # Viewer no longer sees troll_bob's chat messages or suggestions.
            filtered_chat = client.get(
                "/api/chat?theater_id=shared_stage&join_key=JOIN-123",
                headers=viewer_headers,
            ).json()
            assert [m["author"] for m in filtered_chat] == ["host_owner", "host_owner"]

            filtered_suggestions = client.get(
                "/api/suggestions?theater_id=shared_stage&join_key=JOIN-123",
                headers=viewer_headers,
            ).json()
            assert [s["author"] for s in filtered_suggestions] == ["host_owner"]

            # Unblocked owner still sees all messages and suggestions.
            owner_chat = client.get(
                "/api/chat?theater_id=shared_stage",
                headers=owner_headers,
            ).json()
            assert len(owner_chat) == 4

            # Viewer unblocks troll_bob -> content becomes visible again.
            unblock_res = client.delete(
                "/api/users/me/blocks/troll_bob",
                headers=viewer_headers,
            )
            assert unblock_res.status_code == 200
            restored_chat = client.get(
                "/api/chat?theater_id=shared_stage&join_key=JOIN-123",
                headers=viewer_headers,
            ).json()
            assert len(restored_chat) == 4
    finally:
        theater_access_cache.clear()
        database.close()


def test_owner_blocking_participant_revokes_theater_access_and_contributor_role(tmp_path: Path) -> None:
    database = _make_database(tmp_path)
    theater_manager = TheaterManager(base_theaters_dir=tmp_path / "theaters")
    canvas_state = CanvasStateManager(
        theater=theater_manager.theater("owner_stage"),
    )
    states_registry = MagicMock()
    states_registry.states = {"owner_stage": canvas_state}
    states_registry.get.return_value = canvas_state
    theater_access_cache.clear()
    try:
        owner = database.register_user("theater_owner", "own@example.com", "password123")
        troll = database.register_user("abusive_guest", "guest@example.com", "password123")
        owner_id = int(owner["id"])
        troll_id = int(troll["id"])
        database.record_deployment("owner_stage", owner_id, "KEY-777", name="Owner Stage")
        database.add_contributor("owner_stage", owner_id, troll_id)

        fake_ws = MagicMock()
        fake_ws.close = AsyncMock()
        fake_ws.send_json = AsyncMock()
        canvas_state.connections.active_ws_connections.append(fake_ws)
        canvas_state.connections.active_user_connections[fake_ws] = troll

        owner_headers = _auth_headers(database, owner_id)
        troll_headers = _auth_headers(database, troll_id)

        with patch.object(object_registry, "db", database), \
             patch.object(object_registry, "canvas_states", states_registry):
            client = TestClient(api_server.app)

            # Troll can access theater before being blocked.
            before = client.get(
                "/api/chat?theater_id=owner_stage&join_key=KEY-777",
                headers=troll_headers,
            )
            assert before.status_code == 200

            # Owner blocks troll by user_id.
            res = client.post(
                "/api/users/me/blocks",
                json={"user_id": troll_id},
                headers=owner_headers,
            )
            assert res.status_code == 200

            # Troll's contributor permission was removed and websocket closed.
            baton = database.get_theater_baton_state("owner_stage")
            assert baton is not None
            assert baton["contributors"] == []
            assert fake_ws not in canvas_state.connections.active_ws_connections
            fake_ws.close.assert_awaited_once_with(code=1008)

            # Troll is now rejected with 403 even with the valid join key.
            after = client.get(
                "/api/chat?theater_id=owner_stage&join_key=KEY-777",
                headers=troll_headers,
            )
            assert after.status_code == 403

            # After owner unblocks troll, access with valid join key works again.
            assert client.delete(
                "/api/users/me/blocks/abusive_guest",
                headers=owner_headers,
            ).status_code == 200
            reallowed = client.get(
                "/api/chat?theater_id=owner_stage&join_key=KEY-777",
                headers=troll_headers,
            )
            assert reallowed.status_code == 200
    finally:
        theater_access_cache.clear()
        database.close()


@pytest.mark.asyncio
async def test_server_side_content_filter_blocks_chat_suggestions_text_and_bio(tmp_path: Path) -> None:
    database = _make_database(tmp_path)
    theater_manager = TheaterManager(base_theaters_dir=tmp_path / "theaters")
    canvas_state = CanvasStateManager(
        theater=theater_manager.theater("filter_stage"),
    )
    states_registry = MagicMock()
    states_registry.states = {"filter_stage": canvas_state}
    states_registry.get.return_value = canvas_state
    theater_access_cache.clear()
    try:
        owner = database.register_user("filter_owner", "fowner@example.com", "password123")
        owner_id = int(owner["id"])
        database.record_deployment("filter_stage", owner_id, "KEY-FLT", name="Filter Stage")
        owner_headers = _auth_headers(database, owner_id)

        with patch.object(object_registry, "db", database), \
             patch.object(object_registry, "canvas_states", states_registry):
            client = TestClient(api_server.app)

            # Objectionable chat is rejected and not stored.
            bad_chat = client.post(
                "/api/chat?theater_id=filter_stage",
                json={"author": "filter_owner", "text": "go kill yourself"},
                headers=owner_headers,
            )
            assert bad_chat.status_code == 400
            assert "content filter" in bad_chat.json()["detail"].lower()

            # Objectionable /suggest is rejected and not stored.
            bad_suggest = client.post(
                "/api/chat?theater_id=filter_stage",
                json={"author": "filter_owner", "text": "/suggest you are a faggot"},
                headers=owner_headers,
            )
            assert bad_suggest.status_code == 400
            assert canvas_state.chat.get_messages() == []
            assert canvas_state.chat.get_suggestions() == []

            # Objectionable profile bio is rejected.
            bad_bio = client.put(
                "/api/users/me/profile",
                json={"bio": "heil hitler", "stats_visible": False, "profile_color": "#818cf8"},
                headers=owner_headers,
            )
            assert bad_bio.status_code == 400

            # Objectionable canvas text annotation is rejected over WebSocket.
            sender = MagicMock()
            sender.state.theater_id = "filter_stage"
            sender.send_json = AsyncMock()
            canvas_state.connections.active_user_connections[sender] = owner
            await canvas_routes._apply_doodle_message(
                canvas_state,
                {
                    "type": "text",
                    "id": "ann-1",
                    "client_message_id": "msg-1",
                    "text": "go kill yourself",
                    "x": 0.5,
                    "y": 0.5,
                    "size": 32,
                    "font": "Outfit",
                    "color": "#ffffff",
                },
                sender,
            )
            assert canvas_state.doodles.doodles == []
            sent_payloads = [call.args[0] for call in sender.send_json.await_args_list]
            assert any(p.get("type") == "text_annotation_rejected" for p in sent_payloads)
    finally:
        theater_access_cache.clear()
        database.close()
