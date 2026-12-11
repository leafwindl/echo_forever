-- Echo Gateway v1 清理 + 迁移（单事务）
--
-- 设计要点：
--   1. 清理、DDL、版本登记在同一个事务里，任一步失败整体回滚；
--   2. 所有门禁都在事务内、首次删除之前，异常直接中止，不会出现「检查失败但已删数据」；
--   3. 首行强制 psql 遇错停止，不依赖调用方加 -v ON_ERROR_STOP=1；
--   4. 重跑时先撞版本表或列名检查，绝不会先删掉迁移后新增的消息。
--
-- 执行前提：
--   * 已停服（APP 同步、APP 队列、微信入站、设备语音、proactive、B 站扫描、presence）；
--   * 已在停写确认后重新取得并校验过可恢复的 pg_dump 备份；
--   * 必须用 psql 执行本文件（`\set` 是 psql 元命令）。
--
-- 用法：psql -U <user> -d <db> -f gateway_v1_migrate.sql

\set ON_ERROR_STOP on

BEGIN;

-- 0) 版本表
CREATE TABLE IF NOT EXISTS schema_migrations (
    version TEXT PRIMARY KEY,
    applied_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- 1) 门禁：全部在删除之前
DO $$
DECLARE
    active_notifications int;
    active_turns int;
BEGIN
    IF EXISTS (SELECT 1 FROM schema_migrations WHERE version = 'gateway-v1') THEN
        RAISE EXCEPTION 'gateway-v1 already applied; refusing to touch data again';
    END IF;

    IF NOT EXISTS (
        SELECT 1 FROM information_schema.columns
        WHERE table_name = 'chat_messages' AND column_name = 'channel'
    ) THEN
        RAISE EXCEPTION 'chat_messages.channel not found; database already migrated';
    END IF;

    -- 注意：不在这里校验旧 channel 取值。清理与 DDL 在同一事务内，
    -- 清理会先清空整表，旧值不可能残留；若真有残留，加 CHECK 会失败并整体回滚。

    -- 未完成的通知：pending / retry_wait / sending 都是 Worker 仍可能处理的状态。
    SELECT count(1) INTO active_notifications
    FROM notification_outbox
    WHERE status IN ('pending', 'retry_wait', 'sending');
    IF active_notifications > 0 THEN
        RAISE EXCEPTION 'notification_outbox still has % unfinished rows', active_notifications;
    END IF;

    SELECT count(1) INTO active_turns
    FROM chat_turn_jobs
    WHERE status IN ('collecting', 'queued', 'running');
    IF active_turns > 0 THEN
        RAISE EXCEPTION 'chat_turn_jobs still has % active turns', active_turns;
    END IF;
END $$;

-- 2) 清理前统计
SELECT 'chat_messages' AS table_name, count(1) AS rows FROM chat_messages
UNION ALL SELECT 'chat_message_attachments', count(1) FROM chat_message_attachments
UNION ALL SELECT 'conversation_events', count(1) FROM conversation_events
UNION ALL SELECT 'chat_turn_jobs', count(1) FROM chat_turn_jobs
UNION ALL SELECT 'device_voice_turns', count(1) FROM device_voice_turns
UNION ALL SELECT 'chat_request_results', count(1) FROM chat_request_results
UNION ALL SELECT 'notification_outbox', count(1) FROM notification_outbox
UNION ALL SELECT 'bili_scan_jobs', count(1) FROM bili_scan_jobs;

-- 3) 清理
-- 按 chat_messages.id（数字主键）关联、且没有外键保护的表
DELETE FROM chat_turn_jobs;
DELETE FROM device_voice_turns;

-- 消息本体
DELETE FROM chat_message_attachments;
DELETE FROM conversation_events;
DELETE FROM chat_messages;

-- 幂等结果缓存：response_payload 里存着已删除的回复，重试会直接返回旧结果。
DELETE FROM chat_request_results;

-- 终态通知与已完成扫描任务
DELETE FROM notification_outbox
WHERE status IN ('sent', 'failed', 'discarded', 'invalid');
DELETE FROM bili_scan_jobs WHERE status IN ('completed', 'failed');

-- 保留业务记录，断开指向已删除消息的引用
UPDATE user_memories SET source_message_id = NULL WHERE source_message_id IS NOT NULL;
UPDATE relationship_events SET source_message_id = NULL WHERE source_message_id IS NOT NULL;
UPDATE study_focus_sessions SET completion_message_id = NULL
WHERE completion_message_id IS NOT NULL;
UPDATE proactive_chat_jobs SET message_id = NULL WHERE message_id IS NOT NULL;
UPDATE daily_letters SET source_message_ids = '[]'::jsonb
WHERE source_message_ids IS NOT NULL AND source_message_ids <> '[]'::jsonb;
UPDATE conversations SET summary = '', summary_message_id = 0;

-- 4) 结构迁移
ALTER TABLE chat_messages RENAME COLUMN channel TO conversation_channel;
ALTER TABLE chat_messages RENAME COLUMN source TO producer;

ALTER TABLE chat_messages ALTER COLUMN conversation_channel DROP NOT NULL;
ALTER TABLE chat_messages ALTER COLUMN conversation_channel DROP DEFAULT;
ALTER TABLE chat_messages ALTER COLUMN producer DROP DEFAULT;
ALTER TABLE chat_messages ALTER COLUMN producer SET NOT NULL;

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

CREATE INDEX IF NOT EXISTS idx_chat_messages_user_channel_id
    ON chat_messages (user_id, conversation_channel, id);

-- 5) 版本登记
INSERT INTO schema_migrations (version) VALUES ('gateway-v1');

COMMIT;

-- 6) 清理后统计（事务外，仅展示）
SELECT 'chat_messages' AS table_name, count(1) AS rows FROM chat_messages
UNION ALL SELECT 'chat_message_attachments', count(1) FROM chat_message_attachments
UNION ALL SELECT 'conversation_events', count(1) FROM conversation_events
UNION ALL SELECT 'chat_turn_jobs', count(1) FROM chat_turn_jobs
UNION ALL SELECT 'device_voice_turns', count(1) FROM device_voice_turns
UNION ALL SELECT 'chat_request_results', count(1) FROM chat_request_results
UNION ALL SELECT 'notification_outbox', count(1) FROM notification_outbox
UNION ALL SELECT 'bili_scan_jobs', count(1) FROM bili_scan_jobs;

-- 回滚：
--   * 结构层可逆（DROP CONSTRAINT / RENAME 回原列名），但只能恢复到迁移前；
--   * 消息数据不可逆，只能从备份恢复；
--   * 回滚后必须同时回退代码到迁移前版本。
--
-- 注意：chat_message_attachments 的 COS 对象不会随记录删除，需单独清理（暂缓）。
