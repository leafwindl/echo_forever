# ruff: noqa: ARG002
"""A1-1 启动门禁集成测试：真实 PostgreSQL（隔离库）。

运行方式（不连接生产库）：

    $env:ECHO_A1_TEST_DATABASE_URL = "postgresql://echo:***@127.0.0.1:55433/echo_a1_test"
    python -m pytest Echo-backend/tests/test_a1_schema_startup.py -q

测试只允许在库名以 ``echo_a1_test`` / ``a1_test`` 开头的隔离实例内运行，
并在实例中创建/删除临时数据库，不会触碰既有业务库。
"""

from __future__ import annotations

import os
import unittest
import uuid

import psycopg
from db.postgres_schema import (
    A1_MIGRATION_IN_PROGRESS,
    A1_MIGRATION_VERSION,
    MigrationInProgressError,
    MigrationRequiredError,
    SchemaStructureMismatchError,
    build_postgres_schema_sql,
    init_db,
)

TEST_URL_ENV = "ECHO_A1_TEST_DATABASE_URL"
ALLOWED_DBNAME_PREFIXES = ("echo_a1_test", "a1_test")
A1_COLUMNS = (
    "lease_generation",
    "recovery_count",
    "max_recoveries",
    "legacy_status",
    "legacy_claim_count",
    "counter_migration_version",
    "attempt_count_known",
)


def _with_dbname(url: str, dbname: str) -> str:
    params = psycopg.conninfo.conninfo_to_dict(url)
    params["dbname"] = dbname
    return psycopg.conninfo.make_conninfo(**params)


def _dbname_of(url: str) -> str:
    return str(psycopg.conninfo.conninfo_to_dict(url).get("dbname") or "")


class _DatabaseTestCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.admin_url = os.environ.get(TEST_URL_ENV, "").strip()
        if not cls.admin_url:
            raise unittest.SkipTest(f"{TEST_URL_ENV} not set; integration test skipped")
        if not _dbname_of(cls.admin_url).startswith(ALLOWED_DBNAME_PREFIXES):
            raise unittest.SkipTest(
                f"{TEST_URL_ENV} dbname must start with {ALLOWED_DBNAME_PREFIXES}; "
                "refusing to run against a non-isolated database"
            )

    def setUp(self):
        self.dbname = f"a1_test_{uuid.uuid4().hex[:12]}"
        self.url = _with_dbname(self.admin_url, self.dbname)
        with psycopg.connect(self.admin_url, autocommit=True) as conn:
            conn.execute(f'CREATE DATABASE "{self.dbname}"')

    def tearDown(self):
        with psycopg.connect(self.admin_url, autocommit=True) as conn:
            conn.execute(f'DROP DATABASE IF EXISTS "{self.dbname}" WITH (FORCE)')

    def _execute(self, *statements: str) -> None:
        with psycopg.connect(self.url, autocommit=True) as conn:
            for statement in statements:
                conn.execute(statement)

    def _fetch(self, sql: str, params: tuple = ()) -> list[tuple]:
        with psycopg.connect(self.url) as conn, conn.cursor() as cursor:
            cursor.execute(sql, params)
            return cursor.fetchall()

    def _columns(self, table: str) -> set[str]:
        rows = self._fetch(
            "SELECT column_name FROM information_schema.columns "
            "WHERE table_schema = 'public' AND table_name = %s",
            (table,),
        )
        return {str(row[0]) for row in rows}

    def _versions(self) -> set[str]:
        rows = self._fetch("SELECT version FROM schema_migrations")
        return {str(row[0]) for row in rows}


class FreshDatabaseStartupTests(_DatabaseTestCase):
    def test_fresh_database_initializes_and_writes_completion_marker(self):
        init_db(self.url)

        self.assertIn(A1_MIGRATION_VERSION, self._versions())
        for table in ("chat_turn_jobs", "proactive_chat_jobs", "outbound_deliveries"):
            self.assertTrue(set(A1_COLUMNS).issubset(self._columns(table)))

        # CHECK 已允许 unknown；A1 迁移后才能把 sending 收敛到 unknown。
        with psycopg.connect(self.url) as conn:
            conn.execute(
                """
                INSERT INTO outbound_deliveries (
                    delivery_id, turn_id, user_id, channel, reply_group_id, status
                ) VALUES ('d_unknown', 't_unknown', 'u_unknown', 'wechat', 'rg_unknown', 'unknown')
                """
            )

    def test_second_startup_is_idempotent(self):
        init_db(self.url)
        init_db(self.url)

        self.assertEqual(self._versions(), {A1_MIGRATION_VERSION})


class LegacyDatabaseStartupTests(_DatabaseTestCase):
    def _create_claim_tables_only(self) -> None:
        self._execute(
            "CREATE TABLE chat_turn_jobs (id BIGSERIAL PRIMARY KEY)",
            "CREATE TABLE proactive_chat_jobs (id BIGSERIAL PRIMARY KEY)",
            "CREATE TABLE outbound_deliveries (id BIGSERIAL PRIMARY KEY)",
        )

    def test_legacy_database_is_rejected_before_any_ddl(self):
        self._create_claim_tables_only()

        with self.assertRaises(MigrationRequiredError):
            init_db(self.url)

        # 拒绝发生在 DDL 之前：新列没有被自动补上，标记表也没有被创建。
        self.assertNotIn("lease_generation", self._columns("chat_turn_jobs"))
        self.assertEqual(
            self._fetch("SELECT to_regclass('schema_migrations') AS relation")[0][0],
            None,
        )

    def test_business_tables_without_claim_tables_are_rejected(self):
        """历史 Schema 可能已有 users 业务数据但尚未引入 claim 表。"""
        self._execute(
            "CREATE TABLE users (id BIGSERIAL PRIMARY KEY)",
            "INSERT INTO users DEFAULT VALUES",
        )

        with self.assertRaises(MigrationRequiredError):
            init_db(self.url)

        self.assertEqual(
            self._fetch("SELECT to_regclass('schema_migrations') AS relation")[0][0],
            None,
        )

    def test_registry_without_completion_marker_is_rejected(self):
        self._execute(
            "CREATE TABLE chat_turn_jobs (id BIGSERIAL PRIMARY KEY)",
            "CREATE TABLE proactive_chat_jobs (id BIGSERIAL PRIMARY KEY)",
            "CREATE TABLE outbound_deliveries (id BIGSERIAL PRIMARY KEY)",
            "CREATE TABLE schema_migrations ("
            "version TEXT PRIMARY KEY, applied_at TIMESTAMPTZ NOT NULL DEFAULT NOW())",
        )

        with self.assertRaises(MigrationRequiredError):
            init_db(self.url)

    def test_in_progress_marker_blocks_startup(self):
        self._execute(
            "CREATE TABLE chat_turn_jobs (id BIGSERIAL PRIMARY KEY)",
            "CREATE TABLE proactive_chat_jobs (id BIGSERIAL PRIMARY KEY)",
            "CREATE TABLE outbound_deliveries (id BIGSERIAL PRIMARY KEY)",
            "CREATE TABLE schema_migrations ("
            "version TEXT PRIMARY KEY, applied_at TIMESTAMPTZ NOT NULL DEFAULT NOW())",
            f"INSERT INTO schema_migrations (version) VALUES ('{A1_MIGRATION_IN_PROGRESS}')",
        )

        with self.assertRaises(MigrationInProgressError):
            init_db(self.url)

    def test_registry_with_unknown_version_and_no_claim_tables_is_rejected(self):
        self._execute(
            "CREATE TABLE schema_migrations ("
            "version TEXT PRIMARY KEY, applied_at TIMESTAMPTZ NOT NULL DEFAULT NOW())",
            "INSERT INTO schema_migrations (version) VALUES ('some_other_migration')",
        )

        with self.assertRaises(MigrationRequiredError):
            init_db(self.url)


class MigratedDatabaseStartupTests(_DatabaseTestCase):
    def test_marked_database_is_allowed(self):
        with psycopg.connect(self.url, autocommit=True) as conn:
            for statement in build_postgres_schema_sql(1024):
                conn.execute(statement)
            conn.execute(
                "INSERT INTO schema_migrations (version) VALUES (%s)",
                (A1_MIGRATION_VERSION,),
            )

        init_db(self.url)

        self.assertEqual(self._versions(), {A1_MIGRATION_VERSION})
        self.assertIn("lease_generation", self._columns("chat_turn_jobs"))


class StructureValidationTests(_DatabaseTestCase):
    """完成标记存在但结构不符：必须拒绝启动。"""

    def _create_full_schema(self) -> None:
        with psycopg.connect(self.url, autocommit=True) as conn:
            for statement in build_postgres_schema_sql(1024):
                conn.execute(statement)

    def _mark_migrated(self) -> None:
        with psycopg.connect(self.url, autocommit=True) as conn:
            conn.execute(
                "INSERT INTO schema_migrations (version) VALUES (%s)",
                (A1_MIGRATION_VERSION,),
            )

    def test_marker_with_missing_claim_table_is_rejected(self):
        self._create_full_schema()
        self._execute("DROP TABLE chat_turn_jobs")
        self._mark_migrated()

        with self.assertRaises(SchemaStructureMismatchError):
            init_db(self.url)

    def test_marker_with_missing_column_is_rejected(self):
        self._create_full_schema()
        self._execute("ALTER TABLE chat_turn_jobs DROP COLUMN lease_generation")
        self._mark_migrated()

        with self.assertRaises(SchemaStructureMismatchError):
            init_db(self.url)

    def test_marker_with_wrong_column_type_is_rejected(self):
        self._create_full_schema()
        self._execute(
            "ALTER TABLE chat_turn_jobs ALTER COLUMN recovery_count TYPE BIGINT"
        )
        self._mark_migrated()

        with self.assertRaises(SchemaStructureMismatchError):
            init_db(self.url)

    def test_marker_with_legacy_outbound_check_is_rejected(self):
        self._create_full_schema()
        constraints = self._fetch(
            "SELECT conname FROM pg_constraint "
            "WHERE conrelid = 'outbound_deliveries'::regclass AND contype = 'c' "
            "AND position('status' in pg_get_constraintdef(oid)) > 0"
        )
        self.assertTrue(constraints)
        for (name,) in constraints:
            self._execute(f'ALTER TABLE outbound_deliveries DROP CONSTRAINT "{name}"')
        self._execute(
            "ALTER TABLE outbound_deliveries ADD CONSTRAINT outbound_deliveries_status_check "
            "CHECK (status IN ('pending','sending','delivered','retry','failed'))"
        )
        self._mark_migrated()

        with self.assertRaises(SchemaStructureMismatchError):
            init_db(self.url)


if __name__ == "__main__":
    unittest.main()
