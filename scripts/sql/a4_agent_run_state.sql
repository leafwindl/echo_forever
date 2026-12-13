-- Echo A4：Agent Run 状态机（不含租约）
--
-- 目的：让 agent_runs 具备完整生命周期（状态、取消、预算、心跳、执行归属），
--       并解决服务重启后 Run 永久 running 的问题。
--
-- 重要约束：
--   * 只记录执行事实，不拥有租约：不新增 lease_generation / lease_expires_at；
--   * heartbeat_at 仅用于观测告警，不作为 reclaim 依据；
--   * 增量迁移，不重建表、不删除现有数据。
--
-- 用法（隔离库演练后再上生产）：
--   psql -U echo -d <db> -f a4_agent_run_state.sql
--
-- 前置：先停止所有 claim 型 worker（chat turn / proactive job / delivery），
--       避免旧代码在迁移窗口继续写入。

\set ON_ERROR_STOP on

BEGIN;

CREATE TABLE IF NOT EXISTS schema_migrations (
    version TEXT PRIMARY KEY,
    applied_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- 1. 前置统计：迁移前先看清现有 status 分布。
--    若出现 CHECK 未覆盖的值，本脚本最后 VALIDATE 会失败并回滚，不会留下半迁移状态。
DO $$
DECLARE
    bad_count INTEGER;
BEGIN
    SELECT count(1) INTO bad_count
    FROM agent_runs
    WHERE status NOT IN (
        'pending', 'running', 'completed', 'failed',
        'cancelled', 'timed_out', 'blocked'
    );
    IF bad_count > 0 THEN
        RAISE NOTICE 'agent_runs has % rows with unknown status; fix them before migration', bad_count;
    END IF;
END $$;

-- 2. 执行事实字段（增量）
ALTER TABLE agent_runs ADD COLUMN IF NOT EXISTS cancel_reason TEXT;
ALTER TABLE agent_runs ADD COLUMN IF NOT EXISTS budget_json JSONB NOT NULL DEFAULT '{}'::jsonb;
ALTER TABLE agent_runs ADD COLUMN IF NOT EXISTS heartbeat_at TIMESTAMPTZ;
ALTER TABLE agent_runs ADD COLUMN IF NOT EXISTS owner_ref TEXT;
ALTER TABLE agent_runs ADD COLUMN IF NOT EXISTS owner_kind VARCHAR(16);

-- Proactive 与 Chat 对称：领取时原子写入 Run 归属。
-- 用 to_regclass 守卫：允许在尚未建该表的库上重复执行，不因缺表而中止整个迁移。
DO $$
BEGIN
    IF to_regclass('proactive_chat_jobs') IS NOT NULL THEN
        ALTER TABLE proactive_chat_jobs ADD COLUMN IF NOT EXISTS agent_run_id TEXT;
        EXECUTE 'CREATE INDEX IF NOT EXISTS idx_proactive_chat_jobs_run '
                'ON proactive_chat_jobs(agent_run_id)';
    END IF;
END $$;

-- 3. 状态 CHECK（先 NOT VALID，校验通过后再 VALIDATE；重复执行安全）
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
END $$;

ALTER TABLE agent_runs VALIDATE CONSTRAINT agent_runs_status_check;

-- 4. 索引：启动收敛扫 running；按归属反查
CREATE INDEX IF NOT EXISTS idx_agent_runs_status_started
    ON agent_runs(status, started_at);
CREATE INDEX IF NOT EXISTS idx_agent_runs_owner
    ON agent_runs(owner_kind, owner_ref);

INSERT INTO schema_migrations (version) VALUES ('a4-agent-run-state')
ON CONFLICT (version) DO NOTHING;

COMMIT;

-- 校验
SELECT version FROM schema_migrations ORDER BY version;
SELECT status, count(1) FROM agent_runs GROUP BY status ORDER BY status;
SELECT count(1) AS agent_runs_total FROM agent_runs;

-- 回滚（结构层；数据迁移本身只加列，不丢业务数据）
-- 不允许在回滚时删除 agent_runs 行：
--   ALTER TABLE agent_runs DROP CONSTRAINT IF EXISTS agent_runs_status_check;
--   DROP INDEX IF EXISTS idx_agent_runs_status_started;
--   DROP INDEX IF EXISTS idx_agent_runs_owner;
--   ALTER TABLE agent_runs DROP COLUMN IF EXISTS cancel_reason;
--   ALTER TABLE agent_runs DROP COLUMN IF EXISTS budget_json;
--   ALTER TABLE agent_runs DROP COLUMN IF EXISTS heartbeat_at;
--   ALTER TABLE agent_runs DROP COLUMN IF EXISTS owner_ref;
--   ALTER TABLE agent_runs DROP COLUMN IF EXISTS owner_kind;
--   DROP INDEX IF EXISTS idx_proactive_chat_jobs_run;
--   ALTER TABLE proactive_chat_jobs DROP COLUMN IF EXISTS agent_run_id;
--   DELETE FROM schema_migrations WHERE version = 'a4-agent-run-state';
