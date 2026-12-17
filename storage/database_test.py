"""Unit tests for storage/database.py covering non-trivial logic, edge cases, and async methods."""

import asyncio
import datetime
import tempfile
import threading
import time
import unittest
from pathlib import Path
from queue import Queue
from unittest.mock import MagicMock, patch

from testing.base import BaseTestCase
from pricing.pricing_controller import PricingController
from scripts.migrate_cloud_sql_schema import apply_schema_migrations
from storage.database import (
    CloudPostgresDatabaseManager,
    LocalDatabaseManager,
    DatabaseConnectionTimeout,
    DatabaseOperationTimeout,
    _DictCursor,
    _ReusableConnection,
)


class TestDictCursorAndReusableConnection(unittest.TestCase):
    """Test lower-level helper wrappers: _DictCursor and _ReusableConnection."""

    def test_dict_cursor_with_description(self):
        mock_cursor = MagicMock()
        mock_cursor.description = [("id", None), ("username", None), ("credits", None)]
        mock_cursor.fetchone.return_value = (1, "alice", 50.0)
        mock_cursor.fetchall.return_value = [(1, "alice", 50.0), (2, "bob", 100.0)]

        cursor = _DictCursor(mock_cursor)
        cursor.execute("SELECT * FROM users")
        mock_cursor.execute.assert_called_once_with("SELECT * FROM users", ())

        row = cursor.fetchone()
        self.assertEqual(row, {"id": 1, "username": "alice", "credits": 50.0})

        rows = cursor.fetchall()
        self.assertEqual(
            rows,
            [
                {"id": 1, "username": "alice", "credits": 50.0},
                {"id": 2, "username": "bob", "credits": 100.0},
            ],
        )

    def test_dict_cursor_none_result_and_none_description(self):
        mock_cursor = MagicMock()
        mock_cursor.description = None
        mock_cursor.fetchone.return_value = None

        cursor = _DictCursor(mock_cursor)
        self.assertIsNone(cursor.fetchone())

        # Test when description is None but fetchone returns raw data
        mock_cursor.fetchone.return_value = (1, 2, 3)
        self.assertEqual(cursor.fetchone(), (1, 2, 3))

    def test_dict_cursor_attribute_delegation(self):
        mock_cursor = MagicMock()
        mock_cursor.lastrowid = 42
        cursor = _DictCursor(mock_cursor)
        self.assertEqual(cursor.lastrowid, 42)

    def test_dict_cursor_retries_read_on_a_fresh_connection(self):
        failed_cursor = MagicMock()
        failed_cursor.execute.side_effect = TimeoutError("bad parameter or transport failure")
        replacement_cursor = MagicMock()
        replacement_cursor.description = None
        replacement_cursor.fetchone.return_value = (1,)
        retry_factory = MagicMock(return_value=replacement_cursor)

        cursor = _DictCursor(failed_cursor, retry_cursor_factory=retry_factory)
        cursor.execute("SELECT 1")

        retry_factory.assert_called_once_with()
        replacement_cursor.execute.assert_called_once_with("SELECT 1", ())
        self.assertEqual(cursor.fetchone(), (1,))

    def test_dict_cursor_does_not_retry_write_with_unknown_outcome(self):
        failed_cursor = MagicMock()
        failed_cursor.execute.side_effect = TimeoutError("timed out")
        retry_factory = MagicMock()
        cursor = _DictCursor(failed_cursor, retry_cursor_factory=retry_factory)

        with self.assertRaises(TimeoutError):
            cursor.execute("INSERT INTO users (username) VALUES (?)", ("alice",))

        retry_factory.assert_not_called()

    def test_dict_cursor_closes_and_retries_timed_out_read(self):
        unblock = threading.Event()
        timed_out_connection = MagicMock()
        timed_out_connection.close.side_effect = unblock.set
        failed_cursor = MagicMock()
        failed_cursor.execute.side_effect = lambda *_: unblock.wait(1)
        replacement_cursor = MagicMock()
        retry_factory = MagicMock(return_value=replacement_cursor)

        cursor = _DictCursor(
            failed_cursor,
            retry_cursor_factory=retry_factory,
            operation_timeout=0.01,
            timeout_callback=timed_out_connection.close,
        )
        cursor.execute("SELECT 1")

        timed_out_connection.close.assert_called_once_with()
        retry_factory.assert_called_once_with()
        replacement_cursor.execute.assert_called_once_with("SELECT 1", ())

    def test_reusable_connection_context_manager_normal(self):
        mock_conn = MagicMock()
        reusable = _ReusableConnection(mock_conn, is_dict_cursor=True)

        # Context manager normal exit -> commit without closing
        with reusable as conn:
            c = conn.cursor()
            self.assertIsInstance(c, _DictCursor)

        mock_conn.commit.assert_called_once()
        mock_conn.close.assert_not_called()

    def test_reusable_connection_context_manager_exception(self):
        mock_conn = MagicMock()
        reusable = _ReusableConnection(mock_conn, is_dict_cursor=False)

        with self.assertRaises(RuntimeError):
            with reusable:
                raise RuntimeError("Something failed")

        mock_conn.rollback.assert_called_once()
        mock_conn.commit.assert_not_called()
        mock_conn.close.assert_not_called()

    def test_reusable_connection_releases_its_lease(self):
        mock_conn = MagicMock()
        release = MagicMock()
        reusable = _ReusableConnection(mock_conn, release_callback=release)

        with reusable:
            pass

        release.assert_called_once_with(mock_conn)

    def test_reusable_connection_exception_handling(self):
        mock_conn = MagicMock()
        mock_conn.rollback.side_effect = Exception("Rollback error")
        mock_conn.close.side_effect = Exception("Close error")
        reusable = _ReusableConnection(mock_conn)

        # Ensure rollback and close exception handling inside _ReusableConnection doesn't crash
        reusable.rollback()
        reusable.close()

    def test_reusable_connection_skips_rollback_for_discarded_lease(self):
        mock_conn = MagicMock()
        reusable = _ReusableConnection(mock_conn)
        reusable._discard_connection = mock_conn

        with self.assertRaises(DatabaseOperationTimeout):
            with reusable:
                raise DatabaseOperationTimeout("operation timed out")

        mock_conn.rollback.assert_not_called()


class TestLiveConnectionPool(unittest.TestCase):
    """Verify the live pool isolates requests and always returns leases."""

    def setUp(self):
        self.db = CloudPostgresDatabaseManager("test-instance", "test-db", "test-user", pricing_controller=PricingController())
        self.db._live_pool = Queue(maxsize=2)
        self.db._live_pool_closed = False
        self.db._live_checkout_timeout = 0.01

    def test_checkout_returns_connection_when_context_exits(self):
        raw_connection = MagicMock()
        self.db._live_pool.put_nowait(raw_connection)
        self.db._live_pool_total = 1

        with self.db._get_connection() as connection:
            self.assertIsInstance(connection.cursor(), _DictCursor)

        self.assertIs(self.db._live_pool.get_nowait(), raw_connection)
        raw_connection.commit.assert_called_once()

    def test_reset_token_insert_uses_postgresql_boolean_literal(self) -> None:
        raw_connection = MagicMock()
        raw_cursor = raw_connection.cursor.return_value
        raw_cursor.description = [("id",), ("username",), ("email",)]
        raw_cursor.fetchone.return_value = (42, "resetuser", "reset@example.test")
        self.db._live_pool.put_nowait(raw_connection)
        self.db._live_pool_total = 1

        result = self.db.create_password_reset_token("resetuser")

        self.assertIsNotNone(result)
        insert_sql, insert_params = raw_cursor.execute.call_args.args
        # The SQLite-backed local database accepts 0 here, but PostgreSQL's
        # password_reset_tokens.used column requires a boolean expression.
        self.assertIn("VALUES (%s, %s, %s, %s, FALSE)", insert_sql)
        self.assertEqual(insert_params[1], 42)

    def test_reset_token_completion_uses_postgresql_boolean_literal(self) -> None:
        raw_connection = MagicMock()
        raw_cursor = raw_connection.cursor.return_value
        raw_cursor.description = [("id",), ("username",), ("email",), ("expires_at",), ("used",)]
        expires_at = (datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(minutes=30)).isoformat()
        raw_cursor.fetchone.return_value = (42, "resetuser", "reset@example.test", expires_at, False)
        self.db._live_pool.put_nowait(raw_connection)
        self.db._live_pool_total = 1

        self.assertTrue(self.db.reset_password_with_token("reset-token", "NewPassword123"))

        raw_cursor.execute.assert_any_call(
            "UPDATE password_reset_tokens SET used = TRUE WHERE token = %s", ("reset-token",),
        )
        raw_cursor.execute.assert_any_call("DELETE FROM auth_sessions WHERE user_id = %s", (42,))

    def test_checkout_times_out_when_all_connections_are_leased(self):
        self.db._live_pool.put_nowait(MagicMock())
        self.db._live_pool_total = self.db._live_pool_size
        lease = self.db._get_connection()
        try:
            with self.assertRaises(DatabaseConnectionTimeout):
                self.db._get_connection()
        finally:
            with lease:
                pass

    def test_close_does_not_wait_for_checked_out_connection(self):
        raw_connection = MagicMock()
        self.db._live_pool.put_nowait(raw_connection)
        self.db._live_pool_total = 1
        lease = self.db._get_connection()

        self.db.close()
        raw_connection.close.assert_not_called()

        with lease:
            pass
        raw_connection.close.assert_called_once()

    def test_timed_out_lease_is_discarded_instead_of_returned_to_pool(self):
        raw_connection = MagicMock()
        self.db._live_pool.put_nowait(raw_connection)
        self.db._live_pool_total = 1
        lease = self.db._get_connection()

        self.db._discard_live_connection(lease)
        with lease:
            pass

        self.assertTrue(self.db._live_pool.empty())
        self.assertEqual(self.db._live_pool_total, 0)
        raw_connection.close.assert_called_once()


class TestDatabaseManagerConnectionAndMigration(BaseTestCase):
    """Test connection management, fallback to local SQLite, and table migration logic."""

    def setUp(self):
        super().setUp()
        self.temp_dir = tempfile.TemporaryDirectory()
        self.db_file = Path(self.temp_dir.name) / "test_db.db"
        self.db = LocalDatabaseManager(str(self.db_file), pricing_controller=PricingController())

    def tearDown(self):
        self.db.close()
        try:
            self.temp_dir.cleanup()
        except Exception:
            pass
        super().tearDown()

    def test_concrete_database_manager_constructors(self) -> None:
        pricing = PricingController(voice_credit_rate=3.0)
        local_db = LocalDatabaseManager("local.db", pricing_controller=pricing)
        self.assertFalse(local_db.is_live)
        self.assertEqual(local_db.db_path, "local.db")
        self.assertIs(local_db.pricing_controller, pricing)

        live_db = CloudPostgresDatabaseManager("test-instance", "test-db", "test-user", pricing_controller=pricing)
        self.assertTrue(live_db.is_live)
        self.assertEqual(live_db.cloud_sql_database, "test-db")
        self.assertIs(live_db.pricing_controller, pricing)
        pricing.voice_credit_rate = 4.0
        self.assertEqual(local_db.get_pricing_rates()["voice_credit_rate"], 4.0)
        self.assertEqual(live_db.get_pricing_rates()["voice_credit_rate"], 4.0)

    def test_connection_caching_and_switching(self):
        conn1 = self.db._get_connection()
        self.assertIsNotNone(conn1)

        # Same settings -> returns cached connection
        conn2 = self.db._get_connection()
        self.assertIs(conn1, conn2)

        # Switch db_path -> closes previous connection and opens new connection
        new_db_file = Path(self.temp_dir.name) / "test_db_2.db"
        self.db.db_path = str(new_db_file)
        conn3 = self.db._get_connection()
        self.assertIsNot(conn1, conn3)

    def test_file_database_is_reused_by_a_new_manager(self):
        self.db.register_user("persistent-user", "persistent@example.test", "password")
        self.db.close()

        reopened = LocalDatabaseManager(str(self.db_file), pricing_controller=PricingController())
        self.addCleanup(reopened.close)
        self.assertIsNotNone(reopened.authenticate_user("persistent-user", "password"))

    def test_existing_database_removes_unique_email_index_on_open(self) -> None:
        first_user = self.db.register_user("legacy-user", "shared@example.test", "password")
        with self.db._get_connection() as connection:
            cursor = connection.cursor()
            cursor.execute("DROP INDEX users_email_lower_idx")
            cursor.execute("CREATE UNIQUE INDEX users_email_lower_unique ON users (LOWER(email))")
        self.db.close()

        second_user = self.db.register_user("new-user", "SHARED@example.test", "password")

        self.assertNotEqual(first_user["id"], second_user["id"])
        self.assertEqual(self.db.authenticate_user("legacy-user", "password")["id"], first_user["id"])

    def test_cloud_migration_enables_shared_emails_only_when_requested(self) -> None:
        self.db.register_user("legacy-user", "shared@example.test", "password")
        with self.db._get_connection() as connection:
            cursor = connection.cursor()
            cursor.execute("DROP INDEX users_email_lower_idx")
            cursor.execute("CREATE UNIQUE INDEX users_email_lower_unique ON users (LOWER(email))")
            apply_schema_migrations(connection)

        with self.assertRaisesRegex(ValueError, "Email already registered"):
            self.db.register_user("new-user", "shared@example.test", "password")

        with self.db._get_connection() as connection:
            apply_schema_migrations(connection, allow_shared_emails=True)
            apply_schema_migrations(connection, allow_shared_emails=True)

        self.assertEqual(
            self.db.register_user("new-user", "shared@example.test", "password")["email"],
            "shared@example.test",
        )

    def test_localtest_user_setup(self):
        user = self.db.authenticate_user("localtest", "narratron")
        self.assertIsNotNone(user)
        self.assertEqual(user["username"], "localtest")
        self.assertEqual(user["credits"], 2000.0)

        # Update credits, then ensure _ensure_test_user ensures 2000 credits
        self.db.add_user_credits(user["id"], 50.0, 5.0)
        self.assertEqual(self.db.get_user_by_id(user["id"])["credits"], 2050.0)
        self.db._ensure_test_user()
        self.assertEqual(self.db.get_user_by_id(user["id"])["credits"], 2000.0)


class TestUserManagementAndAuth(BaseTestCase):
    """Test user registration, authentication, validation, and error edge cases."""

    def setUp(self):
        super().setUp()
        self.temp_dir = tempfile.TemporaryDirectory()
        self.db_file = Path(self.temp_dir.name) / "test_user_auth.db"
        self.db = LocalDatabaseManager(str(self.db_file), pricing_controller=PricingController())

    def tearDown(self):
        self.db.close()
        try:
            self.temp_dir.cleanup()
        except Exception:
            pass
        super().tearDown()

    def test_adventure_votes_can_be_changed_and_removed_per_account(self) -> None:
        alice = self.db.register_user("alice", "alice@example.test", "password")["id"]
        bob = self.db.register_user("bob", "bob@example.test", "password")["id"]
        first = self.db.vote_on_adventure("castle", alice, -1)
        self.assertEqual(first, {"score": -1, "upvotes": 0, "total_votes": 1, "my_vote": -1})
        removed = self.db.vote_on_adventure("castle", alice, -1)
        self.assertEqual(removed, {"score": 0, "upvotes": 0, "total_votes": 0, "my_vote": 0})
        self.assertNotIn("castle", self.db.adventure_scores(alice))
        upvoted = self.db.vote_on_adventure("castle", alice, 1)
        self.assertEqual(upvoted, {"score": 1, "upvotes": 1, "total_votes": 1, "my_vote": 1})
        switched = self.db.vote_on_adventure("castle", alice, -1)
        self.assertEqual(switched, {"score": -1, "upvotes": 0, "total_votes": 1, "my_vote": -1})
        self.assertEqual(
            self.db.vote_on_adventure("castle", bob, 1),
            {"score": 0, "upvotes": 1, "total_votes": 2, "my_vote": 1},
        )
        self.db.vote_on_adventure("forest", alice, 1)
        self.assertEqual(
            self.db.adventure_scores(None)["forest"],
            {"score": 1, "upvotes": 1, "total_votes": 1, "my_vote": 0},
        )
        self.assertEqual(
            self.db.adventure_scores(alice)["castle"],
            {"score": 0, "upvotes": 1, "total_votes": 2, "my_vote": -1},
        )
        self.assertEqual(
            self.db.adventure_scores(bob)["forest"],
            {"score": 1, "upvotes": 1, "total_votes": 1, "my_vote": 0},
        )

    def test_registration_persists_attestation_without_marking_internal_users(self) -> None:
        attested = self.db.register_user("attested", "attested@example.test", "password", age_attested=True)
        internal = self.db.register_user("internal", "internal@example.test", "password")
        with self.db._get_connection() as connection:
            cursor = connection.cursor()
            cursor.execute("SELECT age_attested_at, age_attestation_version FROM users WHERE id = ?", (attested["id"],))
            attestation = cursor.fetchone()
            assert attestation["age_attested_at"] == attested["created_at"]
            assert attestation["age_attestation_version"] == "13-plus-v1"
            cursor.execute("SELECT age_attested_at, age_attestation_version FROM users WHERE id = ?", (internal["id"],))
            assert cursor.fetchone() == {"age_attested_at": None, "age_attestation_version": None}

    def test_register_user_validation_errors(self):
        with self.assertRaises(ValueError) as ctx:
            self.db.register_user("  ", "email@test.com", "pass")
        self.assertIn("required", str(ctx.exception).lower())

        with self.assertRaises(ValueError) as ctx:
            self.db.register_user("username", "", "pass")
        self.assertIn("required", str(ctx.exception).lower())

        with self.assertRaises(ValueError) as ctx:
            self.db.register_user("username", "email@test.com", "")
        self.assertIn("required", str(ctx.exception).lower())

    def test_register_user_size_limits(self) -> None:
        # Username too short (< 3 chars)
        with self.assertRaises(ValueError) as ctx:
            self.db.register_user("ab", "email@test.com", "Password123")
        self.assertIn("between 3 and 50 characters", str(ctx.exception))

        # Username too long (> 50 chars)
        with self.assertRaises(ValueError) as ctx:
            self.db.register_user("u" * 51, "email@test.com", "Password123")
        self.assertIn("between 3 and 50 characters", str(ctx.exception))

        # Password too short (< 6 chars)
        with self.assertRaises(ValueError) as ctx:
            self.db.register_user("validuser", "email@test.com", "12345")
        self.assertIn("between 6 and 128 characters", str(ctx.exception))

        # Password too long (> 128 chars)
        with self.assertRaises(ValueError) as ctx:
            self.db.register_user("validuser", "email@test.com", "p" * 129)
        self.assertIn("between 6 and 128 characters", str(ctx.exception))

        # Valid boundary lengths (3 chars, 50 chars, 6 chars, 128 chars)
        user_min = self.db.register_user("abc", "min@test.com", "123456")
        self.assertEqual(user_min["username"], "abc")

        user_max = self.db.register_user("u" * 50, "max@test.com", "p" * 128)
        self.assertEqual(user_max["username"], "u" * 50)

    def test_register_user_requires_distinct_usernames_but_allows_shared_email(self) -> None:
        self.db.register_user("user_one", "user1@test.com", "Pass12345")

        with self.assertRaisesRegex(ValueError, "Username already exists"):
            self.db.register_user("USER_ONE", "different@test.com", "Pass12345")

        second_user = self.db.register_user("user_two", "USER1@TEST.COM", "Pass12345")
        self.assertEqual(second_user["email"], "user1@test.com")

    def test_shared_email_sign_in_requires_username(self) -> None:
        first = self.db.register_user("FirstUser", "shared@test.com", "SamePassword")
        second = self.db.register_user("SecondUser", "shared@test.com", "SamePassword")

        self.assertIsNone(self.db.authenticate_user("SHARED@test.com", "SamePassword"))
        self.assertEqual(self.db.authenticate_user("firstuser", "SamePassword")["id"], first["id"])
        self.assertEqual(self.db.authenticate_user("seconduser", "SamePassword")["id"], second["id"])

    def test_username_takes_precedence_over_another_accounts_email(self) -> None:
        self.db.register_user("EmailOwner", "shared@test.com", "EmailPassword")
        username_owner = self.db.register_user("shared@test.com", "elsewhere@test.com", "UsernamePassword")

        self.assertIsNone(self.db.authenticate_user("SHARED@test.com", "EmailPassword"))
        self.assertEqual(self.db.authenticate_user("SHARED@test.com", "UsernamePassword")["id"], username_owner["id"])
        reset = self.db.create_password_reset_token("SHARED@test.com")
        self.assertIsNotNone(reset)
        self.assertEqual(reset[1]["id"], username_owner["id"])

    def test_authenticate_user_edge_cases(self):
        self.db.register_user("AuthUser", "auth@test.com", "CorrectPassword")

        # Empty inputs
        self.assertIsNone(self.db.authenticate_user("", "CorrectPassword"))
        self.assertIsNone(self.db.authenticate_user("AuthUser", ""))

        # Non-existent user
        self.assertIsNone(self.db.authenticate_user("NonExistent", "CorrectPassword"))

        # Wrong password
        self.assertIsNone(self.db.authenticate_user("AuthUser", "WrongPassword"))

        # Valid auth by username (case-insensitive)
        user_by_name = self.db.authenticate_user("authuser", "CorrectPassword")
        self.assertIsNotNone(user_by_name)
        self.assertEqual(user_by_name["username"], "AuthUser")

        # Valid auth by email (case-insensitive)
        user_by_email = self.db.authenticate_user("AUTH@TEST.COM", "CorrectPassword")
        self.assertIsNotNone(user_by_email)
        self.assertEqual(user_by_email["email"], "auth@test.com")

    def test_get_user_by_id(self):
        user = self.db.register_user("iduser", "id@test.com", "Pass12345")
        found = self.db.get_user_by_id(user["id"])
        self.assertIsNotNone(found)
        self.assertEqual(found["username"], "iduser")
        self.assertEqual(found.get("mic_sensitivity"), 0.5)

        self.assertIsNone(self.db.get_user_by_id(99999))

    def test_update_user_mic_sensitivity(self):
        user = self.db.register_user("micuser", "mic@test.com", "Pass12345")
        self.assertEqual(user.get("mic_sensitivity"), 0.5)

        success = self.db.update_user_mic_sensitivity(user["id"], 0.85)
        self.assertTrue(success)

        found = self.db.get_user_by_id(user["id"])
        self.assertEqual(found.get("mic_sensitivity"), 0.85)

    def test_delete_user_cascades_foreign_keys(self):
        user_a = self.db.register_user("user_a", "a@test.com", "Pass12345")
        user_b = self.db.register_user("user_b", "b@test.com", "Pass12345")

        # 1. Auth session
        token = self.db.create_auth_session(user_a["id"])

        # 2. Theaters & Deployments
        self.db.record_deployment("theater_a", user_a["id"], "KEY-A")
        self.db.record_deployment("theater_b", user_b["id"], "KEY-B")
        with self.db._get_connection() as conn:
            conn.cursor().execute("UPDATE theaters SET active_orator_id = ? WHERE theater_id = ?", (user_a["id"], "theater_b"))

        # 3. Exported theaters & names
        self.db.update_theater_name("theater_exp", "exp", user_id=user_a["id"])

        # 4. Theater views
        self.db.record_theater_view("theater_view_1", user_id=user_a["id"])

        # 5. Payment transactions
        self.db.add_stripe_session_credits(user_a["id"], 100.0, 10.0, stripe_session_id="sess_123")

        # 6. Usage events
        self.db.record_user_usage(user_a["id"], voice_minutes=2.0, images_created=1, idempotency_key="key_usage_1")

        # 7. Password reset tokens
        reset_token, _ = self.db.create_password_reset_token("a@test.com")

        # Delete user_a
        deleted = self.db.delete_user(user_a["id"])
        self.assertTrue(deleted)
        self.assertIsNone(self.db.get_user_by_id(user_a["id"]))

        # Check cascading deletion and SET NULL constraints
        with self.db._get_connection() as conn:
            cursor = conn.cursor()

            # Auth session should be CASCADE deleted
            cursor.execute("SELECT * FROM auth_sessions WHERE token = ?", (token,))
            self.assertIsNone(cursor.fetchone())

            # Theaters owned by user_a should be CASCADE deleted
            cursor.execute("SELECT * FROM theaters WHERE theater_id = 'theater_a'")
            self.assertIsNone(cursor.fetchone())

            cursor.execute("SELECT * FROM theaters WHERE theater_id = 'theater_exp'")
            self.assertIsNone(cursor.fetchone())

            # Theater where user_a was active_orator should have active_orator_id SET NULL
            cursor.execute("SELECT active_orator_id FROM theaters WHERE theater_id = 'theater_b'")
            row = cursor.fetchone()
            self.assertIsNotNone(row)
            self.assertIsNone(row["active_orator_id"])

            # Theater views should have user_id SET NULL
            cursor.execute("SELECT user_id FROM theater_views WHERE theater_id = 'theater_view_1'")
            row = cursor.fetchone()
            self.assertIsNotNone(row)
            self.assertIsNone(row["user_id"])

            # Payment transactions should be CASCADE deleted
            cursor.execute("SELECT * FROM payment_transactions WHERE user_id = ?", (user_a["id"],))
            self.assertEqual(len(cursor.fetchall()), 0)

            # Usage events should be CASCADE deleted
            cursor.execute("SELECT * FROM usage_events WHERE user_id = ?", (user_a["id"],))
            self.assertEqual(len(cursor.fetchall()), 0)

            # Password reset tokens should be CASCADE deleted
            cursor.execute("SELECT * FROM password_reset_tokens WHERE token = ?", (reset_token,))
            self.assertIsNone(cursor.fetchone())


class TestAuthSessionsAndActivity(BaseTestCase):
    """Test auth session creation, expiration, validation, activity recording, and token deletion."""

    def setUp(self):
        super().setUp()
        self.temp_dir = tempfile.TemporaryDirectory()
        self.db_file = Path(self.temp_dir.name) / "test_sessions.db"
        self.db = LocalDatabaseManager(str(self.db_file), pricing_controller=PricingController())
        self.user = self.db.register_user("sessuser", "sess@test.com", "Pass12345")

    def tearDown(self):
        self.db.close()
        try:
            self.temp_dir.cleanup()
        except Exception:
            pass
        super().tearDown()

    def test_validate_session_token_empty_or_invalid(self):
        self.assertIsNone(self.db.validate_session_token(""))
        self.assertIsNone(self.db.validate_session_token("non_existent_token"))

    def test_validate_session_token_expired(self):
        token = self.db.create_auth_session(self.user["id"], days_valid=1)

        # Manually set expires_at in the past
        past_time = (datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(days=2)).isoformat()
        with self.db._get_connection() as conn:
            conn.cursor().execute(
                "UPDATE auth_sessions SET expires_at = ? WHERE token = ?",
                (past_time, token)
            )
            conn.commit()

        # Validation should return None and delete the expired token
        self.assertIsNone(self.db.validate_session_token(token))

        with self.db._get_connection() as conn:
            row = conn.cursor().execute("SELECT * FROM auth_sessions WHERE token = ?", (token,)).fetchone()
            self.assertIsNone(row)

    def test_validate_session_token_record_activity_toggle(self):
        token = self.db.create_auth_session(self.user["id"])
        res = self.db.validate_session_token(token, record_activity=False)
        self.assertIsNotNone(res)
        self.assertEqual(res["id"], self.user["id"])

    def test_record_user_activity(self):
        self.assertFalse(self.db.record_user_activity(0))
        self.assertTrue(self.db.record_user_activity(self.user["id"]))

    def test_invalidate_session_token_missing(self):
        self.assertFalse(self.db.invalidate_session_token("fake_token"))


class TestPasswordResetFlowEdgeCases(BaseTestCase):
    """Test password reset token generation, validation, expiration, and password reset."""

    def setUp(self):
        super().setUp()
        self.temp_dir = tempfile.TemporaryDirectory()
        self.db_file = Path(self.temp_dir.name) / "test_reset.db"
        self.db = LocalDatabaseManager(str(self.db_file), pricing_controller=PricingController())
        self.user = self.db.register_user("resetuser", "reset@test.com", "OldPassword123")

    def tearDown(self):
        self.db.close()
        try:
            self.temp_dir.cleanup()
        except Exception:
            pass
        super().tearDown()

    def test_create_password_reset_token_invalid_inputs(self):
        self.assertIsNone(self.db.create_password_reset_token(""))
        self.assertIsNone(self.db.create_password_reset_token("nonexistent@test.com"))

    def test_shared_email_reset_only_changes_the_named_account(self) -> None:
        second = self.db.register_user("seconduser", "RESET@test.com", "OtherPassword123")
        self.assertIsNone(self.db.create_password_reset_token("reset@test.com"))

        reset = self.db.create_password_reset_token("SECONDUSER")
        self.assertIsNotNone(reset)
        token, account = reset
        self.assertEqual(account["id"], second["id"])
        self.assertTrue(self.db.reset_password_with_token(token, "NewPassword123"))
        self.assertIsNone(self.db.authenticate_user("seconduser", "OtherPassword123"))
        self.assertEqual(self.db.authenticate_user("seconduser", "NewPassword123")["id"], second["id"])
        self.assertEqual(self.db.authenticate_user("resetuser", "OldPassword123")["id"], self.user["id"])

    def test_validate_password_reset_token_expired(self):
        res = self.db.create_password_reset_token("reset@test.com", minutes_valid=15)
        self.assertIsNotNone(res)
        token, _ = res

        # Force token expiration
        past_time = (datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(minutes=30)).isoformat()
        with self.db._get_connection() as conn:
            conn.cursor().execute(
                "UPDATE password_reset_tokens SET expires_at = ? WHERE token = ?",
                (past_time, token)
            )
            conn.commit()

        self.assertIsNone(self.db.validate_password_reset_token(token))

    def test_reset_password_with_empty_password(self):
        res = self.db.create_password_reset_token("resetuser")
        self.assertIsNotNone(res)
        token, _ = res
        self.assertFalse(self.db.reset_password_with_token(token, ""))


class TestDeploymentCreditsAndPersistence(BaseTestCase):
    """Test credit operations, deployment recording, persistence toggles, and deletion."""

    def setUp(self):
        super().setUp()
        self.temp_dir = tempfile.TemporaryDirectory()
        self.db_file = Path(self.temp_dir.name) / "test_dep.db"
        self.db = LocalDatabaseManager(str(self.db_file), pricing_controller=PricingController())
        self.user = self.db.register_user("depuser", "dep@test.com", "Pass12345")

    def tearDown(self):
        self.db.close()
        try:
            self.temp_dir.cleanup()
        except Exception:
            pass
        super().tearDown()

    def test_record_deployment_insufficient_credits(self) -> None:
        # User has default 0.0 credits; recording deployment costing 150 should fail
        with self.assertRaises(ValueError) as ctx:
            self.db.record_deployment("expensive_theater", self.user["id"], "KEY-EXP", cost=150.0)
        self.assertIn("insufficient credits", str(ctx.exception).lower())

    def test_record_deployment_atomic_credit_guard_rolls_back_on_race(self) -> None:
        self.db.add_user_credits(self.user["id"], 20.0, 1.0)
        real_get_conn = self.db._get_connection

        class RacedCursor:
            def __init__(self, inner: object) -> None:
                self._inner = inner
                self.rowcount = 0

            def execute(self, sql: str, params: tuple[object, ...] = ()) -> object:
                if sql.startswith("UPDATE users SET credits = credits - ?"):
                    # Simulate concurrent debit draining credits before UPDATE runs.
                    self._inner.execute("UPDATE users SET credits = 5.0 WHERE id = ?", (self.user_id,))
                result = self._inner.execute(sql, params)
                self.rowcount = self._inner.rowcount
                return result

            def fetchone(self) -> object:
                return self._inner.fetchone()

        class RacedConn:
            def __init__(self, inner: object, user_id: int) -> None:
                self._inner = inner
                self._user_id = user_id

            def __enter__(self) -> "RacedConn":
                self._inner.__enter__()
                return self

            def __exit__(self, *args: object) -> None:
                self._inner.__exit__(*args)

            def cursor(self) -> RacedCursor:
                cur = RacedCursor(self._inner.cursor())
                cur.user_id = self._user_id
                return cur

            def rollback(self) -> None:
                self._inner.rollback()

            def commit(self) -> None:
                self._inner.commit()

        with patch.object(self.db, "_get_connection", side_effect=lambda: RacedConn(real_get_conn(), self.user["id"])):
            with self.assertRaises(ValueError) as ctx:
                self.db.record_deployment("raced_theater", self.user["id"], "KEY-RACE", cost=10.0)
        self.assertIn("insufficient credits", str(ctx.exception).lower())
        self.assertIsNone(self.db.get_deployment("raced_theater"))

    def test_add_user_credits_validation(self):
        with self.assertRaises(ValueError) as ctx:
            self.db.add_user_credits(self.user["id"], 0.0, 10.0)
        self.assertIn("positive", str(ctx.exception).lower())

        with self.assertRaises(ValueError) as ctx:
            self.db.add_user_credits(99999, 50.0, 10.0)
        self.assertIn("not found", str(ctx.exception).lower())

    def test_delete_deployment(self):
        self.db.record_deployment("theater_to_delete", self.user["id"], "KEY-DEL")
        self.assertIsNotNone(self.db.get_deployment("theater_to_delete"))

        self.assertTrue(self.db.delete_deployment("theater_to_delete"))
        self.assertIsNone(self.db.get_deployment("theater_to_delete"))

        # Deleting non-existent deployment returns False
        self.assertFalse(self.db.delete_deployment("theater_to_delete"))

    def test_record_deployment_with_name(self):
        self.db.record_deployment(
            "adv_named_theater",
            self.user["id"],
            "KEY-ADV-NAME",
            cost=0.0,
            name="Lesovik Station Adventure",
        )
        dep = self.db.get_deployment("adv_named_theater")
        self.assertIsNotNone(dep)
        self.assertEqual(dep["theater_id"], "adv_named_theater")
        self.assertEqual(dep["user_id"], self.user["id"])
        self.assertEqual(dep["name"], "Lesovik Station Adventure")

        records = self.db.get_user_theater_records(self.user["id"])
        adv_record = next(r for r in records if r["theater_id"] == "adv_named_theater")
        self.assertEqual(adv_record["metadata"]["name"], "Lesovik Station Adventure")

    def test_get_user_theater_records_is_scoped_and_uses_exported_metadata(self):
        other_user = self.db.register_user("otherdepuser", "other-dep@test.com", "Pass12345")
        self.db.record_deployment("my_theater", self.user["id"], "MY-KEY")
        self.db.record_deployment("other_theater", other_user["id"], "OTHER-KEY")
        self.db.update_theater_name("my_theater", "My Theater")

        records = self.db.get_user_theater_records(self.user["id"])

        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]["theater_id"], "my_theater")
        self.assertEqual(records[0]["metadata"]["name"], "My Theater")
        self.assertEqual(records[0]["metadata"]["join_key"], "MY-KEY")

    def test_set_and_get_theater_persistence_edge_cases(self):
        # Non-existent theater
        self.assertFalse(self.db.set_theater_persistence("fake_theater", True))
        self.assertFalse(self.db.get_theater_persistence("fake_theater"))

        # Valid theater
        self.db.record_deployment("theater_pers", self.user["id"], "KEY-PERS", cost=0.0, is_persistent=False)
        self.assertFalse(self.db.get_theater_persistence("theater_pers"))

        # Enable persistence -> last_billed_at should be populated
        self.assertTrue(self.db.set_theater_persistence("theater_pers", True))
        self.assertTrue(self.db.get_theater_persistence("theater_pers"))
        dep = self.db.get_deployment("theater_pers")
        self.assertIsNotNone(dep["last_billed_at"])

    def test_tool_call_ledger_is_idempotent_and_exposes_totals(self) -> None:
        initial_credits = self.db.get_user_by_id(self.user["id"])["credits"]
        first = self.db.record_user_usage(
            self.user["id"], live_agent_tool_calls=3, idempotency_key="live-calls",
        )
        second = asyncio.run(self.db.record_user_usage_async(
            self.user["id"], live_agent_tool_calls=3, idempotency_key="live-calls",
        ))
        self.assertAlmostEqual(first["credits"], initial_credits - 0.45)
        self.assertEqual(second["credits"], first["credits"])
        self.assertEqual(second["total_live_agent_tool_calls"], 3)
        self.assertEqual(self.db.get_user_by_id(self.user["id"])["total_live_agent_tool_calls"], 3)
        with self.assertRaises(ValueError):
            self.db.record_user_usage(self.user["id"], live_agent_tool_calls=4, idempotency_key="live-calls")
        with self.assertRaises(ValueError):
            self.db.record_user_usage(self.user["id"], live_agent_tool_calls=-1)

    def test_record_user_usage_default_pricing_and_totals(self):
        # Initial user has 0.0 credits, 0.0 voice mins, 0 images created, 0 music created
        res = self.db.record_user_usage(self.user["id"], voice_minutes=15.5, images_created=4, music_created=2)
        self.assertEqual(res["total_voice_minutes"], 15.5)
        self.assertEqual(res["total_images_created"], 4)
        self.assertEqual(res["total_music_created"], 2)
        # Default cost: 15.5 (voice) + 4.0 (images) + 4.0 (2 music * 2.0 cr) = 23.5 credits deducted -> 0.0 - 23.5 = -23.5
        self.assertEqual(res["credits"], -23.5)

        # Record subsequent usage
        res2 = self.db.record_user_usage(self.user["id"], voice_minutes=10.0, images_created=2, music_created=1, credit_cost=5.0)
        self.assertEqual(res2["total_voice_minutes"], 25.5)
        self.assertEqual(res2["total_images_created"], 6)
        self.assertEqual(res2["total_music_created"], 3)
        # Explicit cost 5.0 deducted -> -23.5 - 5.0 = -28.5
        self.assertEqual(res2["credits"], -28.5)

    def test_record_user_usage_story_plans_are_totaled_and_billed(self):
        self.db.pricing_controller.story_planning_credit_rate = 1.5
        result = self.db.record_user_usage(self.user["id"], story_plans=2)
        self.assertEqual(result["total_story_plans"], 2)
        self.assertEqual(result["credits"], -3.0)

    def test_record_user_usage_character_voiced_turns_are_totaled_and_billed(self):
        self.db.pricing_controller.story_planning_credit_rate = 0.5
        self.db.pricing_controller.character_voicing_turn_credit_rate = 0.25
        result = self.db.record_user_usage(
            self.user["id"], story_plans=1, character_voiced_turns=1,
        )
        self.assertEqual(result["total_story_plans"], 1)
        self.assertEqual(result["total_character_voiced_turns"], 1)
        self.assertEqual(result["credits"], -0.75)

    def test_record_user_usage_interactive_canvas_are_totaled_and_billed(self):
        self.db.pricing_controller.interactive_canvas_credit_rate = 0.25
        result = self.db.record_user_usage(
            self.user["id"], interactive_canvas_used=2,
        )
        self.assertEqual(result["total_interactive_canvas_used"], 2)
        self.assertEqual(result["credits"], -0.50)

    def test_record_user_usage_sound_effects_are_totaled_and_billed(self) -> None:
        result = self.db.record_user_usage(
            self.user["id"], sound_effects_used=3,
        )
        self.assertEqual(result["total_sound_effects_used"], 3)
        self.assertAlmostEqual(result["credits"], -0.60)
        user = self.db.get_user_by_id(self.user["id"])
        self.assertIsNotNone(user)
        self.assertEqual(user["total_sound_effects_used"], 3)

        with self.assertRaises(ValueError):
            self.db.record_user_usage(self.user["id"], sound_effects_used=-1)

    def test_record_user_usage_negative_credits_allowed(self):
        # User has 0.0 credits; deduct 150.0 credits -> credits should become -150.0
        res = self.db.record_user_usage(self.user["id"], voice_minutes=100.0, images_created=50, credit_cost=150.0)
        self.assertEqual(res["credits"], -150.0)
        self.assertEqual(res["total_voice_minutes"], 100.0)
        self.assertEqual(res["total_images_created"], 50)

    def test_record_user_usage_idempotency_key_deducts_once(self):
        key = "usage-event-1"
        first = self.db.record_user_usage(
            self.user["id"], voice_minutes=2.0, images_created=1,
            credit_cost=3.0, idempotency_key=key,
        )
        second = self.db.record_user_usage(
            self.user["id"], voice_minutes=2.0, images_created=1,
            credit_cost=3.0, idempotency_key=key,
        )

        self.assertEqual(first["credits"], -3.0)
        self.assertEqual(second["credits"], -3.0)
        self.assertEqual(second["total_voice_minutes"], 2.0)
        self.assertEqual(second["total_images_created"], 1)

    def test_deployment_id_is_claimed_before_credits_are_deducted(self):
        self.db.add_user_credits(self.user["id"], 10.0, 1.0)
        self.db.record_deployment("idempotent-deployment", self.user["id"], "KEY", cost=3.0)
        after_first = self.db.get_user_by_id(self.user["id"])["credits"]

        with self.assertRaises(Exception):
            self.db.record_deployment("idempotent-deployment", self.user["id"], "KEY", cost=3.0)

        self.assertEqual(self.db.get_user_by_id(self.user["id"])["credits"], after_first)

    def test_record_user_usage_validation_errors(self):
        with self.assertRaises(ValueError) as ctx:
            self.db.record_user_usage(self.user["id"], voice_minutes=-1.0, images_created=5)
        self.assertIn("non-negative", str(ctx.exception).lower())

        with self.assertRaises(ValueError) as ctx:
            self.db.record_user_usage(self.user["id"], voice_minutes=5.0, images_created=-2)
        self.assertIn("non-negative", str(ctx.exception).lower())

        with self.assertRaises(ValueError) as ctx:
            self.db.record_user_usage(self.user["id"], voice_minutes=5.0, images_created=2, credit_cost=-10.0)
        self.assertIn("non-negative", str(ctx.exception).lower())

        with self.assertRaises(ValueError) as ctx:
            self.db.record_user_usage(99999, voice_minutes=5.0, images_created=2)
        self.assertIn("not found", str(ctx.exception).lower())


class TestBatonManagement(BaseTestCase):
    """Test multi-orator allowed list, baton request, accept, decline, and take back operations."""

    def setUp(self):
        super().setUp()
        self.temp_dir = tempfile.TemporaryDirectory()
        self.db_file = Path(self.temp_dir.name) / "test_baton.db"
        self.db = LocalDatabaseManager(str(self.db_file), pricing_controller=PricingController())
        self.owner = self.db.register_user("owner_user", "owner@test.com", "Pass12345")
        self.orator1 = self.db.register_user("orator_one", "orator1@test.com", "Pass12345")
        self.orator2 = self.db.register_user("orator_two", "orator2@test.com", "Pass12345")
        self.theater_id = "baton_theater_1"
        self.db.record_deployment(self.theater_id, self.owner["id"], "KEY-BATON")

    def tearDown(self):
        self.db.close()
        try:
            self.temp_dir.cleanup()
        except Exception:
            pass
        super().tearDown()

    def test_get_baton_state_nonexistent_theater(self):
        self.assertIsNone(self.db.get_theater_baton_state("non_existent_theater"))

    def test_get_baton_state_batches_user_lookups(self):
        self.db.add_contributor(self.theater_id, self.owner["id"], self.orator1["id"])
        self.db.add_contributor(self.theater_id, self.owner["id"], self.orator2["id"])
        with patch.object(self.db, "get_users_by_ids", wraps=self.db.get_users_by_ids) as get_users:
            state = self.db.get_theater_baton_state(self.theater_id)

        get_users.assert_called_once_with([self.owner["id"], self.owner["id"], self.orator1["id"], self.orator2["id"]])
        self.assertEqual(
            [user["id"] for user in state["contributors"]],
            [self.orator1["id"], self.orator2["id"]],
        )

    def test_add_contributor_permissions_and_idempotency(self):
        # Non-owner attempting to add contributor
        with self.assertRaises(ValueError) as ctx:
            self.db.add_contributor(self.theater_id, owner_id=self.orator1["id"], target_user_id=self.orator2["id"])
        self.assertIn("owner", str(ctx.exception).lower())

        # Target user does not exist
        with self.assertRaises(ValueError) as ctx:
            self.db.add_contributor(self.theater_id, owner_id=self.owner["id"], target_user_id=99999)
        self.assertIn("exist", str(ctx.exception).lower())

        # Owner adds orator1 as contributor
        state = self.db.add_contributor(self.theater_id, owner_id=self.owner["id"], target_user_id=self.orator1["id"])
        self.assertEqual(len(state["contributors"]), 1)
        self.assertEqual(state["contributors"][0]["username"], "orator_one")
        # Idempotent add (adding orator1 again should not duplicate)
        state2 = self.db.add_contributor(self.theater_id, owner_id=self.owner["id"], target_user_id=self.orator1["id"])
        self.assertEqual(len(state2["contributors"]), 1)

    def test_remove_contributor_and_active_orator_reset(self):
        self.db.add_contributor(self.theater_id, self.owner["id"], self.orator1["id"])

        # Non-owner cannot remove
        with self.assertRaises(ValueError):
            self.db.remove_contributor(self.theater_id, owner_id=self.orator1["id"], target_user_id=self.orator1["id"])

        # Directly set orator1 as active orator in DB
        with self.db._get_connection() as conn:
            conn.cursor().execute(
                "UPDATE theaters SET active_orator_id = ? WHERE theater_id = ?",
                (self.orator1["id"], self.theater_id)
            )
            conn.commit()

        # Remove orator1 -> active orator should automatically reset to owner
        state = self.db.remove_contributor(self.theater_id, owner_id=self.owner["id"], target_user_id=self.orator1["id"])
        self.assertEqual(len(state["contributors"]), 0)
        self.assertEqual(state["active_orator"]["id"], self.owner["id"])

    def test_request_accept_decline_and_take_back_baton(self):
        self.db.add_contributor(self.theater_id, self.owner["id"], self.orator1["id"])

        # Request baton for target not in contributors
        with self.assertRaises(ValueError):
            self.db.request_baton(self.theater_id, owner_id=self.owner["id"], target_user_id=self.orator2["id"])

        # Request baton by non-owner
        with self.assertRaises(ValueError):
            self.db.request_baton(self.theater_id, owner_id=self.orator1["id"], target_user_id=self.orator1["id"])

        # Owner requests baton to orator1
        state = self.db.request_baton(self.theater_id, owner_id=self.owner["id"], target_user_id=self.orator1["id"], timeout_seconds=60)
        self.assertIsNotNone(state["baton_request"])
        self.assertEqual(state["baton_request"]["target_user_id"], self.orator1["id"])

        # Wrong user attempts to accept baton
        with self.assertRaises(ValueError):
            self.db.accept_baton(self.theater_id, target_user_id=self.orator2["id"])

        # orator1 accepts baton
        state_accepted = self.db.accept_baton(self.theater_id, target_user_id=self.orator1["id"])
        self.assertEqual(state_accepted["active_orator"]["id"], self.orator1["id"])
        self.assertIsNone(state_accepted["baton_request"])

        # Owner takes back baton
        state_taken = self.db.take_back_baton(self.theater_id, owner_id=self.owner["id"])
        self.assertEqual(state_taken["active_orator"]["id"], self.owner["id"])

        # Owner requests baton again, then declines
        self.db.request_baton(self.theater_id, owner_id=self.owner["id"], target_user_id=self.orator1["id"])
        state_declined = self.db.decline_baton(self.theater_id, target_user_id=self.orator1["id"])
        self.assertIsNone(state_declined["baton_request"])

    def test_get_baton_state_auto_expires_old_request(self):
        self.db.add_contributor(self.theater_id, self.owner["id"], self.orator1["id"])
        self.db.request_baton(self.theater_id, self.owner["id"], self.orator1["id"], timeout_seconds=1)

        # Set baton request expiration in past
        past_time = (datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(seconds=10)).isoformat()
        with self.db._get_connection() as conn:
            dep = conn.cursor().execute("SELECT baton_request FROM theaters WHERE theater_id = ?", (self.theater_id,)).fetchone()
            import json
            req_dict = json.loads(dep["baton_request"])
            req_dict["expires_at"] = past_time
            conn.cursor().execute(
                "UPDATE theaters SET baton_request = ? WHERE theater_id = ?",
                (json.dumps(req_dict), self.theater_id)
            )
            conn.commit()

        # Querying state should detect expired request and auto-decline it
        state = self.db.get_theater_baton_state(self.theater_id)
        self.assertIsNone(state["baton_request"])


class TestTheaterExportAndReconstruction(BaseTestCase):
    """Test metadata querying, export to database, and reconstructing theater file structures."""

    def setUp(self):
        super().setUp()
        self.temp_dir = tempfile.TemporaryDirectory()
        self.db_file = Path(self.temp_dir.name) / "test_export.db"
        self.db = LocalDatabaseManager(str(self.db_file), pricing_controller=PricingController())
        self.user = self.db.register_user("expuser", "exp@test.com", "Pass12345")

    def tearDown(self):
        self.db.close()
        try:
            self.temp_dir.cleanup()
        except Exception:
            pass
        super().tearDown()

    def test_get_theater_by_join_key(self):
        self.db.record_deployment("join_key_theater", self.user["id"], "My-Custom-Key")
        found = self.db.get_theater_by_join_key("  my-custom-key ")
        self.assertIsNotNone(found)
        self.assertEqual(found["theater_id"], "join_key_theater")

        self.assertIsNone(self.db.get_theater_by_join_key("UNKNOWN-KEY"))

    def test_get_all_exported_theater_ids(self):
        self.db.record_deployment("theater_in_deployments", self.user["id"], "KEY-1")
        self.db.record_deployment("theater_in_exports", self.user["id"], "KEY-2")

        ids = self.db.get_all_exported_theater_ids()
        self.assertIn("theater_in_deployments", ids)
        self.assertIn("theater_in_exports", ids)
class TestCreditGiftExpiry(BaseTestCase):
    """Test edge cases in credit gift expiry logic."""

    def setUp(self):
        super().setUp()
        self.temp_dir = tempfile.TemporaryDirectory()
        self.db_file = Path(self.temp_dir.name) / "test_credit_gifts.db"
        self.db = LocalDatabaseManager(str(self.db_file), pricing_controller=PricingController())
        self.sender = self.db.register_user("gift_sender", "gift-sender@test.com", "Pass12345")
        self.recipient = self.db.register_user("gift_recipient", "gift-recipient@test.com", "Pass12345")
        self.db.add_user_credits(self.sender["id"], 20.0, 1.0)

    def tearDown(self):
        self.db.close()
        self.temp_dir.cleanup()
        super().tearDown()

    def test_credit_gift_expires_after_one_week_without_transferring_credits(self):
        gift = self.db.create_credit_gift(self.sender["id"], 5.0)
        with self.db._get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute(
                "SELECT created_at, expires_at FROM credit_referrals WHERE token = ?", (gift["token"],)
            )
            stored = cursor.fetchone()

        created_at = datetime.datetime.fromisoformat(stored["created_at"])
        expires_at = datetime.datetime.fromisoformat(stored["expires_at"])
        self.assertEqual(expires_at - created_at, datetime.timedelta(days=7))

        # At the exact seven-day boundary, the gift must no longer be redeemable.
        with self.db._get_connection() as conn:
            conn.cursor().execute(
                "UPDATE credit_referrals SET expires_at = ? WHERE token = ?",
                (created_at.isoformat(), gift["token"]),
            )

        with self.assertRaisesRegex(ValueError, "expired"):
            self.db.claim_credit_gift(gift["token"], self.recipient["id"])

        self.assertEqual(self.db.get_user_by_id(self.sender["id"])["credits"], 20.0)
        self.assertEqual(self.db.get_user_by_id(self.recipient["id"])["credits"], 0.0)


class TestAsyncDatabaseMethods(BaseTestCase):
    """Test all async wrapper methods on DatabaseManager."""

    def setUp(self):
        super().setUp()
        self.temp_dir = tempfile.TemporaryDirectory()
        self.db_file = Path(self.temp_dir.name) / "test_async.db"
        self.db = LocalDatabaseManager(str(self.db_file), pricing_controller=PricingController())

    def tearDown(self):
        self.db.close()
        try:
            self.temp_dir.cleanup()
        except Exception:
            pass
        super().tearDown()

    def test_all_async_methods(self):
        async def _run():
            # register_user_async
            user = await self.db.register_user_async("async_hero", "hero@test.com", "Pass12345")
            self.assertEqual(user["username"], "async_hero")

            # create_auth_session_async & validate
            token = await self.db.create_auth_session_async(user["id"])
            self.assertTrue(len(token) > 10)

            # record_deployment_async
            dep_ok = await self.db.record_deployment_async("async_theater", user["id"], "KEY-ASYNC")
            self.assertTrue(dep_ok)

            # record_theater_view_async
            view_ok = await self.db.record_theater_view_async("async_theater", user["id"], "127.0.0.1")
            self.assertTrue(view_ok)

            # add_user_credits_async
            credit_res = await self.db.add_user_credits_async(user["id"], 50.0, 5.0)
            self.assertEqual(credit_res["credits_added"], 50.0)

            # record_user_usage_async
            usage_res = await self.db.record_user_usage_async(user["id"], voice_minutes=5.0, images_created=2)
            self.assertEqual(usage_res["total_voice_minutes"], 5.0)
            self.assertEqual(usage_res["total_images_created"], 2)

# async theater internals now in theater_repository

            # invalidate_session_token_async
            inval_ok = await self.db.invalidate_session_token_async(token)
            self.assertTrue(inval_ok)

            # password reset async
            reset_token, _ = self.db.create_password_reset_token("hero@test.com")
            reset_ok = await self.db.reset_password_with_token_async(reset_token, "NewPass12345")
            self.assertTrue(reset_ok)

            # Baton async methods
            baton_user = await self.db.register_user_async("baton_hero", "baton@test.com", "Pass12345")
            await self.db.add_contributor_async("async_theater", user["id"], baton_user["id"])
            baton_state = await self.db.get_theater_baton_state_async("async_theater")
            self.assertEqual(len(baton_state["contributors"]), 1)

            await self.db.request_baton_async("async_theater", user["id"], baton_user["id"])
            await self.db.accept_baton_async("async_theater", baton_user["id"])
            await self.db.take_back_baton_async("async_theater", user["id"])
            await self.db.request_baton_async("async_theater", user["id"], baton_user["id"])
            await self.db.decline_baton_async("async_theater", baton_user["id"])
            await self.db.remove_contributor_async("async_theater", user["id"], baton_user["id"])
            del_ok = await self.db.delete_user_async(user["id"])
            self.assertTrue(del_ok)

        asyncio.run(_run())


class TestPostgresSchemaAndTables(BaseTestCase):
    """Test table setup and structure from storage/schema/postgres.sql."""

    def setUp(self):
        super().setUp()
        self.temp_dir = tempfile.TemporaryDirectory()
        self.db_file = Path(self.temp_dir.name) / "test_postgres_schema.db"
        self.db = LocalDatabaseManager(str(self.db_file), pricing_controller=PricingController())

    def tearDown(self):
        self.db.close()
        try:
            self.temp_dir.cleanup()
        except Exception:
            pass
        super().tearDown()

    def test_schema_tables_exist(self):
        with self.db._get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute("SELECT COUNT(*) AS count FROM music_catalog_stats WHERE id = TRUE")
            row = cursor.fetchone()
            self.assertIsNotNone(row)
            self.assertEqual(row["count"], 1)

            cursor.execute("SELECT COUNT(*) AS count FROM sound_effects_catalog_stats WHERE id = TRUE")
            sfx_row = cursor.fetchone()
            self.assertIsNotNone(sfx_row)
            self.assertEqual(sfx_row["count"], 1)

    def test_sound_effects_catalog_storage_and_bm25_query(self) -> None:
        # Local non-live database ignores catalog writes/reads.
        self.db.add_sound_effects_catalog_clip(
            "ignored_clip",
            "ignored.wav",
            "thunder storm",
            "fal-sfx",
            "v1",
            {"thunder": 1, "storm": 1},
        )
        self.assertEqual(
            self.db.find_sound_effects_catalog_candidates({"thunder": 1}),
            [],
        )
        with self.db._get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute("SELECT COUNT(*) AS count FROM sound_effects_catalog_clips")
            self.assertEqual(cursor.fetchone()["count"], 0)

        # With live mode enabled, clip insertion populates all four catalog tables.
        self.db.is_live = True
        self.db.add_sound_effects_catalog_clip(
            "clip_thunder_storm",
            "thunder_storm.wav",
            "loud thunder crack in heavy storm",
            "fal-sfx",
            "v1",
            {"loud": 1, "thunder": 1, "crack": 1, "in": 1, "heavy": 1, "storm": 1},
        )
        self.db.add_sound_effects_catalog_clip(
            "clip_distant_thunder",
            "distant_thunder.wav",
            "distant thunder rolling over hills",
            "fal-sfx",
            "v1",
            {"distant": 1, "thunder": 1, "rolling": 1, "over": 1, "hills": 1},
        )
        # Empty term frequencies are skipped.
        self.db.add_sound_effects_catalog_clip(
            "clip_empty",
            "empty.wav",
            "!!!",
            "fal-sfx",
            "v1",
            {},
        )

        with self.db._get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute("SELECT COUNT(*) AS count FROM sound_effects_catalog_clips")
            self.assertEqual(cursor.fetchone()["count"], 2)

            cursor.execute(
                "SELECT document_frequency FROM sound_effects_catalog_term_stats WHERE term = ?",
                ("thunder",),
            )
            self.assertEqual(cursor.fetchone()["document_frequency"], 2)

            cursor.execute(
                "SELECT document_count, total_token_count FROM sound_effects_catalog_stats WHERE id = TRUE"
            )
            stats_row = cursor.fetchone()
            self.assertEqual(stats_row["document_count"], 2)
            self.assertEqual(stats_row["total_token_count"], 11)

        # Empty query returns [] without querying PostgreSQL.
        self.assertEqual(self.db.find_sound_effects_catalog_candidates({}), [])

        # Verify BM25 SQL targets the sound_effects_catalog_* tables and passes bound params.
        mock_cursor = MagicMock()
        mock_cursor.fetchall.return_value = [
            {
                "id": "clip_thunder_storm",
                "filename": "thunder_storm.wav",
                "prompt": "loud thunder crack in heavy storm",
                "bm25_score": 2.4,
            }
        ]
        mock_conn = MagicMock()
        mock_conn.__enter__.return_value = mock_conn
        mock_conn.cursor.return_value = mock_cursor

        with patch.object(self.db, "_get_connection", return_value=mock_conn):
            candidates = self.db.find_sound_effects_catalog_candidates(
                {"thunder": 1, "storm": 2},
                limit=3,
            )

        self.assertEqual(len(candidates), 1)
        self.assertEqual(candidates[0]["id"], "clip_thunder_storm")
        executed_sql, executed_params = mock_cursor.execute.call_args[0]
        self.assertIn("sound_effects_catalog_stats", executed_sql)
        self.assertIn("sound_effects_catalog_terms", executed_sql)
        self.assertIn("sound_effects_catalog_term_stats", executed_sql)
        self.assertIn("sound_effects_catalog_clips", executed_sql)
        self.assertEqual(executed_params, ("thunder", 1, "storm", 2, 3))

    def test_localtest_seeded_on_init(self) -> None:
        user = self.db.authenticate_user("localtest", "narratron")
        self.assertIsNotNone(user)
        if user is not None:
            self.assertEqual(user["credits"], 2000.0)

    def test_user_stamps_crud_and_limit(self) -> None:
        user = self.db.register_user("stamptester", "stamptester@example.com", "pass123")
        user_id = int(user["id"])

        self.assertEqual(self.db.count_user_stamps(user_id), 0)
        self.assertEqual(self.db.get_user_stamps(user_id), [])

        # Create 10 stamps
        stamp_ids = []
        for i in range(10):
            stamp = self.db.create_user_stamp(
                user_id=user_id,
                name=f"Stamp {i}",
                filename=f"stamp_{i}.png",
                content_type="image/png",
            )
            self.assertEqual(stamp["name"], f"Stamp {i}")
            self.assertEqual(stamp["filename"], f"stamp_{i}.png")
            stamp_ids.append(int(stamp["id"]))

        self.assertEqual(self.db.count_user_stamps(user_id), 10)
        stamps = self.db.get_user_stamps(user_id)
        self.assertEqual(len(stamps), 10)

        # 11th stamp must fail
        with self.assertRaises(ValueError):
            self.db.create_user_stamp(
                user_id=user_id,
                name="Overflow Stamp",
                filename="overflow.png",
                content_type="image/png",
            )

        # Profile includes stamps
        profile = self.db.get_user_profile("stamptester", user_id)
        self.assertIsNotNone(profile)
        if profile is not None:
            self.assertEqual(len(profile["stamps"]), 10)

        # Delete one stamp
        deleted = self.db.delete_user_stamp(stamp_ids[0], user_id)
        self.assertTrue(deleted)
        self.assertEqual(self.db.count_user_stamps(user_id), 9)

        # Now creating a 10th stamp succeeds
        new_stamp = self.db.create_user_stamp(
            user_id=user_id,
            name="New 10th Stamp",
            filename="new_10.png",
            content_type="image/png",
        )
        self.assertIsNotNone(new_stamp)
        self.assertEqual(self.db.count_user_stamps(user_id), 10)

    def test_user_stamps_async_methods(self) -> None:
        user = self.db.register_user("asyncstamper", "asyncstamper@example.com", "pass123")
        user_id = int(user["id"])

        async def _run() -> None:
            stamp = await self.db.create_user_stamp_async(
                user_id=user_id,
                name="Async Stamp",
                filename="async.png",
                content_type="image/png",
            )
            self.assertEqual(stamp["name"], "Async Stamp")
            stamps = await self.db.get_user_stamps_async(user_id)
            self.assertEqual(len(stamps), 1)

            deleted = await self.db.delete_user_stamp_async(int(stamp["id"]), user_id)
            self.assertTrue(deleted)

        asyncio.run(_run())

    def test_generation_slots_acquire_release_and_cap(self) -> None:
        user1 = self.db.register_user("slotuser1", "slot1@example.com", "pass123")
        user2 = self.db.register_user("slotuser2", "slot2@example.com", "pass123")
        uid1 = int(user1["id"])
        uid2 = int(user2["id"])

        slot1 = self.db.acquire_generation_slot(uid1, "stamp", "theater1", max_concurrent=3)
        self.assertIsNotNone(slot1)
        slot2 = self.db.acquire_generation_slot(uid1, "editor", "theater1", max_concurrent=3)
        self.assertIsNotNone(slot2)
        slot3 = self.db.acquire_generation_slot(uid1, "stamp", "theater2", max_concurrent=3)
        self.assertIsNotNone(slot3)
        self.assertEqual(self.db.count_active_generation_slots(uid1), 3)

        # 4th slot for user1 is rejected
        slot4 = self.db.acquire_generation_slot(uid1, "stamp", "theater1", max_concurrent=3)
        self.assertIsNone(slot4)
        self.assertEqual(self.db.count_active_generation_slots(uid1), 3)

        # user2 has independent slots
        user2_slot = self.db.acquire_generation_slot(uid2, "stamp", "theater1", max_concurrent=3)
        self.assertIsNotNone(user2_slot)
        self.assertEqual(self.db.count_active_generation_slots(uid2), 1)

        # Release one slot for user1 allows new slot
        assert slot2 is not None
        self.db.release_generation_slot(slot2)
        self.assertEqual(self.db.count_active_generation_slots(uid1), 2)
        slot5 = self.db.acquire_generation_slot(uid1, "editor", "theater2", max_concurrent=3)
        self.assertIsNotNone(slot5)
        self.assertEqual(self.db.count_active_generation_slots(uid1), 3)

    def test_generation_slots_expired_cleanup(self) -> None:
        user = self.db.register_user("slotexpire", "slotexpire@example.com", "pass123")
        uid = int(user["id"])

        # Acquire with a 0.2s timeout
        slot1 = self.db.acquire_generation_slot(uid, "stamp", "theater1", max_concurrent=1, timeout_seconds=0.2)
        self.assertIsNotNone(slot1)
        # Immediate attempt is blocked
        slot2 = self.db.acquire_generation_slot(uid, "stamp", "theater1", max_concurrent=1, timeout_seconds=60.0)
        self.assertIsNone(slot2)

        # Sleep to let slot1 expire
        time.sleep(0.3)

        # Expired slot is cleaned up on next acquire attempt
        slot3 = self.db.acquire_generation_slot(uid, "stamp", "theater1", max_concurrent=1, timeout_seconds=60.0)
        self.assertIsNotNone(slot3)

    def test_generation_slots_validation(self) -> None:
        with self.assertRaises(ValueError):
            self.db.acquire_generation_slot(-1, "stamp", "theater1")
        with self.assertRaises(ValueError):
            self.db.acquire_generation_slot(1, "", "theater1")
        with self.assertRaises(ValueError):
            self.db.acquire_generation_slot(1, "stamp", "")
        with self.assertRaises(ValueError):
            self.db.acquire_generation_slot(1, "stamp", "theater1", max_concurrent=0)
        with self.assertRaises(ValueError):
            self.db.acquire_generation_slot(1, "stamp", "theater1", timeout_seconds=0)
        with self.assertRaises(ValueError):
            self.db.release_generation_slot("")
        with self.assertRaises(ValueError):
            self.db.count_active_generation_slots(-1)

    def test_generation_slots_async_methods(self) -> None:
        user = self.db.register_user("slotasync", "slotasync@example.com", "pass123")
        uid = int(user["id"])

        async def _run() -> None:
            slot = await self.db.acquire_generation_slot_async(uid, "stamp", "theater1")
            self.assertIsNotNone(slot)
            assert slot is not None
            await self.db.release_generation_slot_async(slot)
            count = self.db.count_active_generation_slots(uid)
            self.assertEqual(count, 0)

        asyncio.run(_run())

    def test_get_user_theater_ids(self) -> None:
        user = self.db.register_user("theaterowner", "theaterowner@example.com", "pass123")
        uid = int(user["id"])
        self.assertEqual(self.db.get_user_theater_ids(uid), [])

        self.db.record_deployment("theater_alpha", uid, "KEY-1", cost=0.0, name="Alpha")
        self.db.record_deployment("theater_beta", uid, "KEY-2", cost=0.0, name="Beta")
        self.assertEqual(sorted(self.db.get_user_theater_ids(uid)), ["theater_alpha", "theater_beta"])

    def test_theater_ownership_tombstone_survives_deployment_and_account_deletion(self) -> None:
        owner = self.db.register_user("tombstone_owner", "owner@example.com", "Password123")
        attacker = self.db.register_user("tombstone_attacker", "attacker@example.com", "Password123")
        owner_id = int(owner["id"])
        attacker_id = int(attacker["id"])
        self.db.add_user_credits(attacker_id, 50.0, 5.0)

        self.db.record_deployment("theater_del_one", owner_id, "KEY-ONE", cost=0.0, name="One")
        self.db.record_deployment("theater_del_two", owner_id, "KEY-TWO", cost=0.0, name="Two")

        active_record = self.db.get_theater_ownership("theater_del_one")
        self.assertIsNotNone(active_record)
        assert active_record is not None
        self.assertEqual(active_record["owner_user_id"], owner_id)
        self.assertEqual(active_record["status"], "active")
        self.assertIsNone(active_record["deleted_at"])

        # Deleting a single deployment creates a persistent tombstone.
        self.assertTrue(self.db.delete_deployment("theater_del_one"))
        self.assertIsNone(self.db.get_deployment("theater_del_one"))
        deleted_record = self.db.get_theater_ownership("theater_del_one")
        self.assertIsNotNone(deleted_record)
        assert deleted_record is not None
        self.assertEqual(deleted_record["owner_user_id"], owner_id)
        self.assertEqual(deleted_record["status"], "deleted")
        self.assertEqual(deleted_record["deletion_reason"], "theater_deleted")
        self.assertIsNotNone(deleted_record["deleted_at"])

        # Another account cannot reclaim the deleted theater ID via record_deployment or update_theater_name.
        with self.assertRaises(ValueError):
            self.db.record_deployment("theater_del_one", attacker_id, "KEY-HIJACK", cost=5.0, name="Hijacked")
        self.assertIsNone(self.db.get_deployment("theater_del_one"))
        attacker_after = self.db.get_user_by_id(attacker_id)
        self.assertIsNotNone(attacker_after)
        assert attacker_after is not None
        self.assertEqual(attacker_after["credits"], 50.0)
        self.assertFalse(self.db.update_theater_name("theater_del_one", "Hijacked", user_id=attacker_id))
        self.assertIsNone(self.db.get_deployment("theater_del_one"))

        # Cleanup query includes both active and previously owned tombstoned theater IDs.
        self.assertEqual(
            self.db.get_owned_theater_ids_for_cleanup(owner_id),
            ["theater_del_one", "theater_del_two"],
        )

        # Deleting the user account tombstones remaining theaters independently of the deleted user row.
        self.assertTrue(self.db.delete_user(owner_id))
        self.assertIsNone(self.db.get_user_by_id(owner_id))
        self.assertIsNone(self.db.get_deployment("theater_del_two"))
        account_tombstone = self.db.get_theater_ownership("theater_del_two")
        self.assertIsNotNone(account_tombstone)
        assert account_tombstone is not None
        self.assertEqual(account_tombstone["owner_user_id"], owner_id)
        self.assertEqual(account_tombstone["status"], "deleted")
        self.assertEqual(account_tombstone["deletion_reason"], "account_deleted")

        with self.assertRaises(ValueError):
            self.db.record_deployment("theater_del_two", attacker_id, "KEY-HIJACK-2", cost=0.0, name="Hijacked 2")
        self.assertIsNone(self.db.get_deployment("theater_del_two"))


if __name__ == "__main__":
    unittest.main()
