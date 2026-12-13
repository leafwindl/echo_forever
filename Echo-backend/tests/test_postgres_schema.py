import re
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from db.postgres_schema import (
    A1_CLAIM_TABLES,
    A1_MIGRATION_IN_PROGRESS,
    A1_MIGRATION_VERSION,
    build_postgres_schema_sql,
    build_postgres_schema_text,
)

A1_FENCING_COLUMNS = (
    "lease_generation BIGINT NOT NULL DEFAULT 0",
    "recovery_count INTEGER NOT NULL DEFAULT 0",
    "max_recoveries INTEGER NOT NULL DEFAULT 5",
    "legacy_status VARCHAR(24)",
    "legacy_claim_count INTEGER NOT NULL DEFAULT 0",
    "counter_migration_version SMALLINT NOT NULL DEFAULT 0",
    "attempt_count_known BOOLEAN NOT NULL DEFAULT FALSE",
)


def _table_block(schema_text: str, table: str) -> str:
    match = re.search(
        rf"CREATE TABLE IF NOT EXISTS {table} \((.*?)\n        \)",
        schema_text,
        re.S,
    )
    if match is None:
        raise AssertionError(f"missing CREATE TABLE for {table}")
    return match.group(1)


class PostgresSchemaTests(unittest.TestCase):
    def test_schema_contains_pgvector_memory_embedding(self):
        schema_text = build_postgres_schema_text(vector_dimension=1024)

        self.assertIn("CREATE EXTENSION IF NOT EXISTS vector", schema_text)
        self.assertIn("embedding vector(1024) NOT NULL", schema_text)
        self.assertIn("CREATE TABLE IF NOT EXISTS memory_embeddings", schema_text)
        self.assertIn("CREATE TABLE IF NOT EXISTS sticker_embeddings", schema_text)
        self.assertIn("semantic_text TEXT NOT NULL", schema_text)

    def test_schema_contains_chat_lifecycle_and_voice_files(self):
        schema_text = build_postgres_schema_text(vector_dimension=1024)

        self.assertIn("status TEXT NOT NULL DEFAULT 'active'", schema_text)
        self.assertIn("summarized_at TIMESTAMPTZ", schema_text)
        self.assertIn("delete_after TIMESTAMPTZ", schema_text)
        self.assertIn("CREATE TABLE IF NOT EXISTS voice_files", schema_text)

    def test_schema_contains_device_identity_and_speaker_tables(self):
        schema_text = build_postgres_schema_text()
        self.assertIn("CREATE TABLE IF NOT EXISTS devices", schema_text)
        self.assertIn("CREATE TABLE IF NOT EXISTS device_credentials", schema_text)
        self.assertIn("CREATE TABLE IF NOT EXISTS device_pairings", schema_text)
        self.assertIn("CREATE TABLE IF NOT EXISTS device_provisioning_sessions", schema_text)
        self.assertIn("token_hash TEXT NOT NULL UNIQUE", schema_text)
        self.assertIn("CREATE TABLE IF NOT EXISTS speaker_profiles", schema_text)
        self.assertIn("CREATE TABLE IF NOT EXISTS device_voice_turns", schema_text)
        self.assertIn("conversation_channel TEXT", schema_text)
        self.assertIn("producer TEXT NOT NULL", schema_text)
        self.assertIn("visibility TEXT NOT NULL DEFAULT 'main_chat'", schema_text)
        self.assertIn("storage_provider TEXT NOT NULL", schema_text)

    def test_schema_contains_user_persona_settings(self):
        schema_text = build_postgres_schema_text(vector_dimension=1024)

        self.assertIn("CREATE TABLE IF NOT EXISTS user_personas", schema_text)
        self.assertIn("user_id TEXT PRIMARY KEY", schema_text)
        self.assertIn("avoid_topics JSONB NOT NULL", schema_text)
        self.assertIn("relationship_pace VARCHAR(32) NOT NULL DEFAULT 'natural'", schema_text)
        self.assertIn("affection_style VARCHAR(32) NOT NULL DEFAULT 'contextual'", schema_text)
        self.assertIn("is_customized BOOLEAN NOT NULL DEFAULT TRUE", schema_text)
        self.assertIn("onboarding_completed BOOLEAN NOT NULL DEFAULT TRUE", schema_text)
        self.assertIn("schema_version INTEGER NOT NULL DEFAULT 3", schema_text)

    def test_schema_contains_relationship_state_and_event_log(self):
        schema_text = build_postgres_schema_text(vector_dimension=1024)

        self.assertIn("CREATE TABLE IF NOT EXISTS relationship_states", schema_text)
        self.assertIn("affection_permission VARCHAR(32)", schema_text)
        self.assertIn("CREATE TABLE IF NOT EXISTS relationship_events", schema_text)
        self.assertIn("idx_relationship_events_user_type", schema_text)

    def test_phone_auth_upgrade_alters_legacy_users_before_creating_index(self):
        statements = [
            statement.strip() for statement in build_postgres_schema_sql(vector_dimension=1024)
        ]

        drop_openid = statements.index("ALTER TABLE users DROP COLUMN IF EXISTS openid")
        add_phone = statements.index("ALTER TABLE users ADD COLUMN IF NOT EXISTS phone TEXT")
        add_phone_verified_at = statements.index(
            "ALTER TABLE users ADD COLUMN IF NOT EXISTS phone_verified_at TIMESTAMPTZ"
        )
        create_phone_index = statements.index(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_users_phone ON users(phone) WHERE phone IS NOT NULL"
        )

        self.assertLess(drop_openid, add_phone)
        self.assertLess(add_phone, create_phone_index)
        self.assertLess(add_phone_verified_at, create_phone_index)

    def test_schema_contains_direct_app_releases(self):
        schema_text = build_postgres_schema_text(vector_dimension=1024)

        self.assertIn("CREATE TABLE IF NOT EXISTS app_releases", schema_text)
        self.assertIn("UNIQUE(platform, channel, version_code)", schema_text)
        self.assertIn("idx_app_releases_latest", schema_text)

    def test_schema_contains_firmware_releases(self):
        schema_text = build_postgres_schema_text(vector_dimension=1024)

        self.assertIn("CREATE TABLE IF NOT EXISTS firmware_releases", schema_text)
        self.assertIn("UNIQUE(board_type, board_variant, version)", schema_text)
        self.assertIn("idx_firmware_releases_latest", schema_text)

    def test_a1_claim_tables_have_fencing_columns(self):
        schema_text = build_postgres_schema_text(vector_dimension=1024)

        for table in A1_CLAIM_TABLES:
            block = _table_block(schema_text, table)
            for column in A1_FENCING_COLUMNS:
                self.assertIn(column, block, f"{table} missing {column}")

    def test_a1_alembic_style_incremental_alters_exist(self):
        statements = build_postgres_schema_sql(vector_dimension=1024)

        for table in A1_CLAIM_TABLES:
            for column in A1_FENCING_COLUMNS:
                expected = f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS {column.split(' ')[0]}"
                self.assertTrue(
                    any(statement.startswith(expected) for statement in statements),
                    f"missing incremental alter: {expected}",
                )

    def test_outbound_deliveries_allows_unknown_status(self):
        block = _table_block(
            build_postgres_schema_text(vector_dimension=1024),
            "outbound_deliveries",
        )

        self.assertIn("'delivered', 'unknown', 'retry'", block)

    def test_schema_contains_a1_migration_registry(self):
        schema_text = build_postgres_schema_text(vector_dimension=1024)

        self.assertIn("CREATE TABLE IF NOT EXISTS schema_migrations", schema_text)
        self.assertIn("version TEXT PRIMARY KEY", schema_text)
        self.assertEqual(A1_MIGRATION_VERSION, "a1_fencing_counters_v1")
        self.assertEqual(A1_MIGRATION_IN_PROGRESS, "a1_fencing_counters_v1_in_progress")


if __name__ == "__main__":
    unittest.main()
