-- Echo Gateway v2：批次按渠道隔离 + 投递失败可重试
--
-- 变更：
--   1. chat_turn_jobs 增加 channel，APP 与微信不再合并进同一批；
--   2. status 允许 delivery_failed，回复已落库但渠道发送失败时进入该状态等待重投。
--
-- 用法：psql -U echo -d echo -f gateway_v2_channel.sql

\set ON_ERROR_STOP on

BEGIN;

CREATE TABLE IF NOT EXISTS schema_migrations (
    version TEXT PRIMARY KEY,
    applied_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM schema_migrations WHERE version = 'gateway-v2') THEN
        RAISE EXCEPTION 'gateway-v2 already applied';
    END IF;
END $$;

-- 1) 批次渠道
ALTER TABLE chat_turn_jobs ADD COLUMN IF NOT EXISTS channel VARCHAR(24);
UPDATE chat_turn_jobs SET channel = 'app_chat' WHERE channel IS NULL;
ALTER TABLE chat_turn_jobs ALTER COLUMN channel SET NOT NULL;

-- 2) 状态枚举增加 delivery_failed
ALTER TABLE chat_turn_jobs DROP CONSTRAINT IF EXISTS chat_turn_jobs_status_check;
ALTER TABLE chat_turn_jobs
    ADD CONSTRAINT chat_turn_jobs_status_check
    CHECK (status IN (
        'collecting', 'queued', 'running', 'completed',
        'delivery_failed', 'failed', 'cancelled'
    ));

-- 3) 版本登记
INSERT INTO schema_migrations (version) VALUES ('gateway-v2');

COMMIT;

-- 校验
SELECT version FROM schema_migrations ORDER BY version;
SELECT column_name, is_nullable FROM information_schema.columns
WHERE table_name = 'chat_turn_jobs' AND column_name = 'channel';

-- 回滚（仅结构层）：
--   ALTER TABLE chat_turn_jobs DROP COLUMN IF EXISTS channel;
--   ALTER TABLE chat_turn_jobs DROP CONSTRAINT IF EXISTS chat_turn_jobs_status_check;
--   ALTER TABLE chat_turn_jobs ADD CONSTRAINT chat_turn_jobs_status_check
--     CHECK (status IN ('collecting','queued','running','completed','failed','cancelled'));
--   DELETE FROM schema_migrations WHERE version = 'gateway-v2';
