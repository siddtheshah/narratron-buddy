"""Database module for user management, authentication, and theater deployment tracking using PostgreSQL."""

import asyncio
import datetime
import hashlib
import os
from pathlib import Path
import secrets
import threading
import time
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from queue import Empty, Queue
from typing import Any, Dict, Iterable, List, Literal, Optional, TypedDict, Union
import logging
import re
from dotenv import load_dotenv
from pydantic import JsonValue
from pricing.pricing_controller import PricingController

load_dotenv()

logger = logging.getLogger(__name__)

MIN_USERNAME_LENGTH: int = 3
MAX_USERNAME_LENGTH: int = 50
MAX_DISPLAY_NAME_LENGTH: int = 50
MIN_PASSWORD_LENGTH: int = 6
MAX_PASSWORD_LENGTH: int = 128


def normalize_display_name(display_name: str) -> str:
    """Validate and normalize an optional user display name (empty string clears it)."""
    cleaned = display_name.strip()
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in cleaned):
        raise ValueError("Display name must be a single line without control characters.")
    if len(cleaned) > MAX_DISPLAY_NAME_LENGTH:
        raise ValueError(f"Display name must be {MAX_DISPLAY_NAME_LENGTH} characters or fewer.")
    return cleaned


def resolve_display_name(username: str, display_name: str | None) -> str:
    """Return the user's display name if set, otherwise fall back to their account username."""
    cleaned = (display_name or "").strip()
    return cleaned if cleaned else username

# A username always identifies one account. An email can identify an account
# only when exactly one user has that email.
_AUTH_ACCOUNT_ID = """
    COALESCE(
        (SELECT id FROM users WHERE LOWER(username) = LOWER(?)),
        (SELECT CASE WHEN COUNT(*) = 1 THEN MIN(id) END
         FROM (SELECT id FROM users WHERE LOWER(email) = LOWER(?) LIMIT 2) AS email_matches)
    )
"""


class DatabaseConnectionTimeout(TimeoutError):
    """Raised when a live database connection is not available in time."""


class DatabaseOperationTimeout(TimeoutError):
    """Raised after a live database operation exceeds its deadline."""


class StorageChargeRecord(TypedDict):
    user_id: int
    storage_bytes: int
    chargeable_bytes: int
    chargeable_gb: float
    hours: int
    amount: float


class StorageBillingTickResult(TypedDict):
    watermark: str
    hours_billed: int
    charges: list[StorageChargeRecord]


class TheaterStorageRecord(TypedDict):
    theater_id: str
    storage_bytes: int | None
    storage_revision: int


class TheaterOwnershipRecord(TypedDict):
    theater_id: str
    owner_user_id: int
    status: str
    created_at: str
    deleted_at: str | None
    deletion_reason: str | None


@dataclass(frozen=True)
class AppStoreCreditEvent:
    environment: str
    transaction_id: str
    product_id: str
    credits: float
    purchased_at: int | None
    price_milliunits: int | None
    currency: str | None
    refund_milli_percent: int = 0
    refund_event_at: int | None = None


class AppStoreCreditResult(TypedDict):
    balance: float
    status: Literal["credited", "refunded"]


class AdventureScore(TypedDict):
    score: int
    upvotes: int
    total_votes: int
    my_vote: int


class BlockedUserRecord(TypedDict):
    user_id: int
    username: str
    display_name: str
    blocked_at: str


class _DictCursor:
    """Wraps a DB-API cursor so fetchone/fetchall return dicts keyed by column name.

    pg8000 returns tuples, so this uses cursor.description
    to map tuple positions to column names after each query.
    """

    def __init__(
        self,
        cursor,
        retry_cursor_factory=None,
        operation_timeout: Optional[float] = None,
        timeout_callback=None,
        sql_adapter=None,
    ):
        self._cursor = cursor
        self._retry_cursor_factory = retry_cursor_factory
        self._operation_timeout = operation_timeout
        self._timeout_callback = timeout_callback
        self._sql_adapter = sql_adapter

    def pin_to_transaction(self) -> None:
        """Keep subsequent reads on this connection, including after a timeout."""
        self._retry_cursor_factory = None

    def execute(self, sql, params=()):
        try:
            self._execute_with_deadline(sql, params)
        except Exception as exc:
            # A response timeout can leave a remote connection unusable.
            # Retrying reads is safe; retrying a write after an unknown outcome
            # could duplicate a credit charge or another state change.
            if not self._retry_cursor_factory or not _is_retryable_read_error(sql, exc):
                raise
            self._cursor = self._retry_cursor_factory()
            self._execute_with_deadline(sql, params)
        return self

    def _execute_with_deadline(self, sql, params) -> None:
        """Execute a statement and tear down a connection that outlives its deadline."""
        sql = self._sql_adapter(sql) if self._sql_adapter else sql
        self._run_with_deadline(lambda: self._cursor.execute(sql, params))

    def _run_with_deadline(self, operation):
        """Run one remote database call within its deadline."""
        if self._operation_timeout is None:
            return operation()

        expired = threading.Event()

        def _expire() -> None:
            expired.set()
            if self._timeout_callback:
                try:
                    self._timeout_callback()
                except Exception:
                    logger.warning("Failed to close a timed-out live database connection.", exc_info=True)

        timer = threading.Timer(self._operation_timeout, _expire)
        timer.daemon = True
        timer.start()
        try:
            result = operation()
        finally:
            timer.cancel()

        if expired.is_set():
            raise DatabaseOperationTimeout(
                f"Live database operation exceeded {self._operation_timeout:.1f}s."
            )
        return result

    def fetchone(self):
        row = self._run_with_deadline(self._cursor.fetchone)
        if row is None:
            return None
        return self._row_to_dict(row)

    def fetchall(self):
        return [self._row_to_dict(r) for r in self._run_with_deadline(self._cursor.fetchall)]

    def _row_to_dict(self, row):
        if isinstance(row, dict):
            return row
        if self._cursor.description is None:
            return row
        cols = [col[0] for col in self._cursor.description]
        return dict(zip(cols, row))

    def __getattr__(self, name):
        return getattr(self._cursor, name)


def _is_retryable_read_error(sql: str, exc: Exception) -> bool:
    """Return whether a failed idempotent query may use a fresh connection."""
    statement = sql.lstrip().upper()
    if not statement.startswith(("SELECT", "PRAGMA", "EXPLAIN")):
        return False
    if isinstance(exc, (TimeoutError, ConnectionError, OSError)) or "interfaceerror" in exc.__class__.__name__.lower():
        return True
    message = str(exc).lower()
    return any(marker in message for marker in ("timeout", "connection", "network", "transport", "interface", "bad parameter", "misuse"))


class _ReusableConnection:
    """Wraps a DB-API connection so context managers commit or rollback without closing the underlying connection."""

    def __init__(
        self,
        conn,
        is_dict_cursor: bool = False,
        lock: Optional[Any] = None,
        retry_cursor_factory=None,
        release_callback=None,
        operation_timeout: Optional[float] = None,
        timeout_callback=None,
        sql_adapter=None,
    ):
        self._conn = conn
        self._is_dict_cursor = is_dict_cursor
        self._lock = lock
        self._retry_cursor_factory = retry_cursor_factory
        self._release_callback = release_callback
        self._operation_timeout = operation_timeout
        self._timeout_callback = timeout_callback
        self._sql_adapter = sql_adapter

    def cursor(self):
        if self._is_dict_cursor:
            return _DictCursor(
                self._conn.cursor(),
                self._retry_cursor_factory,
                operation_timeout=self._operation_timeout,
                timeout_callback=self._timeout_callback,
                sql_adapter=self._sql_adapter,
            )
        return self._conn.cursor()

    def commit(self):
        self._run_with_deadline(self._conn.commit)

    def rollback(self):
        try:
            self._run_with_deadline(self._conn.rollback)
        except Exception:
            pass

    def close(self):
        try:
            self._conn.close()
        except Exception:
            pass

    def __enter__(self):
        if self._lock:
            started_at = time.monotonic()
            self._lock.acquire()
            wait_seconds = time.monotonic() - started_at
            if wait_seconds >= 0.5:
                logger.warning("Waited %.2fs for the shared database connection.", wait_seconds)
        return self

    def _run_with_deadline(self, operation) -> None:
        """Keep a stuck transaction finalization from retaining a live lease."""
        if self._operation_timeout is None:
            operation()
            return

        expired = threading.Event()

        def _expire() -> None:
            expired.set()
            if self._timeout_callback:
                try:
                    self._timeout_callback()
                except Exception:
                    logger.warning("Failed to close a timed-out live database connection.", exc_info=True)

        timer = threading.Timer(self._operation_timeout, _expire)
        timer.daemon = True
        timer.start()
        try:
            operation()
        finally:
            timer.cancel()

        if expired.is_set():
            raise DatabaseOperationTimeout(
                f"Live database operation exceeded {self._operation_timeout:.1f}s."
            )

    def __exit__(self, exc_type, exc_val, exc_tb):
        try:
            if exc_type is not None:
                # A timed-out live operation marks this lease as poisoned.
                # Calling rollback after the driver has timed out can panic
                # while the driver is still processing it, so discard the lease instead.
                if getattr(self, "_discard_connection", None) is not self._conn:
                    self.rollback()
            else:
                self.commit()
        finally:
            if self._lock:
                self._lock.release()
            if self._release_callback:
                self._release_callback(self._conn)
        return False

    def __getattr__(self, name):
        return getattr(self._conn, name)


class _DatabaseManagerBase:
    """Shared Narratron queries; concrete backends own connection details."""

    def __init__(self, pricing_controller: PricingController) -> None:
        self.pricing_controller = pricing_controller

    @staticmethod
    def _get_live_connection_timeout(value: Optional[float]) -> float:
        """Return a bounded timeout for each Cloud SQL operation."""
        try:
            timeout = float(5.0 if value is None else value)
        except (TypeError, ValueError):
            timeout = 5.0
        return max(0.1, timeout)

    @staticmethod
    def _get_live_pool_size(value: Optional[int]) -> int:
        """Return a bounded live connection pool size."""
        try:
            size = int(8 if value is None else value)
        except (TypeError, ValueError):
            size = 8
        return min(max(1, size), 32)

    def _get_live_checkout_timeout(self, value: Optional[float]) -> float:
        """Bound how long a request may wait for an idle live connection."""
        try:
            timeout = float(self._live_connection_timeout if value is None else value)
        except (TypeError, ValueError):
            timeout = self._live_connection_timeout
        return max(0.1, timeout)

    def get_pricing_rates(self) -> Dict[str, float]:
        """Return current pricing rates dictionary for polling."""
        return self.pricing_controller.get_rates()

    def _get_connection(self):
        raise NotImplementedError

    def add_music_catalog_track(
        self,
        track_id: str,
        artifact_filename: str,
        prompt: str,
        provider: str,
        model: str,
        term_frequencies: Dict[str, int],
    ) -> None:
        """Persist one private catalog document and its corpus statistics.

        This index deliberately lives only in Cloud SQL PostgreSQL. Local
        development can generate music normally without attempting a database
        connection or maintaining a divergent search index.
        """
        if not self.is_live:
            return
        token_count = sum(term_frequencies.values())
        if not token_count:
            return
        now = datetime.datetime.now(datetime.timezone.utc).isoformat()
        with self._get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute(
                "INSERT INTO music_catalog_tracks "
                "(id, artifact_filename, prompt, provider, model, token_count, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (track_id, artifact_filename, prompt, provider, model, token_count, now),
            )
            for term, frequency in term_frequencies.items():
                cursor.execute(
                    "INSERT INTO music_catalog_terms (track_id, term, term_frequency) VALUES (?, ?, ?)",
                    (track_id, term, frequency),
                )
                cursor.execute(
                    "INSERT INTO music_catalog_term_stats (term, document_frequency) VALUES (?, 1) "
                    "ON CONFLICT (term) DO UPDATE SET document_frequency = "
                    "music_catalog_term_stats.document_frequency + 1",
                    (term,),
                )
            cursor.execute(
                "UPDATE music_catalog_stats SET document_count = document_count + 1, "
                "total_token_count = total_token_count + ? WHERE id = TRUE",
                (token_count,),
            )

    def find_music_catalog_candidates(
        self, term_frequencies: Dict[str, int], limit: int = 5
    ) -> List[Dict[str, Any]]:
        """Return BM25-ranked private catalog candidates from PostgreSQL."""
        if not self.is_live or not term_frequencies:
            return []
        values_sql = ", ".join("(?, ?)" for _ in term_frequencies)
        params: list[Any] = [value for item in term_frequencies.items() for value in item]
        params.append(max(1, int(limit)))
        sql = f"""
            WITH raw_query_terms(term, query_tf) AS (VALUES {values_sql}),
            query_terms AS (
                -- pg8000 may bind VALUES parameters as text.  Cast here so
                -- BM25 arithmetic never depends on driver type inference.
                SELECT term::TEXT, query_tf::DOUBLE PRECISION
                FROM raw_query_terms
            ),
            corpus AS (
                SELECT document_count, total_token_count,
                       total_token_count::DOUBLE PRECISION / NULLIF(document_count, 0) AS average_length
                FROM music_catalog_stats WHERE id = TRUE
            ), scores AS (
                SELECT terms.track_id,
                    SUM(
                        LN(1 + (corpus.document_count - stats.document_frequency + 0.5)
                           / (stats.document_frequency + 0.5))
                        * ((terms.term_frequency * 2.2)
                           / (terms.term_frequency + 1.2 * (1 - 0.75
                              + 0.75 * tracks.token_count / NULLIF(corpus.average_length, 0))))
                        * query_terms.query_tf
                    ) AS bm25_score
                FROM query_terms
                JOIN music_catalog_terms AS terms ON terms.term = query_terms.term
                JOIN music_catalog_term_stats AS stats ON stats.term = terms.term
                JOIN music_catalog_tracks AS tracks ON tracks.id = terms.track_id
                CROSS JOIN corpus
                GROUP BY terms.track_id
            )
            SELECT tracks.id, tracks.artifact_filename AS filename, tracks.prompt, scores.bm25_score
            FROM scores JOIN music_catalog_tracks AS tracks ON tracks.id = scores.track_id
            ORDER BY scores.bm25_score DESC
            LIMIT ?
        """
        with self._get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute(sql, tuple(params))
            return cursor.fetchall()

    def add_sound_effects_catalog_clip(
        self,
        clip_id: str,
        artifact_filename: str,
        prompt: str,
        provider: str,
        model: str,
        term_frequencies: Mapping[str, int],
    ) -> None:
        """Persist one private sound effects catalog document and its corpus statistics.

        This index deliberately lives only in Cloud SQL PostgreSQL. Local
        development can generate sound effects normally without attempting a
        database connection or maintaining a divergent search index.
        """
        if not self.is_live:
            return
        token_count = sum(term_frequencies.values())
        if not token_count:
            return
        now = datetime.datetime.now(datetime.timezone.utc).isoformat()
        with self._get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute(
                "INSERT INTO sound_effects_catalog_clips "
                "(id, artifact_filename, prompt, provider, model, token_count, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (clip_id, artifact_filename, prompt, provider, model, token_count, now),
            )
            for term, frequency in term_frequencies.items():
                cursor.execute(
                    "INSERT INTO sound_effects_catalog_terms (clip_id, term, term_frequency) "
                    "VALUES (?, ?, ?)",
                    (clip_id, term, frequency),
                )
                cursor.execute(
                    "INSERT INTO sound_effects_catalog_term_stats (term, document_frequency) "
                    "VALUES (?, 1) "
                    "ON CONFLICT (term) DO UPDATE SET document_frequency = "
                    "sound_effects_catalog_term_stats.document_frequency + 1",
                    (term,),
                )
            cursor.execute(
                "UPDATE sound_effects_catalog_stats SET document_count = document_count + 1, "
                "total_token_count = total_token_count + ? WHERE id = TRUE",
                (token_count,),
            )

    def find_sound_effects_catalog_candidates(
        self,
        term_frequencies: Mapping[str, int],
        limit: int = 5,
    ) -> list[dict[str, JsonValue]]:
        """Return BM25-ranked private sound effects catalog candidates from PostgreSQL."""
        if not self.is_live or not term_frequencies:
            return []
        values_sql = ", ".join("(?, ?)" for _ in term_frequencies)
        params: list[str | int] = []
        for term, frequency in term_frequencies.items():
            params.append(term)
            params.append(frequency)
        params.append(max(1, int(limit)))
        sql = f"""
            WITH raw_query_terms(term, query_tf) AS (VALUES {values_sql}),
            query_terms AS (
                -- pg8000 may bind VALUES parameters as text.  Cast here so
                -- BM25 arithmetic never depends on driver type inference.
                SELECT term::TEXT, query_tf::DOUBLE PRECISION
                FROM raw_query_terms
            ),
            corpus AS (
                SELECT document_count, total_token_count,
                       total_token_count::DOUBLE PRECISION / NULLIF(document_count, 0) AS average_length
                FROM sound_effects_catalog_stats WHERE id = TRUE
            ), scores AS (
                SELECT terms.clip_id,
                    SUM(
                        LN(1 + (corpus.document_count - stats.document_frequency + 0.5)
                           / (stats.document_frequency + 0.5))
                        * ((terms.term_frequency * 2.2)
                           / (terms.term_frequency + 1.2 * (1 - 0.75
                              + 0.75 * clips.token_count / NULLIF(corpus.average_length, 0))))
                        * query_terms.query_tf
                    ) AS bm25_score
                FROM query_terms
                JOIN sound_effects_catalog_terms AS terms ON terms.term = query_terms.term
                JOIN sound_effects_catalog_term_stats AS stats ON stats.term = terms.term
                JOIN sound_effects_catalog_clips AS clips ON clips.id = terms.clip_id
                CROSS JOIN corpus
                GROUP BY terms.clip_id
            )
            SELECT clips.id, clips.artifact_filename AS filename, clips.prompt, scores.bm25_score
            FROM scores JOIN sound_effects_catalog_clips AS clips ON clips.id = scores.clip_id
            ORDER BY scores.bm25_score DESC
            LIMIT ?
        """
        with self._get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute(sql, tuple(params))
            return cursor.fetchall()

    def _open_live_connection(self):
        raise NotImplementedError

    def _ensure_live_pool(self) -> None:
        """Create the live connection pool once, before serving requests."""
        with self._connection_lock:
            if self._live_pool is not None:
                return

            logger.info(
                "Preparing Cloud SQL PostgreSQL connection pool (max size=%d, connection timeout=%.1fs).",
                self._live_pool_size,
                self._live_connection_timeout,
            )
            pool = Queue(maxsize=self._live_pool_size)
            try:
                self._live_pool = pool
                self._live_pool_total = 0
                self._live_pool_closed = False
                self._ensure_tables_exist()
            except Exception:
                self._live_pool = None
                self._live_pool_total = 0
                raise

    def _checkout_live_connection(self) -> _ReusableConnection:
        create_connection = False
        with self._connection_lock:
            pool = self._live_pool
            if pool is None or self._live_pool_closed:
                raise DatabaseConnectionTimeout("Live database connection pool is unavailable.")
            try:
                conn = pool.get_nowait()
            except Empty:
                if self._live_pool_total < self._live_pool_size:
                    self._live_pool_total += 1
                    conn = None
                    create_connection = True
                else:
                    conn = None

        if create_connection:
            try:
                conn = self._open_live_connection()
            except Exception:
                with self._connection_lock:
                    self._live_pool_total = max(0, self._live_pool_total - 1)
                raise

        if conn is None:
            try:
                conn = pool.get(timeout=self._live_checkout_timeout)
            except Empty as exc:
                raise DatabaseConnectionTimeout(
                    f"Timed out after {self._live_checkout_timeout:.1f}s waiting for a live database connection."
                ) from exc

        lease = _ReusableConnection(
            conn,
            is_dict_cursor=True,
            operation_timeout=self._live_connection_timeout,
            sql_adapter=self._adapt_sql,
        )
        lease._release_callback = lambda returned: self._release_live_connection(lease, returned)
        lease._retry_cursor_factory = lambda: self._replace_live_cursor(lease)
        lease._timeout_callback = lambda: self._discard_live_connection(lease)
        return lease

    def _release_live_connection(self, lease: _ReusableConnection, conn) -> None:
        """Return a lease to its pool, or close it after shutdown."""
        should_close = False
        with self._connection_lock:
            pool = self._live_pool
            if getattr(lease, "_discard_connection", None) is conn:
                self._live_pool_total = max(0, self._live_pool_total - 1)
                should_close = True
            elif pool is not None and not self._live_pool_closed:
                try:
                    pool.put_nowait(conn)
                    return
                except Exception:
                    logger.warning("Failed to return live database connection to pool.", exc_info=True)
            else:
                should_close = True
        try:
            # Close only after the database call has returned. Closing from
            # the deadline timer races an active driver call.
            if should_close:
                conn.close()
        except Exception:
            pass

    def _discard_live_connection(self, lease: _ReusableConnection) -> None:
        """Mark a timed-out lease for disposal after its active call returns."""
        conn = lease._conn
        lease._discard_connection = conn
        logger.warning(
            "Live database operation exceeded %.1fs; discarding its connection after the operation returns.",
            self._live_connection_timeout,
        )

    def _replace_live_cursor(self, lease: _ReusableConnection):
        """Replace only the failed lease before retrying an idempotent read."""
        logger.warning("Retrying a failed Cloud SQL read with a new connection.")
        replacement = self._open_live_connection()
        old_connection = lease._conn
        lease._conn = replacement
        lease._discard_connection = None
        try:
            old_connection.close()
        except Exception:
            pass
        return replacement.cursor()

    def _ensure_tables_exist(self) -> None:
        if getattr(self, "_initializing_tables", False):
            return
        self._initializing_tables = True
        try:
            self._init_db()
        finally:
            self._initializing_tables = False

    def _init_db(self) -> None:
        """Initialize database schema from storage/schema/postgres.sql if tables do not exist."""
        schema_path = Path(__file__).resolve().parent / "schema" / "postgres.sql"
        if not schema_path.is_file():
            schema_path = Path(r"C:\Users\sidds\Documents\narratron-buddy\storage\schema\postgres.sql")

        schema_sql = schema_path.read_text(encoding="utf-8")
        with self._get_connection() as conn:
            cursor = conn.cursor()
            for statement in schema_sql.split(";"):
                statement = "\n".join(
                    line for line in statement.splitlines() if not line.lstrip().startswith("--")
                ).strip()
                if statement:
                    cursor.execute(statement)
            conn.commit()

    @staticmethod
    def _adapt_sql(sql: str) -> str:
        """Translate generic parameter placeholders and syntax for PostgreSQL."""
        translated = sql.replace("?", "%s")
        translated = translated.replace("INSERT OR IGNORE INTO", "INSERT INTO")
        if "INSERT OR IGNORE INTO" in sql:
            translated = translated.rstrip().rstrip(";") + " ON CONFLICT DO NOTHING"
        return translated

    def register_user(
        self,
        username: str,
        email: str,
        password: str,
        *,
        age_attested: bool = False,
        display_name: str = "",
    ) -> dict[str, str | int | float | None]:
        """Register a new user account."""
        username_clean = username.strip()
        display_name_clean = normalize_display_name(display_name)
        email_clean = email.strip().lower()
        if not username_clean or not email_clean or not password:
            raise ValueError("Username, email, and password are required.")
        if len(username_clean) < MIN_USERNAME_LENGTH or len(username_clean) > MAX_USERNAME_LENGTH:
            raise ValueError(
                f"Username must be between {MIN_USERNAME_LENGTH} and {MAX_USERNAME_LENGTH} characters."
            )
        if len(password) < MIN_PASSWORD_LENGTH or len(password) > MAX_PASSWORD_LENGTH:
            raise ValueError(
                f"Password must be between {MIN_PASSWORD_LENGTH} and {MAX_PASSWORD_LENGTH} characters."
            )

        salt = secrets.token_hex(16)
        password_hash = hashlib.sha256((password + salt).encode("utf-8")).hexdigest()
        created_at = datetime.datetime.now(datetime.timezone.utc).isoformat()
        age_attested_at = created_at if age_attested else None
        age_attestation_version = "13-plus-v1" if age_attested else None

        with self._get_connection() as conn:
            cursor = conn.cursor()
            try:
                cursor.execute(
                    "INSERT INTO users (username, display_name, email, password_hash, salt, created_at, credits, age_attested_at, age_attestation_version) "
                    "VALUES (?, ?, ?, ?, ?, ?, 0.0, ?, ?) ON CONFLICT (LOWER(username)) DO NOTHING RETURNING id",
                    (username_clean, display_name_clean, email_clean, password_hash, salt, created_at, age_attested_at, age_attestation_version)
                )
            except Exception as exc:
                # Older databases retain the unique email index until migration.
                if "users_email_lower_unique" in str(exc):
                    raise ValueError("Email already registered.") from exc
                raise
            row = cursor.fetchone()
            if row is None:
                raise ValueError("Username already exists.")
            return {
                "id": row["id"],
                "username": username_clean,
                "display_name": resolve_display_name(username_clean, display_name_clean),
                "email": email_clean,
                "credits": 0.0,
                "total_voice_minutes": 0.0,
                "total_live_agent_tool_calls": 0,
                "total_images_created": 0,
                "total_music_created": 0,
                "total_story_plans": 0,
                "total_character_voiced_turns": 0,
                "total_interactive_canvas_used": 0,
                "total_sound_effects_used": 0,
                "mic_sensitivity": 0.5,
                "created_at": created_at,
            }

    def authenticate_user(self, username_or_email: str, password: str) -> Optional[Dict]:
        """Authenticate user credentials."""
        query_val = username_or_email.strip()
        if not query_val or not password:
            return None

        with self._get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute(
                "SELECT id, username, display_name, email, password_hash, salt, credits, total_voice_minutes, "
                "total_live_agent_tool_calls, total_images_created, total_music_created, total_story_plans, "
                "total_character_voiced_turns, total_interactive_canvas_used, total_sound_effects_used, mic_sensitivity, created_at "
                f"FROM users WHERE banned_at IS NULL AND id = {_AUTH_ACCOUNT_ID}",
                (query_val, query_val)
            )
            row = cursor.fetchone()
            if not row:
                return None

            user_dict = dict(row)
            expected_hash = hashlib.sha256((password + user_dict["salt"]).encode("utf-8")).hexdigest()
            if secrets.compare_digest(expected_hash, user_dict["password_hash"]):
                return {
                    "id": user_dict["id"],
                    "username": user_dict["username"],
                    "display_name": resolve_display_name(user_dict["username"], user_dict.get("display_name")),
                    "email": user_dict["email"],
                    "credits": user_dict.get("credits", 0.0),
                    "total_voice_minutes": user_dict.get("total_voice_minutes", 0.0),
                    "total_live_agent_tool_calls": user_dict.get("total_live_agent_tool_calls", 0),
                    "total_images_created": user_dict.get("total_images_created", 0),
                    "total_music_created": user_dict.get("total_music_created", 0),
                    "total_story_plans": user_dict.get("total_story_plans", 0),
                    "total_character_voiced_turns": user_dict.get("total_character_voiced_turns", 0),
                    "total_interactive_canvas_used": user_dict.get("total_interactive_canvas_used", 0),
                    "total_sound_effects_used": user_dict.get("total_sound_effects_used", 0),
                    "mic_sensitivity": user_dict.get("mic_sensitivity", 0.5),
                    "created_at": user_dict["created_at"]
                }
            return None

    def get_user_by_id(self, user_id: int) -> Optional[Dict]:
        with self._get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute("SELECT id, username, display_name, email, credits, total_voice_minutes, total_live_agent_tool_calls, total_images_created, total_music_created, total_story_plans, total_character_voiced_turns, total_interactive_canvas_used, total_sound_effects_used, mic_sensitivity, created_at FROM users WHERE id = ?", (user_id,))
            row = cursor.fetchone()
            if not row:
                return None
            user_dict = dict(row)
            user_dict["display_name"] = resolve_display_name(user_dict["username"], user_dict.get("display_name"))
            return user_dict

    def delete_user(self, user_id: int) -> bool:
        """Permanently delete a user account, tombstoning owned theaters and cascading dependent records."""
        now_iso = datetime.datetime.now(datetime.timezone.utc).isoformat()
        with self._get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute(
                "SELECT theater_id, created_at FROM theaters WHERE user_id = ?",
                (user_id,),
            )
            owned_rows = cursor.fetchall()
            for row in owned_rows:
                theater_id = str(row["theater_id"])
                created_at = str(row["created_at"] or now_iso)
                cursor.execute(
                    """
                    INSERT INTO theater_ownership_records
                        (theater_id, owner_user_id, status, created_at, deleted_at, deletion_reason)
                    VALUES (?, ?, 'deleted', ?, ?, 'account_deleted')
                    ON CONFLICT(theater_id) DO UPDATE SET
                        status = 'deleted',
                        deleted_at = COALESCE(theater_ownership_records.deleted_at, excluded.deleted_at),
                        deletion_reason = COALESCE(theater_ownership_records.deletion_reason, excluded.deletion_reason)
                    """,
                    (theater_id, user_id, created_at, now_iso),
                )
            cursor.execute(
                """
                UPDATE theater_ownership_records
                SET status = 'deleted',
                    deleted_at = COALESCE(deleted_at, ?),
                    deletion_reason = COALESCE(deletion_reason, 'account_deleted')
                WHERE owner_user_id = ?
                """,
                (now_iso, user_id),
            )
            cursor.execute("DELETE FROM users WHERE id = ?", (user_id,))
            deleted = bool(cursor.rowcount and cursor.rowcount > 0)
            conn.commit()
            return deleted

    def get_users_by_ids(self, user_ids: Iterable[int]) -> Dict[int, Dict]:
        """Return the requested users in one batched lookup, keyed by user ID."""
        ids = list(dict.fromkeys(user_id for user_id in user_ids if user_id is not None))
        if not ids:
            return {}

        users: Dict[int, Dict] = {}
        # Keep the batch safely bounded below driver variable limits.
        with self._get_connection() as conn:
            cursor = conn.cursor()
            for start in range(0, len(ids), 900):
                batch = ids[start:start + 900]
                placeholders = ", ".join("?" for _ in batch)
                cursor.execute(
                    f"SELECT id, username, display_name FROM users WHERE id IN ({placeholders})",
                    tuple(batch),
                )
                for row in cursor.fetchall():
                    user_dict = dict(row)
                    user_dict["display_name"] = resolve_display_name(
                        user_dict["username"], user_dict.get("display_name")
                    )
                    users[user_dict["id"]] = user_dict
        return users

    def get_user_profile(self, username: str, viewer_user_id: Optional[int] = None) -> Optional[Dict[str, Any]]:
        """Return a public profile, exposing stats only to its owner when private."""
        with self._get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute(
                "SELECT id, username, display_name, bio, stats_visible, lifetime_credits_used, profile_color FROM users WHERE LOWER(username) = LOWER(?)",
                (username.strip(),),
            )
            user = cursor.fetchone()
            if not user:
                return None
            profile = dict(user)
            profile["display_name"] = resolve_display_name(
                profile["username"], profile.get("display_name")
            )
            profile_user_id = profile.pop("id")
            is_owner = profile_user_id == viewer_user_id
            stats_visible = bool(profile.pop("stats_visible", False))
            profile["is_owner"] = is_owner
            profile["stats_visible"] = stats_visible
            if is_owner or stats_visible:
                cursor.execute(
                    """
                    SELECT COUNT(*) AS count
                    FROM theater_views views
                    JOIN theaters ON theaters.theater_id = views.theater_id
                    WHERE theaters.user_id = ?
                    """,
                    (profile_user_id,),
                )
                profile["stats"] = {
                    "lifetime_credits_used": profile.pop("lifetime_credits_used", 0.0),
                    "theater_views": cursor.fetchone()["count"],
                }
            else:
                profile.pop("lifetime_credits_used", None)
                profile["stats"] = None
            profile["stamps"] = self.get_user_stamps(profile_user_id)
            return profile

    def friend_action(self, user_id: int, username: str, action: str) -> None:
        """Change a single undirected relationship; only its recipient may accept."""
        with self._get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute("SELECT id FROM users WHERE LOWER(username) = LOWER(?)", (username.strip(),))
            target = cursor.fetchone()
            if not target:
                raise ValueError("User not found.")
            target_id = int(target["id"])
            if user_id == target_id:
                raise ValueError("You cannot friend yourself.")
            pair = (min(user_id, target_id), max(user_id, target_id))
            if action in {"request", "accept"}:
                cursor.execute(
                    "SELECT 1 FROM user_blocks "
                    "WHERE (blocker_user_id = ? AND blocked_user_id = ?) "
                    "   OR (blocker_user_id = ? AND blocked_user_id = ?) LIMIT 1",
                    (user_id, target_id, target_id, user_id),
                )
                if cursor.fetchone() is not None:
                    raise ValueError("Cannot update friendship while a user block is active.")
            if action == "request":
                cursor.execute(
                    "INSERT INTO friendships (user_low, user_high, requester_id) VALUES (?, ?, ?) ON CONFLICT (user_low, user_high) DO NOTHING",
                    (*pair, user_id),
                )
            elif action == "accept":
                cursor.execute(
                    "UPDATE friendships SET status = 'accepted' WHERE user_low = ? AND user_high = ? AND requester_id = ? AND status = 'pending'",
                    (*pair, target_id),
                )
                if not cursor.rowcount:
                    raise ValueError("No incoming friend request to accept.")
            elif action == "remove":
                cursor.execute("DELETE FROM friendships WHERE user_low = ? AND user_high = ?", pair)
            else:
                raise ValueError("Unknown friend action.")

    def adventure_scores(self, user_id: int | None) -> dict[str, AdventureScore]:
        with self._get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute(
                """SELECT adventure_id, SUM(vote) AS score,
                          COUNT(*) FILTER (WHERE vote = 1) AS upvotes,
                          COUNT(*) AS total_votes,
                          COALESCE(MAX(vote) FILTER (WHERE user_id = ?), 0) AS my_vote
                   FROM adventure_votes GROUP BY adventure_id""",
                (user_id,),
            )
            return {
                row["adventure_id"]: AdventureScore(
                    score=row["score"],
                    upvotes=row["upvotes"],
                    total_votes=row["total_votes"],
                    my_vote=row["my_vote"],
                )
                for row in cursor.fetchall()
            }

    def vote_on_adventure(self, adventure_id: str, user_id: int, vote: int) -> AdventureScore:
        """Toggle or update a user's vote for an adventure and return the updated tally."""
        with self._get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute(
                "SELECT vote FROM adventure_votes WHERE adventure_id = ? AND user_id = ?",
                (adventure_id, user_id),
            )
            existing = cursor.fetchone()
            if existing is not None and existing["vote"] == vote:
                cursor.execute(
                    "DELETE FROM adventure_votes WHERE adventure_id = ? AND user_id = ?",
                    (adventure_id, user_id),
                )
            else:
                cursor.execute(
                    """INSERT INTO adventure_votes (adventure_id, user_id, vote)
                       VALUES (?, ?, ?)
                       ON CONFLICT (adventure_id, user_id) DO UPDATE SET vote = excluded.vote""",
                    (adventure_id, user_id, vote),
                )
            cursor.execute(
                """SELECT COALESCE(SUM(vote), 0) AS score,
                          COUNT(*) FILTER (WHERE vote = 1) AS upvotes,
                          COUNT(*) AS total_votes,
                          COALESCE(MAX(vote) FILTER (WHERE user_id = ?), 0) AS my_vote
                   FROM adventure_votes WHERE adventure_id = ?""",
                (user_id, adventure_id),
            )
            row = cursor.fetchone()
            conn.commit()
            return AdventureScore(
                score=row["score"],
                upvotes=row["upvotes"],
                total_votes=row["total_votes"],
                my_vote=row["my_vote"],
            )

    def block_user(self, blocker_user_id: int, blocked_username: str) -> BlockedUserRecord:
        """Persistently block *blocked_username* for *blocker_user_id* (idempotent)."""
        clean_username = blocked_username.strip()
        if not clean_username:
            raise ValueError("Username is required.")
        with self._get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute(
                "SELECT id, username, display_name FROM users WHERE LOWER(username) = LOWER(?)",
                (clean_username,),
            )
            target = cursor.fetchone()
            if target is None:
                raise LookupError("User not found.")
            target_id = int(target["id"])
            target_username = str(target["username"])
            target_display_name = resolve_display_name(target_username, target.get("display_name"))
            if blocker_user_id == target_id:
                raise ValueError("You cannot block yourself.")
            now_iso = datetime.datetime.now(datetime.timezone.utc).isoformat()
            cursor.execute(
                "INSERT INTO user_blocks (blocker_user_id, blocked_user_id, created_at) "
                "VALUES (?, ?, ?) ON CONFLICT (blocker_user_id, blocked_user_id) DO NOTHING",
                (blocker_user_id, target_id, now_iso),
            )
            pair = (min(blocker_user_id, target_id), max(blocker_user_id, target_id))
            cursor.execute(
                "DELETE FROM friendships WHERE user_low = ? AND user_high = ?",
                pair,
            )
            cursor.execute(
                "SELECT created_at FROM user_blocks WHERE blocker_user_id = ? AND blocked_user_id = ?",
                (blocker_user_id, target_id),
            )
            row = cursor.fetchone()
            blocked_at = str(row["created_at"]) if row is not None else now_iso
            conn.commit()
            return {
                "user_id": target_id,
                "username": target_username,
                "display_name": target_display_name,
                "blocked_at": blocked_at,
            }

    def block_user_by_id(self, blocker_user_id: int, blocked_user_id: int) -> BlockedUserRecord:
        """Persistently block *blocked_user_id* for *blocker_user_id* (idempotent)."""
        if blocker_user_id == blocked_user_id:
            raise ValueError("You cannot block yourself.")
        with self._get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute("SELECT id, username, display_name FROM users WHERE id = ?", (blocked_user_id,))
            target = cursor.fetchone()
            if target is None:
                raise LookupError("User not found.")
            target_id = int(target["id"])
            target_username = str(target["username"])
            target_display_name = resolve_display_name(target_username, target.get("display_name"))
            now_iso = datetime.datetime.now(datetime.timezone.utc).isoformat()
            cursor.execute(
                "INSERT INTO user_blocks (blocker_user_id, blocked_user_id, created_at) "
                "VALUES (?, ?, ?) ON CONFLICT (blocker_user_id, blocked_user_id) DO NOTHING",
                (blocker_user_id, target_id, now_iso),
            )
            pair = (min(blocker_user_id, target_id), max(blocker_user_id, target_id))
            cursor.execute(
                "DELETE FROM friendships WHERE user_low = ? AND user_high = ?",
                pair,
            )
            cursor.execute(
                "SELECT created_at FROM user_blocks WHERE blocker_user_id = ? AND blocked_user_id = ?",
                (blocker_user_id, target_id),
            )
            row = cursor.fetchone()
            blocked_at = str(row["created_at"]) if row is not None else now_iso
            conn.commit()
            return {
                "user_id": target_id,
                "username": target_username,
                "display_name": target_display_name,
                "blocked_at": blocked_at,
            }

    def unblock_user(self, blocker_user_id: int, blocked_username: str) -> bool:
        """Idempotently remove a user block by username."""
        clean_username = blocked_username.strip()
        if not clean_username:
            return False
        with self._get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute(
                "DELETE FROM user_blocks "
                "WHERE blocker_user_id = ? "
                "  AND blocked_user_id IN (SELECT id FROM users WHERE LOWER(username) = LOWER(?))",
                (blocker_user_id, clean_username),
            )
            conn.commit()
            return bool(cursor.rowcount and cursor.rowcount > 0)

    def unblock_user_by_id(self, blocker_user_id: int, blocked_user_id: int) -> bool:
        """Idempotently remove a user block by user ID."""
        with self._get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute(
                "DELETE FROM user_blocks WHERE blocker_user_id = ? AND blocked_user_id = ?",
                (blocker_user_id, blocked_user_id),
            )
            conn.commit()
            return bool(cursor.rowcount and cursor.rowcount > 0)

    def list_blocked_users(self, blocker_user_id: int) -> list[BlockedUserRecord]:
        """List all users blocked by *blocker_user_id*, newest first."""
        with self._get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute(
                """SELECT u.id AS user_id, u.username, u.display_name, b.created_at AS blocked_at
                FROM user_blocks b
                JOIN users u ON u.id = b.blocked_user_id
                WHERE b.blocker_user_id = ?
                ORDER BY b.created_at DESC, LOWER(u.username) ASC""",
                (blocker_user_id,),
            )
            return [
                {
                    "user_id": int(row["user_id"]),
                    "username": str(row["username"]),
                    "display_name": resolve_display_name(str(row["username"]), row.get("display_name")),
                    "blocked_at": str(row["blocked_at"]),
                }
                for row in cursor.fetchall()
            ]

    def get_blocked_usernames(self, blocker_user_id: int) -> frozenset[str]:
        """Return lowercased usernames of users blocked by *blocker_user_id*."""
        with self._get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute(
                """SELECT LOWER(u.username) AS username_lower
                FROM user_blocks b
                JOIN users u ON u.id = b.blocked_user_id
                WHERE b.blocker_user_id = ?""",
                (blocker_user_id,),
            )
            return frozenset(str(row["username_lower"]) for row in cursor.fetchall())

    def is_user_blocked(self, blocker_user_id: int, target_user_id: int) -> bool:
        """Return True when *blocker_user_id* has blocked *target_user_id*."""
        with self._get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute(
                "SELECT 1 FROM user_blocks WHERE blocker_user_id = ? AND blocked_user_id = ? LIMIT 1",
                (blocker_user_id, target_user_id),
            )
            return cursor.fetchone() is not None

    def get_friendships(self, user_id: int) -> list[dict[str, JsonValue]]:
        """List accepted friends and incoming/outgoing requests without private data."""
        with self._get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute(
                """SELECT u.username, u.display_name, f.status, f.requester_id
                FROM friendships f JOIN users u
                  ON u.id = CASE WHEN f.user_low = ? THEN f.user_high ELSE f.user_low END
                WHERE f.user_low = ? OR f.user_high = ? ORDER BY LOWER(u.username)""",
                (user_id, user_id, user_id),
            )
            return [
                {
                    "username": row["username"],
                    "display_name": resolve_display_name(row["username"], row.get("display_name")),
                    "status": row["status"] if row["status"] == "accepted" else (
                        "outgoing" if row["requester_id"] == user_id else "incoming"
                    ),
                }
                for row in cursor.fetchall()
            ]

    def get_friend_theaters(self, user_id: int) -> list[dict[str, JsonValue]]:
        """Only accepted friends grant discovery of their joinable theaters."""
        with self._get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute(
                """SELECT t.theater_id, t.name, t.join_key, u.username, u.display_name
                FROM friendships f JOIN users u
                  ON u.id = CASE WHEN f.user_low = ? THEN f.user_high ELSE f.user_low END
                JOIN theaters t ON t.user_id = u.id
                WHERE (f.user_low = ? OR f.user_high = ?) AND f.status = 'accepted'
                  AND t.join_key IS NOT NULL AND t.join_key <> ''
                  AND NOT EXISTS (
                      SELECT 1 FROM user_blocks b
                      WHERE (b.blocker_user_id = ? AND b.blocked_user_id = u.id)
                         OR (b.blocker_user_id = u.id AND b.blocked_user_id = ?)
                  )
                ORDER BY LOWER(u.username), t.name, t.theater_id""",
                (user_id, user_id, user_id, user_id, user_id),
            )
            results: list[dict[str, JsonValue]] = []
            for row in cursor.fetchall():
                entry = dict(row)
                entry["display_name"] = resolve_display_name(str(entry["username"]), entry.get("display_name"))
                results.append(entry)
            return results

    def update_user_profile(
        self,
        user_id: int,
        bio: str,
        stats_visible: bool,
        profile_color: str,
        display_name: str | None = None,
    ) -> bool:
        """Update the owner-controlled public fields of a profile."""
        if len(bio) > 1_000:
            raise ValueError("Bio must be 1,000 characters or fewer.")
        if not re.fullmatch(r"#[0-9a-fA-F]{6}", profile_color):
            raise ValueError("Profile color must be a six-digit hex color.")
        normalized_display_name = (
            normalize_display_name(display_name) if display_name is not None else None
        )
        with self._get_connection() as conn:
            cursor = conn.cursor()
            if normalized_display_name is not None:
                cursor.execute(
                    "UPDATE users SET bio = ?, stats_visible = ?, profile_color = ?, display_name = ? WHERE id = ?",
                    (bio.strip(), int(stats_visible), profile_color.lower(), normalized_display_name, user_id),
                )
            else:
                cursor.execute(
                    "UPDATE users SET bio = ?, stats_visible = ?, profile_color = ? WHERE id = ?",
                    (bio.strip(), int(stats_visible), profile_color.lower(), user_id),
                )
            return cursor.rowcount > 0

    def get_user_by_username(
        self, username: str
    ) -> Optional[Dict[str, Union[str, int, float, bool, None]]]:
        """Retrieve user record by username."""
        clean_username = username.strip()
        if not clean_username:
            return None
        with self._get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute(
                "SELECT id, username, display_name, email, credits, total_voice_minutes, total_live_agent_tool_calls, total_images_created, "
                "total_music_created, total_story_plans, total_character_voiced_turns, "
                "total_interactive_canvas_used, total_sound_effects_used, mic_sensitivity, bio, stats_visible, "
                "lifetime_credits_used, profile_color, created_at, last_active_at "
                "FROM users WHERE LOWER(username) = LOWER(?)",
                (clean_username,),
            )
            row = cursor.fetchone()
            if not row:
                return None
            user_dict = dict(row)
            user_dict["display_name"] = resolve_display_name(
                str(user_dict["username"]), user_dict.get("display_name")
            )
            return user_dict

    def get_user_stamps(self, user_id: int) -> List[Dict[str, Union[int, str]]]:
        """Return all stamps saved by the specified user, ordered by ID."""
        with self._get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute(
                "SELECT id, user_id, name, filename, content_type, created_at "
                "FROM user_stamps WHERE user_id = ? ORDER BY id ASC",
                (user_id,),
            )
            rows = cursor.fetchall()
            return [dict(row) for row in rows]

    def get_user_stamp(self, stamp_id: int, user_id: int) -> Optional[Dict[str, Union[int, str]]]:
        """Retrieve a specific stamp owned by the specified user."""
        with self._get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute(
                "SELECT id, user_id, name, filename, content_type, created_at "
                "FROM user_stamps WHERE id = ? AND user_id = ?",
                (stamp_id, user_id),
            )
            row = cursor.fetchone()
            return dict(row) if row else None

    def get_stamp_by_id(self, stamp_id: int) -> Optional[Dict[str, Union[int, str]]]:
        """Retrieve a stamp by its global ID."""
        with self._get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute(
                "SELECT id, user_id, name, filename, content_type, created_at "
                "FROM user_stamps WHERE id = ?",
                (stamp_id,),
            )
            row = cursor.fetchone()
            return dict(row) if row else None

    def count_user_stamps(self, user_id: int) -> int:
        """Return the number of stamps owned by the specified user."""
        with self._get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute(
                "SELECT COUNT(*) AS count FROM user_stamps WHERE user_id = ?",
                (user_id,),
            )
            row = cursor.fetchone()
            return int(row["count"]) if row else 0

    def create_user_stamp(
        self, user_id: int, name: str, filename: str, content_type: str
    ) -> Dict[str, Union[int, str]]:
        """Create a stamp record in the database, enforcing the 10-stamp limit."""
        clean_name = name.strip()
        if not clean_name:
            raise ValueError("Stamp name cannot be empty.")
        clean_filename = filename.strip()
        if not clean_filename:
            raise ValueError("Stamp filename cannot be empty.")
        with self._get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute(
                "SELECT COUNT(*) AS count FROM user_stamps WHERE user_id = ?",
                (user_id,),
            )
            row = cursor.fetchone()
            current_count = int(row["count"]) if row else 0
            if current_count >= 10:
                raise ValueError("Users may store a maximum of 10 stamps.")

            created_at = datetime.datetime.now(datetime.timezone.utc).isoformat()
            cursor.execute(
                "INSERT INTO user_stamps (user_id, name, filename, content_type, created_at) "
                "VALUES (?, ?, ?, ?, ?) RETURNING id",
                (user_id, clean_name, clean_filename, content_type.strip(), created_at),
            )
            stamp_id = cursor.fetchone()["id"]
            conn.commit()
            return {
                "id": stamp_id,
                "user_id": user_id,
                "name": clean_name,
                "filename": clean_filename,
                "content_type": content_type.strip(),
                "created_at": created_at,
            }

    def delete_user_stamp(self, stamp_id: int, user_id: int) -> bool:
        """Delete a stamp owned by the specified user."""
        with self._get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute(
                "DELETE FROM user_stamps WHERE id = ? AND user_id = ?",
                (stamp_id, user_id),
            )
            deleted = cursor.rowcount > 0
            conn.commit()
            return deleted

    def create_credit_gift(self, sender_user_id: int, credits: float) -> Dict[str, Any]:
        """Create a single-use, seven-day credit gift without reserving funds."""
        try:
            credits = float(credits)
        except (TypeError, ValueError) as exc:
            raise ValueError("Gift amount must be a positive number.") from exc
        if credits <= 0 or not credits < float("inf"):
            raise ValueError("Gift amount must be a positive number.")

        now = datetime.datetime.now(datetime.timezone.utc)
        expires_at = now + datetime.timedelta(days=7)
        token = secrets.token_urlsafe(32)
        with self._get_connection() as conn:
            cursor = conn.cursor()
            cursor.pin_to_transaction()
            self._check_credit_gift_sender(cursor, sender_user_id)
            cursor.execute(
                "INSERT INTO credit_referrals "
                "(token, sender_user_id, credits, created_at, expires_at, status) "
                "VALUES (?, ?, ?, ?, ?, 'pending')",
                (token, sender_user_id, credits, now.isoformat(), expires_at.isoformat()),
            )
            return {"token": token, "credits": credits, "expires_at": expires_at.isoformat()}

    def get_credit_gift(self, token: str) -> Optional[Dict[str, Any]]:
        """Return safe status data for a gift link without exposing either user."""
        with self._get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute(
                "SELECT token, credits, expires_at, claimed_by_user_id, status "
                "FROM credit_referrals WHERE token = ?",
                (token,),
            )
            row = cursor.fetchone()
            if not row:
                return None
            gift = dict(row)
            now = datetime.datetime.now(datetime.timezone.utc).isoformat()
            if gift["status"] == "pending" and gift["expires_at"] <= now:
                cursor.execute("UPDATE credit_referrals SET status = 'expired' WHERE token = ?", (token,))
                gift["status"] = "expired"
            gift["claimed"] = bool(gift.pop("claimed_by_user_id"))
            gift.pop("token", None)
            return gift

    def claim_credit_gift(self, token: str, recipient_user_id: int) -> dict[str, JsonValue]:
        """Transfer a valid gift once and make its sender and recipient friends atomically."""
        now = datetime.datetime.now(datetime.timezone.utc).isoformat()
        with self._get_connection() as conn:
            cursor = conn.cursor()
            cursor.pin_to_transaction()
            cursor.execute(
                "SELECT sender_user_id, credits, expires_at, status, claimed_by_user_id "
                "FROM credit_referrals WHERE token = ?",
                (token,),
            )
            gift = cursor.fetchone()
            if not gift:
                raise ValueError("Gift link not found.")
            gift = dict(gift)
            if gift["status"] != "pending" or gift["claimed_by_user_id"] is not None:
                raise ValueError("This gift has already been claimed.")
            if gift["expires_at"] <= now:
                cursor.execute("UPDATE credit_referrals SET status = 'expired' WHERE token = ?", (token,))
                raise ValueError("This gift link has expired.")
            if gift["sender_user_id"] == recipient_user_id:
                raise ValueError("You cannot claim your own gift.")

            sender_user_id = int(gift["sender_user_id"])
            self._check_credit_gift_sender(cursor, sender_user_id)
            # Claim the referral before moving credits.  This serializes
            # competing claim attempts; any later failure rolls it back.
            cursor.execute(
                "UPDATE credit_referrals SET claimed_by_user_id = ?, claimed_at = ?, status = 'claimed' "
                "WHERE token = ? AND status = 'pending' AND claimed_by_user_id IS NULL AND expires_at > ?",
                (recipient_user_id, now, token, now),
            )
            if cursor.rowcount != 1:
                raise ValueError("This gift is no longer available.")
            cursor.execute(
                "UPDATE users SET credits = credits - ? WHERE id = ? AND credits >= ?",
                (gift["credits"], gift["sender_user_id"], gift["credits"]),
            )
            if cursor.rowcount != 1:
                raise ValueError("The sender no longer has enough credits for this gift.")
            cursor.execute("UPDATE users SET credits = credits + ? WHERE id = ?", (gift["credits"], recipient_user_id))
            if cursor.rowcount != 1:
                raise ValueError("Recipient account not found.")
            cursor.execute(
                "INSERT INTO friendships (user_low, user_high, requester_id, status) "
                "VALUES (?, ?, ?, 'accepted') "
                "ON CONFLICT (user_low, user_high) DO UPDATE SET status = 'accepted'",
                (min(sender_user_id, recipient_user_id), max(sender_user_id, recipient_user_id), sender_user_id),
            )
            return {
                "credits": gift["credits"],
                "expires_at": gift["expires_at"],
                "sender_user_id": gift["sender_user_id"],
            }

    @staticmethod
    def _check_credit_gift_sender(cursor: _DictCursor, user_id: int) -> None:
        # Use the same user lock as App Store delivery so a sandbox grant
        # cannot race the transfer of credits through an existing gift link.
        cursor.execute("SELECT 1 FROM users WHERE id = ? FOR UPDATE", (user_id,))
        if cursor.fetchone() is None:
            raise ValueError("User not found.")
        cursor.execute(
            "SELECT 1 FROM app_store_credit_transactions WHERE user_id = ? AND environment = 'Sandbox' LIMIT 1",
            (user_id,),
        )
        if cursor.fetchone() is not None:
            raise ValueError("Accounts used for App Store sandbox purchases cannot send credit gifts.")

    def create_auth_session(self, user_id: int, days_valid: int = 7) -> str:
        """Create a new session token for a user."""
        token = secrets.token_urlsafe(32)
        now = datetime.datetime.now(datetime.timezone.utc)
        expires = now + datetime.timedelta(days=days_valid)

        with self._get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute(
                "INSERT INTO auth_sessions (token, user_id, created_at, expires_at) VALUES (?, ?, ?, ?)",
                (token, user_id, now.isoformat(), expires.isoformat())
            )
            conn.commit()
        return token

    def validate_session_token(self, token: str, record_activity: bool = True) -> Optional[Dict]:
        """Validate an active authentication token and return user information if valid."""
        if not token:
            return None

        with self._get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute(
                """
                SELECT u.id, u.username, u.display_name, u.email, u.credits, u.total_voice_minutes, u.total_live_agent_tool_calls, u.total_images_created, u.total_music_created, u.total_story_plans, u.total_character_voiced_turns, u.total_interactive_canvas_used, u.total_sound_effects_used, u.mic_sensitivity, u.profile_color, u.created_at, s.expires_at
                FROM auth_sessions s
                JOIN users u ON s.user_id = u.id
                WHERE s.token = ? AND u.banned_at IS NULL
                """,
                (token,)
            )
            row = cursor.fetchone()
            if not row:
                return None

            res = dict(row)
            res["display_name"] = resolve_display_name(res["username"], res.get("display_name"))
            expires_at = datetime.datetime.fromisoformat(res["expires_at"])

            if datetime.datetime.now(datetime.timezone.utc) > expires_at:
                cursor.execute("DELETE FROM auth_sessions WHERE token = ?", (token,))
                conn.commit()
                return None

            if record_activity:
                self.record_user_activity(res["id"])
            return res

    def update_user_mic_sensitivity(self, user_id: int, mic_sensitivity: float) -> bool:
        """Update microphone sensitivity setting for a user."""
        with self._get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute(
                "UPDATE users SET mic_sensitivity = ? WHERE id = ?",
                (mic_sensitivity, user_id)
            )
            conn.commit()
            return cursor.rowcount > 0

    def record_user_activity(self, user_id: int) -> bool:
        """Update last_active_at timestamp for user."""
        if not user_id:
            return False
        return True

    def record_theater_view(self, theater_id: str, user_id: Optional[int] = None, ip_address: Optional[str] = None) -> bool:
        """Record a theater view event in database."""
        if not theater_id:
            return False
        now_iso = datetime.datetime.now(datetime.timezone.utc).isoformat()
        try:
            with self._get_connection() as conn:
                cursor = conn.cursor()
                cursor.execute(
                    "INSERT INTO theater_views (theater_id, user_id, viewed_at, ip_address) VALUES (?, ?, ?, ?)",
                    (theater_id, user_id, now_iso, ip_address)
                )
                conn.commit()
                if user_id:
                    self.record_user_activity(user_id)
                return True
        except Exception as e:
            logger.error(f"Error recording theater view: {e}")
            return False

    def get_stats_summary(self) -> Dict[str, Any]:
        """Fetch stats summary including account counts, active users (7d), and theater views."""
        now = datetime.datetime.now(datetime.timezone.utc)
        seven_days_ago = (now - datetime.timedelta(days=7)).isoformat()

        with self._get_connection() as conn:
            cursor = conn.cursor()

            # 1. Number of accounts
            cursor.execute("SELECT COUNT(*) as count FROM users")
            total_accounts = cursor.fetchone()["count"]

            # 2. Active users in the last 7 days
            cursor.execute("""
                SELECT COUNT(DISTINCT user_id) as count FROM (
                    SELECT id as user_id FROM users WHERE (last_active_at IS NOT NULL AND last_active_at >= ?) OR created_at >= ?
                    UNION
                    SELECT user_id FROM auth_sessions WHERE created_at >= ?
                    UNION
                    SELECT user_id FROM theaters WHERE created_at >= ?
                    UNION
                    SELECT user_id FROM theater_views WHERE user_id IS NOT NULL AND viewed_at >= ?
                )
            """, (seven_days_ago, seven_days_ago, seven_days_ago, seven_days_ago, seven_days_ago))
            active_users_7d = cursor.fetchone()["count"]

            # 3. Theater views
            cursor.execute("SELECT COUNT(*) as count FROM theater_views")
            total_theater_views = cursor.fetchone()["count"]

            cursor.execute("SELECT COUNT(*) as count FROM theater_views WHERE viewed_at >= ?", (seven_days_ago,))
            theater_views_7d = cursor.fetchone()["count"]

            # 4. Top viewed theaters
            cursor.execute("""
                SELECT v.theater_id as theater_id, COUNT(*) as views,
                       COALESCE(t.name, t.theater_id, v.theater_id) as name
                FROM theater_views v
                LEFT JOIN theaters t ON v.theater_id = t.theater_id
                GROUP BY v.theater_id, t.name, t.theater_id
                ORDER BY views DESC
                LIMIT 10
            """)
            top_viewed_theaters = [dict(r) for r in cursor.fetchall()]

            # 5. Daily theater views for past 7 days
            daily_views_7d = []
            for i in range(6, -1, -1):
                day_start = (now - datetime.timedelta(days=i)).replace(hour=0, minute=0, second=0, microsecond=0)
                day_end = day_start + datetime.timedelta(days=1)
                day_str = day_start.strftime("%Y-%m-%d")
                cursor.execute(
                    "SELECT COUNT(*) as count FROM theater_views WHERE viewed_at >= ? AND viewed_at < ?",
                    (day_start.isoformat(), day_end.isoformat())
                )
                cnt = cursor.fetchone()["count"]
                daily_views_7d.append({"date": day_str, "views": cnt})

            # 6. Daily active users for past 7 days
            daily_active_users_7d = []
            for i in range(6, -1, -1):
                day_start = (now - datetime.timedelta(days=i)).replace(hour=0, minute=0, second=0, microsecond=0)
                day_end = day_start + datetime.timedelta(days=1)
                day_str = day_start.strftime("%Y-%m-%d")
                cursor.execute("""
                    SELECT COUNT(DISTINCT user_id) as count FROM (
                        SELECT id as user_id FROM users WHERE (last_active_at IS NOT NULL AND last_active_at >= ? AND last_active_at < ?) OR (created_at >= ? AND created_at < ?)
                        UNION
                        SELECT user_id FROM auth_sessions WHERE created_at >= ? AND created_at < ?
                        UNION
                        SELECT user_id FROM theaters WHERE created_at >= ? AND created_at < ?
                        UNION
                        SELECT user_id FROM theater_views WHERE user_id IS NOT NULL AND viewed_at >= ? AND viewed_at < ?
                    )
                """, (
                    day_start.isoformat(), day_end.isoformat(),
                    day_start.isoformat(), day_end.isoformat(),
                    day_start.isoformat(), day_end.isoformat(),
                    day_start.isoformat(), day_end.isoformat(),
                    day_start.isoformat(), day_end.isoformat()
                ))
                cnt = cursor.fetchone()["count"]
                daily_active_users_7d.append({"date": day_str, "active_users": cnt})

            return {
                "total_accounts": total_accounts,
                "active_users_7d": active_users_7d,
                "total_theater_views": total_theater_views,
                "theater_views_7d": theater_views_7d,
                "top_viewed_theaters": top_viewed_theaters,
                "daily_views_7d": daily_views_7d,
                "daily_active_users_7d": daily_active_users_7d
            }

    def invalidate_session_token(self, token: str) -> bool:
        """Delete an auth session token on logout."""
        with self._get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute("DELETE FROM auth_sessions WHERE token = ?", (token,))
            conn.commit()
            return cursor.rowcount > 0

    def create_password_reset_token(self, email_or_username: str, minutes_valid: int = 30) -> Optional[tuple[str, Dict]]:
        """Create a single-use reset token for a username or an unambiguous email."""
        query_val = email_or_username.strip()
        if not query_val:
            return None

        with self._get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute(
                f"SELECT id, username, email FROM users WHERE id = {_AUTH_ACCOUNT_ID}",
                (query_val, query_val)
            )
            row = cursor.fetchone()
            if not row:
                return None
            user_dict = dict(row)

        token = secrets.token_urlsafe(32)
        now = datetime.datetime.now(datetime.timezone.utc)
        expires = now + datetime.timedelta(minutes=minutes_valid)

        with self._get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute(
                "INSERT INTO password_reset_tokens (token, user_id, created_at, expires_at, used) VALUES (?, ?, ?, ?, FALSE)",
                (token, user_dict["id"], now.isoformat(), expires.isoformat())
            )
            conn.commit()
            return token, user_dict

    def validate_password_reset_token(self, token: str) -> Optional[Dict]:
        """Validate password reset token and return associated user."""
        if not token:
            return None

        with self._get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute(
                """
                SELECT u.id, u.username, u.email, t.expires_at, t.used
                FROM password_reset_tokens t
                JOIN users u ON t.user_id = u.id
                WHERE t.token = ?
                """,
                (token,)
            )
            row = cursor.fetchone()
            if not row:
                return None

            res = dict(row)
            if res["used"]:
                return None

            expires_at = datetime.datetime.fromisoformat(res["expires_at"])
            if datetime.datetime.now(datetime.timezone.utc) > expires_at:
                return None

            return {"id": res["id"], "username": res["username"], "email": res["email"]}

    def reset_password_with_token(self, token: str, new_password: str) -> bool:
        """Reset user password using token."""
        user = self.validate_password_reset_token(token)
        if not user or not new_password:
            return False

        salt = secrets.token_hex(16)
        password_hash = hashlib.sha256((new_password + salt).encode("utf-8")).hexdigest()

        with self._get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute(
                "UPDATE users SET password_hash = ?, salt = ? WHERE id = ?",
                (password_hash, salt, user["id"])
            )
            cursor.execute("UPDATE password_reset_tokens SET used = TRUE WHERE token = ?", (token,))
            cursor.execute("DELETE FROM auth_sessions WHERE user_id = ?", (user["id"],))
            conn.commit()
            return True

    def record_deployment(self, theater_id: str, user_id: int, join_key: str, cost: float = 0.0, is_persistent: bool = False, name: Optional[str] = None) -> bool:
        """Record deployment in database and deduct cost from user credits."""
        now_iso = datetime.datetime.now(datetime.timezone.utc).isoformat()
        with self._get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute("SELECT credits FROM users WHERE id = ?", (user_id,))
            user = cursor.fetchone()
            if not user:
                raise ValueError(f"User {user_id} not found.")
            if cost > 0.0 and user["credits"] < cost:
                raise ValueError("Insufficient credits for theater deployment.")

            persistent_val = 1 if is_persistent else 0
            last_billed_val = now_iso if is_persistent else None
            cursor.execute(
                "SELECT owner_user_id, status FROM theater_ownership_records WHERE theater_id = ?",
                (theater_id,),
            )
            existing_ownership = cursor.fetchone()
            if existing_ownership is not None:
                if str(existing_ownership["status"]) != "active":
                    raise ValueError(f"Theater '{theater_id}' has been deleted and cannot be reclaimed.")
                if int(existing_ownership["owner_user_id"]) != user_id:
                    raise ValueError(f"Theater '{theater_id}' is owned by another account.")
            # Claim the durable theater ID before debiting.  A retry with the
            # same ID hits the primary-key constraint before it can deduct.
            cursor.execute(
                "INSERT INTO theaters (theater_id, user_id, name, join_key, cost, created_at, is_persistent, last_billed_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (theater_id, user_id, name, join_key, cost, now_iso, persistent_val, last_billed_val)
            )
            cursor.execute(
                "INSERT INTO theater_ownership_records (theater_id, owner_user_id, status, created_at) "
                "VALUES (?, ?, 'active', ?) ON CONFLICT (theater_id) DO NOTHING",
                (theater_id, user_id, now_iso),
            )
            if cost > 0.0:
                cursor.execute(
                    "UPDATE users SET credits = credits - ?, lifetime_credits_used = lifetime_credits_used + ? WHERE id = ? AND credits >= ?",
                    (cost, cost, user_id, cost),
                )
                if cursor.rowcount == 0:
                    conn.rollback()
                    raise ValueError("Insufficient credits for theater deployment.")
            conn.commit()
            return True

    def add_user_credits(self, user_id: int, credits_amount: float, usd_amount: float, payment_method: str = "card_mock") -> Dict[str, Any]:
        """Add credits to a user's account and log payment transaction."""
        if credits_amount <= 0:
            raise ValueError("Credit amount must be positive.")
        
        now_iso = datetime.datetime.now(datetime.timezone.utc).isoformat()
        with self._get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute(
                "UPDATE users SET credits = credits + ? WHERE id = ?",
                (credits_amount, user_id)
            )
            if cursor.rowcount == 0:
                raise ValueError("User not found.")
            
            cursor.execute(
                """INSERT INTO payment_transactions (user_id, amount_usd, credits_added, payment_method, status, created_at)
                   VALUES (?, ?, ?, ?, 'completed', ?) RETURNING id""",
                (user_id, usd_amount, credits_amount, payment_method, now_iso)
            )
            tx_id = cursor.fetchone()["id"]
            
            cursor.execute("SELECT id, username, email, credits, total_voice_minutes, total_live_agent_tool_calls, total_images_created, total_music_created, total_story_plans, total_character_voiced_turns, total_interactive_canvas_used, total_sound_effects_used, created_at FROM users WHERE id = ?", (user_id,))
            updated_user = dict(cursor.fetchone())
            conn.commit()
            return {
                "transaction_id": tx_id,
                "user": updated_user,
                "credits_added": credits_amount,
                "amount_usd": usd_amount,
                "created_at": now_iso
            }

    def add_stripe_session_credits(
        self, user_id: int, credits_amount: float, usd_amount: float, stripe_session_id: str,
        payment_method: str = "stripe_checkout"
    ) -> Dict[str, Any]:
        """Credit a paid Stripe Checkout session exactly once."""
        if not stripe_session_id:
            raise ValueError("Stripe Checkout session ID is required.")
        if credits_amount <= 0:
            raise ValueError("Credit amount must be positive.")

        now_iso = datetime.datetime.now(datetime.timezone.utc).isoformat()
        with self._get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute("SELECT 1 FROM users WHERE id = ?", (user_id,))
            if cursor.fetchone() is None:
                raise ValueError("User not found.")

            # Claim the Stripe session before changing the user's balance.  The
            # unique index makes this safe when a Checkout return and webhook
            # delivery (or webhook retries) arrive concurrently.
            cursor.execute(
                "INSERT INTO payment_transactions "
                "(user_id, amount_usd, credits_added, payment_method, status, created_at, stripe_session_id) "
                "VALUES (?, ?, ?, ?, 'completed', ?, ?) ON CONFLICT DO NOTHING RETURNING id",
                (user_id, usd_amount, credits_amount, payment_method, now_iso, stripe_session_id),
            )
            inserted = cursor.fetchone()
            credited = inserted is not None
            if credited:
                cursor.execute("UPDATE users SET credits = credits + ? WHERE id = ?", (credits_amount, user_id))
            else:
                cursor.execute(
                    "SELECT id, created_at FROM payment_transactions WHERE stripe_session_id = ?",
                    (stripe_session_id,),
                )
                existing = cursor.fetchone()
                tx_id = existing["id"] if isinstance(existing, dict) else existing[0]
                created_at = existing["created_at"] if isinstance(existing, dict) else existing[1]
            cursor.execute(
                "SELECT id, username, email, credits, total_voice_minutes, total_live_agent_tool_calls, total_images_created, total_music_created, total_story_plans, total_character_voiced_turns, total_interactive_canvas_used, total_sound_effects_used, created_at "
                "FROM users WHERE id = ?", (user_id,)
            )
            updated_user = dict(cursor.fetchone())
            if credited:
                tx_id = inserted["id"]
                created_at = now_iso
            return {"transaction_id": tx_id, "user": updated_user,
                    "credits_added": credits_amount if credited else 0.0,
                    "amount_usd": usd_amount, "created_at": created_at,
                    "already_credited": not credited}

    def get_or_create_app_store_account_token(self, user_id: int) -> uuid.UUID | None:
        """Get a stable, opaque App Store account token, including for existing users."""
        with self._get_connection() as conn:
            cursor = conn.cursor()
            cursor.pin_to_transaction()
            cursor.execute(
                "INSERT INTO app_store_account_tokens (user_id, token) "
                "SELECT id, ? FROM users WHERE id = ? ON CONFLICT (user_id) DO NOTHING",
                (str(uuid.uuid4()), user_id),
            )
            cursor.execute("SELECT token FROM app_store_account_tokens WHERE user_id = ?", (user_id,))
            row = cursor.fetchone()
            return uuid.UUID(row["token"]) if row is not None else None

    def get_app_store_purchase_owner(self, token: uuid.UUID) -> int | None:
        with self._get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute("SELECT user_id FROM app_store_account_tokens WHERE token = ?", (str(token),))
            row = cursor.fetchone()
            return row["user_id"] if row is not None else None

    def apply_app_store_credit_event(
        self, user_id: int, event: AppStoreCreditEvent,
    ) -> AppStoreCreditResult | None:
        """Apply the latest refund state and adjust credits atomically with the purchase record."""
        key = (event.environment, event.transaction_id)
        with self._get_connection() as conn:
            cursor = conn.cursor()
            cursor.pin_to_transaction()
            # Serialize balance changes with each other and with account deletion.
            cursor.execute("SELECT credits FROM users WHERE id = ? FOR UPDATE", (user_id,))
            user = cursor.fetchone()
            if user is None:
                return None
            balance = user["credits"]
            cursor.execute(
                "INSERT INTO app_store_credit_transactions "
                "(environment, transaction_id, user_id, product_id, credits, credits_applied, "
                "purchased_at, price_milliunits, currency) "
                "VALUES (?, ?, ?, ?, ?, 0, ?, ?, ?) ON CONFLICT (environment, transaction_id) DO NOTHING",
                (*key, user_id, event.product_id, event.credits, event.purchased_at, event.price_milliunits, event.currency),
            )
            inserted = cursor.rowcount == 1
            cursor.execute(
                "SELECT user_id, product_id, credits, credits_applied, refund_event_at "
                "FROM app_store_credit_transactions WHERE environment = ? AND transaction_id = ?",
                key,
            )
            purchase = cursor.fetchone()
            if purchase["user_id"] != user_id or purchase["product_id"] != event.product_id:
                return None

            net_credits = purchase["credits_applied"]
            last_refund = purchase["refund_event_at"]
            newer_refund = event.refund_event_at is not None and (
                last_refund is None or event.refund_event_at > last_refund
            )
            if inserted or newer_refund:
                net_credits = purchase["credits"] * (100_000 - event.refund_milli_percent) / 100_000
                delta = net_credits - purchase["credits_applied"]
                cursor.execute(
                    "UPDATE app_store_credit_transactions SET credits_applied = ?, refund_event_at = ? "
                    "WHERE environment = ? AND transaction_id = ?",
                    (net_credits, event.refund_event_at, *key),
                )
                if delta:
                    cursor.execute(
                        "UPDATE users SET credits = credits + ? WHERE id = ?",
                        (delta, user_id),
                    )
                    balance += delta
            return {"balance": balance, "status": "credited" if net_credits > 0 else "refunded"}

    def record_user_usage(
        self,
        user_id: int,
        voice_minutes: float = 0.0,
        images_created: int = 0,
        music_created: int = 0,
        story_plans: int = 0,
        character_voiced_turns: int = 0,
        interactive_canvas_used: int = 0,
        layered_animations_created: int = 0,
        sound_effects_used: int = 0,
        credit_cost: Optional[float] = None,
        idempotency_key: Optional[str] = None,
        live_agent_tool_calls: int = 0,
    ) -> Dict[str, Any]:
        """Record metered usage for a user while simultaneously updating credit balance.

        Credits are allowed to go negative per user settings/preferences.
        """
        layered_animations_created = 0 if layered_animations_created is None else layered_animations_created
        if (
            live_agent_tool_calls < 0
            or voice_minutes < 0
            or images_created < 0
            or music_created < 0
            or story_plans < 0
            or character_voiced_turns < 0
            or interactive_canvas_used < 0
            or layered_animations_created < 0
            or sound_effects_used < 0
        ):
            raise ValueError(
                "Usage parameters (voice_minutes, images_created, music_created, story_plans, character_voiced_turns, interactive_canvas_used, layered_animations_created, sound_effects_used, live_agent_tool_calls) must be non-negative."
            )

        if credit_cost is None:
            credit_cost = self.pricing_controller.calculate_usage_cost(
                live_agent_tool_calls=live_agent_tool_calls,
                voice_minutes=voice_minutes,
                images_created=images_created,
                music_created=music_created,
                story_plans=story_plans,
                character_voiced_turns=character_voiced_turns,
                interactive_canvas_used=interactive_canvas_used,
                layered_animations_created=layered_animations_created,
                sound_effects_used=sound_effects_used,
            )
        elif credit_cost < 0:
            raise ValueError("credit_cost must be non-negative.")
        event_key = idempotency_key or f"usage:{uuid.uuid4()}"
        now_iso = datetime.datetime.now(datetime.timezone.utc).isoformat()

        with self._get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute("SELECT 1 FROM users WHERE id = ?", (user_id,))
            if not cursor.fetchone():
                raise ValueError("User not found.")
            cursor.execute(
                "INSERT OR IGNORE INTO usage_events "
                "(idempotency_key, user_id, voice_minutes, images_created, music_created, story_plans, character_voiced_turns, interactive_canvas_used, layered_animations_created, sound_effects_used, live_agent_tool_calls, credit_cost, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (event_key, user_id, voice_minutes, images_created, music_created, story_plans, character_voiced_turns, interactive_canvas_used, layered_animations_created, sound_effects_used, live_agent_tool_calls, credit_cost, now_iso),
            )
            claimed = cursor.rowcount == 1
            if not claimed:
                cursor.execute(
                    "SELECT user_id, voice_minutes, images_created, music_created, story_plans, character_voiced_turns, interactive_canvas_used, layered_animations_created, sound_effects_used, live_agent_tool_calls, credit_cost FROM usage_events WHERE idempotency_key = ?",
                    (event_key,),
                )
                existing = cursor.fetchone()
                existing_music = existing["music_created"] if (existing and "music_created" in existing) else 0
                existing_story_plans = existing["story_plans"] if (existing and "story_plans" in existing) else 0
                existing_character_voiced_turns = existing["character_voiced_turns"] if (existing and "character_voiced_turns" in existing) else 0
                existing_interactive_canvas_used = existing["interactive_canvas_used"] if (existing and "interactive_canvas_used" in existing) else 0
                existing_layered_animations = existing["layered_animations_created"] if (existing and "layered_animations_created" in existing) else 0
                existing_sound_effects_used = existing["sound_effects_used"] if (existing and "sound_effects_used" in existing) else 0
                if not existing or (
                    existing["live_agent_tool_calls"] != live_agent_tool_calls
                    or existing["user_id"] != user_id
                    or existing["voice_minutes"] != voice_minutes
                    or existing["images_created"] != images_created
                    or existing_music != music_created
                    or existing_story_plans != story_plans
                    or existing_character_voiced_turns != character_voiced_turns
                    or existing_interactive_canvas_used != interactive_canvas_used
                    or existing_layered_animations != layered_animations_created
                    or existing_sound_effects_used != sound_effects_used
                    or existing["credit_cost"] != credit_cost
                ):
                    raise ValueError("Usage idempotency key was already used for different usage.")
            if claimed:
                cursor.execute(
                    """
                    UPDATE users
                    SET total_voice_minutes = total_voice_minutes + ?,
                        total_live_agent_tool_calls = total_live_agent_tool_calls + ?,
                        total_images_created = total_images_created + ?,
                        total_music_created = total_music_created + ?,
                        total_story_plans = total_story_plans + ?,
                        total_character_voiced_turns = total_character_voiced_turns + ?,
                        total_interactive_canvas_used = total_interactive_canvas_used + ?,
                        total_sound_effects_used = total_sound_effects_used + ?,
                        credits = credits - ?,
                        lifetime_credits_used = lifetime_credits_used + ?
                    WHERE id = ?
                    """,
                    (voice_minutes, live_agent_tool_calls, images_created, music_created, story_plans, character_voiced_turns, interactive_canvas_used, sound_effects_used, credit_cost, credit_cost, user_id),
                )
                if cursor.rowcount == 0:
                    raise ValueError("User not found.")

            cursor.execute(
                "SELECT id, username, email, credits, total_voice_minutes, total_live_agent_tool_calls, total_images_created, total_music_created, total_story_plans, total_character_voiced_turns, total_interactive_canvas_used, total_sound_effects_used, created_at FROM users WHERE id = ?",
                (user_id,),
            )
            updated_user = dict(cursor.fetchone())
            return updated_user

    def get_user_transactions(self, user_id: int) -> List[Dict[str, Any]]:
        """Retrieve payment transaction history for a user."""
        with self._get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute(
                "SELECT * FROM payment_transactions WHERE user_id = ? ORDER BY id DESC",
                (user_id,)
            )
            return [dict(row) for row in cursor.fetchall()]

    def record_user_feedback(
        self, reporter_user_id: int, category: str, details: str, theater_id: str | None = None,
    ) -> int:
        """Store product feedback independently of the moderation queue."""
        if category not in ("bug", "suggestion") or not details.strip():
            raise ValueError("Select a feedback category and enter a description")
        with self._get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute(
                """INSERT INTO user_feedback
                (reporter_user_id, category, details, theater_id, created_at)
                VALUES (?, ?, ?, ?, ?) RETURNING id""",
                (reporter_user_id, category, details.strip(), theater_id,
                 datetime.datetime.now(datetime.timezone.utc).isoformat()),
            )
            return int(cursor.fetchone()["id"])

    def list_user_feedback(
        self, category: str, status: str = "pending", limit: int = 100,
    ) -> list[dict[str, JsonValue]]:
        """Trusted bug/suggestion queue with reporter identity and theater context."""
        with self._get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute(
                """SELECT f.*, u.username AS reporter_username
                FROM user_feedback f LEFT JOIN users u ON u.id = f.reporter_user_id
                WHERE f.category = ? AND f.status = ?
                ORDER BY f.created_at, f.id LIMIT ?""",
                (category, status, max(1, min(limit, 500))),
            )
            return [dict(row) for row in cursor.fetchall()]

    def review_user_feedback(
        self, report_id: int, reviewer_user_id: int, status: str, notes: str,
    ) -> bool:
        """Record feedback triage from trusted operator tooling."""
        if status not in ("reviewed", "dismissed", "actioned"):
            raise ValueError("Invalid review status")
        with self._get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute(
                """UPDATE user_feedback SET status = ?, reviewed_at = ?,
                reviewer_user_id = ?, review_notes = ? WHERE id = ?""",
                (status, datetime.datetime.now(datetime.timezone.utc).isoformat(),
                 reviewer_user_id, notes, report_id),
            )
            return cursor.rowcount > 0

    def record_theater_report(
        self, theater_id: str, theater_name: str, owner_user_id: int,
        active_orator_user_id: int, reporter_user_id: int, reason: str,
        details: str, content_sha256: str, storage_path: str,
    ) -> int:
        """Link each report to reusable evidence in a single transaction."""
        snapshot_id = f"{theater_id}_{content_sha256}"
        now = datetime.datetime.now(datetime.timezone.utc).isoformat()
        with self._get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute(
                """INSERT INTO theater_report_snapshots
                (snapshot_id, theater_id, content_sha256, storage_path, created_at)
                VALUES (?, ?, ?, ?, ?) ON CONFLICT (theater_id, content_sha256) DO NOTHING""",
                (snapshot_id, theater_id, content_sha256, storage_path, now),
            )
            cursor.execute(
                """INSERT INTO theater_reports
                (theater_id, theater_name, owner_user_id, active_orator_user_id,
                 reporter_user_id, reason, details, snapshot_id, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?) RETURNING id""",
                (theater_id, theater_name, owner_user_id, active_orator_user_id,
                 reporter_user_id, reason, details, snapshot_id, now),
            )
            return int(cursor.fetchone()["id"])

    def list_theater_reports(self, status: str = "pending", limit: int = 100) -> list[dict[str, JsonValue]]:
        """Trusted moderation queue, including evidence and account identities."""
        with self._get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute(
                """SELECT r.*, s.storage_path, s.content_sha256,
                   owner.username AS owner_username, owner.email AS owner_email,
                   owner.banned_at AS owner_banned_at,
                   orator.username AS active_orator_username,
                   reporter.username AS reporter_username
                FROM theater_reports r JOIN theater_report_snapshots s USING (snapshot_id)
                LEFT JOIN users owner ON owner.id = r.owner_user_id
                LEFT JOIN users orator ON orator.id = r.active_orator_user_id
                LEFT JOIN users reporter ON reporter.id = r.reporter_user_id
                WHERE r.status = ? ORDER BY r.created_at, r.id LIMIT ?""",
                (status, max(1, min(limit, 500))),
            )
            return [dict(row) for row in cursor.fetchall()]

    def review_theater_report(
        self, report_id: int, reviewer_user_id: int, status: str, notes: str,
    ) -> bool:
        """Update a report from trusted moderation tooling only."""
        if status not in ("reviewed", "dismissed", "actioned"):
            raise ValueError("Invalid review status")
        with self._get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute(
                """UPDATE theater_reports SET status = ?, reviewed_at = ?,
                reviewer_user_id = ?, review_notes = ? WHERE id = ?""",
                (status, datetime.datetime.now(datetime.timezone.utc).isoformat(),
                 reviewer_user_id, notes, report_id),
            )
            return cursor.rowcount > 0

    def ban_user(self, user_id: int, reason: str) -> bool:
        """Ban an account and revoke sessions from trusted moderation tooling."""
        if not reason.strip():
            raise ValueError("A ban reason is required")
        with self._get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute(
                "UPDATE users SET banned_at = ?, ban_reason = ? WHERE id = ?",
                (datetime.datetime.now(datetime.timezone.utc).isoformat(), reason.strip(), user_id),
            )
            updated = cursor.rowcount > 0
            cursor.execute("DELETE FROM auth_sessions WHERE user_id = ?", (user_id,))
        from utils.auth_cache import auth_session_cache
        auth_session_cache.invalidate_user(user_id)
        return updated

    def get_deployment(self, theater_id: str) -> Optional[Dict]:
        with self._get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute("SELECT * FROM theaters WHERE theater_id = ?", (theater_id,))
            row = cursor.fetchone()
            if not row:
                return None
            return dict(row)

    def get_deployments(self, theater_ids: Iterable[str]) -> Dict[str, Dict]:
        """Return deployments for theater IDs with batched queries, keyed by ID."""
        ids = list(dict.fromkeys(theater_id for theater_id in theater_ids if theater_id))
        if not ids:
            return {}

        deployments: Dict[str, Dict] = {}
        with self._get_connection() as conn:
            cursor = conn.cursor()
            for start in range(0, len(ids), 900):
                batch = ids[start:start + 900]
                placeholders = ", ".join("?" for _ in batch)
                cursor.execute(
                    f"SELECT * FROM theaters WHERE theater_id IN ({placeholders})",
                    tuple(batch),
                )
                for row in cursor.fetchall():
                    deployment = dict(row)
                    deployments[deployment["theater_id"]] = deployment
        return deployments

    def get_user_theater_records(self, user_id: int) -> List[Dict[str, Any]]:
        """Return a user's deploy-page theater data with one database query.

        The deploy page only displays theaters owned by the signed-in user.  Keeping
        this lookup user-scoped avoids scanning every deployment, export, and view
        record before the browser discards other users' theaters.
        """
        with self._get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute(
                """
                SELECT
                    theaters.theater_id,
                    theaters.join_key,
                    theaters.created_at,
                    theaters.last_billed_at,
                    theaters.name AS exported_name,
                    (
                        SELECT MAX(views.viewed_at)
                        FROM theater_views AS views
                        WHERE views.theater_id = theaters.theater_id
                    ) AS last_viewed_at
                FROM theaters
                WHERE theaters.user_id = ?
                """,
                (user_id,),
            )
            rows = cursor.fetchall()

        records: List[Dict[str, Any]] = []
        for row in rows:
            row = dict(row)
            theater_id = row["theater_id"]
            metadata = {
                "theater_id": theater_id,
                "name": row.get("exported_name") or theater_id,
                "status": "deployed",
                "join_key": row["join_key"],
                "created_at": row["created_at"],
                "mounted_references": [],
                "mounted_playlists": {},
                "config": {},
            }
            last_used_at = max(
                value for value in (row.get("created_at"), row.get("last_billed_at"), row.get("last_viewed_at"))
                if value
            ) if any((row.get("created_at"), row.get("last_billed_at"), row.get("last_viewed_at"))) else ""
            records.append({"theater_id": theater_id, "metadata": metadata, "last_used_at": last_used_at})
        return records

    def get_user_theater_ids(self, user_id: int) -> list[str]:
        """Return all theater IDs owned by the specified user."""
        with self._get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute("SELECT theater_id FROM theaters WHERE user_id = ?", (user_id,))
            rows = cursor.fetchall()
            return [str(row["theater_id"]) for row in rows]

    def get_owned_theater_ids_for_cleanup(self, user_id: int) -> list[str]:
        """Return all theater IDs currently or historically owned by the user."""
        with self._get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute(
                """
                SELECT theater_id FROM theaters WHERE user_id = ?
                UNION
                SELECT theater_id FROM theater_ownership_records WHERE owner_user_id = ?
                ORDER BY theater_id
                """,
                (user_id, user_id),
            )
            return [str(row["theater_id"]) for row in cursor.fetchall()]

    def get_theater_ownership(self, theater_id: str) -> TheaterOwnershipRecord | None:
        """Return persistent ownership or deletion tombstone metadata for a theater."""
        with self._get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute(
                "SELECT theater_id, owner_user_id, status, created_at, deleted_at, deletion_reason "
                "FROM theater_ownership_records WHERE theater_id = ?",
                (theater_id,),
            )
            row = cursor.fetchone()
            if row is None:
                return None
            return TheaterOwnershipRecord(
                theater_id=str(row["theater_id"]),
                owner_user_id=int(row["owner_user_id"]),
                status=str(row["status"]),
                created_at=str(row["created_at"]),
                deleted_at=str(row["deleted_at"]) if row["deleted_at"] is not None else None,
                deletion_reason=str(row["deletion_reason"]) if row["deletion_reason"] is not None else None,
            )

    def record_theater_tombstone(
        self,
        theater_id: str,
        owner_user_id: int,
        *,
        reason: str = "deleted",
    ) -> None:
        """Persist a deletion tombstone independently of removable deployment rows."""
        now_iso = datetime.datetime.now(datetime.timezone.utc).isoformat()
        with self._get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute(
                """
                INSERT INTO theater_ownership_records
                    (theater_id, owner_user_id, status, created_at, deleted_at, deletion_reason)
                VALUES (?, ?, 'deleted', ?, ?, ?)
                ON CONFLICT(theater_id) DO UPDATE SET
                    status = 'deleted',
                    deleted_at = COALESCE(theater_ownership_records.deleted_at, excluded.deleted_at),
                    deletion_reason = COALESCE(theater_ownership_records.deletion_reason, excluded.deletion_reason)
                """,
                (theater_id, owner_user_id, now_iso, now_iso, reason),
            )
            conn.commit()

    def get_user_theater_storage(self, user_id: int) -> list[TheaterStorageRecord]:
        """Read quota totals without touching theater directories."""
        with self._get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute(
                "SELECT theater_id, storage_bytes, storage_revision FROM theaters WHERE user_id = ?",
                (user_id,),
            )
            return [TheaterStorageRecord(theater_id=row["theater_id"], storage_bytes=row["storage_bytes"],
                                         storage_revision=row["storage_revision"]) for row in cursor.fetchall()]

    def invalidate_theater_storage(self, theater_id: str) -> None:
        """Invalidate only the changed theater, including an in-flight size scan."""
        with self._get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute(
                "UPDATE theaters SET storage_bytes = NULL, storage_revision = storage_revision + 1 "
                "WHERE theater_id = ?",
                (theater_id,),
            )
            conn.commit()

    def cache_theater_storage(self, theater_id: str, size_bytes: int, revision: int) -> bool:
        """Never publish a scan whose theater changed or was deleted while scanning."""
        if size_bytes < 0:
            raise ValueError("Theater storage size cannot be negative.")
        with self._get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute(
                "UPDATE theaters SET storage_bytes = ? WHERE theater_id = ? AND storage_revision = ?",
                (size_bytes, theater_id, revision),
            )
            updated = cursor.rowcount > 0
            conn.commit()
            return updated


    def update_theater_name(self, theater_id: str, new_name: str, user_id: Optional[int] = None) -> bool:
        """Update the display name of a theater in theaters table."""
        now_iso = datetime.datetime.now(datetime.timezone.utc).isoformat()
        with self._get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute(
                "SELECT owner_user_id, status FROM theater_ownership_records WHERE theater_id = ?",
                (theater_id,),
            )
            ownership = cursor.fetchone()
            if ownership is not None:
                if str(ownership["status"]) != "active":
                    return False
                if user_id is not None and int(ownership["owner_user_id"]) != user_id:
                    return False
            elif user_id is not None:
                cursor.execute(
                    "INSERT INTO theater_ownership_records (theater_id, owner_user_id, status, created_at) "
                    "VALUES (?, ?, 'active', ?) ON CONFLICT (theater_id) DO NOTHING",
                    (theater_id, user_id, now_iso),
                )
            cursor.execute(
                """
                INSERT INTO theaters (theater_id, user_id, name, exported_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(theater_id) DO UPDATE SET
                    name = excluded.name,
                    user_id = coalesce(excluded.user_id, theaters.user_id),
                    exported_at = excluded.exported_at
                """,
                (theater_id, user_id, new_name, now_iso)
            )
            conn.commit()
            return True

    def delete_deployment(self, theater_id: str, *, reason: str = "theater_deleted") -> bool:
        now_iso = datetime.datetime.now(datetime.timezone.utc).isoformat()
        with self._get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute("SELECT user_id, created_at FROM theaters WHERE theater_id = ?", (theater_id,))
            existing = cursor.fetchone()
            cursor.execute("DELETE FROM theaters WHERE theater_id = ?", (theater_id,))
            c1 = cursor.rowcount or 0
            if existing is not None and existing["user_id"] is not None:
                created_at = str(existing["created_at"] or now_iso)
                cursor.execute(
                    """
                    INSERT INTO theater_ownership_records
                        (theater_id, owner_user_id, status, created_at, deleted_at, deletion_reason)
                    VALUES (?, ?, 'deleted', ?, ?, ?)
                    ON CONFLICT(theater_id) DO UPDATE SET
                        status = 'deleted',
                        deleted_at = COALESCE(theater_ownership_records.deleted_at, excluded.deleted_at),
                        deletion_reason = COALESCE(theater_ownership_records.deletion_reason, excluded.deletion_reason)
                    """,
                    (theater_id, int(existing["user_id"]), created_at, now_iso, reason),
                )
            else:
                cursor.execute(
                    """
                    UPDATE theater_ownership_records
                    SET status = 'deleted',
                        deleted_at = COALESCE(deleted_at, ?),
                        deletion_reason = COALESCE(deletion_reason, ?)
                    WHERE theater_id = ?
                    """,
                    (now_iso, reason, theater_id),
                )
            conn.commit()
            return c1 > 0


    def set_theater_persistence(self, theater_id: str, is_persistent: bool) -> bool:
        """Set whether a theater session is marked as persistent."""
        now_iso = datetime.datetime.now(datetime.timezone.utc).isoformat()
        with self._get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute("SELECT last_billed_at FROM theaters WHERE theater_id = ?", (theater_id,))
            dep = cursor.fetchone()
            if not dep:
                return False
            
            persistent_val = 1 if is_persistent else 0
            if is_persistent:
                last_billed = dep["last_billed_at"] if isinstance(dep, dict) else dep[0]
                if not last_billed:
                    last_billed = now_iso
                cursor.execute(
                    "UPDATE theaters SET is_persistent = ?, last_billed_at = ? WHERE theater_id = ?",
                    (persistent_val, last_billed, theater_id)
                )
            else:
                cursor.execute(
                    "UPDATE theaters SET is_persistent = ? WHERE theater_id = ?",
                    (persistent_val, theater_id)
                )
            conn.commit()
            return True

    def get_theater_persistence(self, theater_id: str) -> bool:
        """Check if a theater session is marked persistent."""
        with self._get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute("SELECT is_persistent FROM theaters WHERE theater_id = ?", (theater_id,))
            row = cursor.fetchone()
            if not row:
                return False
            val = row["is_persistent"] if isinstance(row, dict) else row[0]
            return bool(val)

    def get_storage_billing_watermark(self) -> Optional[str]:
        """Return the current storage billing watermark ISO timestamp, or None if not set."""
        with self._get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute("SELECT watermark FROM storage_billing_watermark WHERE id = 1")
            row = cursor.fetchone()
            if not row:
                return None
            return str(row["watermark"])

    def set_storage_billing_watermark(self, watermark: str) -> bool:
        """Set or update the storage billing watermark timestamp."""
        now_iso = datetime.datetime.now(datetime.timezone.utc).isoformat()
        with self._get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute(
                """
                INSERT INTO storage_billing_watermark (id, watermark, updated_at)
                VALUES (1, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    watermark = excluded.watermark,
                    updated_at = excluded.updated_at
                """,
                (watermark, now_iso),
            )
            conn.commit()
            return True

    def get_all_theater_owner_ids(self) -> list[int]:
        """Return distinct user IDs who own at least one theater."""
        with self._get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute("SELECT DISTINCT user_id FROM theaters WHERE user_id IS NOT NULL")
            rows = cursor.fetchall()
            return [int(row["user_id"]) for row in rows]

    def run_storage_billing_tick(
        self,
        current_time: Optional[datetime.datetime] = None,
        theaters_root: Optional[Path] = None,
        checkouts_root: Optional[Path] = None,
    ) -> StorageBillingTickResult:
        """Idempotently charge billing and advance the storage billing watermark.

        If the server was offline, this bills assuming the storage use over the offline
        time on its next storage tick.
        The first 50 MB per user is free; storage exceeding 50 MB is billed at the
        marketed credit rate for the elapsed hours.
        """
        now = current_time or datetime.datetime.now(datetime.timezone.utc)
        if now.tzinfo is None:
            now = now.replace(tzinfo=datetime.timezone.utc)

        watermark_str = self.get_storage_billing_watermark()
        if watermark_str is None:
            now_iso = now.isoformat()
            self.set_storage_billing_watermark(now_iso)
            return StorageBillingTickResult(
                watermark=now_iso,
                hours_billed=0,
                charges=[],
            )

        try:
            watermark_dt = datetime.datetime.fromisoformat(watermark_str)
            if watermark_dt.tzinfo is None:
                watermark_dt = watermark_dt.replace(tzinfo=datetime.timezone.utc)
        except Exception:
            watermark_dt = now

        elapsed_seconds = (now - watermark_dt).total_seconds()
        elapsed_hours = elapsed_seconds / 3600.0
        if elapsed_hours < 1.0:
            return StorageBillingTickResult(
                watermark=watermark_str,
                hours_billed=0,
                charges=[],
            )

        hours_to_bill = int(elapsed_hours)
        new_watermark_dt = watermark_dt + datetime.timedelta(hours=hours_to_bill)
        new_watermark = new_watermark_dt.isoformat()

        owner_ids = self.get_all_theater_owner_ids()
        user_charges: list[StorageChargeRecord] = []

        from storage.storage_limits import FREE_USER_THEATER_STORAGE_BYTES, calculate_user_theaters_storage_bytes

        for uid in owner_ids:
            total_bytes = calculate_user_theaters_storage_bytes(
                uid, db=self, theaters_root=theaters_root, checkouts_root=checkouts_root
            )
            if total_bytes > FREE_USER_THEATER_STORAGE_BYTES:
                chargeable_bytes = total_bytes - FREE_USER_THEATER_STORAGE_BYTES
                chargeable_gb = chargeable_bytes / (1024.0 * 1024.0 * 1024.0)
                cost = self.pricing_controller.calculate_storage_cost(chargeable_gb, days=hours_to_bill / 24.0)
                user_charges.append(
                    StorageChargeRecord(
                        user_id=uid,
                        storage_bytes=total_bytes,
                        chargeable_bytes=chargeable_bytes,
                        chargeable_gb=chargeable_gb,
                        hours=hours_to_bill,
                        amount=cost,
                    )
                )

        with self._get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute(
                "UPDATE storage_billing_watermark SET watermark = ?, updated_at = ? WHERE id = 1 AND watermark = ?",
                (new_watermark, now.isoformat(), watermark_str),
            )
            if cursor.rowcount == 0:
                return StorageBillingTickResult(
                    watermark=watermark_str,
                    hours_billed=0,
                    charges=[],
                )

            for charge in user_charges:
                cost = charge["amount"]
                uid = charge["user_id"]
                if cost > 0.0:
                    cursor.execute(
                        "UPDATE users SET credits = credits - ?, lifetime_credits_used = lifetime_credits_used + ? WHERE id = ?",
                        (cost, cost, uid),
                    )
                cursor.execute(
                    "UPDATE theaters SET last_billed_at = ? WHERE user_id = ?",
                    (new_watermark, uid),
                )
            conn.commit()

        return StorageBillingTickResult(
            watermark=new_watermark,
            hours_billed=hours_to_bill,
            charges=user_charges,
        )

    async def run_storage_billing_tick_async(
        self,
        current_time: Optional[datetime.datetime] = None,
        theaters_root: Optional[Path] = None,
        checkouts_root: Optional[Path] = None,
    ) -> StorageBillingTickResult:
        """Run storage billing tick asynchronously without blocking the event loop."""
        return await asyncio.to_thread(
            self.run_storage_billing_tick, current_time, theaters_root, checkouts_root
        )

    def get_theater_by_join_key(self, join_key: str) -> Optional[Dict]:
        clean_key = join_key.strip().upper()
        with self._get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute("SELECT * FROM theaters WHERE UPPER(join_key) = ?", (clean_key,))
            row = cursor.fetchone()
            return dict(row) if row else None

    def get_all_exported_theater_ids(self) -> List[str]:
        """Get all distinct theater IDs stored in theaters table."""
        with self._get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute("SELECT theater_id FROM theaters")
            return [row["theater_id"] for row in cursor.fetchall() if row["theater_id"]]

    def get_theaters_last_used(self) -> Dict[str, str]:
        """Return a mapping of theater_id to its most recent activity timestamp (ISO string)."""
        activity_map: Dict[str, str] = {}
        with self._get_connection() as conn:
            cursor = conn.cursor()
            # 1. theaters created_at / last_billed_at / exported_at
            cursor.execute("SELECT theater_id, created_at, last_billed_at, exported_at FROM theaters")
            for row in cursor.fetchall():
                tid = row["theater_id"]
                if tid:
                    for field in ("last_billed_at", "created_at", "exported_at"):
                        ts = row[field]
                        if ts and (tid not in activity_map or ts > activity_map[tid]):
                            activity_map[tid] = ts

            # 2. theater_views viewed_at
            cursor.execute("SELECT theater_id, MAX(viewed_at) as last_viewed FROM theater_views GROUP BY theater_id")
            for row in cursor.fetchall():
                tid = row["theater_id"]
                ts = row["last_viewed"]
                if tid and ts and (tid not in activity_map or ts > activity_map[tid]):
                    activity_map[tid] = ts

        return activity_map


    async def record_theater_view_async(
        self, theater_id: str, user_id: Optional[int] = None, ip_address: Optional[str] = None
    ) -> bool:
        """Record theater view asynchronously."""
        try:
            return await asyncio.to_thread(
                self.record_theater_view, theater_id, user_id, ip_address
            )
        except Exception:
            logger.exception("Failed to record view for theater '%s'", theater_id)
            return False

    async def record_deployment_async(
        self, theater_id: str, user_id: int, join_key: str, cost: float = 0.0, is_persistent: bool = False, name: Optional[str] = None
    ) -> bool:
        """Record deployment asynchronously."""
        return await asyncio.to_thread(
            self.record_deployment, theater_id, user_id, join_key, cost, is_persistent, name
        )

    async def register_user_async(self, username: str, email: str, password: str) -> Dict:
        """Register user asynchronously."""
        return await asyncio.to_thread(self.register_user, username, email, password)

    async def create_auth_session_async(self, user_id: int, days_valid: int = 7) -> str:
        """Create auth session asynchronously."""
        return await asyncio.to_thread(self.create_auth_session, user_id, days_valid)

    async def invalidate_session_token_async(self, token: str) -> bool:
        """Invalidate session token asynchronously."""
        return await asyncio.to_thread(self.invalidate_session_token, token)

    async def add_user_credits_async(
        self, user_id: int, credits_amount: float, usd_amount: float, payment_method: str = "card_mock"
    ) -> Dict[str, Any]:
        """Add user credits asynchronously."""
        return await asyncio.to_thread(
            self.add_user_credits, user_id, credits_amount, usd_amount, payment_method
        )

    async def record_user_usage_async(
        self,
        user_id: int,
        voice_minutes: float = 0.0,
        images_created: int = 0,
        music_created: int = 0,
        story_plans: int = 0,
        character_voiced_turns: int = 0,
        interactive_canvas_used: int = 0,
        layered_animations_created: int = 0,
        sound_effects_used: int = 0,
        credit_cost: Optional[float] = None,
        idempotency_key: Optional[str] = None,
        live_agent_tool_calls: int = 0,
    ) -> Dict[str, Any]:
        """Record user usage asynchronously."""
        return await asyncio.to_thread(
            self.record_user_usage,
            user_id=user_id,
            live_agent_tool_calls=live_agent_tool_calls,
            voice_minutes=voice_minutes,
            images_created=images_created,
            music_created=music_created,
            story_plans=story_plans,
            character_voiced_turns=character_voiced_turns,
            interactive_canvas_used=interactive_canvas_used,
            layered_animations_created=layered_animations_created,
            sound_effects_used=sound_effects_used,
            credit_cost=credit_cost,
            idempotency_key=idempotency_key,
        )

    async def reset_password_with_token_async(self, token: str, new_password: str) -> bool:
        """Reset password asynchronously."""
        return await asyncio.to_thread(self.reset_password_with_token, token, new_password)

    def get_theater_baton_state(self, theater_id: str) -> Optional[Dict[str, Any]]:
        dep = self.get_deployment(theater_id)
        if not dep:
            return None
        import json
        allowed_ids = json.loads(dep.get("contributors") or "[]")
        active_orator_id = dep.get("active_orator_id") or dep["user_id"]
        baton_req_raw = dep.get("baton_request")
        baton_req = json.loads(baton_req_raw) if baton_req_raw else None
        
        if baton_req and "expires_at" in baton_req:
            now_iso = datetime.datetime.now(datetime.timezone.utc).isoformat()
            if now_iso > baton_req["expires_at"]:
                self.decline_baton(theater_id, baton_req.get("target_user_id"))
                baton_req = None

        users_by_id = self.get_users_by_ids(
            [dep["user_id"], active_orator_id, *allowed_ids]
        )
        owner_user = users_by_id.get(dep["user_id"])
        active_orator_user = users_by_id.get(active_orator_id)
        allowed_users = [
            {"id": user["id"], "username": user["username"], "display_name": user["display_name"]}
            for user_id in allowed_ids
            if (user := users_by_id.get(user_id))
        ]

        return {
            "theater_id": theater_id,
            "owner": {
                "id": owner_user["id"],
                "username": owner_user["username"],
                "display_name": owner_user["display_name"],
            } if owner_user else None,
            "active_orator": {
                "id": active_orator_user["id"],
                "username": active_orator_user["username"],
                "display_name": active_orator_user["display_name"],
            } if active_orator_user else None,
            "contributors": allowed_users,
            "baton_request": baton_req,
        }

    def add_contributor(self, theater_id: str, owner_id: int, target_user_id: int) -> Dict[str, Any]:
        dep = self.get_deployment(theater_id)
        if not dep or dep["user_id"] != owner_id:
            raise ValueError("Only the theater owner can add contributors.")
        target_user = self.get_user_by_id(target_user_id)
        if not target_user:
            raise ValueError("Target user does not exist.")
        
        import json
        allowed_ids = json.loads(dep.get("contributors") or "[]")
        if target_user_id not in allowed_ids:
            allowed_ids.append(target_user_id)
            with self._get_connection() as conn:
                cursor = conn.cursor()
                cursor.execute(
                    "UPDATE theaters SET contributors = ? WHERE theater_id = ?",
                    (json.dumps(allowed_ids), theater_id)
                )
                conn.commit()
        return self.get_theater_baton_state(theater_id)

    def remove_contributor(self, theater_id: str, owner_id: int, target_user_id: int) -> Dict[str, Any]:
        dep = self.get_deployment(theater_id)
        if not dep or dep["user_id"] != owner_id:
            raise ValueError("Only the theater owner can remove contributors.")
        
        import json
        allowed_ids = json.loads(dep.get("contributors") or "[]")
        if target_user_id in allowed_ids:
            allowed_ids.remove(target_user_id)
        
        active_orator_id = dep.get("active_orator_id") or dep["user_id"]
        if active_orator_id == target_user_id:
            active_orator_id = owner_id
            
        with self._get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute(
                "UPDATE theaters SET contributors = ?, active_orator_id = ? WHERE theater_id = ?",
                (json.dumps(allowed_ids), active_orator_id, theater_id)
            )
            conn.commit()
        return self.get_theater_baton_state(theater_id)

    def request_baton(self, theater_id: str, owner_id: int, target_user_id: int, timeout_seconds: int = 30) -> Dict[str, Any]:
        dep = self.get_deployment(theater_id)
        if not dep or dep["user_id"] != owner_id:
            raise ValueError("Only the theater owner can request passing the baton.")
        
        import json
        allowed_ids = json.loads(dep.get("contributors") or "[]")
        if target_user_id not in allowed_ids and target_user_id != owner_id:
            raise ValueError("Target user is not in contributors.")
        
        target_user = self.get_user_by_id(target_user_id)
        if not target_user:
            raise ValueError("Target user does not exist.")
            
        now = datetime.datetime.now(datetime.timezone.utc)
        expires = now + datetime.timedelta(seconds=timeout_seconds)
        baton_req = {
            "target_user_id": target_user["id"],
            "target_username": target_user["username"],
            "target_display_name": target_user["display_name"],
            "requested_by_id": owner_id,
            "created_at": now.isoformat(),
            "expires_at": expires.isoformat(),
        }
        with self._get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute(
                "UPDATE theaters SET baton_request = ? WHERE theater_id = ?",
                (json.dumps(baton_req), theater_id)
            )
            conn.commit()
        return self.get_theater_baton_state(theater_id)

    def accept_baton(self, theater_id: str, target_user_id: int) -> Dict[str, Any]:
        dep = self.get_deployment(theater_id)
        if not dep:
            raise ValueError("Theater not found.")
        import json
        baton_req_raw = dep.get("baton_request")
        if not baton_req_raw:
            raise ValueError("No active baton request found.")
        baton_req = json.loads(baton_req_raw)
        if baton_req.get("target_user_id") != target_user_id:
            raise ValueError("Baton request is not for this user.")
            
        with self._get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute(
                "UPDATE theaters SET active_orator_id = ?, baton_request = NULL WHERE theater_id = ?",
                (target_user_id, theater_id)
            )
            conn.commit()
        return self.get_theater_baton_state(theater_id)

    def decline_baton(self, theater_id: str, target_user_id: Optional[int] = None) -> Dict[str, Any]:
        with self._get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute(
                "UPDATE theaters SET baton_request = NULL WHERE theater_id = ?",
                (theater_id,)
            )
            conn.commit()
        return self.get_theater_baton_state(theater_id)

    def take_back_baton(self, theater_id: str, owner_id: int) -> Dict[str, Any]:
        dep = self.get_deployment(theater_id)
        if not dep or dep["user_id"] != owner_id:
            raise ValueError("Only the theater owner can take back the baton.")
            
        with self._get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute(
                "UPDATE theaters SET active_orator_id = ?, baton_request = NULL WHERE theater_id = ?",
                (owner_id, theater_id)
            )
            conn.commit()
        return self.get_theater_baton_state(theater_id)

    async def get_theater_baton_state_async(self, theater_id: str) -> Optional[Dict[str, Any]]:
        return await asyncio.to_thread(self.get_theater_baton_state, theater_id)

    async def add_contributor_async(self, theater_id: str, owner_id: int, target_user_id: int) -> Dict[str, Any]:
        return await asyncio.to_thread(self.add_contributor, theater_id, owner_id, target_user_id)

    async def remove_contributor_async(self, theater_id: str, owner_id: int, target_user_id: int) -> Dict[str, Any]:
        return await asyncio.to_thread(self.remove_contributor, theater_id, owner_id, target_user_id)

    async def request_baton_async(self, theater_id: str, owner_id: int, target_user_id: int, timeout_seconds: int = 30) -> Dict[str, Any]:
        return await asyncio.to_thread(self.request_baton, theater_id, owner_id, target_user_id, timeout_seconds)

    async def accept_baton_async(self, theater_id: str, target_user_id: int) -> Dict[str, Any]:
        return await asyncio.to_thread(self.accept_baton, theater_id, target_user_id)

    async def decline_baton_async(self, theater_id: str, target_user_id: Optional[int] = None) -> Dict[str, Any]:
        return await asyncio.to_thread(self.decline_baton, theater_id, target_user_id)

    async def take_back_baton_async(self, theater_id: str, owner_id: int) -> Dict[str, Any]:
        return await asyncio.to_thread(self.take_back_baton, theater_id, owner_id)

    async def delete_user_async(self, user_id: int) -> bool:
        return await asyncio.to_thread(self.delete_user, user_id)

    async def get_user_stamps_async(
        self, user_id: int
    ) -> List[Dict[str, Union[int, str]]]:
        return await asyncio.to_thread(self.get_user_stamps, user_id)

    async def get_user_stamp_async(
        self, stamp_id: int, user_id: int
    ) -> Optional[Dict[str, Union[int, str]]]:
        return await asyncio.to_thread(self.get_user_stamp, stamp_id, user_id)

    async def create_user_stamp_async(
        self, user_id: int, name: str, filename: str, content_type: str
    ) -> Dict[str, Union[int, str]]:
        return await asyncio.to_thread(
            self.create_user_stamp, user_id, name, filename, content_type
        )

    async def delete_user_stamp_async(self, stamp_id: int, user_id: int) -> bool:
        return await asyncio.to_thread(self.delete_user_stamp, stamp_id, user_id)

    async def block_user_async(self, blocker_user_id: int, blocked_username: str) -> BlockedUserRecord:
        return await asyncio.to_thread(self.block_user, blocker_user_id, blocked_username)

    async def block_user_by_id_async(self, blocker_user_id: int, blocked_user_id: int) -> BlockedUserRecord:
        return await asyncio.to_thread(self.block_user_by_id, blocker_user_id, blocked_user_id)

    async def unblock_user_async(self, blocker_user_id: int, blocked_username: str) -> bool:
        return await asyncio.to_thread(self.unblock_user, blocker_user_id, blocked_username)

    async def unblock_user_by_id_async(self, blocker_user_id: int, blocked_user_id: int) -> bool:
        return await asyncio.to_thread(self.unblock_user_by_id, blocker_user_id, blocked_user_id)

    async def list_blocked_users_async(self, blocker_user_id: int) -> list[BlockedUserRecord]:
        return await asyncio.to_thread(self.list_blocked_users, blocker_user_id)

    async def get_blocked_usernames_async(self, blocker_user_id: int) -> frozenset[str]:
        return await asyncio.to_thread(self.get_blocked_usernames, blocker_user_id)

    async def is_user_blocked_async(self, blocker_user_id: int, target_user_id: int) -> bool:
        return await asyncio.to_thread(self.is_user_blocked, blocker_user_id, target_user_id)

    def acquire_generation_slot(
        self,
        user_id: int,
        job_type: str,
        theater_id: str,
        max_concurrent: int = 3,
        timeout_seconds: float = 300.0,
    ) -> str | None:
        """Acquire a concurrent generation slot for user_id.

        Returns slot_id if acquired, or None if the user is already at max_concurrent active jobs.
        Expired slots (e.g. from crashed workers) are automatically cleaned up.
        """
        if user_id <= 0:
            raise ValueError("user_id must be a positive integer.")
        if max_concurrent <= 0:
            raise ValueError("max_concurrent must be positive.")
        if timeout_seconds <= 0:
            raise ValueError("timeout_seconds must be positive.")
        if not job_type:
            raise ValueError("job_type is required.")
        if not theater_id:
            raise ValueError("theater_id is required.")

        now = datetime.datetime.now(datetime.timezone.utc)
        now_iso = now.isoformat()
        expires_at = (now + datetime.timedelta(seconds=timeout_seconds)).isoformat()
        slot_id = uuid.uuid4().hex

        with self._get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute("DELETE FROM generation_slots WHERE expires_at <= ?", (now_iso,))
            cursor.execute(
                "SELECT COUNT(*) AS active_count FROM generation_slots WHERE user_id = ? AND expires_at > ?",
                (user_id, now_iso),
            )
            row = cursor.fetchone()
            count = 0
            if row is not None:
                count = int(row["active_count"])
            if count >= max_concurrent:
                return None
            cursor.execute(
                "INSERT INTO generation_slots (id, user_id, job_type, theater_id, created_at, expires_at) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (slot_id, user_id, job_type, theater_id, now_iso, expires_at),
            )
            conn.commit()
            return slot_id

    def release_generation_slot(self, slot_id: str) -> None:
        """Release a previously acquired generation slot."""
        if not slot_id:
            raise ValueError("slot_id is required.")
        with self._get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute("DELETE FROM generation_slots WHERE id = ?", (slot_id,))
            conn.commit()

    def count_active_generation_slots(self, user_id: int) -> int:
        """Count currently unexpired generation slots for user_id."""
        if user_id <= 0:
            raise ValueError("user_id must be a positive integer.")
        now_iso = datetime.datetime.now(datetime.timezone.utc).isoformat()
        with self._get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute("DELETE FROM generation_slots WHERE expires_at <= ?", (now_iso,))
            cursor.execute(
                "SELECT COUNT(*) AS active_count FROM generation_slots WHERE user_id = ? AND expires_at > ?",
                (user_id, now_iso),
            )
            row = cursor.fetchone()
            if row is None:
                return 0
            return int(row["active_count"])

    async def acquire_generation_slot_async(
        self,
        user_id: int,
        job_type: str,
        theater_id: str,
        max_concurrent: int = 3,
        timeout_seconds: float = 300.0,
    ) -> str | None:
        return await asyncio.to_thread(
            self.acquire_generation_slot,
            user_id,
            job_type,
            theater_id,
            max_concurrent,
            timeout_seconds,
        )

    async def release_generation_slot_async(self, slot_id: str) -> None:
        await asyncio.to_thread(self.release_generation_slot, slot_id)


class LocalDatabaseManager(_DatabaseManagerBase):
    """Narratron storage backed by storage.postgresql, used for development and tests."""

    def __init__(
        self,
        db_path: Optional[str] = None,
        *,
        pricing_controller: PricingController,
    ) -> None:
        super().__init__(pricing_controller=pricing_controller)
        self.is_live = False
        self.db_path = db_path
        self._pg = None
        self._conn = None
        self._cached_db_path = None
        self._connection_lock = threading.RLock()

    def close(self) -> None:
        with self._connection_lock:
            if self._conn is not None:
                try:
                    self._conn.close()
                except Exception:
                    pass
                self._conn = None
            if self._pg is not None:
                try:
                    self._pg.stop()
                except Exception:
                    pass
                self._pg = None
            self._cached_db_path = None

    def _get_connection(self):
        with self._connection_lock:
            db_path = str(self.db_path) if self.db_path is not None else None
            if self._conn is not None and self._cached_db_path != db_path:
                self.close()
            if self._conn is None:
                from storage.postgresql import Postgresql
                # ``Postgresql`` accepts a directory plus database name.  A
                # LocalDatabaseManager caller, however, supplies a database
                # *file* (for example ``deployer.db``).  Passing that file as
                # no directory previously created a temporary database, which
                # was deleted at shutdown instead of being reused next run.
                database_dir = None
                database_name = "test"
                if db_path and db_path != ":memory:":
                    requested_path = Path(db_path).resolve()
                    if requested_path.is_dir():
                        database_dir = str(requested_path)
                        database_name = requested_path.name
                    else:
                        requested_path.parent.mkdir(parents=True, exist_ok=True)
                        database_dir = str(requested_path.parent)
                        database_name = requested_path.stem
                self._pg = Postgresql(
                    base_dir=database_dir,
                    database=database_name,
                )
                raw_conn = self._pg.get_connection()
                self._conn = _ReusableConnection(
                    raw_conn,
                    is_dict_cursor=True,
                    lock=self._connection_lock,
                    sql_adapter=self._adapt_sql,
                )
                self._cached_db_path = db_path
                self._ensure_tables_exist()
                self._ensure_test_user()
            return self._conn

    def _ensure_test_user(self) -> None:
        """Ensure test mode user 'localtest' exists with password 'narratron' and 2000 credits."""
        if self._conn is None:
            return
        with self._conn as conn:
            cursor = conn.cursor()
            cursor.execute("SELECT id, credits FROM users WHERE LOWER(username) = LOWER(?)", ("localtest",))
            row = cursor.fetchone()
            if not row:
                salt = secrets.token_hex(16)
                password_hash = hashlib.sha256(("narratron" + salt).encode("utf-8")).hexdigest()
                created_at = datetime.datetime.now(datetime.timezone.utc).isoformat()
                cursor.execute(
                    "INSERT INTO users (username, email, password_hash, salt, created_at, credits) "
                    "VALUES (?, ?, ?, ?, ?, ?) RETURNING id",
                    ("localtest", "localtest@narratron.test", password_hash, salt, created_at, 2000.0),
                )
                conn.commit()
            else:
                cursor.execute(
                    "UPDATE users SET credits = ? WHERE LOWER(username) = LOWER(?)",
                    (2000.0, "localtest"),
                )
                conn.commit()


class CloudPostgresDatabaseManager(_DatabaseManagerBase):
    """Narratron storage backed by Cloud SQL PostgreSQL with IAM authentication."""

    def __init__(
        self,
        connection_name: Optional[str] = None,
        database: Optional[str] = None,
        iam_user: Optional[str] = None,
        connection_timeout: Optional[float] = None,
        pool_size: Optional[int] = None,
        checkout_timeout: Optional[float] = None,
        *,
        pricing_controller: PricingController,
    ) -> None:
        super().__init__(pricing_controller=pricing_controller)
        self.is_live = True
        self.cloud_sql_instance = connection_name or os.environ.get("CLOUD_SQL_CONNECTION_NAME")
        self.cloud_sql_database = database or os.environ.get("CLOUD_SQL_DATABASE", "narratron-db")
        self.cloud_sql_iam_user = iam_user or os.environ.get("CLOUD_SQL_IAM_USER")
        self._cloud_sql_connector = None
        self._connection_lock = threading.RLock()
        self._live_connection_timeout = self._get_live_connection_timeout(connection_timeout)
        self._live_pool_size = self._get_live_pool_size(pool_size)
        self._live_checkout_timeout = self._get_live_checkout_timeout(checkout_timeout)
        self._live_pool: Optional[Queue] = None
        self._live_pool_total = 0
        self._live_pool_closed = False

    def close(self) -> None:
        with self._connection_lock:
            self._live_pool_closed = True
            pool, self._live_pool = self._live_pool, None
            self._live_pool_total = 0
            while pool is not None:
                try:
                    pool.get_nowait().close()
                except Empty:
                    break
            if self._cloud_sql_connector is not None:
                self._cloud_sql_connector.close()
                self._cloud_sql_connector = None

    def _get_connection(self):
        self._ensure_live_pool()
        return self._checkout_live_connection()

    def _open_live_connection(self):
        if not self.cloud_sql_instance or not self.cloud_sql_iam_user:
            raise ValueError("CLOUD_SQL_CONNECTION_NAME and CLOUD_SQL_IAM_USER are required for Cloud SQL IAM authentication.")
        try:
            from google.cloud.sql.connector import Connector
        except ImportError as exc:
            raise RuntimeError("Cloud SQL PostgreSQL requires cloud-sql-python-connector[pg8000].") from exc
        with self._connection_lock:
            if self._cloud_sql_connector is None:
                self._cloud_sql_connector = Connector()
            connector = self._cloud_sql_connector
        return connector.connect(
            self.cloud_sql_instance, "pg8000", user=self.cloud_sql_iam_user,
            db=self.cloud_sql_database, enable_iam_auth=True,
        )

    def _ensure_tables_exist(self) -> None:
        if self._live_pool is None:
            return
        try:
            with self._get_connection() as conn:
                conn.cursor().execute("SELECT 1 FROM users LIMIT 1")
        except Exception as exc:
            raise RuntimeError(
                "Cloud SQL schema is unavailable. Import storage/schema/postgres.sql before starting "
                f"the application. PostgreSQL reported: {exc}"
            ) from exc


DatabaseManager = _DatabaseManagerBase
