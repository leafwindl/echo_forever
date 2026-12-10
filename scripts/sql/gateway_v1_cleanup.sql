-- Echo Gateway v1 历史数据清理
-- 用途：清空测试阶段的聊天历史，为 conversation_channel / producer 迁移做准备。
-- 执行前提：
--   1. 已完成 pg_dump 备份；
--   2. 已停止 chat worker / proactive worker / bili scan worker / presence worker（或整体停服）；
--   3. 已确认无需保留任何测试消息。
-- 本脚本不删除长期配置表（users、personas、relationship、devices、stickers 等）。
-- 若 notification_outbox 仍有 pending/running，脚本会中止。

-- 1) 前置检查：有待处理通知则中止
DO $$
DECLARE pending_count int;
BEGIN
    SELECT count(1) INTO pending_count
    FROM notification_outbox
    WHERE status IN ('pending', 'running');
    IF pending_count > 0 THEN
        RAISE EXCEPTION 'notification_outbox still has % pending/running rows; confirm manually before cleanup', pending_count;
    END IF;
END $$;

-- 2) 清理前行数
SELECT 'chat_messages' AS table_name, count(1) AS rows FROM chat_messages
UNION ALL SELECT 'chat_message_attachments', count(1) FROM chat_message_attachments
UNION ALL SELECT 'conversation_events', count(1) FROM conversation_events
UNION ALL SELECT 'notification_outbox', count(1) FROM notification_outbox
UNION ALL SELECT 'bili_scan_jobs', count(1) FROM bili_scan_jobs
UNION ALL SELECT 'conversations', count(1) FROM conversations;

-- 3) 清理
BEGIN;
DELETE FROM chat_message_attachments;
DELETE FROM conversation_events;
DELETE FROM chat_messages;
DELETE FROM notification_outbox WHERE status IN ('sent', 'failed');
DELETE FROM bili_scan_jobs WHERE status IN ('completed', 'failed');
UPDATE conversations SET summary = '', summary_message_id = 0;
COMMIT;

-- 4) 清理后行数
SELECT 'chat_messages' AS table_name, count(1) AS rows FROM chat_messages
UNION ALL SELECT 'chat_message_attachments', count(1) FROM chat_message_attachments
UNION ALL SELECT 'conversation_events', count(1) FROM conversation_events
UNION ALL SELECT 'notification_outbox', count(1) FROM notification_outbox
UNION ALL SELECT 'bili_scan_jobs', count(1) FROM bili_scan_jobs;

-- 注意：
--   * chat_message_attachments 的 COS 对象不会随记录删除，需单独清理（暂缓）。
--   * 本脚本不可回滚到清理前状态，只能从备份恢复。
