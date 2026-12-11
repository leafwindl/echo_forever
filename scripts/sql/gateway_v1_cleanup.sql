-- Echo Gateway v1 历史数据清理
-- 用途：清空测试阶段的聊天历史，为 conversation_channel / producer 迁移做准备。
-- 执行前提：
--   1. 已完成 pg_dump 备份（chat_messages / chat_message_attachments / conversation_events /
--      chat_turn_jobs / device_voice_turns / user_memories / relationship_events /
--      study_focus_sessions / notification_outbox / bili_scan_jobs / conversations）；
--   2. 已整体停服，覆盖 APP 同步、APP 队列、微信入站、设备语音、proactive、B 站扫描、presence；
--   3. 已确认无需保留任何测试消息。
-- 不删除长期配置表（users、personas、devices、push_targets、stickers 等）。
-- 消息派生表（user_memories 等）保留内容，只断开指向已删除消息的引用。

-- 1) 前置检查
DO $$
DECLARE
    pending_notifications int;
    active_turns int;
BEGIN
    SELECT count(1) INTO pending_notifications
    FROM notification_outbox
    WHERE status IN ('pending', 'running');
    IF pending_notifications > 0 THEN
        RAISE EXCEPTION 'notification_outbox still has % pending/running rows', pending_notifications;
    END IF;

    SELECT count(1) INTO active_turns
    FROM chat_turn_jobs
    WHERE status IN ('collecting', 'queued', 'running');
    IF active_turns > 0 THEN
        RAISE EXCEPTION 'chat_turn_jobs still has % active turns', active_turns;
    END IF;
END $$;

-- 2) 清理前行数
SELECT 'chat_messages' AS table_name, count(1) AS rows FROM chat_messages
UNION ALL SELECT 'chat_message_attachments', count(1) FROM chat_message_attachments
UNION ALL SELECT 'conversation_events', count(1) FROM conversation_events
UNION ALL SELECT 'chat_turn_jobs', count(1) FROM chat_turn_jobs
UNION ALL SELECT 'device_voice_turns', count(1) FROM device_voice_turns
UNION ALL SELECT 'user_memories', count(1) FROM user_memories
UNION ALL SELECT 'relationship_events', count(1) FROM relationship_events
UNION ALL SELECT 'notification_outbox', count(1) FROM notification_outbox
UNION ALL SELECT 'bili_scan_jobs', count(1) FROM bili_scan_jobs;

-- 3) 清理
BEGIN;

-- 先清派生任务与设备回合：它们按 chat_messages.id 关联，且没有外键保护。
DELETE FROM chat_turn_jobs;
DELETE FROM device_voice_turns;

DELETE FROM chat_message_attachments;
DELETE FROM conversation_events;
DELETE FROM chat_messages;
DELETE FROM notification_outbox WHERE status IN ('sent', 'failed');
DELETE FROM bili_scan_jobs WHERE status IN ('completed', 'failed');

-- 长期记忆与关系事件保留内容，只断开指向已删除消息的悬空引用。
UPDATE user_memories SET source_message_id = NULL WHERE source_message_id IS NOT NULL;
UPDATE relationship_events SET source_message_id = NULL WHERE source_message_id IS NOT NULL;
UPDATE study_focus_sessions SET completion_message_id = NULL WHERE completion_message_id IS NOT NULL;

-- 摘要游标重置
UPDATE conversations SET summary = '', summary_message_id = 0;

COMMIT;

-- 4) 清理后行数
SELECT 'chat_messages' AS table_name, count(1) AS rows FROM chat_messages
UNION ALL SELECT 'chat_message_attachments', count(1) FROM chat_message_attachments
UNION ALL SELECT 'conversation_events', count(1) FROM conversation_events
UNION ALL SELECT 'chat_turn_jobs', count(1) FROM chat_turn_jobs
UNION ALL SELECT 'device_voice_turns', count(1) FROM device_voice_turns
UNION ALL SELECT 'user_memories', count(1) FROM user_memories
UNION ALL SELECT 'relationship_events', count(1) FROM relationship_events
UNION ALL SELECT 'notification_outbox', count(1) FROM notification_outbox
UNION ALL SELECT 'bili_scan_jobs', count(1) FROM bili_scan_jobs;

-- 注意：
--   * chat_message_attachments 的 COS 对象不会随记录删除，需单独清理（暂缓）。
--   * proactive_goals 保留：trigger_ref 存 memory_id / agenda 引用，不是消息 ID。
--   * 本脚本不可回滚到清理前状态，只能从备份恢复。
