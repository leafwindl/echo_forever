-- Echo Gateway v1 结构迁移
-- 用途：把 chat_messages.channel 改为 conversation_channel，source 改为 producer，
--       并加上取值约束。
-- 执行前提：必须先执行 gateway_v1_cleanup.sql。
--   旧数据中存在 'bili' / 'presence_action' 等不在新枚举内的值，
--   未清理就加 CHECK 会直接失败。
-- 本脚本只执行一次，由 schema_migrations 记录版本，不保证可重复执行。

BEGIN;

-- 0) 迁移版本表与重复执行保护
CREATE TABLE IF NOT EXISTS schema_migrations (
    version TEXT PRIMARY KEY,
    applied_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM schema_migrations WHERE version = 'gateway-v1') THEN
        RAISE EXCEPTION 'gateway-v1 already applied';
    END IF;
    IF NOT EXISTS (
        SELECT 1 FROM information_schema.columns
        WHERE table_name = 'chat_messages' AND column_name = 'channel'
    ) THEN
        RAISE EXCEPTION 'chat_messages.channel not found; nothing to migrate';
    END IF;
    -- 未清理就加 CHECK 会因 bili / presence_action 等旧值失败，提前给出明确报错。
    IF EXISTS (
        SELECT 1 FROM chat_messages
        WHERE channel IS NOT NULL
          AND channel NOT IN ('app_chat', 'wechat', 'douyin', 'device_voice')
    ) THEN
        RAISE EXCEPTION 'chat_messages still has legacy channel values; run cleanup first';
    END IF;
END $$;

-- 1) 重命名列
ALTER TABLE chat_messages RENAME COLUMN channel TO conversation_channel;
ALTER TABLE chat_messages RENAME COLUMN source TO producer;

-- 2) 去掉旧默认值与 NOT NULL
ALTER TABLE chat_messages ALTER COLUMN conversation_channel DROP NOT NULL;
ALTER TABLE chat_messages ALTER COLUMN conversation_channel DROP DEFAULT;
ALTER TABLE chat_messages ALTER COLUMN producer DROP DEFAULT;
ALTER TABLE chat_messages ALTER COLUMN producer SET NOT NULL;

-- 3) 取值约束
ALTER TABLE chat_messages
    ADD CONSTRAINT chat_messages_conversation_channel_check
    CHECK (
        conversation_channel IS NULL
        OR conversation_channel IN ('app_chat', 'wechat', 'douyin', 'device_voice')
    );

ALTER TABLE chat_messages
    ADD CONSTRAINT chat_messages_producer_check
    CHECK (
        producer IN ('inbound', 'agent', 'proactive', 'bili_worker', 'presence', 'system')
    );

-- 4) 检索索引（阶段 2 使用，成本低，随迁移一起建）
CREATE INDEX IF NOT EXISTS idx_chat_messages_user_channel_id
    ON chat_messages (user_id, conversation_channel, id);

-- 5) 记录版本
INSERT INTO schema_migrations (version) VALUES ('gateway-v1') ON CONFLICT (version) DO NOTHING;

COMMIT;

-- 回滚（仅结构层，且必须在清空历史之前才有意义）：
--   ALTER TABLE chat_messages DROP CONSTRAINT IF EXISTS chat_messages_producer_check;
--   ALTER TABLE chat_messages DROP CONSTRAINT IF EXISTS chat_messages_conversation_channel_check;
--   ALTER TABLE chat_messages RENAME COLUMN producer TO source;
--   ALTER TABLE chat_messages RENAME COLUMN conversation_channel TO channel;
--   并回退代码版本。
