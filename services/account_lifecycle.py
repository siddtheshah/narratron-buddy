"""Explicit lifecycle coordination for account deletion and owned theater cleanup."""

from __future__ import annotations

import asyncio
import logging
from typing import Protocol, TypedDict

from api_server.theater_access_cache import TheaterAccessCache
from components.canvas.canvas_state_service import CanvasStateService
from components.theater_manager import TheaterManager, validate_theater_id
from services.suggestion_service import SuggestionService
from services.theater_builder import DraftInfo
from storage.database import DatabaseManager
from storage.stamp_storage import StampStorage
from storage.theater_repository import TheaterRepository
from utils.auth_cache import AuthSessionCache

logger = logging.getLogger(__name__)


class LiveSessionController(Protocol):
    """Minimal contract for discovering and stopping live agent sessions."""

    def get_theater_ids_for_owner(self, owner_user_id: int) -> list[str]:
        ...

    def stop_session(self, theater_id: str) -> bool:
        ...


class TheaterCleanupResult(TypedDict):
    theater_id: str
    session_stopped: bool
    canvas_evicted: bool
    local_removed: bool
    repository_removed: bool
    tombstone_recorded: bool
    errors: list[str]


class AccountDeletionResult(TypedDict):
    user_id: int
    deleted: bool
    theaters_cleaned: list[TheaterCleanupResult]
    stamps_removed: int
    errors: list[str]


class AccountLifecycleService:
    """Coordinate live-session quiescing, cache eviction, and storage cleanup on account deletion."""

    def __init__(
        self,
        *,
        database_manager: DatabaseManager,
        theater_manager: TheaterManager,
        theater_repository: TheaterRepository,
        live_agent_manager: LiveSessionController,
        canvas_state_service: CanvasStateService,
        suggestion_service: SuggestionService,
        stamp_storage: StampStorage,
        theater_access_cache: TheaterAccessCache,
        auth_session_cache: AuthSessionCache,
        checkout_locks: dict[str, asyncio.Lock],
        billing_locks: dict[int, asyncio.Lock],
    ) -> None:
        self._db = database_manager
        self._theater_manager = theater_manager
        self._theater_repository = theater_repository
        self._live_agent_manager = live_agent_manager
        self._canvas_states = canvas_state_service
        self._suggestion_service = suggestion_service
        self._stamp_storage = stamp_storage
        self._theater_access_cache = theater_access_cache
        self._auth_session_cache = auth_session_cache
        self._checkout_locks = checkout_locks
        self._billing_locks = billing_locks

    def _discover_draft_theater_ids(self, owner_user_id: int) -> list[str]:
        """Find local draft workspaces belonging to owner_user_id even if missing from the DB."""
        base_dir = self._theater_manager.base_dir
        if not base_dir.is_dir():
            return []
        matched: list[str] = []
        for entry in sorted(base_dir.iterdir(), key=lambda path: path.name):
            if not entry.is_dir():
                continue
            try:
                validate_theater_id(entry.name)
            except ValueError:
                continue
            manifest = entry / "editor.json"
            if not manifest.is_file():
                continue
            try:
                info = DraftInfo.model_validate_json(manifest.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                logger.warning("Skipping unreadable draft manifest during account cleanup: %s", manifest)
                continue
            if info.owner_id == owner_user_id:
                matched.append(entry.name)
        return matched

    def _discover_owned_theater_ids(self, owner_user_id: int) -> list[str]:
        """Collect all theater IDs owned by owner_user_id across DB, active sessions, and local drafts."""
        discovered: list[str] = []
        seen: set[str] = set()
        sources = (
            self._db.get_owned_theater_ids_for_cleanup(owner_user_id),
            self._live_agent_manager.get_theater_ids_for_owner(owner_user_id),
            self._discover_draft_theater_ids(owner_user_id),
        )
        for batch in sources:
            for raw_id in batch:
                theater_id = str(raw_id).strip()
                if theater_id and theater_id not in seen:
                    seen.add(theater_id)
                    discovered.append(theater_id)
        return discovered

    def cleanup_theater(
        self,
        theater_id: str,
        *,
        owner_user_id: int,
        reason: str = "account_deleted",
    ) -> TheaterCleanupResult:
        """Tombstone, quiesce, evict caches, and remove local and durable files for one theater."""
        errors: list[str] = []
        session_stopped = False
        canvas_evicted = False
        local_removed = False
        repository_removed = False
        tombstone_recorded = False

        try:
            validate_theater_id(theater_id)
        except ValueError as exc:
            logger.warning("Skipping invalid theater_id '%s' during lifecycle cleanup: %s", theater_id, exc)
            return TheaterCleanupResult(
                theater_id=theater_id,
                session_stopped=False,
                canvas_evicted=False,
                local_removed=False,
                repository_removed=False,
                tombstone_recorded=False,
                errors=[f"invalid_theater_id: {exc}"],
            )

        # Persist the tombstone first so a partial storage failure can never
        # leave a durable package reclaimable by another account.
        try:
            self._db.record_theater_tombstone(theater_id, owner_user_id, reason=reason)
            tombstone_recorded = True
        except Exception as exc:
            logger.exception("Failed to record deletion tombstone for theater '%s'", theater_id)
            errors.append(f"tombstone: {exc}")

        try:
            session_stopped = bool(self._live_agent_manager.stop_session(theater_id=theater_id))
        except Exception as exc:
            logger.exception("Failed to stop live agent session for theater '%s'", theater_id)
            errors.append(f"stop_session: {exc}")

        try:
            canvas_evicted = bool(self._canvas_states.evict(theater_id))
        except Exception as exc:
            logger.exception("Failed to evict canvas state for theater '%s'", theater_id)
            errors.append(f"canvas_evict: {exc}")

        try:
            self._suggestion_service.evict(theater_id)
        except Exception as exc:
            logger.exception("Failed to evict cached suggestions for theater '%s'", theater_id)
            errors.append(f"suggestions_evict: {exc}")

        try:
            self._theater_access_cache.invalidate_theater(theater_id)
        except Exception as exc:
            logger.exception("Failed to invalidate theater access cache for '%s'", theater_id)
            errors.append(f"access_cache: {exc}")

        self._checkout_locks.pop(theater_id, None)

        try:
            local_removed = bool(self._theater_manager.destroy_theater(theater_id))
        except Exception as exc:
            logger.exception("Failed to delete local theater directory for '%s'", theater_id)
            errors.append(f"local_delete: {exc}")

        try:
            repository_removed = bool(self._theater_repository.delete_theater(theater_id))
        except Exception as exc:
            logger.exception("Failed to delete durable theater package for '%s'", theater_id)
            errors.append(f"repository_delete: {exc}")

        # Re-evict in-memory caches after storage removal to clear any entry
        # populated by a racing read before the database deletion commits.
        try:
            self._canvas_states.evict(theater_id)
            self._theater_access_cache.invalidate_theater(theater_id)
        except Exception as exc:
            logger.exception("Failed post-cleanup cache eviction for theater '%s'", theater_id)
            errors.append(f"post_cache_evict: {exc}")

        return TheaterCleanupResult(
            theater_id=theater_id,
            session_stopped=session_stopped,
            canvas_evicted=canvas_evicted,
            local_removed=local_removed,
            repository_removed=repository_removed,
            tombstone_recorded=tombstone_recorded,
            errors=errors,
        )

    def _cleanup_user_stamps(
        self,
        user_id: int,
        stamps: list[dict[str, int | str]],
        errors: list[str],
    ) -> int:
        """Delete all personal stamp blobs from local storage and GCS."""
        removed = 0
        for stamp in stamps:
            filename = str(stamp.get("filename") or "").strip()
            if not filename:
                continue
            try:
                if self._stamp_storage.delete_stamp(user_id, filename):
                    removed += 1
            except Exception as exc:
                logger.exception("Failed to delete personal stamp '%s' for user %d", filename, user_id)
                errors.append(f"stamp:{filename}: {exc}")

        try:
            removed += int(self._stamp_storage.delete_user_stamps(user_id))
        except Exception as exc:
            logger.exception("Failed to purge personal stamp directory for user %d", user_id)
            errors.append(f"stamp_dir: {exc}")
        return removed

    def delete_account(
        self,
        user_id: int,
        *,
        auth_token: str | None = None,
    ) -> AccountDeletionResult:
        """Quiesce owned sessions, purge owned theaters/drafts/stamps, and delete the user account."""
        errors: list[str] = []

        if auth_token:
            try:
                self._db.invalidate_session_token(auth_token)
            except Exception as exc:
                logger.exception("Failed to invalidate session token during account deletion for user %d", user_id)
                errors.append(f"invalidate_token: {exc}")
            self._auth_session_cache.invalidate_token(auth_token)
        self._auth_session_cache.invalidate_user(user_id)

        theater_ids = self._discover_owned_theater_ids(user_id)
        stamps = self._db.get_user_stamps(user_id)

        theaters_cleaned: list[TheaterCleanupResult] = []
        for theater_id in theater_ids:
            cleanup_result = self.cleanup_theater(
                theater_id,
                owner_user_id=user_id,
                reason="account_deleted",
            )
            theaters_cleaned.append(cleanup_result)
            for err in cleanup_result["errors"]:
                errors.append(f"theater:{theater_id}:{err}")

        stamps_removed = self._cleanup_user_stamps(user_id, stamps, errors)
        self._billing_locks.pop(user_id, None)

        deleted = self._db.delete_user(user_id)

        self._auth_session_cache.invalidate_user(user_id)
        for theater_id in theater_ids:
            self._theater_access_cache.invalidate_theater(theater_id)

        return AccountDeletionResult(
            user_id=user_id,
            deleted=deleted,
            theaters_cleaned=theaters_cleaned,
            stamps_removed=stamps_removed,
            errors=errors,
        )
