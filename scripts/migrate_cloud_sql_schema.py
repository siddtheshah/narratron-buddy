"""Apply idempotent Narratron PostgreSQL schema migrations to Cloud SQL.

Apply this to an already-bootstrapped application database using the configured
Cloud SQL IAM connection as the owning role.
"""

import argparse
import sys
from pathlib import Path

from pg8000.dbapi import Connection


PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from pricing.pricing_controller import PricingController
from storage.database import CloudPostgresDatabaseManager


MIGRATIONS = (
    """CREATE TABLE IF NOT EXISTS adventure_votes (
        adventure_id TEXT NOT NULL,
        user_id BIGINT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
        vote SMALLINT NOT NULL CHECK (vote IN (-1, 1)),
        PRIMARY KEY (adventure_id, user_id)
    )""",
    """CREATE TABLE IF NOT EXISTS app_store_account_tokens (
        user_id BIGINT PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
        token TEXT NOT NULL UNIQUE
    )""",
    """CREATE TABLE IF NOT EXISTS app_store_credit_transactions (
        environment TEXT NOT NULL CHECK (environment IN ('Production', 'Sandbox')),
        transaction_id TEXT NOT NULL,
        user_id BIGINT REFERENCES users(id) ON DELETE SET NULL,
        product_id TEXT NOT NULL,
        credits DOUBLE PRECISION NOT NULL CHECK (credits > 0),
        credits_applied DOUBLE PRECISION NOT NULL,
        purchased_at BIGINT,
        price_milliunits BIGINT,
        currency TEXT,
        refund_event_at BIGINT,
        PRIMARY KEY (environment, transaction_id)
    )""",
    "CREATE INDEX IF NOT EXISTS app_store_credit_transactions_user_idx ON app_store_credit_transactions(user_id)",
    "ALTER TABLE theaters ADD COLUMN IF NOT EXISTS storage_bytes BIGINT CHECK (storage_bytes >= 0)",
    "ALTER TABLE theaters ADD COLUMN IF NOT EXISTS storage_revision BIGINT NOT NULL DEFAULT 0",
    """CREATE TABLE IF NOT EXISTS friendships (
        user_low BIGINT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
        user_high BIGINT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
        requester_id BIGINT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
        status TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'accepted')),
        PRIMARY KEY (user_low, user_high),
        CHECK (user_low < user_high),
        CHECK (requester_id = user_low OR requester_id = user_high)
    )""",
    "CREATE INDEX IF NOT EXISTS friendships_high_idx ON friendships(user_high)",
    "ALTER TABLE users ADD COLUMN IF NOT EXISTS total_live_agent_tool_calls INTEGER NOT NULL DEFAULT 0",
    "ALTER TABLE usage_events ADD COLUMN IF NOT EXISTS live_agent_tool_calls INTEGER NOT NULL DEFAULT 0",
    "ALTER TABLE users ADD COLUMN IF NOT EXISTS age_attested_at TEXT",
    "ALTER TABLE users ADD COLUMN IF NOT EXISTS age_attestation_version TEXT",
    "ALTER TABLE users ADD COLUMN IF NOT EXISTS total_character_voiced_turns INTEGER NOT NULL DEFAULT 0",
    "ALTER TABLE usage_events ADD COLUMN IF NOT EXISTS character_voiced_turns INTEGER NOT NULL DEFAULT 0",
    "ALTER TABLE users ADD COLUMN IF NOT EXISTS total_interactive_canvas_used INTEGER NOT NULL DEFAULT 0",
    "ALTER TABLE usage_events ADD COLUMN IF NOT EXISTS interactive_canvas_used INTEGER NOT NULL DEFAULT 0",
    "ALTER TABLE users ADD COLUMN IF NOT EXISTS total_layered_animations_created INTEGER NOT NULL DEFAULT 0",
    "ALTER TABLE usage_events ADD COLUMN IF NOT EXISTS layered_animations_created INTEGER NOT NULL DEFAULT 0",
    "ALTER TABLE users ADD COLUMN IF NOT EXISTS total_sound_effects_used INTEGER NOT NULL DEFAULT 0",
    "ALTER TABLE usage_events ADD COLUMN IF NOT EXISTS sound_effects_used INTEGER NOT NULL DEFAULT 0",
    """CREATE TABLE IF NOT EXISTS storage_billing_watermark (
        id INTEGER PRIMARY KEY CHECK (id = 1),
        watermark TEXT NOT NULL,
        updated_at TEXT NOT NULL
    )""",
    "ALTER TABLE users ADD COLUMN IF NOT EXISTS display_name TEXT NOT NULL DEFAULT ''",
    """CREATE TABLE IF NOT EXISTS sound_effects_catalog_clips (
        id TEXT PRIMARY KEY,
        artifact_filename TEXT NOT NULL UNIQUE,
        prompt TEXT NOT NULL,
        provider TEXT NOT NULL,
        model TEXT NOT NULL,
        token_count INTEGER NOT NULL,
        created_at TEXT NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS sound_effects_catalog_terms (
        clip_id TEXT NOT NULL REFERENCES sound_effects_catalog_clips(id) ON DELETE CASCADE,
        term TEXT NOT NULL,
        term_frequency INTEGER NOT NULL,
        PRIMARY KEY (clip_id, term)
    )""",
    "CREATE INDEX IF NOT EXISTS sound_effects_catalog_terms_term_clip_idx ON sound_effects_catalog_terms(term, clip_id)",
    """CREATE TABLE IF NOT EXISTS sound_effects_catalog_term_stats (
        term TEXT PRIMARY KEY,
        document_frequency INTEGER NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS sound_effects_catalog_stats (
        id BOOLEAN PRIMARY KEY DEFAULT TRUE CHECK (id),
        document_count INTEGER NOT NULL DEFAULT 0,
        total_token_count BIGINT NOT NULL DEFAULT 0
    )""",
    "INSERT INTO sound_effects_catalog_stats (id) VALUES (TRUE) ON CONFLICT (id) DO NOTHING",
)

SHARED_EMAIL_MIGRATIONS = (
    "CREATE INDEX IF NOT EXISTS users_email_lower_idx ON users (LOWER(email))",
    "DROP INDEX IF EXISTS users_email_lower_unique",
)


def apply_schema_migrations(connection: Connection, *, allow_shared_emails: bool = False) -> None:
    cursor = connection.cursor()
    for statement in MIGRATIONS:
        cursor.execute(statement)
    if allow_shared_emails:
        for statement in SHARED_EMAIL_MIGRATIONS:
            cursor.execute(statement)
    connection.commit()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--allow-shared-emails",
        action="store_true",
        help="Enable shared email addresses after every app instance supports them.",
    )
    args = parser.parse_args()
    database = CloudPostgresDatabaseManager(pricing_controller=PricingController.from_env())
    connection = database._open_live_connection()
    try:
        apply_schema_migrations(connection, allow_shared_emails=args.allow_shared_emails)
        print("Cloud SQL schema migrations applied successfully.")
    finally:
        connection.close()
        database.close()
