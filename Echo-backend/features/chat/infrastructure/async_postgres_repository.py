from __future__ import annotations

import logging
import uuid
from collections.abc import Collection
from datetime import UTC, datetime

from db.postgres_connection import get_connection, transaction

from features.agent.domain.delivery import (
    DeliveryItem,
    build_delivery_items,
    validate_agent_delivery_segments,
)
from features.agent.domain.entities import ContentPart
from features.chat.domain.delivery import (
    DeliveryReapResult,
    UnknownDeliveryReport,
)
from features.chat.domain.entities import (
    CHAT_CHANNEL_APP,
    ChatAcceptedTurn,
    ChatBatchInput,
    ChatDeliveryPresentation,
    ChatHistoryMessage,
    ChatMessageAcceptance,
    ChatQueueFullError,
    ChatReplyGroup,
    ChatTurnJob,
    ChatTurnStatus,
    PreparedChatReply,
)
from features.chat.infrastructure import postgres_repositories

logger = logging.getLogger(__name__)


def _lease_is_live(row) -> bool:
    """行锁已持有后的租约复核：数据库时钟与进程时钟都不得过期。"""
    if not bool(row["lease_valid"]):
        return False
    lease_expires_at = row["lease_expires_at"]
    return lease_expires_at is not None and lease_expires_at > datetime.now(UTC)


class PostgresAsyncChatRepository:
    def accept_message(
        self,
        *,
        user_id: str,
        client_message_id: str,
        message_type: str,
        content: str,
        content_parts: tuple[ContentPart, ...],
        quiet_window_ms: int,
        maximum_window_ms: int,
        maximum_batch_messages: int,
        maximum_batch_characters: int,
        maximum_queued_messages: int,
        message_channel: str = CHAT_CHANNEL_APP,
    ) -> ChatMessageAcceptance:
        with transaction() as conn:
            conversation_id = postgres_repositories.get_or_create_active_conversation(
                user_id,
                conn=conn,
            )
            with conn.cursor() as cursor:
                cursor.execute(
                    """
                    SELECT conversation_id
                    FROM conversations
                    WHERE user_id = %s AND conversation_id = %s
                    FOR UPDATE
                    """,
                    (user_id, conversation_id),
                )
                if cursor.fetchone() is None:
                    raise ValueError("Active conversation is unavailable")

                existing = self._find_existing_message(
                    conn,
                    user_id,
                    client_message_id,
                )
                if existing is not None:
                    existing_parts = tuple(
                        (part.type, part.sticker_id, part.url)
                        for part in existing.content_parts
                    )
                    incoming_parts = tuple(
                        (part.type, part.sticker_id, part.url) for part in content_parts
                    )
                    if (
                        existing.message_type != message_type
                        or existing.content != ("" if message_type == "sticker" else content)
                        or existing_parts != incoming_parts
                    ):
                        raise ValueError(
                            "client_message_id cannot be reused with different chat content"
                        )
                    turn = self._turn_for_message(conn, existing.agent_turn_id)
                    return ChatMessageAcceptance(
                        conversation_id=conversation_id,
                        message=existing,
                        turn=turn,
                        replayed=True,
                    )

                cursor.execute(
                    """
                    SELECT COALESCE(SUM(message_count), 0) AS queued_count
                    FROM chat_turn_jobs
                    WHERE user_id = %s
                      AND conversation_id = %s
                      AND status IN ('collecting', 'queued', 'running')
                    """,
                    (user_id, conversation_id),
                )
                row = cursor.fetchone()
                if int(row["queued_count"] if row else 0) >= maximum_queued_messages:
                    raise ChatQueueFullError("Too many chat messages are waiting")

            visible_content = "" if message_type == "sticker" else content
            internal_id, stable_message_id = postgres_repositories._add_message_record(
                user_id=user_id,
                role="user",
                content=visible_content,
                conversation_id=conversation_id,
                message_type=message_type,
                conn=conn,
                client_message_id=client_message_id,
                producer="inbound",
                conversation_channel=message_channel,
            )
            postgres_repositories._add_message_attachments(
                conn,
                user_id,
                stable_message_id,
                content_parts,
                position_offset=1 if visible_content else 0,
            )

            character_count = len(content)
            turn_id, turn_status = self._append_or_create_turn(
                conn=conn,
                user_id=user_id,
                conversation_id=conversation_id,
                channel=message_channel,
                message_id=internal_id,
                character_count=character_count,
                quiet_window_ms=quiet_window_ms,
                maximum_window_ms=maximum_window_ms,
                maximum_batch_messages=maximum_batch_messages,
                maximum_batch_characters=maximum_batch_characters,
            )
            with conn.cursor() as cursor:
                cursor.execute(
                    """
                    UPDATE chat_messages
                    SET agent_turn_id = %s
                    WHERE id = %s AND user_id = %s
                    """,
                    (turn_id, internal_id, user_id),
                )
                cursor.execute(
                    "SELECT created_at FROM chat_messages WHERE id = %s",
                    (internal_id,),
                )
                created_row = cursor.fetchone()

            return ChatMessageAcceptance(
                conversation_id=conversation_id,
                message=ChatHistoryMessage(
                    message_id=internal_id,
                    stable_message_id=stable_message_id,
                    client_message_id=client_message_id,
                    role="user",
                    message_type=message_type,
                    content=visible_content,
                    content_parts=content_parts,
                    created_at=created_row["created_at"],
                    agent_turn_id=turn_id,
                    conversation_channel=message_channel,
                    producer="inbound",
                ),
                turn=ChatAcceptedTurn(turn_id=turn_id, status=turn_status),
            )

    def claim_due_turn(self, lease_seconds: int, run_id: str) -> ChatTurnJob | None:
        """原子领取：同一条 UPDATE 写入租约代次与 Run 归属。

        A1：claim 只递增 ``lease_generation``，不再消耗业务 ``attempt_count``；
        崩溃恢复由 ``recovery_count`` 单独预算，旧 Worker 的迟到回写由
        generation + 租约有效性双重 CAS 拒绝。
        """
        with transaction() as conn, conn.cursor() as cursor:
            # 1) 已耗尽但仍在可领取态的僵尸行收敛（防止永久 queued）。
            cursor.execute(
                """
                UPDATE chat_turn_jobs
                SET status = 'failed',
                    error_code = CASE
                        WHEN recovery_count >= max_recoveries THEN 'recovery_exhausted'
                        ELSE 'attempt_exhausted'
                    END,
                    lease_expires_at = NULL,
                    updated_at = NOW()
                WHERE status = 'queued'
                  AND (attempt_count >= max_attempts OR recovery_count >= max_recoveries)
                """
            )
            # 2) 租约过期回收：崩溃不消耗业务尝试次数。
            cursor.execute(
                """
                UPDATE chat_turn_jobs
                SET status = CASE
                        WHEN recovery_count + 1 >= max_recoveries
                          OR attempt_count >= max_attempts THEN 'failed'
                        ELSE 'queued'
                    END,
                    error_code = CASE
                        WHEN recovery_count + 1 >= max_recoveries THEN 'recovery_exhausted'
                        WHEN attempt_count >= max_attempts THEN 'attempt_exhausted'
                        ELSE 'worker_lease_expired'
                    END,
                    recovery_count = recovery_count + 1,
                    lease_expires_at = NULL,
                    updated_at = NOW()
                WHERE status = 'running'
                  AND lease_expires_at IS NOT NULL
                  AND lease_expires_at < clock_timestamp()
                """
            )
            # 3) 选行：同样的预算条件保证耗尽行不再被领取。
            cursor.execute(
                """
                SELECT job.*
                FROM chat_turn_jobs job
                WHERE job.status IN ('collecting', 'queued')
                  AND (job.status = 'queued' OR job.collect_until <= NOW())
                  AND job.attempt_count < job.max_attempts
                  AND job.recovery_count < job.max_recoveries
                  AND NOT EXISTS (
                      SELECT 1
                      FROM chat_turn_jobs active
                      WHERE active.conversation_id = job.conversation_id
                        AND active.status = 'running'
                  )
                ORDER BY job.collect_until ASC, job.id ASC
                FOR UPDATE SKIP LOCKED
                LIMIT 1
                """
            )
            row = cursor.fetchone()
            if row is None:
                return None
            cursor.execute(
                """
                UPDATE chat_turn_jobs
                SET status = 'running',
                    lease_generation = lease_generation + 1,
                    started_at = NOW(),
                    lease_expires_at = clock_timestamp() + (%s * INTERVAL '1 second'),
                    agent_run_id = %s,
                    updated_at = NOW(),
                    error_code = NULL
                WHERE turn_id = %s
                RETURNING *
                """,
                (lease_seconds, run_id, row["turn_id"]),
            )
            claimed = cursor.fetchone()
        return self._turn_job(claimed) if claimed else None

    def turn_run_owner_state(
        self,
        turn_id: str,
        run_id: str,
        lease_generation: int,
    ) -> str | None:
        """运行期/启动确认：返回 None 表示归属仍有效，否则返回失效原因。"""
        if not turn_id:
            return "owner_missing"
        with get_connection() as conn, conn.cursor() as cursor:
            cursor.execute(
                """
                SELECT status, lease_generation, agent_run_id,
                       (lease_expires_at IS NULL OR lease_expires_at <= clock_timestamp())
                           AS lease_expired
                FROM chat_turn_jobs WHERE turn_id = %s
                """,
                (turn_id,),
            )
            row = cursor.fetchone()
        if row is None:
            return "owner_missing"
        if str(row["status"]) != "running":
            return "owner_not_running"
        if int(row["lease_generation"]) != int(lease_generation):
            return "owner_reassigned"
        if str(row["agent_run_id"] or "") != run_id:
            return "owner_reassigned"
        if bool(row["lease_expired"]):
            return "owner_lease_expired"
        return None

    def bind_turn_run(self, turn_id: str, run_id: str, lease_generation: int) -> bool:
        """Run 创建后立即绑定到 Turn，且只接受仍有效的本次领取。

        条件包含本次 claim 的 ``lease_generation`` 与未过期租约：
        - Turn 已回到 queued/collecting 或已终态 → 拒绝；
        - Turn 已被重领（generation 变化）→ 旧执行的迟到绑定被拒绝；
        - 租约已过期 → 拒绝。
        """
        if not turn_id or not run_id:
            return False
        with transaction() as conn, conn.cursor() as cursor:
            cursor.execute(
                """
                SELECT status, lease_generation, lease_expires_at,
                       (lease_expires_at IS NOT NULL
                        AND lease_expires_at > clock_timestamp()) AS lease_valid
                FROM chat_turn_jobs
                WHERE turn_id = %s
                FOR UPDATE
                """,
                (turn_id,),
            )
            current = cursor.fetchone()
            if (
                current is None
                or current["status"] != "running"
                or int(current["lease_generation"]) != max(int(lease_generation), 0)
                or not _lease_is_live(current)
            ):
                return False
            cursor.execute(
                """
                UPDATE chat_turn_jobs
                SET agent_run_id = %s, updated_at = NOW()
                WHERE turn_id = %s
                  AND status = 'running'
                  AND lease_generation = %s
                  AND lease_expires_at IS NOT NULL
                  AND lease_expires_at > clock_timestamp()
                """,
                (run_id, turn_id, max(int(lease_generation), 0)),
            )
            return cursor.rowcount == 1

    def turn_is_cancelled(self, turn_id: str) -> bool:
        """运行中的 Run 用它在工具边界确认所属 Turn 是否已被权威取消。"""
        if not turn_id:
            return False
        with get_connection() as conn, conn.cursor() as cursor:
            cursor.execute(
                "SELECT status FROM chat_turn_jobs WHERE turn_id = %s",
                (turn_id,),
            )
            row = cursor.fetchone()
        return bool(row) and str(row["status"]) == "cancelled"

    def load_batch(self, turn: ChatTurnJob) -> ChatBatchInput:
        with get_connection() as conn:
            with conn.cursor() as cursor:
                cursor.execute(
                    """
                    SELECT id, message_id, client_message_id, role, content,
                           message_type, agent_turn_id, reply_group_id,
                           sequence_in_group, in_reply_to_message_id, created_at,
                           conversation_channel, producer
                    FROM chat_messages
                    WHERE user_id = %s
                      AND conversation_id = %s
                      AND agent_turn_id = %s
                      AND role = 'user'
                      AND status = 'active'
                    ORDER BY id ASC
                    """,
                    (turn.user_id, turn.conversation_id, turn.turn_id),
                )
                rows = cursor.fetchall()
            attachments = postgres_repositories._load_message_attachments(
                conn,
                turn.user_id,
                [str(row["message_id"] or "") for row in rows],
            )

        messages = tuple(
            self._history_message(
                row,
                attachments.get(str(row["message_id"] or ""), ()),
            )
            for row in rows
        )
        batch_has_text = any(message.content.strip() for message in messages)
        rendered = [
            postgres_repositories._render_message_content(
                message.content,
                attachments.get(message.stable_message_id, ()),
                include_sticker_descriptions=not batch_has_text,
            )
            for message in messages
        ]
        if len(rendered) == 1:
            combined_content = rendered[0]
        else:
            lines = ["用户连续发送了以下消息，请按顺序整体理解并自然回复："]
            lines.extend(f"{index}. {value}" for index, value in enumerate(rendered, start=1))
            combined_content = "\n".join(lines)

        sticker_intents: list[str] = []
        for message in messages:
            for attachment in attachments.get(message.stable_message_id, ()):
                if attachment.get("type") != "sticker":
                    continue
                metadata = attachment.get("metadata") or {}
                tags = " ".join(str(tag) for tag in metadata.get("semantic_tags") or [])
                description = str(metadata.get("description") or "").strip()
                intent = tags if batch_has_text else " ".join(
                    part for part in (description, tags) if part
                )
                if intent:
                    sticker_intents.append(intent)

        return ChatBatchInput(
            turn=turn,
            messages=messages,
            combined_content=combined_content,
            sticker_intent="；".join(sticker_intents),
            conversation_channel=(
                messages[0].conversation_channel if messages else None
            ),
        )

    def complete_turn(
        self,
        turn: ChatTurnJob,
        reply: PreparedChatReply,
        presentation: ChatDeliveryPresentation,
    ) -> ChatReplyGroup | None:
        reply_group_id = f"reply_{uuid.uuid4().hex}"
        with transaction() as conn:
            with conn.cursor() as cursor:
                cursor.execute(
                    """
                    SELECT status, lease_generation, agent_run_id, lease_expires_at
                    FROM chat_turn_jobs
                    WHERE turn_id = %s
                    FOR UPDATE
                    """,
                    (turn.turn_id,),
                )
                current = cursor.fetchone()
                if current is None or current["status"] != "running":
                    return None
                # 只允许本次领取、且仍绑定本 Run 的执行完成这个 Turn。
                # generation 回答"谁持有"，租约回答"持有是否仍有效"。
                if int(current["lease_generation"]) != int(turn.lease_generation):
                    return None
                # 行锁可能等待了一段时间；必须用真实时钟重新判断租约。
                lease_expires_at = current["lease_expires_at"]
                if lease_expires_at is None or lease_expires_at <= datetime.now(UTC):
                    return None
                if str(current["agent_run_id"] or "") != str(reply.run_id or ""):
                    return None
            # 回复继承该批次自身的渠道；批次已按渠道隔离。
            source_channel = turn.channel

            text_segments = tuple(
                segment.strip()
                for segment in reply.reply_segments
                if segment.strip()
            )
            if not text_segments and reply.reply.strip():
                text_segments = (reply.reply.strip(),)
            validate_agent_delivery_segments(text_segments)
            sticker_parts = tuple(
                part for part in reply.content_parts if part.type == "sticker" and part.sticker_id
            )
            deliveries = list(
                build_delivery_items(
                    text_segments,
                    sticker_parts,
                    reply.sticker_placement,
                )
            )
            if not deliveries:
                deliveries.append(
                    DeliveryItem("text", "刚才这次回复没有完成，再和我说一次好吗？")
                )

            created_messages: list[ChatHistoryMessage] = []
            last_text_index = max(
                (
                    index
                    for index, delivery in enumerate(deliveries)
                    if delivery.message_type == "text"
                ),
                default=-1,
            )
            for sequence, delivery in enumerate(deliveries):
                message_type = delivery.message_type
                content = delivery.content
                parts = delivery.parts
                internal_id, stable_message_id = postgres_repositories._add_message_record(
                    user_id=turn.user_id,
                    role="assistant",
                    content=content,
                    conversation_id=turn.conversation_id,
                    message_type=message_type,
                    conn=conn,
                    agent_turn_id=turn.turn_id,
                    reply_group_id=reply_group_id,
                    sequence_in_group=sequence,
                    in_reply_to_message_id=turn.input_last_message_id,
                    producer="agent",
                    conversation_channel=source_channel,
                )
                postgres_repositories._add_message_attachments(
                    conn,
                    turn.user_id,
                    stable_message_id,
                    parts,
                    position_offset=1 if content else 0,
                )
                message_sources = reply.sources if sequence == last_text_index else ()
                postgres_repositories._add_source_attachments(
                    conn,
                    turn.user_id,
                    stable_message_id,
                    message_sources,
                    position_offset=1 if content else 0,
                )
                message_notes = reply.context_notes if sequence == last_text_index else ()
                postgres_repositories._add_context_notes(
                    conn,
                    turn.user_id,
                    stable_message_id,
                    message_notes,
                    position_offset=100,
                )
                with conn.cursor() as cursor:
                    cursor.execute(
                        "SELECT created_at FROM chat_messages WHERE id = %s",
                        (internal_id,),
                    )
                    row = cursor.fetchone()
                created_messages.append(
                    ChatHistoryMessage(
                        message_id=internal_id,
                        stable_message_id=stable_message_id,
                        role="assistant",
                        message_type=message_type,
                        content=content,
                        content_parts=parts,
                        sources=message_sources,
                        created_at=row["created_at"],
                        agent_turn_id=turn.turn_id,
                        reply_group_id=reply_group_id,
                        sequence_in_group=sequence,
                        in_reply_to_message_id=turn.input_last_message_id,
                        conversation_channel=source_channel,
                        producer="agent",
                    )
                )

            with conn.cursor() as cursor:
                cursor.execute(
                    """
                    UPDATE chat_turn_jobs
                    SET status = 'completed',
                        attempt_count = attempt_count + 1,
                        attempt_count_known = TRUE,
                        agent_run_id = %s,
                        reply_group_id = %s,
                        lease_expires_at = NULL,
                        completed_at = NOW(),
                        updated_at = NOW(),
                        error_code = %s
                    WHERE turn_id = %s AND status = 'running'
                      AND lease_generation = %s AND agent_run_id = %s
                      AND lease_expires_at IS NOT NULL AND lease_expires_at > clock_timestamp()
                    """,
                    (
                        reply.run_id or None,
                        reply_group_id,
                        reply.error_code,
                        turn.turn_id,
                        turn.lease_generation,
                        reply.run_id or "",
                    ),
                )
                if cursor.rowcount != 1:
                    raise RuntimeError("Chat turn completion lost its running lease")
                # 回复与待投递记录同事务提交：进程中断后仍有任务可以接手。
                if source_channel:
                    cursor.execute(
                        """
                        INSERT INTO outbound_deliveries (
                            delivery_id, turn_id, user_id, channel, reply_group_id,
                            attempt_count_known, counter_migration_version
                        ) VALUES (%s, %s, %s, %s, %s, TRUE, 3)
                        ON CONFLICT (turn_id, channel) DO NOTHING
                        """,
                        (
                            f"dlv_{uuid.uuid4().hex}",
                            turn.turn_id,
                            turn.user_id,
                            source_channel,
                            reply_group_id,
                        ),
                    )

        normalized_delays = tuple(presentation.message_delays_ms[: len(created_messages)])
        if len(normalized_delays) < len(created_messages):
            normalized_delays += (0,) * (len(created_messages) - len(normalized_delays))
        normalized_presentation = ChatDeliveryPresentation(
            agent_elapsed_ms=presentation.agent_elapsed_ms,
            initial_delay_ms=presentation.initial_delay_ms,
            message_delays_ms=normalized_delays,
        )
        return ChatReplyGroup(
            turn_id=turn.turn_id,
            reply_group_id=reply_group_id,
            conversation_id=turn.conversation_id,
            messages=tuple(created_messages),
            presentation=normalized_presentation,
        )



    def claim_delivery(self, lease_seconds: int) -> dict[str, object] | None:
        """独立领取一条待投递记录；claim 只递增 lease_generation。"""
        with transaction() as conn, conn.cursor() as cursor:
            cursor.execute(
                """
                UPDATE outbound_deliveries d
                SET status = 'sending',
                    lease_generation = lease_generation + 1,
                    lease_expires_at = clock_timestamp() + (%s * INTERVAL '1 second'),
                    updated_at = NOW()
                WHERE d.delivery_id = (
                    SELECT delivery_id FROM outbound_deliveries
                    WHERE status IN ('pending', 'retry')
                      AND next_attempt_at <= NOW()
                      AND (lease_expires_at IS NULL OR lease_expires_at < clock_timestamp())
                      AND attempt_count < max_attempts
                      AND recovery_count < max_recoveries
                    ORDER BY next_attempt_at ASC, created_at ASC
                    LIMIT 1
                    FOR UPDATE SKIP LOCKED
                )
                RETURNING delivery_id, turn_id, user_id, channel, reply_group_id,
                          status, attempt_count, max_attempts, lease_generation
                """,
                (lease_seconds,),
            )
            row = cursor.fetchone()
        return dict(row) if row is not None else None

    def delivery_claim_is_live(self, delivery_id: str, lease_generation: int) -> bool:
        """渠道调用前确认仍持有有效的 sending 租约。"""
        with get_connection() as conn, conn.cursor() as cursor:
            cursor.execute(
                """
                SELECT 1 FROM outbound_deliveries
                WHERE delivery_id = %s AND status = 'sending'
                  AND lease_generation = %s
                  AND lease_expires_at IS NOT NULL
                  AND lease_expires_at > clock_timestamp()
                """,
                (delivery_id, max(int(lease_generation), 0)),
            )
            return cursor.fetchone() is not None

    def mark_delivery_delivered(
        self, delivery_id: str, lease_generation: int
    ) -> bool:
        with transaction() as conn, conn.cursor() as cursor:
            cursor.execute(
                """
                SELECT status, lease_generation, lease_expires_at,
                       (lease_expires_at IS NOT NULL
                        AND lease_expires_at > clock_timestamp()) AS lease_valid
                FROM outbound_deliveries
                WHERE delivery_id = %s
                FOR UPDATE
                """,
                (delivery_id,),
            )
            current = cursor.fetchone()
            if (
                current is None
                or current["status"] != "sending"
                or int(current["lease_generation"]) != max(int(lease_generation), 0)
                or not _lease_is_live(current)
            ):
                return False
            cursor.execute(
                """
                UPDATE outbound_deliveries
                SET status = 'delivered',
                    attempt_count = attempt_count + 1,
                    attempt_count_known = TRUE,
                    delivered_at = NOW(),
                    lease_expires_at = NULL, last_error = NULL, updated_at = NOW()
                WHERE delivery_id = %s AND status = 'sending'
                  AND lease_generation = %s
                  AND lease_expires_at IS NOT NULL
                  AND lease_expires_at > clock_timestamp()
                """,
                (delivery_id, max(int(lease_generation), 0)),
            )
            return cursor.rowcount == 1

    def mark_delivery_retry(
        self,
        delivery_id: str,
        error_code: str,
        delay_seconds: int,
        lease_generation: int,
    ) -> bool:
        with transaction() as conn, conn.cursor() as cursor:
            cursor.execute(
                """
                SELECT status, lease_generation, lease_expires_at,
                       (lease_expires_at IS NOT NULL
                        AND lease_expires_at > clock_timestamp()) AS lease_valid
                FROM outbound_deliveries
                WHERE delivery_id = %s
                FOR UPDATE
                """,
                (delivery_id,),
            )
            current = cursor.fetchone()
            if (
                current is None
                or current["status"] != "sending"
                or int(current["lease_generation"]) != max(int(lease_generation), 0)
                or not _lease_is_live(current)
            ):
                return False
            cursor.execute(
                """
                UPDATE outbound_deliveries
                SET attempt_count = attempt_count + 1,
                    attempt_count_known = TRUE,
                    status = CASE
                        WHEN attempt_count + 1 < max_attempts THEN 'retry'
                        ELSE 'failed'
                    END,
                    next_attempt_at = CASE
                        WHEN attempt_count + 1 < max_attempts
                        THEN clock_timestamp() + (%s * INTERVAL '1 second')
                        ELSE next_attempt_at
                    END,
                    lease_expires_at = NULL,
                    last_error = %s,
                    updated_at = NOW()
                WHERE delivery_id = %s AND status = 'sending'
                  AND lease_generation = %s
                  AND lease_expires_at IS NOT NULL
                  AND lease_expires_at > clock_timestamp()
                """,
                (
                    delay_seconds,
                    error_code[:200],
                    delivery_id,
                    max(int(lease_generation), 0),
                ),
            )
            return cursor.rowcount == 1

    def mark_delivery_unknown(
        self, delivery_id: str, error_code: str, lease_generation: int
    ) -> bool:
        """传输层调用结果不确定（超时/异常）：留作 unknown 等待人工核查或回执确认。"""
        with transaction() as conn, conn.cursor() as cursor:
            cursor.execute(
                """
                SELECT status, lease_generation, lease_expires_at,
                       (lease_expires_at IS NOT NULL
                        AND lease_expires_at > clock_timestamp()) AS lease_valid
                FROM outbound_deliveries
                WHERE delivery_id = %s
                FOR UPDATE
                """,
                (delivery_id,),
            )
            current = cursor.fetchone()
            if (
                current is None
                or current["status"] != "sending"
                or int(current["lease_generation"]) != max(int(lease_generation), 0)
                or not _lease_is_live(current)
            ):
                return False
            cursor.execute(
                """
                UPDATE outbound_deliveries
                SET status = 'unknown',
                    attempt_count = attempt_count + 1,
                    attempt_count_known = TRUE,
                    lease_expires_at = NULL,
                    last_error = %s,
                    updated_at = NOW()
                WHERE delivery_id = %s AND status = 'sending'
                  AND lease_generation = %s
                  AND lease_expires_at IS NOT NULL
                  AND lease_expires_at > clock_timestamp()
                """,
                (error_code[:200], delivery_id, max(int(lease_generation), 0)),
            )
            return cursor.rowcount == 1

    def mark_delivery_submitted(
        self, delivery_id: str, lease_generation: int
    ) -> bool:
        """传输层已接受（APP SSE 发布成功 / 渠道仅返回 ok），不代表客户端收到。"""
        with transaction() as conn, conn.cursor() as cursor:
            cursor.execute(
                """
                SELECT status, lease_generation, lease_expires_at,
                       (lease_expires_at IS NOT NULL
                        AND lease_expires_at > clock_timestamp()) AS lease_valid
                FROM outbound_deliveries
                WHERE delivery_id = %s
                FOR UPDATE
                """,
                (delivery_id,),
            )
            current = cursor.fetchone()
            if (
                current is None
                or current["status"] != "sending"
                or int(current["lease_generation"]) != max(int(lease_generation), 0)
                or not _lease_is_live(current)
            ):
                return False
            cursor.execute(
                """
                UPDATE outbound_deliveries
                SET status = 'submitted',
                    attempt_count = attempt_count + 1,
                    attempt_count_known = TRUE,
                    lease_expires_at = NULL, last_error = NULL, updated_at = NOW()
                WHERE delivery_id = %s AND status = 'sending'
                  AND lease_generation = %s
                  AND lease_expires_at IS NOT NULL
                  AND lease_expires_at > clock_timestamp()
                """,
                (delivery_id, max(int(lease_generation), 0)),
            )
            return cursor.rowcount == 1

    def confirm_delivery_delivered(self, delivery_id: str) -> bool:
        """明确送达回执（客户端 / 平台确认），可从任意未送达状态直接确认。"""
        with transaction() as conn, conn.cursor() as cursor:
            cursor.execute(
                """
                SELECT status FROM outbound_deliveries
                WHERE delivery_id = %s
                FOR UPDATE
                """,
                (delivery_id,),
            )
            current = cursor.fetchone()
            if current is None:
                return False
            if current["status"] == "delivered":
                return True
            cursor.execute(
                """
                UPDATE outbound_deliveries
                SET status = 'delivered',
                    attempt_count_known = TRUE,
                    delivered_at = COALESCE(delivered_at, NOW()),
                    lease_expires_at = NULL, last_error = NULL, updated_at = NOW()
                WHERE delivery_id = %s AND status <> 'delivered'
                """,
                (delivery_id,),
            )
            return cursor.rowcount == 1

    def reap_expired_deliveries(
        self,
        idempotent_channels: Collection[str],
        batch_size: int,
    ) -> DeliveryReapResult:
        """回收租约过期的 sending：回执→delivered，幂等渠道→retry，否则→unknown。

        只处理 status='sending' 且数据库时钟确认过期的行；每行都用
        lease_generation 做 CAS，避免与刚写回的 submitted/delivered 竞争。
        unknown 只是终态，本方法永不把它改回 retry。
        """
        retried = 0
        unknown = 0
        delivered = 0
        idempotent = {
            str(channel).strip().lower()
            for channel in idempotent_channels
            if str(channel).strip()
        }
        with transaction() as conn, conn.cursor() as cursor:
            cursor.execute(
                """
                SELECT delivery_id, channel, lease_generation, attempt_count,
                       max_attempts, recovery_count, max_recoveries,
                       (delivered_at IS NOT NULL) AS has_receipt
                FROM outbound_deliveries
                WHERE status = 'sending'
                  AND lease_expires_at IS NOT NULL
                  AND lease_expires_at < clock_timestamp()
                ORDER BY lease_expires_at ASC, delivery_id ASC
                LIMIT %s
                FOR UPDATE SKIP LOCKED
                """,
                (max(int(batch_size), 1),),
            )
            rows = cursor.fetchall()
            for row in rows:
                delivery_id = str(row["delivery_id"])
                lease_generation = int(row["lease_generation"])
                attempt_count = int(row["attempt_count"])
                max_attempts = int(row["max_attempts"])
                recovery_count = int(row["recovery_count"])
                max_recoveries = int(row["max_recoveries"])
                channel = str(row["channel"]).strip().lower()
                if bool(row["has_receipt"]):
                    target = "delivered"
                    cursor.execute(
                        """
                        UPDATE outbound_deliveries
                        SET status = 'delivered',
                            delivered_at = COALESCE(delivered_at, NOW()),
                            lease_expires_at = NULL, last_error = NULL,
                            updated_at = NOW()
                        WHERE delivery_id = %s AND status = 'sending'
                          AND lease_generation = %s
                          AND lease_expires_at < clock_timestamp()
                        """,
                        (delivery_id, lease_generation),
                    )
                    if cursor.rowcount == 1:
                        delivered += 1
                    continue
                can_retry = (
                    channel in idempotent
                    and recovery_count + 1 < max_recoveries
                    and attempt_count < max_attempts
                )
                if can_retry:
                    target = "retry"
                    cursor.execute(
                        """
                        UPDATE outbound_deliveries
                        SET status = 'retry',
                            recovery_count = recovery_count + 1,
                            attempt_count_known = FALSE,
                            next_attempt_at = clock_timestamp(),
                            lease_expires_at = NULL,
                            last_error = 'sending_lease_expired',
                            updated_at = NOW()
                        WHERE delivery_id = %s AND status = 'sending'
                          AND lease_generation = %s
                          AND lease_expires_at < clock_timestamp()
                        """,
                        (delivery_id, lease_generation),
                    )
                    if cursor.rowcount == 1:
                        retried += 1
                else:
                    target = "unknown"
                    cursor.execute(
                        """
                        UPDATE outbound_deliveries
                        SET status = 'unknown',
                            recovery_count = recovery_count + 1,
                            attempt_count_known = FALSE,
                            lease_expires_at = NULL,
                            last_error = 'sending_lease_expired',
                            updated_at = NOW()
                        WHERE delivery_id = %s AND status = 'sending'
                          AND lease_generation = %s
                          AND lease_expires_at < clock_timestamp()
                        """,
                        (delivery_id, lease_generation),
                    )
                    if cursor.rowcount == 1:
                        unknown += 1
                if cursor.rowcount != 1:
                    logger.warning(
                        "Chat delivery reaper CAS lost delivery_id=%s target=%s",
                        delivery_id,
                        target,
                    )
        return DeliveryReapResult(
            retried=retried, unknown=unknown, delivered=delivered
        )

    def get_unknown_delivery_report(self) -> UnknownDeliveryReport:
        with get_connection() as conn, conn.cursor() as cursor:
            cursor.execute(
                """
                SELECT COUNT(*)::int AS total,
                       MIN(updated_at) AS oldest_since,
                       MAX(GREATEST(
                           EXTRACT(EPOCH FROM (clock_timestamp() - updated_at)), 0
                       )) AS longest_age_seconds
                FROM outbound_deliveries
                WHERE status = 'unknown'
                """
            )
            row = cursor.fetchone()
        if row is None or int(row["total"] or 0) == 0:
            return UnknownDeliveryReport(count=0)
        longest = row["longest_age_seconds"]
        return UnknownDeliveryReport(
            count=int(row["total"]),
            oldest_since=row["oldest_since"],
            longest_age_seconds=float(longest) if longest is not None else None,
        )

    def load_reply_group_by_id(
        self,
        user_id: str,
        reply_group_id: str,
    ) -> ChatReplyGroup | None:
        if not reply_group_id:
            return None
        with get_connection() as conn, conn.cursor() as cursor:
            cursor.execute(
                """
                SELECT id, message_id, client_message_id, role, content, message_type,
                       created_at, agent_turn_id, reply_group_id, sequence_in_group,
                       in_reply_to_message_id, conversation_channel, producer
                FROM chat_messages
                WHERE user_id = %s AND reply_group_id = %s
                ORDER BY sequence_in_group, id
                """,
                (user_id, reply_group_id),
            )
            rows = cursor.fetchall()
            if not rows:
                return None
            attachments = postgres_repositories._load_message_attachments(
                conn,
                user_id,
                [str(row["message_id"] or "") for row in rows],
            )
        messages = tuple(
            self._history_message(
                row,
                attachments.get(str(row["message_id"] or ""), ()),
            )
            for row in rows
        )
        return ChatReplyGroup(
            turn_id=str(rows[0]["agent_turn_id"] or ""),
            reply_group_id=reply_group_id,
            conversation_id="",
            messages=messages,
            presentation=ChatDeliveryPresentation(
                agent_elapsed_ms=0,
                initial_delay_ms=0,
                message_delays_ms=(0,) * len(messages),
            ),
        )

    def mark_delivery_failed(
        self, turn_id: str, error_code: str, lease_generation: int
    ) -> bool:
        """回复已落库但渠道投递失败：保留内容，等后续重试投递。

        completed 行没有有效租约，接受 generation 校验即可；running 行仍要求
        租约有效。先锁行再校验，避免锁等待绕过租约约束。
        """
        with transaction() as conn, conn.cursor() as cursor:
            cursor.execute(
                """
                SELECT status, lease_generation, lease_expires_at,
                       (lease_expires_at IS NOT NULL
                        AND lease_expires_at > clock_timestamp()) AS lease_valid
                FROM chat_turn_jobs
                WHERE turn_id = %s
                FOR UPDATE
                """,
                (turn_id,),
            )
            current = cursor.fetchone()
            if (
                current is None
                or int(current["lease_generation"]) != max(int(lease_generation), 0)
            ):
                return False
            if current["status"] == "running":
                if not _lease_is_live(current):
                    return False
            elif current["status"] != "completed":
                return False
            cursor.execute(
                """
                UPDATE chat_turn_jobs
                SET status = 'delivery_failed', error_code = %s, updated_at = NOW()
                WHERE turn_id = %s AND lease_generation = %s
                  AND (
                    status = 'completed'
                    OR (
                      status = 'running'
                      AND lease_expires_at IS NOT NULL
                      AND lease_expires_at > clock_timestamp()
                    )
                  )
                """,
                (error_code[:120], turn_id, max(int(lease_generation), 0)),
            )
            return cursor.rowcount == 1

    def claim_delivery_retry_turn(self, lease_seconds: int) -> ChatTurnJob | None:
        with transaction() as conn, conn.cursor() as cursor:
            cursor.execute(
                """
                UPDATE chat_turn_jobs
                SET status = 'running',
                    lease_generation = lease_generation + 1,
                    lease_expires_at = clock_timestamp() + (%s * INTERVAL '1 second'),
                    updated_at = NOW()
                WHERE turn_id = (
                    SELECT turn_id FROM chat_turn_jobs
                    WHERE status = 'delivery_failed'
                    ORDER BY updated_at ASC
                    LIMIT 1
                    FOR UPDATE SKIP LOCKED
                )
                RETURNING *
                """,
                (lease_seconds,),
            )
            row = cursor.fetchone()
        return self._turn_job(row) if row is not None else None

    def load_reply_group(self, turn: ChatTurnJob) -> ChatReplyGroup | None:
        """按 reply_group_id 读回已持久化的回复，用于重试投递。"""
        if not turn.reply_group_id:
            return None
        with get_connection() as conn, conn.cursor() as cursor:
            cursor.execute(
                """
                SELECT id, message_id, client_message_id, role, content, message_type,
                       created_at, agent_turn_id, reply_group_id, sequence_in_group,
                       in_reply_to_message_id, conversation_channel, producer
                FROM chat_messages
                WHERE reply_group_id = %s
                ORDER BY sequence_in_group, id
                """,
                (turn.reply_group_id,),
            )
            rows = cursor.fetchall()
            if not rows:
                return None
            attachments = postgres_repositories._load_message_attachments(
                conn,
                turn.user_id,
                [str(row["message_id"] or "") for row in rows],
            )
        messages = tuple(
            self._history_message(
                row,
                attachments.get(str(row["message_id"] or ""), ()),
            )
            for row in rows
        )
        return ChatReplyGroup(
            turn_id=turn.turn_id,
            reply_group_id=turn.reply_group_id,
            conversation_id=turn.conversation_id,
            messages=messages,
            presentation=ChatDeliveryPresentation(
                agent_elapsed_ms=0,
                initial_delay_ms=0,
                message_delays_ms=(0,) * len(messages),
            ),
        )

    def mark_delivery_completed(self, turn_id: str, lease_generation: int) -> bool:
        with transaction() as conn, conn.cursor() as cursor:
            cursor.execute(
                """
                SELECT status, lease_generation, lease_expires_at,
                       (lease_expires_at IS NOT NULL
                        AND lease_expires_at > clock_timestamp()) AS lease_valid
                FROM chat_turn_jobs
                WHERE turn_id = %s
                FOR UPDATE
                """,
                (turn_id,),
            )
            current = cursor.fetchone()
            if (
                current is None
                or current["status"] != "running"
                or int(current["lease_generation"]) != max(int(lease_generation), 0)
                or not _lease_is_live(current)
            ):
                return False
            cursor.execute(
                """
                UPDATE chat_turn_jobs
                SET status = 'completed', error_code = NULL,
                    lease_expires_at = NULL, completed_at = NOW(), updated_at = NOW()
                WHERE turn_id = %s AND status = 'running'
                  AND lease_generation = %s
                  AND lease_expires_at IS NOT NULL
                  AND lease_expires_at > clock_timestamp()
                """,
                (turn_id, max(int(lease_generation), 0)),
            )
            return cursor.rowcount == 1

    def fail_turn(self, turn_id: str, error_code: str, lease_generation: int) -> bool:
        """只允许本次领取失败自己的 Turn；旧 Worker 迟到失败不得影响新领取。

        先锁行再校验，避免单条 UPDATE 在等行锁期间租约过期后仍提交。
        """
        with transaction() as conn, conn.cursor() as cursor:
            cursor.execute(
                """
                SELECT status, lease_generation, lease_expires_at,
                       (lease_expires_at IS NOT NULL
                        AND lease_expires_at > clock_timestamp()) AS lease_valid
                FROM chat_turn_jobs
                WHERE turn_id = %s
                FOR UPDATE
                """,
                (turn_id,),
            )
            current = cursor.fetchone()
            if (
                current is None
                or current["status"] != "running"
                or int(current["lease_generation"]) != max(int(lease_generation), 0)
                or not _lease_is_live(current)
            ):
                return False
            cursor.execute(
                """
                UPDATE chat_turn_jobs
                SET status = 'failed', error_code = %s,
                    attempt_count = attempt_count + 1,
                    attempt_count_known = TRUE,
                    lease_expires_at = NULL, completed_at = NOW(), updated_at = NOW()
                WHERE turn_id = %s AND status = 'running'
                  AND lease_generation = %s
                  AND lease_expires_at IS NOT NULL
                  AND lease_expires_at > clock_timestamp()
                """,
                (error_code[:120], turn_id, max(int(lease_generation), 0)),
            )
            return cursor.rowcount == 1

    def reschedule_turn(self, turn_id: str, delay_ms: int, lease_generation: int) -> bool:
        """只允许本次领取重新排队自己的 Turn；让位不消耗业务尝试次数。"""
        with transaction() as conn, conn.cursor() as cursor:
            cursor.execute(
                """
                SELECT status, lease_generation, lease_expires_at,
                       (lease_expires_at IS NOT NULL
                        AND lease_expires_at > clock_timestamp()) AS lease_valid
                FROM chat_turn_jobs
                WHERE turn_id = %s
                FOR UPDATE
                """,
                (turn_id,),
            )
            current = cursor.fetchone()
            if (
                current is None
                or current["status"] != "running"
                or int(current["lease_generation"]) != max(int(lease_generation), 0)
                or not _lease_is_live(current)
            ):
                return False
            cursor.execute(
                """
                UPDATE chat_turn_jobs
                SET status = 'queued',
                    collect_until = NOW() + (%s * INTERVAL '1 millisecond'),
                    lease_expires_at = NULL,
                    updated_at = NOW()
                WHERE turn_id = %s AND status = 'running'
                  AND lease_generation = %s
                  AND lease_expires_at IS NOT NULL
                  AND lease_expires_at > clock_timestamp()
                """,
                (max(delay_ms, 0), turn_id, max(int(lease_generation), 0)),
            )
            return cursor.rowcount == 1

    def has_running_turn(self, user_id: str, conversation_id: str) -> bool:
        with get_connection() as conn, conn.cursor() as cursor:
            cursor.execute(
                """
                SELECT EXISTS (
                    SELECT 1 FROM chat_turn_jobs
                    WHERE user_id = %s AND conversation_id = %s AND status = 'running'
                ) AS active
                """,
                (user_id, conversation_id),
            )
            row = cursor.fetchone()
        return bool(row and row["active"])

    @staticmethod
    def _append_or_create_turn(
        *,
        conn,
        user_id: str,
        conversation_id: str,
        channel: str,
        message_id: int,
        character_count: int,
        quiet_window_ms: int,
        maximum_window_ms: int,
        maximum_batch_messages: int,
        maximum_batch_characters: int,
    ) -> tuple[str, ChatTurnStatus]:
        with conn.cursor() as cursor:
            cursor.execute(
                """
                SELECT *
                FROM chat_turn_jobs
                WHERE user_id = %s
                  AND conversation_id = %s
                  AND channel = %s
                  AND status = 'collecting'
                  AND collect_until > NOW()
                  AND collect_deadline > NOW()
                ORDER BY id DESC
                LIMIT 1
                FOR UPDATE
                """,
                (user_id, conversation_id, channel),
            )
            row = cursor.fetchone()
            can_append = bool(
                row
                and int(row["message_count"]) < maximum_batch_messages
                and int(row["character_count"]) + character_count
                <= maximum_batch_characters
            )
            if can_append:
                new_count = int(row["message_count"]) + 1
                new_characters = int(row["character_count"]) + character_count
                close_now = (
                    new_count >= maximum_batch_messages
                    or new_characters >= maximum_batch_characters
                )
                cursor.execute(
                    """
                    UPDATE chat_turn_jobs
                    SET input_last_message_id = %s,
                        message_count = %s,
                        character_count = %s,
                        collect_until = CASE
                            WHEN %s THEN NOW()
                            ELSE LEAST(
                                collect_deadline,
                                NOW() + (%s * INTERVAL '1 millisecond')
                            )
                        END,
                        updated_at = NOW()
                    WHERE turn_id = %s
                    """,
                    (
                        message_id,
                        new_count,
                        new_characters,
                        close_now,
                        quiet_window_ms,
                        row["turn_id"],
                    ),
                )
                return str(row["turn_id"]), ChatTurnStatus.COLLECTING

            turn_id = f"turn_{uuid.uuid4().hex}"
            cursor.execute(
                """
                INSERT INTO chat_turn_jobs (
                    turn_id, user_id, conversation_id, channel, status,
                    input_first_message_id, input_last_message_id,
                    message_count, character_count, collect_until, collect_deadline,
                    attempt_count_known, counter_migration_version
                ) VALUES (
                    %s, %s, %s, %s, 'collecting', %s, %s, 1, %s,
                    NOW() + (%s * INTERVAL '1 millisecond'),
                    NOW() + (%s * INTERVAL '1 millisecond'),
                    TRUE, 3
                )
                """,
                (
                    turn_id,
                    user_id,
                    conversation_id,
                    channel,
                    message_id,
                    message_id,
                    character_count,
                    min(quiet_window_ms, maximum_window_ms),
                    maximum_window_ms,
                ),
            )
            return turn_id, ChatTurnStatus.COLLECTING

    @staticmethod
    def _find_existing_message(conn, user_id: str, client_message_id: str):
        with conn.cursor() as cursor:
            cursor.execute(
                """
                SELECT id, message_id, client_message_id, role, content,
                       message_type, agent_turn_id, reply_group_id,
                       sequence_in_group, in_reply_to_message_id, created_at,
                       conversation_channel, producer
                FROM chat_messages
                WHERE user_id = %s AND client_message_id = %s
                """,
                (user_id, client_message_id),
            )
            row = cursor.fetchone()
        if row is None:
            return None
        attachments = postgres_repositories._load_message_attachments(
            conn,
            user_id,
            [str(row["message_id"] or "")],
        )
        return PostgresAsyncChatRepository._history_message(
            row,
            attachments.get(str(row["message_id"] or ""), ()),
        )

    @staticmethod
    def _turn_for_message(conn, turn_id: str) -> ChatAcceptedTurn:
        if not turn_id:
            return ChatAcceptedTurn(turn_id="", status=ChatTurnStatus.COMPLETED)
        with conn.cursor() as cursor:
            cursor.execute(
                "SELECT status FROM chat_turn_jobs WHERE turn_id = %s",
                (turn_id,),
            )
            row = cursor.fetchone()
        status = ChatTurnStatus(str(row["status"])) if row else ChatTurnStatus.COMPLETED
        return ChatAcceptedTurn(turn_id=turn_id, status=status)

    @staticmethod
    def _history_message(row, attachments) -> ChatHistoryMessage:
        return ChatHistoryMessage(
            message_id=int(row["id"]),
            stable_message_id=str(row["message_id"] or ""),
            client_message_id=str(row["client_message_id"] or ""),
            role=str(row["role"]),
            message_type=str(row["message_type"]),
            content="" if row["message_type"] == "sticker" else str(row["content"]),
            content_parts=postgres_repositories._history_content_parts(attachments),
            sources=postgres_repositories._history_sources(attachments),
            created_at=row["created_at"],
            agent_turn_id=str(row["agent_turn_id"] or ""),
            reply_group_id=str(row["reply_group_id"] or ""),
            sequence_in_group=int(row["sequence_in_group"] or 0),
            in_reply_to_message_id=(
                int(row["in_reply_to_message_id"])
                if row["in_reply_to_message_id"] is not None
                else None
            ),
            conversation_channel=(
                str(row["conversation_channel"])
                if row["conversation_channel"] is not None
                else None
            ),
            producer=str(row["producer"] or ""),
        )

    @staticmethod
    def _turn_job(row) -> ChatTurnJob:
        return ChatTurnJob(
            turn_id=str(row["turn_id"]),
            user_id=str(row["user_id"]),
            conversation_id=str(row["conversation_id"]),
            channel=str(row.get("channel") or "app_chat"),
            reply_group_id=str(row.get("reply_group_id") or ""),
            status=ChatTurnStatus(str(row["status"])),
            input_first_message_id=int(row["input_first_message_id"]),
            input_last_message_id=int(row["input_last_message_id"]),
            message_count=int(row["message_count"]),
            character_count=int(row["character_count"]),
            attempt_count=int(row["attempt_count"]),
            max_attempts=int(row["max_attempts"]),
            started_at=row["started_at"],
            lease_generation=int(row["lease_generation"]),
        )
