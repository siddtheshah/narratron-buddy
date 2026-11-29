"""Regression tests for AccountLifecycleService cleanup and tombstone isolation."""

from __future__ import annotations

import asyncio
from pathlib import Path

from absl.testing import flagsaver

from api_server.theater_access_cache import TheaterAccessCache
from components.canvas.canvas_state_service import CanvasStateService
from components.theater_manager import TheaterManager
from pricing.pricing_controller import PricingController
from services.account_lifecycle import AccountLifecycleService
from services.suggestion_service import SuggestionItem, SuggestionService, SuggestionsResponse
from services.theater_builder import DraftInfo
from storage.database import LocalDatabaseManager
from storage.local_theater_repository import LocalTheaterRepository
from storage.stamp_storage import StampStorage
from utils.auth_cache import AuthSessionCache


class _FakeSession:
    def __init__(self, theater_id: str, owner_user_id: int) -> None:
        self.theater_id = theater_id
        self.owner_user_id = owner_user_id
        self.closed = False


class _FakeLiveAgentManager:
    def __init__(
        self,
        *,
        call_log: list[str],
        failing_theaters: set[str] | None = None,
    ) -> None:
        self._sessions: dict[str, _FakeSession] = {}
        self._call_log = call_log
        self._failing_theaters = failing_theaters or set()

    def register_session(self, theater_id: str, owner_user_id: int) -> _FakeSession:
        session = _FakeSession(theater_id, owner_user_id)
        self._sessions[theater_id] = session
        return session

    def get_theater_ids_for_owner(self, owner_user_id: int) -> list[str]:
        return [
            theater_id
            for theater_id, session in list(self._sessions.items())
            if session.owner_user_id == owner_user_id
        ]

    def stop_session(self, theater_id: str) -> bool:
        self._call_log.append(f"stop_session:{theater_id}")
        if theater_id in self._failing_theaters:
            raise RuntimeError(f"Simulated stop_session failure for {theater_id}")
        session = self._sessions.pop(theater_id, None)
        if session is None:
            return False
        session.closed = True
        return True

    def is_running(self, theater_id: str) -> bool:
        return theater_id in self._sessions


class _TrackingLocalTheaterRepository(LocalTheaterRepository):
    def __init__(
        self,
        base_dir: Path,
        *,
        call_log: list[str],
        failing_theaters: set[str] | None = None,
    ) -> None:
        super().__init__(base_dir)
        self._call_log = call_log
        self._failing_theaters = failing_theaters or set()

    def delete_theater(self, theater_id: str) -> bool:
        self._call_log.append(f"repo_delete:{theater_id}")
        if theater_id in self._failing_theaters:
            raise OSError(f"Simulated durable storage failure for {theater_id}")
        return super().delete_theater(theater_id)


class _TrackingTheaterManager(TheaterManager):
    def __init__(self, base_theaters_dir: Path, *, call_log: list[str]) -> None:
        super().__init__(base_theaters_dir=base_theaters_dir)
        self._call_log = call_log

    def destroy_theater(self, theater_id: str) -> bool:
        self._call_log.append(f"local_destroy:{theater_id}")
        return super().destroy_theater(theater_id)


@flagsaver.flagsaver(testing_use_local=True)
def test_delete_account_quiesces_sessions_evicts_caches_and_purges_all_owned_assets(
    tmp_path: Path,
) -> None:
    call_log: list[str] = []
    db = LocalDatabaseManager(str(tmp_path / "db.sqlite"), pricing_controller=PricingController())
    try:
        theater_manager = _TrackingTheaterManager(tmp_path / "working", call_log=call_log)
        theater_repository = _TrackingLocalTheaterRepository(tmp_path / "repo", call_log=call_log)
        live_agent_manager = _FakeLiveAgentManager(call_log=call_log)
        canvas_states = CanvasStateService(theater_manager)
        suggestion_service = SuggestionService(config={})
        stamp_storage = StampStorage(base_dir=tmp_path / "stamps")
        access_cache = TheaterAccessCache()
        session_cache = AuthSessionCache()
        checkout_locks: dict[str, asyncio.Lock] = {}
        billing_locks: dict[int, asyncio.Lock] = {}

        user_a = db.register_user("alice", "alice@example.com", "Password123")
        user_b = db.register_user("bob", "bob@example.com", "Password123")
        user_a_id = int(user_a["id"])
        user_b_id = int(user_b["id"])
        token_a = db.create_auth_session(user_a_id)
        session_cache.get_or_validate(token_a, lambda: db.validate_session_token(token_a, record_activity=False))

        # Theater 1: deployed theater owned by Alice with active session, cached canvas, suggestions, and durable repo copy.
        meta_a1 = theater_manager.create_theater(name="Alice Stage", theater_id="alice_stage_1")
        theater_repository.export_theater(meta_a1.theater_id, theater_manager.theater(meta_a1.theater_id).directory())
        db.record_deployment(meta_a1.theater_id, user_a_id, meta_a1.join_key, cost=0.0, name=meta_a1.name)
        session_a1 = live_agent_manager.register_session(meta_a1.theater_id, user_a_id)
        canvas_states.get(meta_a1.theater_id)
        suggestion_service._cache[meta_a1.theater_id] = (
            "fp-1",
            SuggestionsResponse(
                suggestions=[SuggestionItem(title="Storm", description="Thunder rolls", category="Setting")]
            ),
        )
        access_cache.get_or_resolve(
            meta_a1.theater_id,
            access_cache.principal_key(user_id=user_a_id, join_key=None),
            lambda: ({"theater_id": meta_a1.theater_id, "user_id": user_a_id}, True),
        )
        checkout_locks[meta_a1.theater_id] = asyncio.Lock()

        # Theater 2: orphaned local draft workspace for Alice (no row in theaters table) + durable package.
        draft_id = "alice_orphan_draft"
        draft_dir = theater_manager.theater(draft_id).directory()
        draft_dir.mkdir(parents=True, exist_ok=True)
        (draft_dir / "theater.yaml").write_text("live_agent: {}\n", encoding="utf-8")
        (draft_dir / "theater.json").write_text('{"theater_id":"alice_orphan_draft","name":"Draft"}', encoding="utf-8")
        (draft_dir / "editor.json").write_text(
            DraftInfo(theater_id=draft_id, owner_id=user_a_id, name="Draft").model_dump_json(),
            encoding="utf-8",
        )
        theater_repository.export_theater(draft_id, draft_dir)
        session_a2 = live_agent_manager.register_session(draft_id, user_a_id)
        canvas_states.get(draft_id)

        # Personal stamps for Alice (2 tracked in DB + 1 residual disk file) and Bob (must survive).
        stamp_file_1 = stamp_storage.save_stamp(user_a_id, "star.webp", b"webp-1", "image/webp")
        stamp_file_2 = stamp_storage.save_stamp(user_a_id, "moon.webp", b"webp-2", "image/webp")
        db.create_user_stamp(user_a_id, "Star", stamp_file_1, "image/webp")
        db.create_user_stamp(user_a_id, "Moon", stamp_file_2, "image/webp")
        (stamp_storage.base_dir / str(user_a_id) / "residual.webp").write_bytes(b"leftover")

        bob_stamp = stamp_storage.save_stamp(user_b_id, "sun.webp", b"bob-webp", "image/webp")
        db.create_user_stamp(user_b_id, "Sun", bob_stamp, "image/webp")

        # Theater owned by Bob (must remain completely untouched).
        meta_b = theater_manager.create_theater(name="Bob Stage", theater_id="bob_stage_1")
        theater_repository.export_theater(meta_b.theater_id, theater_manager.theater(meta_b.theater_id).directory())
        db.record_deployment(meta_b.theater_id, user_b_id, meta_b.join_key, cost=0.0, name=meta_b.name)
        session_b = live_agent_manager.register_session(meta_b.theater_id, user_b_id)
        canvas_states.get(meta_b.theater_id)

        billing_locks[user_a_id] = asyncio.Lock()
        billing_locks[user_b_id] = asyncio.Lock()

        service = AccountLifecycleService(
            database_manager=db,
            theater_manager=theater_manager,
            theater_repository=theater_repository,
            live_agent_manager=live_agent_manager,
            canvas_state_service=canvas_states,
            suggestion_service=suggestion_service,
            stamp_storage=stamp_storage,
            theater_access_cache=access_cache,
            auth_session_cache=session_cache,
            checkout_locks=checkout_locks,
            billing_locks=billing_locks,
        )

        result = service.delete_account(user_a_id, auth_token=token_a)

        assert result["deleted"] is True
        assert result["errors"] == []
        assert result["stamps_removed"] == 3
        assert {item["theater_id"] for item in result["theaters_cleaned"]} == {meta_a1.theater_id, draft_id}

        # Live sessions stopped BEFORE local/durable deletion.
        assert call_log.index(f"stop_session:{meta_a1.theater_id}") < call_log.index(
            f"local_destroy:{meta_a1.theater_id}"
        )
        assert call_log.index(f"stop_session:{meta_a1.theater_id}") < call_log.index(
            f"repo_delete:{meta_a1.theater_id}"
        )
        assert session_a1.closed is True
        assert session_a2.closed is True
        assert not live_agent_manager.is_running(meta_a1.theater_id)
        assert not live_agent_manager.is_running(draft_id)

        # Canvas states, suggestions, access cache, and locks evicted.
        assert meta_a1.theater_id not in canvas_states.states
        assert draft_id not in canvas_states.states
        assert meta_a1.theater_id not in suggestion_service._cache
        assert meta_a1.theater_id not in checkout_locks
        assert user_a_id not in billing_locks

        # Local working directories, drafts, durable repository packages, and stamps removed.
        assert not theater_manager.theater(meta_a1.theater_id).directory().exists()
        assert not theater_repository.theater_path(meta_a1.theater_id).exists()
        assert not draft_dir.exists()
        assert not theater_repository.theater_path(draft_id).exists()
        assert not (stamp_storage.base_dir / str(user_a_id)).exists()

        # Account and deployments deleted; deletion tombstones persist independently.
        assert db.get_user_by_id(user_a_id) is None
        assert db.validate_session_token(token_a, record_activity=False) is None
        assert db.get_deployment(meta_a1.theater_id) is None
        ownership_a1 = db.get_theater_ownership(meta_a1.theater_id)
        ownership_draft = db.get_theater_ownership(draft_id)
        assert ownership_a1 is not None
        assert ownership_a1["owner_user_id"] == user_a_id
        assert ownership_a1["status"] == "deleted"
        assert ownership_a1["deletion_reason"] == "account_deleted"
        assert ownership_draft is not None
        assert ownership_draft["owner_user_id"] == user_a_id
        assert ownership_draft["status"] == "deleted"

        # Bob's resources are completely unaffected.
        assert db.get_user_by_id(user_b_id) is not None
        assert db.get_deployment(meta_b.theater_id) is not None
        assert session_b.closed is False
        assert live_agent_manager.is_running(meta_b.theater_id)
        assert meta_b.theater_id in canvas_states.states
        assert theater_manager.theater(meta_b.theater_id).directory().exists()
        assert theater_repository.theater_path(meta_b.theater_id).exists()
        assert stamp_storage.read_stamp(user_b_id, bob_stamp) == b"bob-webp"
        assert user_b_id in billing_locks
    finally:
        db.close()


@flagsaver.flagsaver(testing_use_local=True)
def test_delete_account_isolates_partial_errors_and_quarantines_retained_packages(
    tmp_path: Path,
) -> None:
    call_log: list[str] = []
    db = LocalDatabaseManager(str(tmp_path / "db.sqlite"), pricing_controller=PricingController())
    try:
        theater_manager = _TrackingTheaterManager(tmp_path / "working", call_log=call_log)
        theater_repository = _TrackingLocalTheaterRepository(
            tmp_path / "repo",
            call_log=call_log,
            failing_theaters={"failing_theater_1"},
        )
        live_agent_manager = _FakeLiveAgentManager(
            call_log=call_log,
            failing_theaters={"failing_theater_1"},
        )
        canvas_states = CanvasStateService(theater_manager)
        suggestion_service = SuggestionService(config={})
        stamp_storage = StampStorage(base_dir=tmp_path / "stamps")
        access_cache = TheaterAccessCache()
        session_cache = AuthSessionCache()

        user_a = db.register_user("alice", "alice@example.com", "Password123")
        user_b = db.register_user("bob", "bob@example.com", "Password123")
        user_a_id = int(user_a["id"])
        user_b_id = int(user_b["id"])

        for tid in ("failing_theater_1", "healthy_theater_2"):
            meta = theater_manager.create_theater(name=tid, theater_id=tid)
            theater_repository.export_theater(tid, theater_manager.theater(tid).directory())
            db.record_deployment(tid, user_a_id, meta.join_key, cost=0.0, name=tid)
            live_agent_manager.register_session(tid, user_a_id)
            canvas_states.get(tid)

        service = AccountLifecycleService(
            database_manager=db,
            theater_manager=theater_manager,
            theater_repository=theater_repository,
            live_agent_manager=live_agent_manager,
            canvas_state_service=canvas_states,
            suggestion_service=suggestion_service,
            stamp_storage=stamp_storage,
            theater_access_cache=access_cache,
            auth_session_cache=session_cache,
            checkout_locks={},
            billing_locks={},
        )

        result = service.delete_account(user_a_id)

        assert result["deleted"] is True
        assert len(result["errors"]) == 2

        # Even though theater 1 had stop + repo deletion failures, theater 2 was completely cleaned up.
        assert not live_agent_manager.is_running("healthy_theater_2")
        assert not theater_manager.theater("healthy_theater_2").directory().exists()
        assert not theater_repository.theater_path("healthy_theater_2").exists()
        assert "healthy_theater_2" not in canvas_states.states

        # Theater 1's local copy and canvas state were still cleaned up, and its retained durable package is tombstoned.
        assert not theater_manager.theater("failing_theater_1").directory().exists()
        assert "failing_theater_1" not in canvas_states.states
        assert theater_repository.theater_path("failing_theater_1").exists()

        ownership = db.get_theater_ownership("failing_theater_1")
        assert ownership is not None
        assert ownership["owner_user_id"] == user_a_id
        assert ownership["status"] == "deleted"

        # Another account cannot reclaim the retained durable package via record_deployment.
        try:
            db.record_deployment("failing_theater_1", user_b_id, "ATTACK-KEY", cost=0.0, name="Stolen")
            raise AssertionError("Expected ValueError when reclaiming a deleted theater ID")
        except ValueError as exc:
            assert "deleted" in str(exc).lower()
    finally:
        db.close()
