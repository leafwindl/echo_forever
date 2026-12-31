from __future__ import annotations

from psycopg import sql

from shared.config import settings

from db.postgres_connection import transaction

A1_MIGRATION_VERSION = "a1_fencing_counters_v1"
A1_MIGRATION_IN_PROGRESS = "a1_fencing_counters_v1_in_progress"
A1_CLAIM_TABLES = ("chat_turn_jobs", "proactive_chat_jobs", "outbound_deliveries")
A1_REQUIRED_COLUMNS = (
    "lease_generation",
    "recovery_count",
    "max_recoveries",
    "legacy_status",
    "legacy_claim_count",
    "counter_migration_version",
    "attempt_count_known",
)
A1_COLUMN_TYPES = {
    "lease_generation": "bigint",
    "recovery_count": "integer",
    "max_recoveries": "integer",
    "legacy_status": "character varying",
    "legacy_claim_count": "integer",
    "counter_migration_version": "smallint",
    "attempt_count_known": "boolean",
}
# 新库初始化只允许发生在完全空白库上：出现任意 Echo 业务表即视为旧库。
ECHO_BUSINESS_TABLES = ("users", "conversations", "chat_messages", "agent_runs")


class SchemaStartupError(RuntimeError):
    """数据库 schema 状态不允许当前代码启动。"""


class MigrationInProgressError(SchemaStartupError):
    """A1 迁移窗口未结束，必须禁止应用/Worker 启动。"""


class MigrationRequiredError(SchemaStartupError):
    """旧库尚未完成 A1 迁移，禁止靠启动期 DDL 绕过迁移与备份。"""


class SchemaStructureMismatchError(SchemaStartupError):
    """完成标记存在，但三张 claim 表的结构与该标记不符。"""


def _relation_exists(cursor, name: str) -> bool:
    cursor.execute("SELECT to_regclass(%s) IS NOT NULL AS present", (name,))
    row = cursor.fetchone()
    if row is None:
        return False
    return bool(row["present"] if isinstance(row, dict) else row[0])


def _column_types(cursor, table: str) -> dict[str, str]:
    cursor.execute(
        "SELECT column_name, data_type FROM information_schema.columns "
        "WHERE table_schema = 'public' AND table_name = %s",
        (table,),
    )
    result: dict[str, str] = {}
    for row in cursor.fetchall():
        name = row["column_name"] if isinstance(row, dict) else row[0]
        data_type = row["data_type"] if isinstance(row, dict) else row[1]
        result[str(name)] = str(data_type)
    return result


def _outbound_status_check_definitions(cursor) -> list[str]:
    cursor.execute(
        """
        SELECT pg_get_constraintdef(c.oid) AS definition
        FROM pg_constraint c
        JOIN pg_class t ON t.oid = c.conrelid
        WHERE t.relname = 'outbound_deliveries'
          AND c.contype = 'c'
          AND position('status' in pg_get_constraintdef(c.oid)) > 0
        """
    )
    return [
        str(row["definition"] if isinstance(row, dict) else row[0])
        for row in cursor.fetchall()
    ]


def _validate_migrated_structure(cursor) -> None:
    """完成标记存在时只读校验结构；不执行任何 DDL。"""
    for table in A1_CLAIM_TABLES:
        if not _relation_exists(cursor, table):
            raise SchemaStructureMismatchError(
                f"A1 完成标记存在，但缺少 claim 表 {table}；"
                "拒绝启动，请核对迁移产物与登记标记。"
            )
        actual_types = _column_types(cursor, table)
        missing = [
            column for column in A1_REQUIRED_COLUMNS if column not in actual_types
        ]
        if missing:
            raise SchemaStructureMismatchError(
                f"A1 完成标记存在，但 {table} 缺少列 {missing}；拒绝启动。"
            )
        mismatched = [
            f"{column}({actual_types[column]} != {expected})"
            for column, expected in A1_COLUMN_TYPES.items()
            if actual_types.get(column) != expected
        ]
        if mismatched:
            raise SchemaStructureMismatchError(
                f"A1 完成标记存在，但 {table} 列类型不符：{mismatched}；拒绝启动。"
            )

    definitions = _outbound_status_check_definitions(cursor)
    if not definitions:
        raise SchemaStructureMismatchError(
            "A1 完成标记存在，但 outbound_deliveries 缺少 status CHECK；拒绝启动。"
        )
    if any("'unknown'" not in definition for definition in definitions):
        raise SchemaStructureMismatchError(
            "A1 完成标记存在，但 outbound_deliveries 的 status CHECK 未允许 'unknown'；"
            "拒绝启动，请先完成迁移中的 CHECK 扩展。"
        )


def prepare_schema_startup(cursor) -> str:
    """启动前只读预检，返回 ``new_database`` 或 ``migrated``。

    规则（A1 迁移纪律）：
    - 三张 claim 表都不存在、且没有任何 Echo 业务表 → 全新库，允许初始化并写 A1 标记；
    - 三张 claim 表都不存在、但存在任意 Echo 业务表 → 旧库，拒绝（不得按新库初始化）；
    - 旧库（claim 表存在）但没有 schema_migrations → 拒绝，必须先跑迁移；
    - 存在 ``_in_progress`` → 拒绝（迁移窗口未结束）；
    - 无 A1 完成标记 → 拒绝；
    - 有完成标记 → 先只读校验三表、七列类型与 outbound status CHECK；
      结构不符抛 ``SchemaStructureMismatchError``，通过后才允许启动。
    """
    claim_tables = {name: _relation_exists(cursor, name) for name in A1_CLAIM_TABLES}
    registry_exists = _relation_exists(cursor, "schema_migrations")

    if not any(claim_tables.values()):
        business_tables = [
            name for name in ECHO_BUSINESS_TABLES if _relation_exists(cursor, name)
        ]
        if business_tables:
            raise MigrationRequiredError(
                "检测到 Echo 业务表但没有 claim 型表："
                f"{business_tables}；拒绝按新库自动初始化，请先停服核对并执行迁移。"
            )
        if registry_exists:
            cursor.execute("SELECT count(*) AS total FROM schema_migrations")
            row = cursor.fetchone()
            total = int(row["total"] if isinstance(row, dict) else row[0])
            if total > 0:
                raise MigrationRequiredError(
                    "schema_migrations 已有记录但 claim 型表不存在；拒绝自动初始化，请核对数据库。"
                )
        return "new_database"

    if not registry_exists:
        raise MigrationRequiredError(
            "检测到旧数据库结构但没有 schema_migrations；请先停服并执行 A1 迁移脚本，"
            "禁止用应用启动期 DDL 绕过迁移与备份流程。"
        )

    cursor.execute(
        "SELECT version FROM schema_migrations WHERE version IN (%s, %s)",
        (A1_MIGRATION_VERSION, A1_MIGRATION_IN_PROGRESS),
    )
    versions = {
        str(row["version"] if isinstance(row, dict) else row[0])
        for row in cursor.fetchall()
    }
    if A1_MIGRATION_IN_PROGRESS in versions:
        raise MigrationInProgressError(
            "A1 迁移正在进行（a1_fencing_counters_v1_in_progress）；"
            "禁止启动应用或 Worker。"
        )
    if A1_MIGRATION_VERSION in versions:
        _validate_migrated_structure(cursor)
        return "migrated"
    raise MigrationRequiredError(
        "未找到 A1 完成标记 a1_fencing_counters_v1；请先执行迁移脚本，禁止启动 Worker。"
    )


def build_postgres_schema_sql(vector_dimension: int | None = None) -> list[str]:
    """Build PostgreSQL + pgvector schema statements for the migration target."""
    dimension = vector_dimension or settings.embedding_vector_dimension
    if dimension <= 0:
        raise ValueError("Embedding vector dimension must be positive")

    # A1 fencing：三张 claim 型表的租约代次、恢复计数与迁移辅助列。
    # CREATE TABLE 已含这些列；已迁移旧库靠这里幂等补列（仅完成标记存在时才会执行）。
    a1_fencing_statements = [
        f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS {column}"
        for table in A1_CLAIM_TABLES
        for column in (
            "lease_generation BIGINT NOT NULL DEFAULT 0",
            "recovery_count INTEGER NOT NULL DEFAULT 0",
            "max_recoveries INTEGER NOT NULL DEFAULT 5",
            "legacy_status VARCHAR(24)",
            "legacy_claim_count INTEGER NOT NULL DEFAULT 0",
            "counter_migration_version SMALLINT NOT NULL DEFAULT 0",
            "attempt_count_known BOOLEAN NOT NULL DEFAULT FALSE",
        )
    ]

    return [
        "CREATE EXTENSION IF NOT EXISTS vector",
        """
        CREATE TABLE IF NOT EXISTS schema_migrations (
            version TEXT PRIMARY KEY,
            applied_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS users (
            id BIGSERIAL PRIMARY KEY,
            user_id TEXT NOT NULL UNIQUE,
            phone TEXT UNIQUE,
            phone_verified_at TIMESTAMPTZ,
            nickname TEXT,
            avatar_url TEXT,
            status TEXT NOT NULL DEFAULT 'active',
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )
        """,
        "DROP INDEX IF EXISTS idx_users_openid",
        "ALTER TABLE users DROP COLUMN IF EXISTS openid",
        "ALTER TABLE users ADD COLUMN IF NOT EXISTS phone TEXT",
        "ALTER TABLE users ADD COLUMN IF NOT EXISTS phone_verified_at TIMESTAMPTZ",
        """
        CREATE TABLE IF NOT EXISTS sms_verification_challenges (
            request_id TEXT PRIMARY KEY,
            phone TEXT NOT NULL,
            code_hash TEXT NOT NULL,
            purpose VARCHAR(32) NOT NULL CHECK (purpose = 'login'),
            device_id TEXT NOT NULL,
            attempts INTEGER NOT NULL DEFAULT 0 CHECK (attempts >= 0),
            expires_at TIMESTAMPTZ NOT NULL,
            consumed_at TIMESTAMPTZ,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS auth_refresh_tokens (
            token_id TEXT PRIMARY KEY,
            token_hash TEXT NOT NULL UNIQUE,
            token_family_id TEXT NOT NULL,
            user_id TEXT NOT NULL,
            device_id TEXT NOT NULL,
            expires_at TIMESTAMPTZ NOT NULL,
            used_at TIMESTAMPTZ,
            revoked_at TIMESTAMPTZ,
            replaced_by TEXT,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS conversations (
            id BIGSERIAL PRIMARY KEY,
            conversation_id TEXT NOT NULL UNIQUE,
            user_id TEXT NOT NULL,
            title TEXT,
            summary TEXT NOT NULL DEFAULT '',
            summary_message_id BIGINT NOT NULL DEFAULT 0,
            status TEXT NOT NULL DEFAULT 'active',
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS devices (
            id BIGSERIAL PRIMARY KEY,
            device_id TEXT NOT NULL UNIQUE,
            client_id TEXT NOT NULL DEFAULT '',
            owner_user_id TEXT,
            display_name TEXT NOT NULL DEFAULT '我的 Echo',
            firmware_version TEXT NOT NULL DEFAULT '',
            status VARCHAR(16) NOT NULL DEFAULT 'unclaimed'
                CHECK (status IN ('unclaimed', 'online', 'offline', 'revoked')),
            last_seen_at TIMESTAMPTZ,
            wifi_ssid TEXT NOT NULL DEFAULT '',
            bound_at TIMESTAMPTZ,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS device_credentials (
            id BIGSERIAL PRIMARY KEY,
            device_id TEXT NOT NULL,
            credential_hash TEXT NOT NULL UNIQUE,
            status VARCHAR(16) NOT NULL DEFAULT 'active'
                CHECK (status IN ('active', 'revoked')),
            issued_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            last_used_at TIMESTAMPTZ,
            revoked_at TIMESTAMPTZ
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS device_pairings (
            pairing_id TEXT PRIMARY KEY,
            device_id TEXT NOT NULL,
            client_id TEXT NOT NULL DEFAULT '',
            code_hash TEXT NOT NULL,
            attempts INTEGER NOT NULL DEFAULT 0,
            expires_at TIMESTAMPTZ NOT NULL,
            claimed_at TIMESTAMPTZ,
            claimed_by_user_id TEXT,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS device_provisioning_sessions (
            session_id TEXT PRIMARY KEY,
            owner_user_id TEXT NOT NULL,
            token_hash TEXT NOT NULL UNIQUE,
            device_id TEXT,
            client_id TEXT NOT NULL DEFAULT '',
            expires_at TIMESTAMPTZ NOT NULL,
            consumed_at TIMESTAMPTZ,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS speaker_people (
            person_id TEXT PRIMARY KEY,
            owner_user_id TEXT NOT NULL,
            device_id TEXT NOT NULL,
            display_name TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'collecting'
                CHECK (status IN ('collecting', 'verifying', 'active')),
            samples JSONB NOT NULL DEFAULT '[]'::jsonb,
            sample_hashes JSONB NOT NULL DEFAULT '[]'::jsonb,
            embedding JSONB NOT NULL DEFAULT '[]'::jsonb,
            model_id TEXT NOT NULL DEFAULT '',
            consented_at TIMESTAMPTZ NOT NULL,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS speaker_device_calibrations (
            person_id TEXT PRIMARY KEY REFERENCES speaker_people(person_id) ON DELETE CASCADE,
            device_id TEXT NOT NULL,
            owner_user_id TEXT NOT NULL,
            model_id TEXT NOT NULL,
            samples JSONB NOT NULL,
            embedding JSONB NOT NULL,
            verified_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )
        """,
        """
        ALTER TABLE speaker_people
        ADD COLUMN IF NOT EXISTS sample_hashes JSONB NOT NULL DEFAULT '[]'::jsonb
        """,
        """
        CREATE TABLE IF NOT EXISTS speaker_profiles (
            id BIGSERIAL PRIMARY KEY,
            speaker_profile_id TEXT NOT NULL UNIQUE,
            owner_user_id TEXT NOT NULL,
            device_id TEXT NOT NULL,
            display_name TEXT NOT NULL DEFAULT '主人',
            role VARCHAR(24) NOT NULL DEFAULT 'owner',
            embedding JSONB NOT NULL DEFAULT '[]'::jsonb,
            model_name TEXT NOT NULL DEFAULT 'echo-prototype-features',
            model_version TEXT NOT NULL DEFAULT '1',
            verification_threshold DOUBLE PRECISION NOT NULL DEFAULT 0.78,
            status VARCHAR(16) NOT NULL DEFAULT 'active',
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            UNIQUE(owner_user_id, device_id)
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS speaker_enrollment_samples (
            id BIGSERIAL PRIMARY KEY,
            speaker_profile_id TEXT NOT NULL,
            audio_duration_ms INTEGER NOT NULL DEFAULT 0,
            quality_score DOUBLE PRECISION NOT NULL DEFAULT 0,
            embedding JSONB NOT NULL DEFAULT '[]'::jsonb,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS device_voice_turns (
            id BIGSERIAL PRIMARY KEY,
            device_id TEXT NOT NULL,
            user_id TEXT,
            request_id TEXT NOT NULL UNIQUE,
            user_message_id BIGINT,
            assistant_message_id BIGINT,
            speaker_profile_id TEXT,
            speaker_role VARCHAR(24) NOT NULL DEFAULT 'unknown',
            speaker_confidence DOUBLE PRECISION NOT NULL DEFAULT 0,
            verification_status VARCHAR(24) NOT NULL DEFAULT 'unknown',
            asr_text TEXT NOT NULL DEFAULT '',
            audio_duration_ms INTEGER NOT NULL DEFAULT 0,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS chat_messages (
            id BIGSERIAL PRIMARY KEY,
            message_id TEXT UNIQUE,
            client_message_id TEXT,
            user_id TEXT NOT NULL,
            conversation_id TEXT,
            role TEXT NOT NULL,
            content TEXT NOT NULL,
            message_type TEXT NOT NULL DEFAULT 'text',
            agent_turn_id TEXT,
            reply_group_id TEXT,
            sequence_in_group INTEGER NOT NULL DEFAULT 0,
            in_reply_to_message_id BIGINT,
            producer TEXT NOT NULL
                CHECK (producer IN (
                    'inbound', 'agent', 'proactive', 'bili_worker', 'presence', 'system'
                )),
            conversation_channel TEXT
                CHECK (conversation_channel IS NULL
                       OR conversation_channel IN (
                           'app_chat', 'wechat', 'douyin', 'device_voice'
                       )),
            visibility TEXT NOT NULL DEFAULT 'main_chat',
            status TEXT NOT NULL DEFAULT 'active',
            summarized_at TIMESTAMPTZ,
            delete_after TIMESTAMPTZ,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )
        """,
        "ALTER TABLE chat_messages ADD COLUMN IF NOT EXISTS client_message_id TEXT",
        "ALTER TABLE chat_messages ADD COLUMN IF NOT EXISTS agent_turn_id TEXT",
        "ALTER TABLE chat_messages ADD COLUMN IF NOT EXISTS reply_group_id TEXT",
        """
        ALTER TABLE chat_messages
        ADD COLUMN IF NOT EXISTS sequence_in_group INTEGER NOT NULL DEFAULT 0
        """,
        "ALTER TABLE chat_messages ADD COLUMN IF NOT EXISTS in_reply_to_message_id BIGINT",
        """
        ALTER TABLE chat_messages
        ADD COLUMN IF NOT EXISTS visibility TEXT NOT NULL DEFAULT 'main_chat'
        """,
        """
        CREATE TABLE IF NOT EXISTS conversation_events (
            id BIGSERIAL PRIMARY KEY,
            event_type TEXT NOT NULL,
            source TEXT NOT NULL,
            actor TEXT NOT NULL,
            user_id TEXT NOT NULL,
            conversation_id TEXT,
            turn_id TEXT NOT NULL DEFAULT '',
            content TEXT NOT NULL DEFAULT '',
            payload JSONB NOT NULL DEFAULT '{}'::jsonb,
            source_created_at TIMESTAMPTZ,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS chat_request_results (
            user_id TEXT NOT NULL,
            request_id TEXT NOT NULL,
            request_fingerprint TEXT NOT NULL,
            status VARCHAR(24) NOT NULL DEFAULT 'processing',
            response_payload JSONB,
            error_code TEXT,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            PRIMARY KEY(user_id, request_id)
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS user_memories (
            id BIGSERIAL PRIMARY KEY,
            memory_id TEXT NOT NULL UNIQUE,
            user_id TEXT NOT NULL,
            memory_type TEXT NOT NULL,
            content TEXT NOT NULL,
            source_message_id BIGINT,
            confidence DOUBLE PRECISION NOT NULL DEFAULT 0.8,
            importance INTEGER NOT NULL DEFAULT 3,
            status TEXT NOT NULL DEFAULT 'active',
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            expires_at TIMESTAMPTZ
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS user_personas (
            user_id TEXT PRIMARY KEY,
            preferred_name VARCHAR(40),
            reply_style VARCHAR(32) NOT NULL DEFAULT 'natural',
            reply_length VARCHAR(32) NOT NULL DEFAULT 'balanced',
            support_mode VARCHAR(32) NOT NULL DEFAULT 'balanced',
            proactivity VARCHAR(32) NOT NULL DEFAULT 'balanced',
            avoid_topics JSONB NOT NULL DEFAULT '[]'::jsonb,
            about_user VARCHAR(300),
            relationship_pace VARCHAR(32) NOT NULL DEFAULT 'natural',
            affection_style VARCHAR(32) NOT NULL DEFAULT 'contextual',
            enabled BOOLEAN NOT NULL DEFAULT TRUE,
            is_customized BOOLEAN NOT NULL DEFAULT TRUE,
            onboarding_completed BOOLEAN NOT NULL DEFAULT TRUE,
            schema_version INTEGER NOT NULL DEFAULT 3,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS relationship_states (
            user_id TEXT PRIMARY KEY,
            reset_epoch BIGINT NOT NULL DEFAULT 0,
            stage VARCHAR(32) NOT NULL DEFAULT 'new',
            affection INTEGER NOT NULL DEFAULT 1 CHECK (affection BETWEEN 1 AND 1000),
            affection_updated_at TIMESTAMPTZ,
            interaction_turns INTEGER NOT NULL DEFAULT 0 CHECK (interaction_turns >= 0),
            active_days INTEGER NOT NULL DEFAULT 0 CHECK (active_days >= 0),
            shared_memory_count INTEGER NOT NULL DEFAULT 0 CHECK (shared_memory_count >= 0),
            positive_signal_count INTEGER NOT NULL DEFAULT 0 CHECK (positive_signal_count >= 0),
            explicit_relation_signal_count INTEGER NOT NULL DEFAULT 0 CHECK (explicit_relation_signal_count >= 0),
            boundary_signal_count INTEGER NOT NULL DEFAULT 0 CHECK (boundary_signal_count >= 0),
            affection_permission VARCHAR(32) NOT NULL DEFAULT 'unknown',
            last_interaction_date DATE,
            last_interaction_at TIMESTAMPTZ,
            last_boundary_at TIMESTAMPTZ,
            stage_updated_at TIMESTAMPTZ,
            schema_version INTEGER NOT NULL DEFAULT 3,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS relationship_events (
            id BIGSERIAL PRIMARY KEY,
            event_id TEXT NOT NULL UNIQUE,
            user_id TEXT NOT NULL,
            event_type VARCHAR(64) NOT NULL,
            weight INTEGER NOT NULL DEFAULT 0,
            source_message_id BIGINT,
            metadata JSONB NOT NULL DEFAULT '{}'::jsonb,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS relationship_stage_requests (
            id BIGSERIAL PRIMARY KEY,
            request_id TEXT NOT NULL UNIQUE,
            user_id TEXT NOT NULL,
            target_stage VARCHAR(16) NOT NULL
                CHECK (target_stage IN ('familiar', 'ambiguous', 'lover', 'beloved')),
            status VARCHAR(16) NOT NULL DEFAULT 'pending'
                CHECK (status IN ('pending', 'accepted', 'declined', 'deferred', 'expired', 'cancelled')),
            conversation_id TEXT,
            agent_turn_id TEXT,
            evidence TEXT NOT NULL DEFAULT '',
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            resolved_at TIMESTAMPTZ,
            expires_at TIMESTAMPTZ NOT NULL,
            cooldown_until TIMESTAMPTZ
        )
        """,
        """
        CREATE UNIQUE INDEX IF NOT EXISTS idx_relationship_stage_requests_pending
        ON relationship_stage_requests(user_id)
        WHERE status = 'pending'
        """,
        """
        CREATE INDEX IF NOT EXISTS idx_relationship_stage_requests_user_status
        ON relationship_stage_requests(user_id, status, created_at DESC)
        """,
        f"""
        CREATE TABLE IF NOT EXISTS memory_embeddings (
            id BIGSERIAL PRIMARY KEY,
            memory_id TEXT NOT NULL UNIQUE,
            user_id TEXT NOT NULL,
            embedding_model TEXT NOT NULL,
            embedding vector({dimension}) NOT NULL,
            vector_store_id TEXT,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS background_jobs (
            id BIGSERIAL PRIMARY KEY,
            job_id TEXT NOT NULL UNIQUE,
            job_type TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'pending',
            payload JSONB NOT NULL,
            attempts INTEGER NOT NULL DEFAULT 0,
            max_attempts INTEGER NOT NULL DEFAULT 3,
            error TEXT,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            started_at TIMESTAMPTZ,
            finished_at TIMESTAMPTZ
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS voice_files (
            id BIGSERIAL PRIMARY KEY,
            file_id TEXT NOT NULL UNIQUE,
            user_id TEXT,
            conversation_id TEXT,
            message_id TEXT,
            file_type TEXT NOT NULL,
            storage_provider TEXT NOT NULL,
            bucket TEXT,
            object_key TEXT NOT NULL,
            public_url TEXT,
            content_type TEXT,
            size_bytes BIGINT,
            status TEXT NOT NULL DEFAULT 'active',
            expires_at TIMESTAMPTZ,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS agent_runs (
            id BIGSERIAL PRIMARY KEY,
            run_id TEXT NOT NULL UNIQUE,
            user_id TEXT NOT NULL,
            trigger_type VARCHAR(32) NOT NULL,
            trigger_id TEXT,
            status VARCHAR(32) NOT NULL DEFAULT 'pending',
            objective TEXT NOT NULL DEFAULT '',
            step_count INTEGER NOT NULL DEFAULT 0,
            max_steps INTEGER NOT NULL DEFAULT 6,
            error_code TEXT,
            cancel_reason TEXT,
            budget_json JSONB NOT NULL DEFAULT '{}'::jsonb,
            heartbeat_at TIMESTAMPTZ,
            owner_ref TEXT,
            owner_kind VARCHAR(16),
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            started_at TIMESTAMPTZ,
            finished_at TIMESTAMPTZ
        )
        """,
        "ALTER TABLE agent_runs ADD COLUMN IF NOT EXISTS cancel_reason TEXT",
        (
            "ALTER TABLE agent_runs ADD COLUMN IF NOT EXISTS "
            "budget_json JSONB NOT NULL DEFAULT '{}'::jsonb"
        ),
        "ALTER TABLE agent_runs ADD COLUMN IF NOT EXISTS heartbeat_at TIMESTAMPTZ",
        "ALTER TABLE agent_runs ADD COLUMN IF NOT EXISTS owner_ref TEXT",
        "ALTER TABLE agent_runs ADD COLUMN IF NOT EXISTS owner_kind VARCHAR(16)",
        """
        DO $$
        BEGIN
            IF NOT EXISTS (
                SELECT 1 FROM pg_constraint
                WHERE conname = 'agent_runs_status_check'
                  AND conrelid = 'agent_runs'::regclass
            ) THEN
                ALTER TABLE agent_runs
                    ADD CONSTRAINT agent_runs_status_check
                    CHECK (status IN (
                        'pending', 'running', 'completed', 'failed',
                        'cancelled', 'timed_out', 'blocked'
                    )) NOT VALID;
            END IF;
        END $$
        """,
        "ALTER TABLE agent_runs VALIDATE CONSTRAINT agent_runs_status_check",
        """
        CREATE TABLE IF NOT EXISTS agent_tasks (
            task_id TEXT PRIMARY KEY,
            user_id TEXT NOT NULL,
            conversation_id TEXT,
            origin TEXT NOT NULL DEFAULT 'user' CHECK (origin = 'user'),
            request_id TEXT,
            request_fingerprint TEXT,
            control_requests JSONB NOT NULL DEFAULT '{}'::jsonb,
            goal TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'queued' CHECK (status IN (
                'queued', 'running', 'pausing', 'paused', 'completed', 'cancelled',
                'blocked', 'expired'
            )),
            result TEXT,
            plan_version INTEGER NOT NULL DEFAULT 1,
            error_code TEXT,
            attempt_count INTEGER NOT NULL DEFAULT 0,
            max_attempts INTEGER NOT NULL DEFAULT 3,
            recovery_count INTEGER NOT NULL DEFAULT 0,
            max_recoveries INTEGER NOT NULL DEFAULT 10,
            lease_generation BIGINT NOT NULL DEFAULT 0,
            lease_expires_at TIMESTAMPTZ,
            active_run_id TEXT,
            available_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            expires_at TIMESTAMPTZ NOT NULL DEFAULT NOW() + INTERVAL '7 days',
            notify_on_completion BOOLEAN NOT NULL,
            notification_key TEXT,
            notification_attempts INTEGER NOT NULL DEFAULT 0,
            notified_at TIMESTAMPTZ,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            UNIQUE (user_id, request_id),
            CHECK (notify_on_completion = (notification_key IS NOT NULL))
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS agent_task_steps (
            logical_step_id TEXT PRIMARY KEY,
            task_id TEXT NOT NULL REFERENCES agent_tasks(task_id) ON DELETE CASCADE,
            step_no INTEGER NOT NULL,
            kind TEXT NOT NULL CHECK (kind IN ('paper', 'comparison')),
            title TEXT,
            source_text TEXT,
            included BOOLEAN NOT NULL DEFAULT TRUE,
            status TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'completed')),
            failure_count INTEGER NOT NULL DEFAULT 0,
            observation JSONB,
            UNIQUE (task_id, step_no),
            CHECK ((title IS NOT NULL AND source_text IS NOT NULL) = (kind = 'paper'))
        )
        """,
        """
        CREATE INDEX IF NOT EXISTS idx_agent_tasks_user_updated
        ON agent_tasks(user_id, updated_at DESC, task_id)
        """,
        """
        CREATE INDEX IF NOT EXISTS idx_agent_tasks_ready
        ON agent_tasks(available_at, created_at)
        WHERE status IN ('queued', 'running')
           OR (status = 'completed' AND notify_on_completion AND notified_at IS NULL)
        """,
        """
        CREATE INDEX IF NOT EXISTS idx_agent_tasks_expiry
        ON agent_tasks(expires_at)
        WHERE status IN ('queued', 'running', 'pausing', 'paused', 'blocked')
        """,
        """
        CREATE TABLE IF NOT EXISTS agent_tool_calls (
            id BIGSERIAL PRIMARY KEY,
            tool_call_id TEXT NOT NULL UNIQUE,
            run_id TEXT NOT NULL,
            tool_name VARCHAR(80) NOT NULL,
            status VARCHAR(32) NOT NULL DEFAULT 'pending',
            input_summary JSONB NOT NULL DEFAULT '{}'::jsonb,
            output_summary JSONB NOT NULL DEFAULT '{}'::jsonb,
            error_code TEXT,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            started_at TIMESTAMPTZ,
            finished_at TIMESTAMPTZ
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS daily_letters (
            id BIGSERIAL PRIMARY KEY,
            letter_id TEXT NOT NULL UNIQUE,
            user_id TEXT NOT NULL,
            local_date DATE NOT NULL,
            timezone TEXT NOT NULL,
            status VARCHAR(32) NOT NULL DEFAULT 'pending'
                CHECK (status IN (
                    'pending', 'generating', 'retry_wait', 'ready_to_publish',
                    'ready', 'read', 'skipped', 'failed'
                )),
            subject TEXT NOT NULL DEFAULT '',
            content TEXT NOT NULL DEFAULT '',
            source_message_ids JSONB NOT NULL DEFAULT '[]'::jsonb,
            source_memory_ids JSONB NOT NULL DEFAULT '[]'::jsonb,
            generation_version TEXT NOT NULL,
            agent_run_id TEXT NOT NULL DEFAULT '',
            context_version TEXT NOT NULL DEFAULT '',
            context_snapshot JSONB NOT NULL DEFAULT '{}'::jsonb,
            scheduled_at TIMESTAMPTZ,
            publish_at TIMESTAMPTZ,
            generated_at TIMESTAMPTZ,
            published_at TIMESTAMPTZ,
            read_at TIMESTAMPTZ,
            failure_code TEXT,
            reflection TEXT NOT NULL DEFAULT '',
            mood VARCHAR(80) NOT NULL DEFAULT '',
            image_brief JSONB NOT NULL DEFAULT '{}'::jsonb,
            image_storage_key TEXT NOT NULL DEFAULT '',
            image_content_type TEXT NOT NULL DEFAULT '',
            image_width INTEGER,
            image_height INTEGER,
            image_byte_size BIGINT,
            image_provider VARCHAR(64) NOT NULL DEFAULT '',
            image_model VARCHAR(128) NOT NULL DEFAULT '',
            image_reference_version VARCHAR(128) NOT NULL DEFAULT '',
            image_generation_status VARCHAR(32) NOT NULL DEFAULT 'disabled',
            image_failure_code TEXT,
            generation_attempt_count INTEGER NOT NULL DEFAULT 0,
            max_attempts INTEGER NOT NULL DEFAULT 3,
            next_attempt_at TIMESTAMPTZ,
            lease_expires_at TIMESTAMPTZ,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            UNIQUE(user_id, local_date, generation_version)
        )
        """,
        (
            "ALTER TABLE daily_letters ADD COLUMN IF NOT EXISTS "
            "source_memory_ids JSONB NOT NULL DEFAULT '[]'::jsonb"
        ),
        (
            "ALTER TABLE daily_letters ADD COLUMN IF NOT EXISTS "
            "agent_run_id TEXT NOT NULL DEFAULT ''"
        ),
        (
            "ALTER TABLE daily_letters ADD COLUMN IF NOT EXISTS "
            "context_version TEXT NOT NULL DEFAULT ''"
        ),
        (
            "ALTER TABLE daily_letters ADD COLUMN IF NOT EXISTS "
            "context_snapshot JSONB NOT NULL DEFAULT '{}'::jsonb"
        ),
        "ALTER TABLE daily_letters ADD COLUMN IF NOT EXISTS publish_at TIMESTAMPTZ",
        "ALTER TABLE daily_letters ADD COLUMN IF NOT EXISTS reflection TEXT NOT NULL DEFAULT ''",
        "ALTER TABLE daily_letters ADD COLUMN IF NOT EXISTS mood VARCHAR(80) NOT NULL DEFAULT ''",
        (
            "ALTER TABLE daily_letters ADD COLUMN IF NOT EXISTS "
            "image_brief JSONB NOT NULL DEFAULT '{}'::jsonb"
        ),
        (
            "ALTER TABLE daily_letters ADD COLUMN IF NOT EXISTS "
            "image_storage_key TEXT NOT NULL DEFAULT ''"
        ),
        (
            "ALTER TABLE daily_letters ADD COLUMN IF NOT EXISTS "
            "image_content_type TEXT NOT NULL DEFAULT ''"
        ),
        "ALTER TABLE daily_letters ADD COLUMN IF NOT EXISTS image_width INTEGER",
        "ALTER TABLE daily_letters ADD COLUMN IF NOT EXISTS image_height INTEGER",
        "ALTER TABLE daily_letters ADD COLUMN IF NOT EXISTS image_byte_size BIGINT",
        (
            "ALTER TABLE daily_letters ADD COLUMN IF NOT EXISTS "
            "image_provider VARCHAR(64) NOT NULL DEFAULT ''"
        ),
        (
            "ALTER TABLE daily_letters ADD COLUMN IF NOT EXISTS "
            "image_model VARCHAR(128) NOT NULL DEFAULT ''"
        ),
        (
            "ALTER TABLE daily_letters ADD COLUMN IF NOT EXISTS "
            "image_reference_version VARCHAR(128) NOT NULL DEFAULT ''"
        ),
        (
            "ALTER TABLE daily_letters ADD COLUMN IF NOT EXISTS "
            "image_generation_status VARCHAR(32) NOT NULL DEFAULT 'disabled'"
        ),
        "ALTER TABLE daily_letters ADD COLUMN IF NOT EXISTS image_failure_code TEXT",
        (
            "ALTER TABLE daily_letters ADD COLUMN IF NOT EXISTS "
            "generation_attempt_count INTEGER NOT NULL DEFAULT 0"
        ),
        (
            "ALTER TABLE daily_letters ADD COLUMN IF NOT EXISTS "
            "max_attempts INTEGER NOT NULL DEFAULT 3"
        ),
        "ALTER TABLE daily_letters ADD COLUMN IF NOT EXISTS next_attempt_at TIMESTAMPTZ",
        "ALTER TABLE daily_letters ADD COLUMN IF NOT EXISTS lease_expires_at TIMESTAMPTZ",
        """
        DO $$
        BEGIN
            IF NOT EXISTS (
                SELECT 1 FROM pg_constraint
                WHERE conname = 'daily_letters_status_check'
                  AND conrelid = 'daily_letters'::regclass
            ) THEN
                ALTER TABLE daily_letters
                    ADD CONSTRAINT daily_letters_status_check
                    CHECK (status IN (
                        'pending', 'generating', 'retry_wait', 'ready_to_publish',
                        'ready', 'read', 'skipped', 'failed'
                    )) NOT VALID;
            END IF;
        END $$
        """,
        "ALTER TABLE daily_letters VALIDATE CONSTRAINT daily_letters_status_check",
        """
        CREATE TABLE IF NOT EXISTS letter_preferences (
            user_id TEXT PRIMARY KEY,
            enabled BOOLEAN NOT NULL DEFAULT TRUE,
            timezone TEXT NOT NULL DEFAULT 'Asia/Shanghai',
            publish_time TIME NOT NULL DEFAULT '08:00',
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS stickers (
            id BIGSERIAL PRIMARY KEY,
            sticker_id TEXT NOT NULL UNIQUE,
            owner_type VARCHAR(16) NOT NULL,
            owner_user_id TEXT,
            source VARCHAR(16) NOT NULL,
            storage_key TEXT NOT NULL,
            public_url TEXT,
            content_type TEXT NOT NULL,
            width INTEGER,
            height INTEGER,
            byte_size BIGINT NOT NULL DEFAULT 0,
            perceptual_hash TEXT,
            priority INTEGER NOT NULL DEFAULT 100,
            description TEXT NOT NULL DEFAULT '',
            semantic_tags JSONB NOT NULL DEFAULT '[]'::jsonb,
            status VARCHAR(16) NOT NULL DEFAULT 'processing',
            moderation_status VARCHAR(16) NOT NULL DEFAULT 'pending',
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )
        """,
        f"""
        CREATE TABLE IF NOT EXISTS sticker_embeddings (
            sticker_id TEXT PRIMARY KEY,
            embedding_model TEXT NOT NULL,
            semantic_text TEXT NOT NULL,
            embedding vector({dimension}) NOT NULL,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS sticker_generation_jobs (
            id BIGSERIAL PRIMARY KEY,
            job_id TEXT NOT NULL UNIQUE,
            user_id TEXT NOT NULL,
            prompt TEXT NOT NULL,
            normalized_intent TEXT NOT NULL DEFAULT '',
            status VARCHAR(16) NOT NULL DEFAULT 'pending',
            generated_sticker_id TEXT,
            attempts INTEGER NOT NULL DEFAULT 0,
            error_code TEXT,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            finished_at TIMESTAMPTZ
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS chat_message_attachments (
            id BIGSERIAL PRIMARY KEY,
            attachment_id TEXT NOT NULL UNIQUE,
            message_id TEXT NOT NULL,
            user_id TEXT NOT NULL,
            attachment_type VARCHAR(24) NOT NULL,
            resource_id TEXT NOT NULL,
            position INTEGER NOT NULL DEFAULT 0,
            metadata JSONB NOT NULL DEFAULT '{}'::jsonb,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS outbound_deliveries (
            delivery_id TEXT PRIMARY KEY,
            turn_id TEXT NOT NULL,
            user_id TEXT NOT NULL,
            channel VARCHAR(24) NOT NULL,
            reply_group_id TEXT NOT NULL,
            status VARCHAR(16) NOT NULL DEFAULT 'pending'
                CHECK (status IN ('pending', 'sending', 'submitted', 'delivered', 'unknown', 'retry', 'failed')),
            attempt_count INTEGER NOT NULL DEFAULT 0 CHECK (attempt_count >= 0),
            max_attempts INTEGER NOT NULL DEFAULT 5 CHECK (max_attempts > 0),
            lease_generation BIGINT NOT NULL DEFAULT 0,
            recovery_count INTEGER NOT NULL DEFAULT 0,
            max_recoveries INTEGER NOT NULL DEFAULT 5 CHECK (max_recoveries > 0),
            legacy_status VARCHAR(24),
            legacy_claim_count INTEGER NOT NULL DEFAULT 0,
            counter_migration_version SMALLINT NOT NULL DEFAULT 0,
            attempt_count_known BOOLEAN NOT NULL DEFAULT FALSE,
            next_attempt_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            lease_expires_at TIMESTAMPTZ,
            last_error TEXT,
            delivered_at TIMESTAMPTZ,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            UNIQUE(turn_id, channel)
        )
        """,
        """
        CREATE INDEX IF NOT EXISTS idx_outbound_deliveries_due
        ON outbound_deliveries (status, next_attempt_at)
        """,
        """
        CREATE TABLE IF NOT EXISTS chat_turn_jobs (
            id BIGSERIAL PRIMARY KEY,
            turn_id TEXT NOT NULL UNIQUE,
            user_id TEXT NOT NULL,
            conversation_id TEXT NOT NULL,
            -- 批次按渠道隔离：APP 与微信交错发送时不能合并进同一次回复。
            channel VARCHAR(24) NOT NULL,
            status VARCHAR(24) NOT NULL DEFAULT 'collecting'
                CHECK (status IN (
                    'collecting', 'queued', 'running', 'completed', 'delivery_failed',
                    'failed', 'cancelled'
                )),
            input_first_message_id BIGINT NOT NULL,
            input_last_message_id BIGINT NOT NULL,
            message_count INTEGER NOT NULL DEFAULT 1 CHECK (message_count > 0),
            character_count INTEGER NOT NULL DEFAULT 0 CHECK (character_count >= 0),
            collect_until TIMESTAMPTZ NOT NULL,
            collect_deadline TIMESTAMPTZ NOT NULL,
            attempt_count INTEGER NOT NULL DEFAULT 0 CHECK (attempt_count >= 0),
            max_attempts INTEGER NOT NULL DEFAULT 2 CHECK (max_attempts > 0),
            lease_generation BIGINT NOT NULL DEFAULT 0,
            recovery_count INTEGER NOT NULL DEFAULT 0,
            max_recoveries INTEGER NOT NULL DEFAULT 5 CHECK (max_recoveries > 0),
            legacy_status VARCHAR(24),
            legacy_claim_count INTEGER NOT NULL DEFAULT 0,
            counter_migration_version SMALLINT NOT NULL DEFAULT 0,
            attempt_count_known BOOLEAN NOT NULL DEFAULT FALSE,
            agent_run_id TEXT,
            reply_group_id TEXT,
            error_code TEXT,
            lease_expires_at TIMESTAMPTZ,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            started_at TIMESTAMPTZ,
            completed_at TIMESTAMPTZ
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS proactive_chat_preferences (
            user_id TEXT PRIMARY KEY,
            enabled BOOLEAN NOT NULL DEFAULT TRUE,
            allow_echo_scheduling BOOLEAN NOT NULL DEFAULT TRUE,
            allow_spontaneous_chat BOOLEAN NOT NULL DEFAULT TRUE,
            timezone TEXT NOT NULL DEFAULT 'Asia/Shanghai',
            quiet_start TIME NOT NULL DEFAULT '22:30',
            quiet_end TIME NOT NULL DEFAULT '08:00',
            explicit_reminder_quiet_policy VARCHAR(16) NOT NULL DEFAULT 'defer'
                CHECK (explicit_reminder_quiet_policy IN ('honor', 'defer')),
            notification_preview BOOLEAN NOT NULL DEFAULT FALSE,
            cycle_started_at TIMESTAMPTZ,
            allowed_contact_seconds INTEGER NOT NULL DEFAULT 0,
            last_accounted_at TIMESTAMPTZ,
            last_evaluated_slot INTEGER NOT NULL DEFAULT 0,
            last_slot_result VARCHAR(16),
            paused_until TIMESTAMPTZ,
            pause_indefinite BOOLEAN NOT NULL DEFAULT FALSE,
            last_proactive_at TIMESTAMPTZ,
            consecutive_unanswered INTEGER NOT NULL DEFAULT 0,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS chat_schedules (
            id BIGSERIAL PRIMARY KEY,
            schedule_id TEXT NOT NULL UNIQUE,
            user_id TEXT NOT NULL,
            conversation_id TEXT,
            created_by VARCHAR(24) NOT NULL
                CHECK (created_by IN ('user_request', 'echo_agent', 'system_policy')),
            schedule_type VARCHAR(16) NOT NULL
                CHECK (schedule_type IN ('once', 'daily', 'weekly')),
            intent TEXT NOT NULL,
            user_visible_label TEXT NOT NULL DEFAULT '',
            timezone TEXT NOT NULL DEFAULT 'Asia/Shanghai',
            next_run_at TIMESTAMPTZ NOT NULL,
            recurrence_rule JSONB NOT NULL DEFAULT '{}'::jsonb,
            status VARCHAR(16) NOT NULL DEFAULT 'active'
                CHECK (status IN ('active', 'paused', 'completed', 'cancelled')),
            run_count INTEGER NOT NULL DEFAULT 0,
            max_runs INTEGER,
            last_run_at TIMESTAMPTZ,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS proactive_chat_jobs (
            id BIGSERIAL PRIMARY KEY,
            job_id TEXT NOT NULL UNIQUE,
            schedule_id TEXT,
            goal_id TEXT,
            user_id TEXT NOT NULL,
            conversation_id TEXT,
            scheduled_for TIMESTAMPTZ NOT NULL,
            status VARCHAR(16) NOT NULL DEFAULT 'pending'
                CHECK (status IN ('pending', 'running', 'succeeded', 'retry_wait', 'failed', 'suppressed', 'missed')),
            attempt_count INTEGER NOT NULL DEFAULT 0,
            max_attempts INTEGER NOT NULL DEFAULT 2,
            lease_generation BIGINT NOT NULL DEFAULT 0,
            recovery_count INTEGER NOT NULL DEFAULT 0,
            max_recoveries INTEGER NOT NULL DEFAULT 5,
            legacy_status VARCHAR(24),
            legacy_claim_count INTEGER NOT NULL DEFAULT 0,
            counter_migration_version SMALLINT NOT NULL DEFAULT 0,
            attempt_count_known BOOLEAN NOT NULL DEFAULT FALSE,
            lease_expires_at TIMESTAMPTZ,
            error_code TEXT,
            message_id TEXT,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            UNIQUE(schedule_id, scheduled_for)
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS proactive_goals (
            id BIGSERIAL PRIMARY KEY,
            goal_id TEXT NOT NULL UNIQUE,
            user_id TEXT NOT NULL,
            trigger_type VARCHAR(32) NOT NULL,
            trigger_ref TEXT NOT NULL DEFAULT '',
            intent TEXT NOT NULL DEFAULT '',
            action_intent TEXT NOT NULL DEFAULT '',
            plan TEXT NOT NULL DEFAULT '',
            status VARCHAR(16) NOT NULL DEFAULT 'pending'
                CHECK (status IN ('pending', 'reported', 'failed', 'expired', 'cancelled')),
            result_status VARCHAR(16),
            result_summary TEXT NOT NULL DEFAULT '',
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            reported_at TIMESTAMPTZ
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS push_targets (
            id BIGSERIAL PRIMARY KEY,
            user_id TEXT NOT NULL,
            device_id TEXT NOT NULL,
            platform VARCHAR(24) NOT NULL,
            provider VARCHAR(24) NOT NULL DEFAULT 'getui',
            token TEXT NOT NULL,
            app_version TEXT NOT NULL DEFAULT '',
            environment TEXT NOT NULL DEFAULT '',
            locale TEXT NOT NULL DEFAULT '',
            status VARCHAR(16) NOT NULL DEFAULT 'active',
            last_seen_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            last_success_at TIMESTAMPTZ,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            UNIQUE(user_id, device_id)
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS notification_outbox (
            id BIGSERIAL PRIMARY KEY,
            notification_id TEXT NOT NULL UNIQUE,
            user_id TEXT NOT NULL,
            message_id TEXT,
            notification_type VARCHAR(32) NOT NULL,
            title TEXT NOT NULL DEFAULT 'Echo',
            body_policy VARCHAR(16) NOT NULL DEFAULT 'hidden',
            body TEXT NOT NULL DEFAULT '',
            payload JSONB NOT NULL DEFAULT '{}'::jsonb,
            status VARCHAR(16) NOT NULL DEFAULT 'pending',
            attempt_count INTEGER NOT NULL DEFAULT 0,
            next_attempt_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            last_error_code TEXT,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS app_releases (
            id BIGSERIAL PRIMARY KEY,
            release_id TEXT NOT NULL UNIQUE,
            platform VARCHAR(24) NOT NULL,
            channel VARCHAR(32) NOT NULL,
            package_name TEXT NOT NULL,
            version_name VARCHAR(80) NOT NULL,
            version_code BIGINT NOT NULL CHECK (version_code > 0),
            minimum_version_code BIGINT NOT NULL DEFAULT 1
                CHECK (minimum_version_code > 0),
            cos_object_key TEXT NOT NULL,
            sha256 CHAR(64) NOT NULL,
            size_bytes BIGINT NOT NULL CHECK (size_bytes > 0),
            release_notes JSONB NOT NULL DEFAULT '[]'::jsonb,
            mandatory BOOLEAN NOT NULL DEFAULT FALSE,
            status VARCHAR(16) NOT NULL DEFAULT 'draft'
                CHECK (status IN ('draft', 'active', 'revoked')),
            published_at TIMESTAMPTZ,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            UNIQUE(platform, channel, version_code)
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS desktop_nodes (
            id BIGSERIAL PRIMARY KEY,
            node_id TEXT NOT NULL UNIQUE,
            user_id TEXT NOT NULL,
            name TEXT NOT NULL,
            fingerprint TEXT NOT NULL DEFAULT '',
            token_hash CHAR(64) NOT NULL UNIQUE,
            capabilities JSONB NOT NULL DEFAULT '[]'::jsonb,
            owner_type VARCHAR(16) NOT NULL DEFAULT 'user'
                CHECK (owner_type IN ('user', 'echo')),
            status VARCHAR(16) NOT NULL DEFAULT 'offline'
                CHECK (status IN ('online', 'offline', 'revoked')),
            last_seen_at TIMESTAMPTZ,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS desktop_pairing_codes (
            id BIGSERIAL PRIMARY KEY,
            code_hash CHAR(64) NOT NULL UNIQUE,
            user_id TEXT NOT NULL,
            expires_at TIMESTAMPTZ NOT NULL,
            consumed_at TIMESTAMPTZ,
            attempts INTEGER NOT NULL DEFAULT 0 CHECK (attempts >= 0),
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS desktop_actions (
            id BIGSERIAL PRIMARY KEY,
            action_id TEXT NOT NULL UNIQUE,
            node_id TEXT NOT NULL,
            user_id TEXT NOT NULL,
            action TEXT NOT NULL,
            status VARCHAR(16) NOT NULL
                CHECK (status IN ('running', 'completed', 'failed', 'timed_out', 'denied')),
            error_code TEXT,
            duration_ms INTEGER,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            completed_at TIMESTAMPTZ
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS bili_scan_jobs (
            id BIGSERIAL PRIMARY KEY,
            job_id TEXT NOT NULL UNIQUE,
            user_id TEXT NOT NULL,
            conversation_id TEXT NOT NULL DEFAULT '',
            item_limit INTEGER NOT NULL DEFAULT 8 CHECK (item_limit > 0),
            chain_id TEXT NOT NULL DEFAULT '',
            round INTEGER NOT NULL DEFAULT 1 CHECK (round > 0),
            status VARCHAR(16) NOT NULL DEFAULT 'pending'
                CHECK (status IN ('pending', 'running', 'completed', 'failed')),
            attempts INTEGER NOT NULL DEFAULT 0 CHECK (attempts >= 0),
            max_attempts INTEGER NOT NULL DEFAULT 2 CHECK (max_attempts > 0),
            result JSONB,
            error TEXT,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            started_at TIMESTAMPTZ,
            finished_at TIMESTAMPTZ
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS mobile_agent_devices (
            id BIGSERIAL PRIMARY KEY,
            device_id TEXT NOT NULL UNIQUE,
            user_id TEXT NOT NULL,
            name TEXT NOT NULL,
            token_hash CHAR(64) NOT NULL UNIQUE,
            status VARCHAR(16) NOT NULL DEFAULT 'offline'
                CHECK (status IN ('online', 'offline', 'revoked')),
            last_seen_at TIMESTAMPTZ,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS mobile_agent_actions (
            id BIGSERIAL PRIMARY KEY,
            action_id TEXT NOT NULL UNIQUE,
            device_id TEXT NOT NULL,
            user_id TEXT NOT NULL,
            action TEXT NOT NULL,
            status VARCHAR(16) NOT NULL
                CHECK (status IN ('running', 'completed', 'failed', 'timed_out')),
            error_code TEXT,
            duration_ms INTEGER,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            completed_at TIMESTAMPTZ
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS mobile_agent_pairing_codes (
            id BIGSERIAL PRIMARY KEY,
            code_hash CHAR(64) NOT NULL UNIQUE,
            user_id TEXT NOT NULL,
            expires_at TIMESTAMPTZ NOT NULL,
            consumed_at TIMESTAMPTZ,
            attempts INTEGER NOT NULL DEFAULT 0 CHECK (attempts >= 0),
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS presence_states (
            user_id TEXT PRIMARY KEY,
            status VARCHAR(16) NOT NULL DEFAULT 'idle'
                CHECK (status IN ('active', 'idle', 'resting', 'sleeping', 'focused')),
            enabled BOOLEAN NOT NULL DEFAULT TRUE,
            last_user_message_at TIMESTAMPTZ,
            last_tick_at TIMESTAMPTZ,
            next_tick_at TIMESTAMPTZ,
            last_thought_at TIMESTAMPTZ,
            thought_budget_date DATE,
            thoughts_used INTEGER NOT NULL DEFAULT 0 CHECK (thoughts_used >= 0),
            last_proactive_message_at TIMESTAMPTZ,
            proactive_messages_used INTEGER NOT NULL DEFAULT 0
                CHECK (proactive_messages_used >= 0),
            proactive_budget_date DATE,
            outreach_sent_count INTEGER NOT NULL DEFAULT 0
                CHECK (outreach_sent_count >= 0),
            outreach_replied_count INTEGER NOT NULL DEFAULT 0
                CHECK (outreach_replied_count >= 0),
            consecutive_unanswered INTEGER NOT NULL DEFAULT 0
                CHECK (consecutive_unanswered >= 0),
            outreach_downshift_until TIMESTAMPTZ,
            outreach_last_counted_at TIMESTAMPTZ,
            proactive_actions_used INTEGER NOT NULL DEFAULT 0
                CHECK (proactive_actions_used >= 0),
            proactive_action_budget_date DATE,
            last_proactive_action_at TIMESTAMPTZ,
            last_decision VARCHAR(24) NOT NULL DEFAULT '',
            last_decision_reason VARCHAR(64) NOT NULL DEFAULT '',
            consecutive_skips INTEGER NOT NULL DEFAULT 0
                CHECK (consecutive_skips >= 0),
            activities_used INTEGER NOT NULL DEFAULT 0
                CHECK (activities_used >= 0),
            activity_budget_date DATE,
            last_activity_at TIMESTAMPTZ,
            consecutive_l0 INTEGER NOT NULL DEFAULT 0
                CHECK (consecutive_l0 >= 0),
            l2_used INTEGER NOT NULL DEFAULT 0
                CHECK (l2_used >= 0),
            l2_budget_date DATE,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS presence_agenda (
            id BIGSERIAL PRIMARY KEY,
            item_id TEXT NOT NULL UNIQUE,
            user_id TEXT NOT NULL,
            kind VARCHAR(24) NOT NULL,
            title TEXT NOT NULL,
            action_kind VARCHAR(24) NOT NULL DEFAULT '',
            status VARCHAR(16) NOT NULL DEFAULT 'open'
                CHECK (status IN ('open', 'done', 'skipped', 'expired')),
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            done_at TIMESTAMPTZ
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS user_profiles (
            user_id TEXT PRIMARY KEY,
            display_name VARCHAR(40) NOT NULL DEFAULT '',
            basics JSONB NOT NULL DEFAULT '{}'::jsonb,
            routine JSONB NOT NULL DEFAULT '{}'::jsonb,
            personality VARCHAR(600) NOT NULL DEFAULT '',
            communication VARCHAR(600) NOT NULL DEFAULT '',
            interests JSONB NOT NULL DEFAULT '[]'::jsonb,
            boundaries JSONB NOT NULL DEFAULT '[]'::jsonb,
            notes TEXT NOT NULL DEFAULT '',
            confidence JSONB NOT NULL DEFAULT '{}'::jsonb,
            updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS presence_thoughts (
            id BIGSERIAL PRIMARY KEY,
            thought_id TEXT NOT NULL UNIQUE,
            user_id TEXT NOT NULL,
            text TEXT NOT NULL,
            salience NUMERIC(4, 3) NOT NULL DEFAULT 0 CHECK (salience >= 0 AND salience <= 1),
            shareable BOOLEAN NOT NULL DEFAULT FALSE,
            action_intent TEXT NOT NULL DEFAULT '',
            source_memory_id TEXT NOT NULL DEFAULT '',
            source_memory_text TEXT NOT NULL DEFAULT '',
            plan TEXT NOT NULL DEFAULT '',
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS presence_events (
            id BIGSERIAL PRIMARY KEY,
            event_id TEXT NOT NULL UNIQUE,
            user_id TEXT NOT NULL,
            event_type VARCHAR(32) NOT NULL,
            detail JSONB NOT NULL DEFAULT '{}'::jsonb,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS firmware_releases (
            id BIGSERIAL PRIMARY KEY,
            release_id TEXT NOT NULL UNIQUE,
            board_type TEXT NOT NULL,
            board_variant TEXT NOT NULL DEFAULT '',
            version VARCHAR(80) NOT NULL,
            cos_object_key TEXT NOT NULL,
            sha256 CHAR(64) NOT NULL,
            size_bytes BIGINT NOT NULL CHECK (size_bytes > 0),
            release_notes JSONB NOT NULL DEFAULT '[]'::jsonb,
            status VARCHAR(16) NOT NULL DEFAULT 'draft'
                CHECK (status IN ('draft', 'active', 'revoked')),
            published_at TIMESTAMPTZ,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            UNIQUE(board_type, board_variant, version)
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS study_focus_sessions (
            session_id TEXT PRIMARY KEY,
            user_id TEXT NOT NULL,
            activity_type VARCHAR(40) NOT NULL DEFAULT '学习',
            short_goal VARCHAR(80) NOT NULL DEFAULT '',
            planned_duration_seconds INTEGER NOT NULL
                CHECK (planned_duration_seconds BETWEEN 60 AND 10800),
            actual_duration_seconds INTEGER NOT NULL DEFAULT 0
                CHECK (actual_duration_seconds BETWEEN 0 AND 10800),
            status VARCHAR(24) NOT NULL DEFAULT 'running'
                CHECK (status IN ('running', 'paused', 'completed', 'ended_early')),
            started_at TIMESTAMPTZ NOT NULL,
            ended_at TIMESTAMPTZ,
            timezone VARCHAR(80) NOT NULL DEFAULT 'UTC',
            completion_message_id BIGINT,
            completion_goal_id TEXT,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )
        """,
        "CREATE INDEX IF NOT EXISTS idx_users_user_id ON users(user_id)",
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_users_phone ON users(phone) WHERE phone IS NOT NULL",
        """
        CREATE INDEX IF NOT EXISTS idx_sms_challenges_phone_created
        ON sms_verification_challenges(phone, created_at DESC)
        """,
        """
        CREATE INDEX IF NOT EXISTS idx_sms_challenges_device_created
        ON sms_verification_challenges(device_id, created_at DESC)
        """,
        """
        CREATE INDEX IF NOT EXISTS idx_sms_challenges_expires
        ON sms_verification_challenges(expires_at)
        WHERE consumed_at IS NULL
        """,
        """
        CREATE INDEX IF NOT EXISTS idx_refresh_tokens_family
        ON auth_refresh_tokens(token_family_id)
        """,
        """
        CREATE INDEX IF NOT EXISTS idx_refresh_tokens_user_device
        ON auth_refresh_tokens(user_id, device_id, created_at DESC)
        """,
        """
        CREATE INDEX IF NOT EXISTS idx_refresh_tokens_expires
        ON auth_refresh_tokens(expires_at)
        WHERE revoked_at IS NULL
        """,
        "CREATE INDEX IF NOT EXISTS idx_devices_owner_status ON devices(owner_user_id, status, updated_at DESC)",
        "CREATE INDEX IF NOT EXISTS idx_devices_last_seen ON devices(last_seen_at DESC)",
        "CREATE INDEX IF NOT EXISTS idx_device_credentials_device_status ON device_credentials(device_id, status)",
        "CREATE INDEX IF NOT EXISTS idx_device_pairings_expires ON device_pairings(expires_at) WHERE claimed_at IS NULL",
        "CREATE INDEX IF NOT EXISTS idx_device_provisioning_sessions_expires ON device_provisioning_sessions(expires_at) WHERE consumed_at IS NULL",
        "CREATE INDEX IF NOT EXISTS idx_device_provisioning_sessions_owner ON device_provisioning_sessions(owner_user_id, created_at DESC)",
        "CREATE INDEX IF NOT EXISTS idx_speaker_profiles_owner_device ON speaker_profiles(owner_user_id, device_id, status)",
        "CREATE INDEX IF NOT EXISTS idx_device_voice_turns_device_created ON device_voice_turns(device_id, created_at DESC)",
        "CREATE INDEX IF NOT EXISTS idx_conversations_user_id ON conversations(user_id)",
        """
        CREATE INDEX IF NOT EXISTS idx_conversations_user_status_updated
        ON conversations(user_id, status, updated_at DESC)
        """,
        """
        CREATE INDEX IF NOT EXISTS idx_chat_messages_user_conversation_id
        ON chat_messages(user_id, conversation_id, id)
        """,
        """
        CREATE INDEX IF NOT EXISTS idx_chat_messages_main_chat_page
        ON chat_messages(user_id, conversation_id, visibility, id DESC)
        """,
        "CREATE INDEX IF NOT EXISTS idx_chat_messages_conversation_id ON chat_messages(conversation_id)",
        "CREATE INDEX IF NOT EXISTS idx_chat_messages_user_created ON chat_messages(user_id, created_at DESC)",
        """
        CREATE UNIQUE INDEX IF NOT EXISTS idx_chat_messages_user_client_message
        ON chat_messages(user_id, client_message_id)
        WHERE client_message_id IS NOT NULL
        """,
        """
        CREATE INDEX IF NOT EXISTS idx_study_focus_user_started
        ON study_focus_sessions(user_id, started_at DESC)
        """,
        """
        CREATE INDEX IF NOT EXISTS idx_study_focus_user_ended
        ON study_focus_sessions(user_id, ended_at DESC)
        WHERE ended_at IS NOT NULL
        """,
        """
        CREATE INDEX IF NOT EXISTS idx_chat_messages_turn_group
        ON chat_messages(agent_turn_id, reply_group_id, sequence_in_group)
        """,
        """
        CREATE INDEX IF NOT EXISTS idx_conversation_events_user_created
        ON conversation_events(user_id, created_at DESC)
        """,
        """
        CREATE INDEX IF NOT EXISTS idx_conversation_events_conversation
        ON conversation_events(conversation_id, id)
        """,
        """
        CREATE INDEX IF NOT EXISTS idx_chat_turn_jobs_due
        ON chat_turn_jobs(status, collect_until, id)
        """,
        """
        CREATE INDEX IF NOT EXISTS idx_chat_turn_jobs_user_conversation
        ON chat_turn_jobs(user_id, conversation_id, status, id)
        """,
        """
        CREATE UNIQUE INDEX IF NOT EXISTS idx_chat_turn_jobs_one_running
        ON chat_turn_jobs(conversation_id)
        WHERE status = 'running'
        """,
        "CREATE INDEX IF NOT EXISTS idx_chat_schedules_user_status_next ON chat_schedules(user_id, status, next_run_at)",
        "CREATE INDEX IF NOT EXISTS idx_proactive_jobs_due ON proactive_chat_jobs(status, scheduled_for, id)",
        "CREATE INDEX IF NOT EXISTS idx_proactive_jobs_user ON proactive_chat_jobs(user_id, created_at DESC)",
        "ALTER TABLE proactive_chat_jobs ADD COLUMN IF NOT EXISTS goal_id TEXT",
        "CREATE INDEX IF NOT EXISTS idx_proactive_jobs_goal ON proactive_chat_jobs(goal_id)",
        "CREATE INDEX IF NOT EXISTS idx_proactive_goals_user_created ON proactive_goals(user_id, created_at DESC)",
        "CREATE INDEX IF NOT EXISTS idx_proactive_goals_status ON proactive_goals(status, created_at)",
        "ALTER TABLE proactive_goals ADD COLUMN IF NOT EXISTS action_intent TEXT NOT NULL DEFAULT ''",
        "ALTER TABLE proactive_goals ADD COLUMN IF NOT EXISTS result_status VARCHAR(16)",
        "ALTER TABLE proactive_goals ADD COLUMN IF NOT EXISTS result_summary TEXT NOT NULL DEFAULT ''",
        "ALTER TABLE study_focus_sessions ADD COLUMN IF NOT EXISTS completion_goal_id TEXT",
        "CREATE INDEX IF NOT EXISTS idx_user_profiles_updated ON user_profiles(updated_at DESC)",
        "ALTER TABLE desktop_nodes ADD COLUMN IF NOT EXISTS owner_type VARCHAR(16) NOT NULL DEFAULT 'user'",
        "ALTER TABLE proactive_chat_preferences ADD COLUMN IF NOT EXISTS cycle_started_at TIMESTAMPTZ",
        "ALTER TABLE proactive_chat_preferences ADD COLUMN IF NOT EXISTS allowed_contact_seconds INTEGER NOT NULL DEFAULT 0",
        "ALTER TABLE proactive_chat_preferences ADD COLUMN IF NOT EXISTS last_accounted_at TIMESTAMPTZ",
        "ALTER TABLE proactive_chat_preferences ADD COLUMN IF NOT EXISTS last_evaluated_slot INTEGER NOT NULL DEFAULT 0",
        "ALTER TABLE proactive_chat_preferences ADD COLUMN IF NOT EXISTS last_slot_result VARCHAR(16)",
        "ALTER TABLE proactive_chat_preferences ADD COLUMN IF NOT EXISTS paused_until TIMESTAMPTZ",
        "ALTER TABLE proactive_chat_preferences ADD COLUMN IF NOT EXISTS pause_indefinite BOOLEAN NOT NULL DEFAULT FALSE",
        "ALTER TABLE proactive_chat_preferences ADD COLUMN IF NOT EXISTS proactivity_level VARCHAR(16) NOT NULL DEFAULT 'standard'",
        "ALTER TABLE proactive_chat_preferences DROP COLUMN IF EXISTS proactive_count",
        "ALTER TABLE proactive_chat_preferences DROP COLUMN IF EXISTS window_started_at",
        "ALTER TABLE push_targets ALTER COLUMN provider SET DEFAULT 'getui'",
        "CREATE INDEX IF NOT EXISTS idx_push_targets_user_status ON push_targets(user_id, status)",
        "CREATE INDEX IF NOT EXISTS idx_notification_outbox_due ON notification_outbox(status, next_attempt_at, id)",
        "CREATE INDEX IF NOT EXISTS idx_user_memories_user_id ON user_memories(user_id)",
        "CREATE INDEX IF NOT EXISTS idx_user_memories_user_status ON user_memories(user_id, status)",
        """
        CREATE INDEX IF NOT EXISTS idx_user_memories_user_status_type
        ON user_memories(user_id, status, memory_type)
        """,
        "CREATE INDEX IF NOT EXISTS idx_user_memories_source_message_id ON user_memories(source_message_id)",
        "CREATE INDEX IF NOT EXISTS idx_user_personas_updated_at ON user_personas(updated_at DESC)",
        "ALTER TABLE relationship_states ADD COLUMN IF NOT EXISTS reset_epoch BIGINT NOT NULL DEFAULT 0",
        "ALTER TABLE relationship_states ADD COLUMN IF NOT EXISTS affection INTEGER NOT NULL DEFAULT 1 CHECK (affection BETWEEN 1 AND 1000)",
        "ALTER TABLE relationship_states ADD COLUMN IF NOT EXISTS affection_updated_at TIMESTAMPTZ",
        "UPDATE relationship_states SET stage = CASE "
        "WHEN stage = 'trusted' THEN 'ambiguous' "
        "WHEN stage = 'close' THEN 'lover' "
        "ELSE stage END "
        "WHERE stage IN ('trusted', 'close')",
        "ALTER TABLE relationship_states ALTER COLUMN schema_version SET DEFAULT 3",
        "UPDATE relationship_states SET schema_version = 3 WHERE schema_version < 3",
        "CREATE INDEX IF NOT EXISTS idx_relationship_states_stage ON relationship_states(stage)",
        "CREATE INDEX IF NOT EXISTS idx_relationship_states_updated_at ON relationship_states(updated_at DESC)",
        "CREATE INDEX IF NOT EXISTS idx_relationship_events_user_created ON relationship_events(user_id, created_at DESC)",
        "CREATE INDEX IF NOT EXISTS idx_relationship_events_user_type ON relationship_events(user_id, event_type)",
        """
        CREATE TABLE IF NOT EXISTS relationship_stage_requests (
            id BIGSERIAL PRIMARY KEY,
            request_id TEXT NOT NULL UNIQUE,
            user_id TEXT NOT NULL,
            target_stage VARCHAR(16) NOT NULL
                CHECK (target_stage IN ('familiar', 'ambiguous', 'lover', 'beloved')),
            status VARCHAR(16) NOT NULL DEFAULT 'pending'
                CHECK (status IN ('pending', 'accepted', 'declined', 'deferred', 'expired', 'cancelled')),
            conversation_id TEXT,
            agent_turn_id TEXT,
            evidence TEXT NOT NULL DEFAULT '',
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            resolved_at TIMESTAMPTZ,
            expires_at TIMESTAMPTZ NOT NULL,
            cooldown_until TIMESTAMPTZ
        )
        """,
        """
        CREATE UNIQUE INDEX IF NOT EXISTS idx_relationship_stage_requests_pending
        ON relationship_stage_requests(user_id)
        WHERE status = 'pending'
        """,
        """
        CREATE INDEX IF NOT EXISTS idx_relationship_stage_requests_user_status
        ON relationship_stage_requests(user_id, status, created_at DESC)
        """,
        "CREATE INDEX IF NOT EXISTS idx_memory_embeddings_memory_id ON memory_embeddings(memory_id)",
        "CREATE INDEX IF NOT EXISTS idx_memory_embeddings_user_id ON memory_embeddings(user_id)",
        """
        CREATE INDEX IF NOT EXISTS idx_memory_embeddings_user_model
        ON memory_embeddings(user_id, embedding_model)
        """,
        """
        CREATE INDEX IF NOT EXISTS idx_background_jobs_status_type
        ON background_jobs(status, job_type, id)
        """,
        "CREATE INDEX IF NOT EXISTS idx_background_jobs_type_created ON background_jobs(job_type, created_at)",
        "CREATE INDEX IF NOT EXISTS idx_voice_files_user_created ON voice_files(user_id, created_at DESC)",
        "CREATE INDEX IF NOT EXISTS idx_voice_files_status_expires ON voice_files(status, expires_at)",
        "CREATE INDEX IF NOT EXISTS idx_agent_runs_user_created ON agent_runs(user_id, created_at DESC)",
        "CREATE INDEX IF NOT EXISTS idx_agent_runs_status_created ON agent_runs(status, created_at)",
        """
        CREATE INDEX IF NOT EXISTS idx_agent_runs_status_started
        ON agent_runs(status, started_at)
        """,
        """
        CREATE INDEX IF NOT EXISTS idx_agent_runs_owner
        ON agent_runs(owner_kind, owner_ref)
        """,
        "CREATE INDEX IF NOT EXISTS idx_agent_tool_calls_run_created ON agent_tool_calls(run_id, created_at)",
        "CREATE INDEX IF NOT EXISTS idx_daily_letters_user_published ON daily_letters(user_id, published_at DESC)",
        "CREATE INDEX IF NOT EXISTS idx_daily_letters_status_scheduled ON daily_letters(status, scheduled_at)",
        "CREATE INDEX IF NOT EXISTS idx_daily_letters_status_publish ON daily_letters(status, publish_at)",
        "CREATE INDEX IF NOT EXISTS idx_stickers_owner_status ON stickers(owner_user_id, status, created_at DESC)",
        "CREATE INDEX IF NOT EXISTS idx_stickers_hash ON stickers(perceptual_hash)",
        """
        CREATE INDEX IF NOT EXISTS idx_sticker_embeddings_model
        ON sticker_embeddings(embedding_model)
        """,
        "ALTER TABLE stickers ADD COLUMN IF NOT EXISTS priority INTEGER NOT NULL DEFAULT 100",
        """
        CREATE INDEX IF NOT EXISTS idx_stickers_echo_priority
        ON stickers(owner_type, status, priority DESC, created_at DESC)
        """,
        "CREATE INDEX IF NOT EXISTS idx_sticker_jobs_status_created ON sticker_generation_jobs(status, created_at)",
        "CREATE INDEX IF NOT EXISTS idx_chat_attachments_message ON chat_message_attachments(message_id, position)",
        "CREATE INDEX IF NOT EXISTS idx_chat_request_results_updated ON chat_request_results(status, updated_at)",
        """
        CREATE INDEX IF NOT EXISTS idx_app_releases_latest
        ON app_releases(platform, channel, version_code DESC)
        WHERE status='active'
        """,
        "ALTER TABLE desktop_nodes ADD COLUMN IF NOT EXISTS fingerprint TEXT NOT NULL DEFAULT ''",
        "ALTER TABLE presence_states ADD COLUMN IF NOT EXISTS "
        "last_proactive_message_at TIMESTAMPTZ",
        "ALTER TABLE presence_states ADD COLUMN IF NOT EXISTS proactive_messages_used "
        "INTEGER NOT NULL DEFAULT 0",
        "ALTER TABLE presence_states ADD COLUMN IF NOT EXISTS proactive_budget_date DATE",
        "ALTER TABLE presence_states ADD COLUMN IF NOT EXISTS outreach_sent_count "
        "INTEGER NOT NULL DEFAULT 0",
        "ALTER TABLE presence_states ADD COLUMN IF NOT EXISTS outreach_replied_count "
        "INTEGER NOT NULL DEFAULT 0",
        "ALTER TABLE presence_states ADD COLUMN IF NOT EXISTS consecutive_unanswered "
        "INTEGER NOT NULL DEFAULT 0",
        "ALTER TABLE presence_states ADD COLUMN IF NOT EXISTS outreach_downshift_until "
        "TIMESTAMPTZ",
        "ALTER TABLE presence_states ADD COLUMN IF NOT EXISTS outreach_last_counted_at "
        "TIMESTAMPTZ",
        "ALTER TABLE presence_states ADD COLUMN IF NOT EXISTS proactive_actions_used "
        "INTEGER NOT NULL DEFAULT 0",
        "ALTER TABLE presence_states ADD COLUMN IF NOT EXISTS proactive_action_budget_date "
        "DATE",
        "ALTER TABLE presence_states ADD COLUMN IF NOT EXISTS last_proactive_action_at "
        "TIMESTAMPTZ",
        "CREATE INDEX IF NOT EXISTS idx_desktop_nodes_user_status "
        "ON desktop_nodes(user_id, status, last_seen_at DESC)",
        "CREATE INDEX IF NOT EXISTS idx_desktop_pairing_codes_expires "
        "ON desktop_pairing_codes(expires_at) WHERE consumed_at IS NULL",
        "CREATE INDEX IF NOT EXISTS idx_desktop_actions_user_created "
        "ON desktop_actions(user_id, created_at DESC)",
        "CREATE INDEX IF NOT EXISTS idx_bili_scan_jobs_status "
        "ON bili_scan_jobs(status, id)",
        "CREATE INDEX IF NOT EXISTS idx_bili_scan_jobs_user_created "
        "ON bili_scan_jobs(user_id, created_at DESC)",
        "ALTER TABLE bili_scan_jobs ADD COLUMN IF NOT EXISTS chain_id "
        "TEXT NOT NULL DEFAULT ''",
        "ALTER TABLE bili_scan_jobs ADD COLUMN IF NOT EXISTS round "
        "INTEGER NOT NULL DEFAULT 1",
        "ALTER TABLE presence_states ADD COLUMN IF NOT EXISTS next_tick_at "
        "TIMESTAMPTZ",
        "ALTER TABLE presence_thoughts ADD COLUMN IF NOT EXISTS plan "
        "TEXT NOT NULL DEFAULT ''",
        "ALTER TABLE proactive_goals ADD COLUMN IF NOT EXISTS plan "
        "TEXT NOT NULL DEFAULT ''",
        "ALTER TABLE presence_states ADD COLUMN IF NOT EXISTS consecutive_skips "
        "INTEGER NOT NULL DEFAULT 0",
        "ALTER TABLE presence_states ADD COLUMN IF NOT EXISTS activities_used "
        "INTEGER NOT NULL DEFAULT 0",
        "ALTER TABLE presence_states ADD COLUMN IF NOT EXISTS activity_budget_date "
        "DATE",
        "ALTER TABLE presence_states ADD COLUMN IF NOT EXISTS last_activity_at "
        "TIMESTAMPTZ",
        "ALTER TABLE presence_states ADD COLUMN IF NOT EXISTS consecutive_l0 "
        "INTEGER NOT NULL DEFAULT 0",
        "ALTER TABLE presence_states ADD COLUMN IF NOT EXISTS l2_used "
        "INTEGER NOT NULL DEFAULT 0",
        "ALTER TABLE presence_states ADD COLUMN IF NOT EXISTS l2_budget_date DATE",
        "ALTER TABLE proactive_chat_preferences ALTER COLUMN enabled SET DEFAULT TRUE",
        "ALTER TABLE proactive_chat_preferences ALTER COLUMN allow_spontaneous_chat "
        "SET DEFAULT TRUE",
        "CREATE INDEX IF NOT EXISTS idx_presence_agenda_user_status "
        "ON presence_agenda(user_id, status, id)",
        "CREATE INDEX IF NOT EXISTS idx_mobile_agent_devices_user_status "
        "ON mobile_agent_devices(user_id, status, last_seen_at DESC)",
        "CREATE INDEX IF NOT EXISTS idx_mobile_agent_pairing_expires "
        "ON mobile_agent_pairing_codes(expires_at) WHERE consumed_at IS NULL",
        "CREATE INDEX IF NOT EXISTS idx_mobile_agent_actions_user_created "
        "ON mobile_agent_actions(user_id, created_at DESC)",
        "CREATE INDEX IF NOT EXISTS idx_presence_thoughts_user_created "
        "ON presence_thoughts(user_id, created_at DESC)",
        "CREATE INDEX IF NOT EXISTS idx_presence_events_user_created "
        "ON presence_events(user_id, created_at DESC)",
        """
        CREATE INDEX IF NOT EXISTS idx_firmware_releases_latest
        ON firmware_releases(board_type, board_variant, version DESC)
        WHERE status='active'
        """,
        # 增量列：必须放在 proactive_chat_jobs 的 CREATE TABLE 之后，空库初始化才不会先 ALTER 后建表。
        "ALTER TABLE proactive_chat_jobs ADD COLUMN IF NOT EXISTS agent_run_id TEXT",
        (
            "CREATE INDEX IF NOT EXISTS idx_proactive_chat_jobs_run "
            "ON proactive_chat_jobs(agent_run_id)"
        ),
        *a1_fencing_statements,
    ]


def build_postgres_schema_text(vector_dimension: int | None = None) -> str:
    return (
        ";\n\n".join(statement.strip() for statement in build_postgres_schema_sql(vector_dimension))
        + ";\n"
    )


def init_db(
    database_url: str | None = None,
    vector_dimension: int | None = None,
) -> None:
    """Initialize the PostgreSQL + pgvector schema.

    A1 门禁：全新库直接初始化并写完成标记；旧库必须先完成迁移，
    否则抛 ``MigrationRequiredError``；迁移窗口内抛 ``MigrationInProgressError``。
    预检发生在任何 DDL 之前，旧库不会因进程启动而被自动改表。
    """
    with transaction(database_url) as conn, conn.cursor() as cursor:
        mode = prepare_schema_startup(cursor)
        for statement in build_postgres_schema_sql(vector_dimension):
            cursor.execute(statement)
        ensure_a2_delivery_status_check(cursor)
        if mode == "new_database":
            cursor.execute(
                "INSERT INTO schema_migrations (version) VALUES (%s) "
                "ON CONFLICT (version) DO NOTHING",
                (A1_MIGRATION_VERSION,),
            )


A2_DELIVERY_STATUS_CHECK_NAME = "outbound_deliveries_status_check"
A2_DELIVERY_STATUS_CHECK_SQL = (
    "ALTER TABLE outbound_deliveries ADD CONSTRAINT "
    "outbound_deliveries_status_check "
    "CHECK (status IN ('pending','sending','submitted','delivered','unknown','retry','failed'))"
)


def ensure_a2_delivery_status_check(cursor) -> None:
    """A2：把 outbound_deliveries 的 status CHECK 幂等扩展到 submitted。

    只扩展状态枚举，不动任何数据行；已包含 submitted（新建库或已迁移）时不做 DDL。
    旧库里 A1 留下的 CHECK 只允许 unknown 而没有 submitted，这里替换它。
    """
    cursor.execute(
        """
        SELECT c.conname, pg_get_constraintdef(c.oid) AS definition
        FROM pg_constraint c
        JOIN pg_class t ON t.oid = c.conrelid
        WHERE t.relname = 'outbound_deliveries'
          AND c.contype = 'c'
          AND position('status' in pg_get_constraintdef(c.oid)) > 0
        """
    )
    constraints = [
        (
            str(row["conname"] if isinstance(row, dict) else row[0]),
            str(row["definition"] if isinstance(row, dict) else row[1]),
        )
        for row in cursor.fetchall()
    ]
    status_checks = [
        (name, definition)
        for name, definition in constraints
        if "'pending'" in definition and "'delivered'" in definition
    ]
    if status_checks and all("'submitted'" in definition for _, definition in status_checks):
        return
    for name, _definition in status_checks:
        cursor.execute(
            sql.SQL("ALTER TABLE outbound_deliveries DROP CONSTRAINT {}").format(
                sql.Identifier(name)
            )
        )
    cursor.execute(A2_DELIVERY_STATUS_CHECK_SQL)
