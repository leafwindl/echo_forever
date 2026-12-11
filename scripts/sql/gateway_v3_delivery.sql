-- Echo Gateway v3：独立投递记录
--
-- 目的：回复与待投递记录同事务提交，投递使用独立状态与租约，
--       进程中断后仍由投递 worker 接手，不依赖生成队列的租约回收。
--
-- 用法：psql -U echo -d echo -f gateway_v3_delivery.sql

\set ON_ERROR_STOP on

BEGIN;

CREATE TABLE IF NOT EXISTS schema_migrations (
    version TEXT PRIMARY KEY,
    applied_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM schema_migrations WHERE version = 'gateway-v3') THEN
        RAISE EXCEPTION 'gateway-v3 already applied';
    END IF;
END $$;

CREATE TABLE IF NOT EXISTS outbound_deliveries (
    delivery_id TEXT PRIMARY KEY,
    turn_id TEXT NOT NULL,
    user_id TEXT NOT NULL,
    channel VARCHAR(24) NOT NULL,
    reply_group_id TEXT NOT NULL,
    status VARCHAR(16) NOT NULL DEFAULT 'pending'
        CHECK (status IN ('pending', 'sending', 'delivered', 'retry', 'failed')),
    attempt_count INTEGER NOT NULL DEFAULT 0 CHECK (attempt_count >= 0),
    max_attempts INTEGER NOT NULL DEFAULT 5 CHECK (max_attempts > 0),
    next_attempt_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    lease_expires_at TIMESTAMPTZ,
    last_error TEXT,
    delivered_at TIMESTAMPTZ,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE(turn_id, channel)
);

CREATE INDEX IF NOT EXISTS idx_outbound_deliveries_due
    ON outbound_deliveries (status, next_attempt_at);

INSERT INTO schema_migrations (version) VALUES ('gateway-v3');

COMMIT;

-- 校验
SELECT version FROM schema_migrations ORDER BY version;
SELECT count(1) AS deliveries FROM outbound_deliveries;

-- 回滚（仅结构层，会丢失待投递记录）：
--   DROP TABLE IF EXISTS outbound_deliveries;
--   DELETE FROM schema_migrations WHERE version = 'gateway-v3';
