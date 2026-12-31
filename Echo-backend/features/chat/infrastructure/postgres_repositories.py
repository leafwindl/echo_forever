import json
import uuid
from datetime import UTC, datetime
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from db.postgres_connection import get_connection, transaction
from shared.config import settings
from shared.prompting.history_sources import strip_echoed_history_labels

from features.agent.domain.entities import ContentPart, ContextNote, SourceReference
from features.auth.public import ensure_user_identity
from features.chat.domain.entities import (
    CHAT_CHANNEL_APP,
    CHAT_VISIBILITY_MAIN,
    ChatHistoryMessage,
    ExternalAssistantDelivery,
    InboundEventConflictError,
)
from features.chat.domain.inbound_images import (
    image_attachment_metadata,
    render_image_history_note,
)
from features.stickers.public import resolve_sticker_asset_url


def get_user_timezone(user_id: str, fallback: str) -> str:
    with get_connection() as conn, conn.cursor() as cursor:
        cursor.execute(
            "SELECT timezone FROM proactive_chat_preferences WHERE user_id = %s",
            (user_id,),
        )
        row = cursor.fetchone()
    candidate = str(row["timezone"] or "").strip() if row else ""
    return _resolve_timezone(candidate, fallback)


def _resolve_timezone(candidate: str, fallback: str) -> str:
    for value in (candidate, fallback, "UTC"):
        if not value.strip():
            continue
        try:
            ZoneInfo(value)
            return value
        except (ZoneInfoNotFoundError, ValueError):
            continue
    return "UTC"


def ensure_conversation(
    user_id: str,
    conversation_id: str | None = None,
    title: str | None = None,
    conn=None,
) -> str:
    if conn is None:
        with transaction() as tx:
            return ensure_conversation(user_id, conversation_id, title, conn=tx)

    ensure_user_identity(user_id=user_id, conn=conn)
    resolved_id = conversation_id or f"conv_{uuid.uuid4().hex}"
    with conn.cursor() as cursor:
        cursor.execute(
            """
            INSERT INTO conversations (conversation_id, user_id, title)
            VALUES (%s, %s, %s)
            ON CONFLICT(conversation_id) DO NOTHING
            """,
            (resolved_id, user_id, title),
        )
    return resolved_id


def get_or_create_active_conversation(user_id: str, conn=None) -> str:
    if conn is None:
        with transaction() as tx:
            return get_or_create_active_conversation(user_id, conn=tx)

    ensure_user_identity(user_id=user_id, conn=conn)
    with conn.cursor() as cursor:
        cursor.execute(
            """
            SELECT conversation_id
            FROM conversations
            WHERE user_id = %s AND status = 'active'
            ORDER BY updated_at DESC, id DESC
            LIMIT 1
            """,
            (user_id,),
        )
        row = cursor.fetchone()

        conversation_id = row["conversation_id"] if row else ensure_conversation(user_id, conn=conn)
        cursor.execute(
            """
            UPDATE chat_messages
            SET conversation_id = %s
            WHERE user_id = %s AND conversation_id IS NULL
            """,
            (conversation_id, user_id),
        )
    return conversation_id


def resolve_owned_active_conversation(
    user_id: str, conversation_id: str | None = None, conn=None
) -> str | None:
    if conn is None:
        with transaction() as tx:
            return resolve_owned_active_conversation(user_id, conversation_id, conn=tx)
    if conversation_id is None:
        return get_or_create_active_conversation(user_id, conn=conn)
    with conn.cursor() as cursor:
        cursor.execute(
            "SELECT conversation_id FROM conversations "
            "WHERE user_id = %s AND conversation_id = %s AND status = 'active'",
            (user_id, conversation_id),
        )
        row = cursor.fetchone()
    return str(row["conversation_id"]) if row else None


def get_conversation_summary(user_id: str, conversation_id: str) -> dict[str, object]:
    with get_connection() as conn, conn.cursor() as cursor:
        cursor.execute(
            """
                SELECT summary, COALESCE(summary_message_id, 0) AS summary_message_id
                FROM conversations
                WHERE user_id = %s AND conversation_id = %s
                """,
            (user_id, conversation_id),
        )
        row = cursor.fetchone()

    if not row:
        return {"summary": "", "summary_message_id": 0}

    return {
        "summary": row["summary"] or "",
        "summary_message_id": int(row["summary_message_id"] or 0),
    }


def update_conversation_summary(
    user_id: str,
    conversation_id: str,
    summary: str,
    summary_message_id: int,
    conn=None,
) -> None:
    if conn is None:
        with transaction() as tx:
            return update_conversation_summary(
                user_id, conversation_id, summary, summary_message_id, conn=tx
            )

    with conn.cursor() as cursor:
        cursor.execute(
            """
            UPDATE conversations
            SET summary = %s,
                summary_message_id = %s,
                updated_at = NOW()
            WHERE user_id = %s AND conversation_id = %s
            """,
            (summary, summary_message_id, user_id, conversation_id),
        )


def _add_message_record(
    user_id: str,
    role: str,
    content: str,
    conversation_id: str | None,
    message_type: str,
    conn,
    client_message_id: str | None = None,
    agent_turn_id: str | None = None,
    reply_group_id: str | None = None,
    sequence_in_group: int = 0,
    in_reply_to_message_id: int | None = None,
    visibility: str = CHAT_VISIBILITY_MAIN,
    *,
    producer: str,
    conversation_channel: str | None = None,
) -> tuple[int, str]:
    ensure_user_identity(user_id=user_id, conn=conn)
    message_id = f"msg_{uuid.uuid4().hex}"
    with conn.cursor() as cursor:
        cursor.execute(
            """
            INSERT INTO chat_messages (
                message_id, client_message_id, user_id, conversation_id, role,
                content, message_type, agent_turn_id, reply_group_id,
                sequence_in_group, in_reply_to_message_id, producer,
                conversation_channel, visibility
            )
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            RETURNING id
            """,
            (
                message_id,
                client_message_id,
                user_id,
                conversation_id,
                role,
                content,
                message_type,
                agent_turn_id,
                reply_group_id,
                sequence_in_group,
                in_reply_to_message_id,
                producer,
                conversation_channel,
                visibility,
            ),
        )
        inserted_row = cursor.fetchone()
        if role == "user":
            cursor.execute(
                """
                UPDATE proactive_chat_preferences
                SET consecutive_unanswered = 0,
                    cycle_started_at = NOW(), allowed_contact_seconds = 0,
                    last_accounted_at = NOW(), last_evaluated_slot = 0,
                    last_slot_result = NULL, updated_at = NOW()
                WHERE user_id = %s
                """,
                (user_id,),
            )
        if conversation_id:
            cursor.execute(
                """
                UPDATE conversations
                SET updated_at = NOW()
                WHERE user_id = %s AND conversation_id = %s
                """,
                (user_id, conversation_id),
            )
    return int(inserted_row["id"]), message_id


def add_external_assistant_message(
    *,
    user_id: str,
    content: str,
    idempotency_key: str,
    producer: str,
    content_parts: tuple[ContentPart, ...] = (),
    context_notes: tuple[ContextNote, ...] = (),
    origin_conversation_id: str | None = None,
) -> ExternalAssistantDelivery:
    with transaction() as conn:
        with conn.cursor() as cursor:
            if origin_conversation_id:
                cursor.execute(
                    "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))",
                    (json.dumps((user_id, idempotency_key), ensure_ascii=False),),
                )
            cursor.execute(
                """
                SELECT id, message_id, client_message_id, role, content,
                       message_type, agent_turn_id, reply_group_id,
                       sequence_in_group, in_reply_to_message_id, created_at,
                       conversation_id, conversation_channel, producer
                FROM chat_messages
                WHERE user_id = %s AND client_message_id = %s
                LIMIT 1
                """,
                (user_id, idempotency_key),
            )
            existing = cursor.fetchone()
        if existing is not None:
            message = ChatHistoryMessage(
                message_id=int(existing["id"]),
                stable_message_id=str(existing["message_id"] or ""),
                client_message_id=str(existing["client_message_id"] or ""),
                role=str(existing["role"]),
                content=str(existing["content"]),
                message_type=str(existing["message_type"]),
                content_parts=(),
                sources=(),
                agent_turn_id=str(existing["agent_turn_id"] or ""),
                reply_group_id=str(existing["reply_group_id"] or ""),
                sequence_in_group=int(existing["sequence_in_group"] or 0),
                in_reply_to_message_id=(
                    int(existing["in_reply_to_message_id"])
                    if existing["in_reply_to_message_id"] is not None
                    else None
                ),
                created_at=existing["created_at"],
                conversation_channel=(
                    str(existing["conversation_channel"])
                    if existing["conversation_channel"] is not None
                    else None
                ),
                producer=str(existing["producer"] or ""),
            )
            return ExternalAssistantDelivery(
                conversation_id=str(existing["conversation_id"] or ""),
                message=message,
                replayed=True,
            )

        conversation_id = resolve_owned_active_conversation(user_id, origin_conversation_id, conn=conn)
        if conversation_id is None:
            conversation_id = get_or_create_active_conversation(user_id, conn=conn)
        reply_group_id = f"external_{uuid.uuid4().hex}"
        internal_id, stable_id = _add_message_record(
            user_id=user_id,
            role="assistant",
            content=content,
            conversation_id=conversation_id,
            message_type="text",
            conn=conn,
            client_message_id=idempotency_key,
            reply_group_id=reply_group_id,
            producer=producer,
            conversation_channel=CHAT_CHANNEL_APP if origin_conversation_id else None,
        )
        _add_message_attachments(conn, user_id, stable_id, content_parts, 0)
        _add_context_notes(conn, user_id, stable_id, context_notes, position_offset=100)
        with conn.cursor() as cursor:
            cursor.execute(
                "SELECT created_at FROM chat_messages WHERE id = %s",
                (internal_id,),
            )
            created_at = cursor.fetchone()["created_at"]
        message = ChatHistoryMessage(
            message_id=internal_id,
            stable_message_id=stable_id,
            client_message_id=idempotency_key,
            role="assistant",
            content=content,
            message_type="text",
            content_parts=content_parts,
            sources=(),
            reply_group_id=reply_group_id,
            created_at=created_at,
            conversation_channel=CHAT_CHANNEL_APP if origin_conversation_id else None,
            producer=producer,
        )
        return ExternalAssistantDelivery(
            conversation_id=conversation_id,
            message=message,
            replayed=False,
        )


def add_internal_assistant_note(
    *,
    user_id: str,
    conversation_id: str,
    content: str,
    producer: str,
) -> int:
    """写一条不展示给客户端的内部动作留痕（visibility='internal'）。

    它不进入模型对话历史，由上下文装配经独立的系统事实通道读取。
    """
    with transaction() as conn:
        internal_id, _stable_id = _add_message_record(
            user_id=user_id,
            role="assistant",
            content=content,
            conversation_id=conversation_id,
            message_type="text",
            conn=conn,
            producer=producer,
            conversation_channel=None,
            visibility="internal",
        )
        return internal_id


def _add_message_attachments(
    conn,
    user_id: str,
    message_id: str,
    content_parts: tuple[ContentPart, ...],
    position_offset: int,
) -> None:
    image_parts = [part for part in content_parts if part.type == "image" and part.url]
    sticker_parts = [part for part in content_parts if part.type == "sticker" and part.sticker_id]
    if not image_parts and not sticker_parts:
        return
    with conn.cursor() as cursor:
        for index, part in enumerate(image_parts, start=position_offset):
            cursor.execute(
                """
                INSERT INTO chat_message_attachments (
                    attachment_id, message_id, user_id, attachment_type,
                    resource_id, position, metadata
                ) VALUES (%s, %s, %s, 'image', %s, %s, %s::jsonb)
                """,
                (
                    f"att_{uuid.uuid4().hex}",
                    message_id,
                    user_id,
                    "",
                    index,
                    json.dumps(image_attachment_metadata(part.url), ensure_ascii=False),
                ),
            )
        for index, part in enumerate(
            sticker_parts, start=position_offset + len(image_parts)
        ):
            cursor.execute(
                """
                SELECT description, semantic_tags, public_url
                FROM stickers
                WHERE sticker_id = %s
                  AND status = 'active'
                  AND (owner_type = 'echo' OR owner_user_id = %s)
                """,
                (part.sticker_id, user_id),
            )
            sticker = cursor.fetchone()
            if sticker is None:
                raise ValueError("Sticker attachment is unavailable")
            tags = sticker["semantic_tags"] or []
            if isinstance(tags, str):
                tags = json.loads(tags)
            metadata = {
                "description": str(sticker["description"] or ""),
                "semantic_tags": list(tags),
                "url": str(sticker["public_url"] or part.url or ""),
            }
            cursor.execute(
                """
                INSERT INTO chat_message_attachments (
                    attachment_id, message_id, user_id, attachment_type,
                    resource_id, position, metadata
                ) VALUES (%s, %s, %s, 'sticker', %s, %s, %s::jsonb)
                """,
                (
                    f"att_{uuid.uuid4().hex}",
                    message_id,
                    user_id,
                    part.sticker_id,
                    index,
                    json.dumps(metadata, ensure_ascii=False),
                ),
            )


def _add_context_notes(
    conn,
    user_id: str,
    message_id: str,
    context_notes: tuple[ContextNote, ...],
    position_offset: int = 0,
) -> None:
    """把工具看到的事实挂在消息上。只给模型看，不返回客户端。"""
    notes = [note for note in context_notes if note.text.strip()]
    if not notes:
        return
    with conn.cursor() as cursor:
        for index, note in enumerate(notes[:3], start=position_offset):
            cursor.execute(
                """
                INSERT INTO chat_message_attachments (
                    attachment_id, message_id, user_id, attachment_type,
                    resource_id, position, metadata
                ) VALUES (%s, %s, %s, 'context_note', '', %s, %s::jsonb)
                """,
                (
                    f"att_{uuid.uuid4().hex}",
                    message_id,
                    user_id,
                    index,
                    json.dumps({"text": note.text.strip()[:400]}, ensure_ascii=False),
                ),
            )


def add_chat_turn(
    user_id: str,
    conversation_id: str,
    user_message: str,
    assistant_reply: str,
    user_message_type: str = "text",
    assistant_message_type: str = "text",
    user_content_parts: tuple[ContentPart, ...] = (),
    assistant_content_parts: tuple[ContentPart, ...] = (),
    conversation_channel: str = CHAT_CHANNEL_APP,
    visibility: str = CHAT_VISIBILITY_MAIN,
    context_notes: tuple[ContextNote, ...] = (),
) -> tuple[int, int]:
    with transaction() as conn:
        user_message_id, user_stable_message_id = _add_message_record(
            user_id=user_id,
            role="user",
            content=user_message,
            conversation_id=conversation_id,
            message_type=user_message_type,
            conn=conn,
            conversation_channel=conversation_channel,
            visibility=visibility,
            producer="inbound",
        )
        _add_message_attachments(
            conn,
            user_id,
            user_stable_message_id,
            user_content_parts,
            position_offset=1 if user_message else 0,
        )
        assistant_message_id, assistant_stable_message_id = _add_message_record(
            user_id=user_id,
            role="assistant",
            content=assistant_reply,
            conversation_id=conversation_id,
            message_type=assistant_message_type,
            conn=conn,
            in_reply_to_message_id=user_message_id,
            conversation_channel=conversation_channel,
            visibility=visibility,
            producer="agent",
        )
        _add_message_attachments(
            conn,
            user_id,
            assistant_stable_message_id,
            assistant_content_parts,
            position_offset=1 if assistant_reply else 0,
        )
        _add_context_notes(
            conn,
            user_id,
            assistant_stable_message_id,
            context_notes,
            position_offset=100,
        )
        return user_message_id, assistant_message_id


def add_inbound_message(
    *,
    user_id: str,
    conversation_id: str,
    message: str,
    message_type: str = "text",
    content_parts: tuple[ContentPart, ...] = (),
    conversation_channel: str = CHAT_CHANNEL_APP,
    visibility: str = CHAT_VISIBILITY_MAIN,
    client_message_id: str | None = None,
) -> tuple[int, str, bool]:
    """先持久化已接收的用户消息；同一渠道事件重试只命中已有记录。"""

    def existing_row(conn):
        if not client_message_id:
            return None
        with conn.cursor() as cursor:
            cursor.execute(
                """
                SELECT id, message_id, conversation_id, role, content, message_type
                FROM chat_messages
                WHERE user_id = %s AND client_message_id = %s
                LIMIT 1
                """,
                (user_id, client_message_id),
            )
            return cursor.fetchone()

    def existing_result(conn, row) -> tuple[int, str, bool]:
        if str(row["role"]) != "user" or str(row["content"]) != message:
            raise InboundEventConflictError(
                "client_message_id cannot be reused with different chat content"
            )
        row_get = getattr(row, "get", None)
        stored_type = row_get("message_type") if callable(row_get) else None
        if stored_type is not None and str(stored_type) != message_type:
            raise InboundEventConflictError(
                "client_message_id cannot be reused with different message type"
            )
        expected_parts = tuple(
            part
            for part in content_parts
            if (part.type == "image" and part.url)
            or (part.type == "sticker" and part.sticker_id)
        )
        stable_message_id = row_get("message_id") if callable(row_get) else None
        if stable_message_id:
            attachments = _load_message_attachments(
                conn, user_id, [str(stable_message_id)]
            ).get(str(stable_message_id), ())
        else:
            attachments = ()
        if _history_content_parts(attachments, include_images=True) != expected_parts:
            raise InboundEventConflictError(
                "client_message_id cannot be reused with different attachments"
            )
        return int(row["id"]), str(row["conversation_id"]), False

    try:
        with transaction() as conn:
            existing = existing_row(conn)
            if existing is not None:
                return existing_result(conn, existing)
            message_id, stable_message_id = _add_message_record(
                user_id=user_id,
                role="user",
                content=message,
                conversation_id=conversation_id,
                message_type=message_type,
                conn=conn,
                client_message_id=client_message_id,
                conversation_channel=conversation_channel,
                visibility=visibility,
                producer="inbound",
            )
            _add_message_attachments(
                conn,
                user_id,
                stable_message_id,
                content_parts,
                position_offset=1 if message else 0,
            )
            return message_id, conversation_id, True
    except ValueError:
        raise
    except Exception:
        # 并发重试可能同时插入同一事件；唯一索引兜底后回查已提交记录。
        if not client_message_id:
            raise
        with get_connection() as conn:
            existing = existing_row(conn)
            if existing is None:
                raise
            return existing_result(conn, existing)


def append_assistant_turn(
    *,
    user_id: str,
    conversation_id: str,
    user_message_id: int,
    assistant_reply: str,
    assistant_message_type: str = "text",
    assistant_content_parts: tuple[ContentPart, ...] = (),
    conversation_channel: str = CHAT_CHANNEL_APP,
    visibility: str = CHAT_VISIBILITY_MAIN,
    context_notes: tuple[ContextNote, ...] = (),
) -> tuple[int, int]:
    """给已经持久化的用户消息追加一次助手回复，不重复插入用户消息。"""
    with transaction() as conn:
        with conn.cursor() as cursor:
            cursor.execute(
                """
                SELECT id, conversation_channel, visibility
                FROM chat_messages
                WHERE id = %s
                  AND user_id = %s
                  AND conversation_id = %s
                  AND role = 'user'
                  AND status = 'active'
                """,
                (user_message_id, user_id, conversation_id),
            )
            row = cursor.fetchone()
        if row is None:
            raise ValueError("User message is unavailable for assistant reply")
        actual_channel = str(row["conversation_channel"] or conversation_channel)
        actual_visibility = str(row["visibility"] or visibility)
        assistant_message_id, assistant_stable_message_id = _add_message_record(
            user_id=user_id,
            role="assistant",
            content=assistant_reply,
            conversation_id=conversation_id,
            message_type=assistant_message_type,
            conn=conn,
            in_reply_to_message_id=user_message_id,
            conversation_channel=actual_channel,
            visibility=actual_visibility,
            producer="agent",
        )
        _add_message_attachments(
            conn,
            user_id,
            assistant_stable_message_id,
            assistant_content_parts,
            position_offset=1 if assistant_reply else 0,
        )
        _add_context_notes(
            conn,
            user_id,
            assistant_stable_message_id,
            context_notes,
            position_offset=100,
        )
        return user_message_id, assistant_message_id


def count_user_messages(user_id: str, conversation_id: str) -> int:
    with get_connection() as conn, conn.cursor() as cursor:
        cursor.execute(
            """
                SELECT COUNT(*) AS message_count
                FROM chat_messages
                WHERE user_id = %s
                  AND conversation_id = %s
                  AND role = 'user'
                  AND status = 'active'
                  AND NOT EXISTS (
                      SELECT 1 FROM device_voice_turns dvt
                      WHERE dvt.speaker_role = 'unknown'
                        AND dvt.user_message_id = chat_messages.id
                  )
                """,
            (user_id, conversation_id),
        )
        row = cursor.fetchone()
    return int(row["message_count"]) if row else 0


def list_recent_user_messages(
    user_id: str,
    conversation_id: str,
    limit: int,
) -> tuple[tuple[int, str], ...]:
    with get_connection() as conn, conn.cursor() as cursor:
        cursor.execute(
            """
                SELECT id, content
                FROM chat_messages
                WHERE user_id = %s
                  AND conversation_id = %s
                  AND role = 'user'
                  AND status = 'active'
                  AND NOT EXISTS (
                      SELECT 1 FROM device_voice_turns dvt
                      WHERE dvt.speaker_role = 'unknown'
                        AND dvt.user_message_id = chat_messages.id
                  )
                ORDER BY id DESC
                LIMIT %s
                """,
            (user_id, conversation_id, limit),
        )
        rows = cursor.fetchall()
    rows.reverse()
    return tuple((int(row["id"]), str(row["content"])) for row in rows)


def get_turn_owner_state(turn_id: str) -> tuple[str, bool, str] | None:
    """只读：turn 状态、租约是否过期、当前绑定的 run_id。

    供 agent 启动/周期收敛判断 Run 的执行归属是否仍然有效。
    """
    if not turn_id:
        return None
    with get_connection() as conn, conn.cursor() as cursor:
        cursor.execute(
            """
            SELECT status,
                   (lease_expires_at IS NOT NULL AND lease_expires_at < NOW())
                       AS lease_expired,
                   agent_run_id
            FROM chat_turn_jobs
            WHERE turn_id = %s
            """,
            (turn_id,),
        )
        row = cursor.fetchone()
    if row is None:
        return None
    return (
        str(row["status"]),
        bool(row["lease_expired"]),
        str(row["agent_run_id"] or ""),
    )


def clear_context(user_id: str) -> tuple[int, int, tuple[str, ...]]:
    with transaction() as conn, conn.cursor() as cursor:
        cursor.execute(
            """
            UPDATE chat_turn_jobs
            SET status = 'cancelled', lease_expires_at = NULL,
                completed_at = NOW(), updated_at = NOW(),
                error_code = 'conversation_cleared'
            WHERE user_id = %s
              AND status IN ('collecting', 'queued', 'running')
            RETURNING agent_run_id
            """,
            (user_id,),
        )
        cancelled_run_ids = tuple(
            str(row["agent_run_id"]).strip()
            for row in cursor.fetchall()
            if str(row["agent_run_id"] or "").strip()
        )
        cursor.execute(
            """
                DELETE FROM chat_message_attachments
                WHERE user_id = %s
                   OR message_id IN (
                        SELECT message_id FROM chat_messages WHERE user_id = %s
                   )
                """,
            (user_id, user_id),
        )
        cursor.execute("DELETE FROM chat_messages WHERE user_id = %s", (user_id,))
        deleted_messages = max(cursor.rowcount, 0)

        cursor.execute(
            """
                UPDATE conversations
                SET summary = '',
                    summary_message_id = 0,
                    updated_at = NOW()
                WHERE user_id = %s
                """,
            (user_id,),
        )
        reset_conversations = max(cursor.rowcount, 0)

    return deleted_messages, reset_conversations, cancelled_run_ids


def get_history(
    user_id: str,
    limit: int = 20,
    conversation_id: str | None = None,
    after_message_id: int = 0,
    before_message_id: int | None = None,
    timezone_name: str = "UTC",
    channel: str | None = None,
) -> list[dict[str, str]]:
    """读取历史消息。

    模型历史默认排除 visibility='internal' 的内部动作留痕：它们不是 Echo
    对用户说过的话，改由 get_internal_context_notes 走独立系统事实通道。

    `channel` 为可选过滤：只匹配该对话渠道的消息；自主消息（渠道为 NULL）
    不会出现在过滤结果里。上下文装配默认不传，保持既有行为。
    """
    with get_connection() as conn:
        with conn.cursor() as cursor:
            before_clause = "AND id < %s" if before_message_id is not None else ""
            channel_clause = "AND conversation_channel = %s" if channel is not None else ""
            if conversation_id:
                params: list[object] = [user_id, conversation_id, after_message_id]
                if before_message_id is not None:
                    params.append(before_message_id)
                if channel is not None:
                    params.append(channel)
                params.append(limit)
                cursor.execute(
                    f"""
                    SELECT message_id, role, content, created_at, message_type,
                           conversation_channel, producer
                    FROM chat_messages
                    WHERE user_id = %s
                      AND conversation_id = %s
                      AND id > %s
                      {before_clause}
                      {channel_clause}
                      AND status = 'active'
                      AND visibility <> 'internal'
                      AND NOT EXISTS (
                          SELECT 1 FROM device_voice_turns dvt
                          WHERE dvt.speaker_role = 'unknown'
                            AND (dvt.user_message_id = chat_messages.id
                                 OR dvt.assistant_message_id = chat_messages.id)
                      )
                    ORDER BY id DESC
                    LIMIT %s
                    """,
                    params,
                )
            else:
                params = [user_id, after_message_id]
                if before_message_id is not None:
                    params.append(before_message_id)
                if channel is not None:
                    params.append(channel)
                params.append(limit)
                cursor.execute(
                    f"""
                    SELECT message_id, role, content, created_at, message_type,
                           conversation_channel, producer
                    FROM chat_messages
                    WHERE user_id = %s
                      AND id > %s
                      {before_clause}
                      {channel_clause}
                      AND status = 'active'
                      AND visibility <> 'internal'
                      AND NOT EXISTS (
                          SELECT 1 FROM device_voice_turns dvt
                          WHERE dvt.speaker_role = 'unknown'
                            AND (dvt.user_message_id = chat_messages.id
                                 OR dvt.assistant_message_id = chat_messages.id)
                      )
                    ORDER BY id DESC
                    LIMIT %s
                    """,
                    params,
                )
            rows = cursor.fetchall()
        attachments = _load_message_attachments(
            conn,
            user_id,
            [str(row["message_id"] or "") for row in rows],
        )

    rows.reverse()
    return _render_timestamped_history(
        rows,
        timezone_name,
        attachments=attachments,
    )


INTERNAL_CONTEXT_NOTE_LIMIT = 5
INTERNAL_CONTEXT_NOTE_MAX_CHARS = 1200
# A6-02：已知由外部数据填充的内部留痕（如 B 站候选）在独立不可信数据通道
# 落地前不进入 system 事实通道；记录本身保留在数据库，不影响审计与来源追溯。
EXTERNAL_CONTEXT_NOTE_PRODUCERS = frozenset({"bili_worker"})


def get_internal_context_notes(
    user_id: str,
    conversation_id: str,
    *,
    after_message_id: int = 0,
    before_message_id: int | None = None,
    limit: int = INTERNAL_CONTEXT_NOTE_LIMIT,
    timezone_name: str = "UTC",
) -> list[dict[str, str]]:
    """读取可信的内部动作留痕，供上下文装配走独立系统事实通道。

    只读 visibility='internal' 的未删除记录，按时间升序返回；get_history
    默认排除这些记录，它们不得冒充 Echo 对用户说过的历史消息。
    producer 属于外部数据来源时（如 bili_worker 的 B 站候选）在此过滤，
    不进入 system 消息；待 A13 独立不可信数据通道落地后再按来源注入。
    """
    clean_conversation_id = (conversation_id or "").strip()
    if not clean_conversation_id:
        return []
    before_clause = "AND id < %s" if before_message_id is not None else ""
    params: list[object] = [user_id, clean_conversation_id, after_message_id]
    if before_message_id is not None:
        params.append(before_message_id)
    params.append(sorted(EXTERNAL_CONTEXT_NOTE_PRODUCERS))
    params.append(max(1, int(limit)))
    with get_connection() as conn, conn.cursor() as cursor:
        cursor.execute(
            f"""
            SELECT content, producer, created_at
            FROM chat_messages
            WHERE user_id = %s
              AND conversation_id = %s
              AND id > %s
              {before_clause}
              AND status = 'active'
              AND visibility = 'internal'
              AND producer <> ALL(%s::text[])
            ORDER BY id DESC
            LIMIT %s
            """,
            params,
        )
        rows = list(cursor.fetchall())
    rows.reverse()
    try:
        zone = ZoneInfo(timezone_name)
    except ZoneInfoNotFoundError:
        zone = ZoneInfo("UTC")
    notes: list[dict[str, str]] = []
    for row in rows:
        content = str(row["content"] or "").strip()
        if not content:
            continue
        created_at = row["created_at"]
        if created_at.tzinfo is None:
            created_at = created_at.replace(tzinfo=UTC)
        notes.append(
            {
                "content": content[:INTERNAL_CONTEXT_NOTE_MAX_CHARS],
                "producer": str(row["producer"] or ""),
                "local_time": created_at.astimezone(zone).isoformat(timespec="seconds"),
            }
        )
    return notes


def get_message_by_id(user_id: str, message_id: str) -> dict[str, object] | None:
    """按稳定 message_id 取原始消息与附件，供摘要来源回查。

    `user_id` 必须由调用方（Runtime）注入，不能来自模型，避免跨用户读取。
    """
    clean_message_id = message_id.strip()
    if not clean_message_id:
        return None
    with get_connection() as conn, conn.cursor() as cursor:
        cursor.execute(
            """
            SELECT id, message_id, role, content, message_type, created_at,
                   conversation_channel, producer, in_reply_to_message_id,
                   agent_turn_id, reply_group_id, sequence_in_group
            FROM chat_messages
            WHERE user_id = %s AND message_id = %s
            """,
            (user_id, clean_message_id),
        )
        row = cursor.fetchone()
        if row is None:
            return None
        attachments = _load_message_attachments(conn, user_id, [clean_message_id])

    return _message_detail_payload(row, attachments.get(clean_message_id, ()))


def get_chat_message_detail_for_channel(
    user_id: str,
    message_id: str,
    *,
    channel: str = CHAT_CHANNEL_APP,
) -> dict[str, object] | None:
    """供当前账号回查自己某频道的主聊天消息（含图片附件）。"""
    clean_message_id = message_id.strip()
    if not clean_message_id:
        return None
    with get_connection() as conn, conn.cursor() as cursor:
        cursor.execute(
            """
            SELECT id, message_id, role, content, message_type, created_at,
                   conversation_channel, producer, in_reply_to_message_id,
                   agent_turn_id, reply_group_id, sequence_in_group
            FROM chat_messages
            WHERE user_id = %s AND message_id = %s
              AND visibility = 'main_chat' AND status = 'active'
              AND (
                  conversation_channel = %s
                  OR (%s = 'app_chat' AND conversation_channel IS NULL)
              )
            """,
            (user_id, clean_message_id, channel, channel),
        )
        row = cursor.fetchone()
        if row is None:
            return None
        attachments = _load_message_attachments(conn, user_id, [clean_message_id])
    return _message_detail_payload(row, attachments.get(clean_message_id, ()))


def _message_detail_payload(
    row: dict[str, object],
    attachment_rows: tuple[dict[str, object], ...],
) -> dict[str, object]:
    return {
        "message_id": str(row["message_id"]),
        "internal_id": int(row["id"]),
        "role": str(row["role"]),
        "content": str(row["content"]),
        "message_type": str(row["message_type"]),
        "conversation_channel": (
            str(row["conversation_channel"])
            if row["conversation_channel"] is not None
            else None
        ),
        "producer": str(row["producer"] or ""),
        "in_reply_to_message_id": (
            int(row["in_reply_to_message_id"])
            if row["in_reply_to_message_id"] is not None
            else None
        ),
        "agent_turn_id": str(row["agent_turn_id"] or ""),
        "reply_group_id": str(row["reply_group_id"] or ""),
        "sequence_in_group": int(row["sequence_in_group"] or 0),
        "created_at": row["created_at"].isoformat(),
        "content_parts": _history_content_parts(attachment_rows, include_images=True),
        "sources": _history_sources(attachment_rows),
    }


def _render_timestamped_history(
    rows,
    timezone_name: str,
    attachments: dict[str, tuple[dict[str, object], ...]] | None = None,
) -> list[dict[str, str]]:
    try:
        zone = ZoneInfo(timezone_name)
    except ZoneInfoNotFoundError:
        zone = ZoneInfo("UTC")

    messages: list[dict[str, str]] = []
    for row in rows:
        created_at = row["created_at"]
        if created_at.tzinfo is None:
            created_at = created_at.replace(tzinfo=UTC)
        local_created_at = created_at.astimezone(zone)
        content = str(row["content"])
        if row["role"] == "assistant" and row.get("producer") == "agent":
            cleaned = strip_echoed_history_labels(content)
            if cleaned != content:
                content = cleaned.strip()
        rendered = _append_history_facts(
            content,
            (attachments or {}).get(str(row["message_id"] or ""), ()),
        )
        messages.append(
            {
                "role": str(row["role"]),
                "content": rendered,
                "local_time": local_created_at.isoformat(timespec="seconds"),
                # Structured provenance stays out of model text; the context
                # builder turns it into untrusted-source metadata.
                "conversation_channel": str(row.get("conversation_channel") or ""),
                "producer": str(row.get("producer") or ""),
                "message_type": str(row.get("message_type") or "text"),
                "has_attachments": bool(
                    (attachments or {}).get(str(row.get("message_id") or ""), ())
                ),
            }
        )
    return messages


def _append_history_facts(
    content: str,
    attachments: tuple[dict[str, object], ...],
) -> str:
    """把来源链接和工具事实附在消息后，供后续追问。

    模型此前完全看不到历史消息的来源，`search_web` 给出的链接下一轮就断。
    """
    if not attachments:
        return content
    lines: list[str] = []
    for attachment in attachments:
        attachment_type = str(attachment.get("type") or "")
        metadata = attachment.get("metadata") or {}
        if attachment_type == "source":
            title = str(metadata.get("title") or "").strip()
            url = str(metadata.get("url") or "").strip()
            if url:
                lines.append(f"[来源] {title} {url}".strip())
        elif attachment_type == "context_note":
            text = str(metadata.get("text") or "").strip()
            if text:
                lines.append(f"[事实] {text}")
        elif attachment_type == "image":
            lines.append(f"[图片] {render_image_history_note(metadata)}")
    if not lines:
        return content
    return "\n".join([content, *lines]).strip()


def filter_owned_message_ids(
    *,
    user_id: str,
    conversation_id: str,
    message_ids: set[str],
) -> set[str]:
    """返回仍存在、属于该账号/会话且可见的稳定消息 ID。

    internal 记录不再是摘要的合法来源：旧摘要里的内部稳定 ID 不得被
    再次带进新摘要，也不得把内部留痕当作用户/助手对话。
    """
    clean_ids = [message_id for message_id in message_ids if message_id]
    if not clean_ids:
        return set()
    with get_connection() as conn, conn.cursor() as cursor:
        cursor.execute(
            """
            SELECT message_id FROM chat_messages
            WHERE user_id = %s
              AND conversation_id = %s
              AND message_id = ANY(%s)
              AND status = 'active'
              AND visibility <> 'internal'
            """,
            (user_id, conversation_id, clean_ids),
        )
        return {str(row["message_id"]) for row in cursor.fetchall()}


def get_conversation_messages(
    user_id: str,
    conversation_id: str,
    after_message_id: int = 0,
    *,
    exclude_internal: bool = False,
) -> list[dict[str, object]]:
    """读取会话活跃消息（默认保持含 internal 的既有合同）。

    摘要专用候选传入 exclude_internal=True，排除 visibility='internal'，
    原始历史/其它消费者默认行为不变。
    """
    visibility_clause = "\n                  AND visibility <> 'internal'" if exclude_internal else ""
    with get_connection() as conn:
        with conn.cursor() as cursor:
            cursor.execute(
                f"""
                SELECT id, message_id, role, content, message_type, created_at
                FROM chat_messages
                WHERE user_id = %s
                  AND conversation_id = %s
                  AND id > %s
                  AND status = 'active'{visibility_clause}
                ORDER BY id ASC
                """,
                (user_id, conversation_id, after_message_id),
            )
            rows = cursor.fetchall()
        attachments = _load_message_attachments(
            conn,
            user_id,
            [str(row["message_id"] or "") for row in rows],
        )

    return [
        {
            "id": int(row["id"]),
            "stable_message_id": str(row["message_id"] or ""),
            "role": row["role"],
            "content": _render_message_content(
                str(row["content"]),
                attachments.get(str(row["message_id"] or ""), ()),
            ),
            "message_type": row["message_type"],
            "timestamp": row["created_at"],
        }
        for row in rows
    ]


def list_recent_assistant_contents(
    user_id: str,
    limit: int = 12,
) -> tuple[str, ...]:
    with get_connection() as conn, conn.cursor() as cursor:
        cursor.execute(
            """
            SELECT content
            FROM chat_messages
            WHERE user_id = %s
              AND role = 'assistant'
              AND status = 'active'
            ORDER BY id DESC
            LIMIT %s
            """,
            (user_id, limit),
        )
        return tuple(str(row["content"] or "") for row in cursor.fetchall())


def list_recent_chat_user_ids(limit: int = 100) -> tuple[str, ...]:
    """Return users with recent chat activity for the presence heartbeat."""
    with get_connection() as conn, conn.cursor() as cursor:
        cursor.execute(
            """
            SELECT user_id
            FROM chat_messages
            WHERE created_at >= NOW() - INTERVAL '7 days'
            GROUP BY user_id
            ORDER BY MAX(created_at) DESC
            LIMIT %s
            """,
            (limit,),
        )
        return tuple(str(row["user_id"]) for row in cursor.fetchall())


def list_messages_page(
    user_id: str,
    conversation_id: str,
    before_id: int | None,
    after_id: int | None,
    limit: int,
    channel: str = CHAT_CHANNEL_APP,
) -> tuple[list[dict[str, object]], bool]:
    params: list[object] = [user_id, conversation_id, channel]
    cursor_clause = ""
    order_direction = "DESC"
    if before_id is not None:
        cursor_clause = "AND id < %s"
        params.append(before_id)
    elif after_id is not None:
        cursor_clause = "AND id > %s"
        order_direction = "ASC"
        params.append(after_id)
    params.append(limit + 1)

    with get_connection() as conn:
        with conn.cursor() as cursor:
            cursor.execute(
                f"""
                SELECT id, message_id, client_message_id, role, content,
                       message_type, agent_turn_id, reply_group_id,
                       sequence_in_group, in_reply_to_message_id, created_at,
                       conversation_channel, producer, visibility
                FROM chat_messages
                WHERE user_id = %s
                  AND conversation_id = %s
                  AND status = 'active'
                  AND visibility = 'main_chat'
                  AND (conversation_channel = %s OR conversation_channel IS NULL)
                  {cursor_clause}
                ORDER BY id {order_direction}
                LIMIT %s
                """,
                params,
            )
            rows = cursor.fetchall()
        has_more = len(rows) > limit
        page_rows = rows[:limit]
        attachments = _load_message_attachments(
            conn,
            user_id,
            [str(row["message_id"] or "") for row in page_rows],
        )

    if after_id is None:
        page_rows.reverse()
    return (
        [
            {
                "message_id": int(row["id"]),
                "stable_message_id": str(row["message_id"] or ""),
                "client_message_id": str(row["client_message_id"] or ""),
                "role": str(row["role"]),
                "content": "" if row["message_type"] == "sticker" else str(row["content"]),
                "message_type": str(row["message_type"]),
                "content_parts": _history_content_parts(
                    attachments.get(str(row["message_id"] or ""), ())
                ),
                "sources": _history_sources(
                    attachments.get(str(row["message_id"] or ""), ())
                ),
                "agent_turn_id": str(row["agent_turn_id"] or ""),
                "reply_group_id": str(row["reply_group_id"] or ""),
                "sequence_in_group": int(row["sequence_in_group"] or 0),
                "in_reply_to_message_id": (
                    int(row["in_reply_to_message_id"])
                    if row["in_reply_to_message_id"] is not None
                    else None
                ),
                "created_at": row["created_at"],
                "conversation_channel": (
                    str(row["conversation_channel"])
                    if row["conversation_channel"] is not None
                    else None
                ),
                "producer": str(row["producer"] or ""),
                "visibility": str(row["visibility"] or CHAT_VISIBILITY_MAIN),
            }
            for row in page_rows
        ],
        has_more,
    )




def get_conversation_timing(
    user_id: str,
    conversation_id: str | None,
    *,
    current_message_id: int | None = None,
) -> dict[str, object] | None:
    if not conversation_id:
        return None
    with get_connection() as conn, conn.cursor() as cursor:
        current_at = datetime.now(UTC)
        before_clause = ""
        params: list[object] = [user_id, conversation_id]
        if current_message_id is not None:
            cursor.execute(
                """
                SELECT created_at
                FROM chat_messages
                WHERE user_id = %s AND conversation_id = %s AND id = %s
                """,
                (user_id, conversation_id, current_message_id),
            )
            current_row = cursor.fetchone()
            if current_row is not None:
                current_at = current_row["created_at"]
            before_clause = "AND id < %s"
            params.append(current_message_id)
        cursor.execute(
            f"""
            SELECT created_at
            FROM chat_messages
            WHERE user_id = %s
              AND conversation_id = %s
              AND role = 'user'
              AND status = 'active'
              {before_clause}
            ORDER BY id DESC
            LIMIT 1
            """,
            params,
        )
        previous = cursor.fetchone()
    if previous is None:
        return None
    previous_at = previous["created_at"]
    if current_at.tzinfo is None:
        current_at = current_at.replace(tzinfo=UTC)
    if previous_at.tzinfo is None:
        previous_at = previous_at.replace(tzinfo=UTC)
    gap_seconds = max(int((current_at - previous_at).total_seconds()), 0)
    state = classify_conversation_gap(gap_seconds)
    return {
        "gap_seconds": gap_seconds,
        "state": state,
        "should_acknowledge_gap": state in {"returned", "long_absence"},
        "current_message_at": current_at.isoformat(),
        "previous_user_at": previous_at.isoformat(),
    }


def classify_conversation_gap(gap_seconds: int) -> str:
    if gap_seconds <= settings.conversation_active_max_seconds:
        return "active"
    if gap_seconds < settings.conversation_returned_min_seconds:
        return "recent"
    if gap_seconds < settings.conversation_long_absence_seconds:
        return "returned"
    return "long_absence"


def _load_message_attachments(
    conn,
    user_id: str,
    message_ids: list[str],
) -> dict[str, tuple[dict[str, object], ...]]:
    clean_ids = [message_id for message_id in message_ids if message_id]
    if not clean_ids:
        return {}
    with conn.cursor() as cursor:
        cursor.execute(
            """
            SELECT attachment.message_id, attachment.attachment_type,
                   attachment.resource_id, attachment.position, attachment.metadata,
                   sticker.sticker_id AS sticker_owned_id,
                   sticker.source AS sticker_source,
                   sticker.storage_key AS sticker_storage_key,
                   sticker.public_url AS sticker_public_url
            FROM chat_message_attachments attachment
            LEFT JOIN stickers sticker
              ON attachment.attachment_type = 'sticker'
             AND sticker.sticker_id = attachment.resource_id
             AND (sticker.owner_type = 'echo' OR sticker.owner_user_id = %s)
            WHERE attachment.message_id = ANY(%s)
              AND attachment.user_id = %s
            ORDER BY attachment.message_id, attachment.position, attachment.id
            """,
            (user_id, clean_ids, user_id),
        )
        rows = cursor.fetchall()
    grouped: dict[str, list[dict[str, object]]] = {}
    for row in rows:
        # 贴纸被引用时也要确认它现在仍归本账号或属于 Echo 公共素材。
        if str(row["attachment_type"]) == "sticker" and not row["sticker_owned_id"]:
            continue
        metadata = row["metadata"] or {}
        if isinstance(metadata, str):
            metadata = json.loads(metadata)
        metadata = dict(metadata)
        if str(row["attachment_type"]) == "sticker" and row["sticker_storage_key"]:
            metadata["url"] = resolve_sticker_asset_url(
                source=str(row["sticker_source"] or ""),
                storage_key=str(row["sticker_storage_key"] or ""),
                public_url=str(row["sticker_public_url"] or metadata.get("url") or ""),
            )
        grouped.setdefault(str(row["message_id"]), []).append(
            {
                "type": str(row["attachment_type"]),
                "resource_id": str(row["resource_id"]),
                "position": int(row["position"]),
                "metadata": metadata,
            }
        )
    return {key: tuple(value) for key, value in grouped.items()}


def _history_content_parts(
    attachments: tuple[dict[str, object], ...],
    *,
    include_images: bool = False,
) -> tuple[ContentPart, ...]:
    """历史消息的附件摘要。

    `image` 只在按 ID 回查时返回；APP 历史契约目前只接受 text/sticker，
    无条件返回 image 会让客户端序列化直接 500。
    """
    parts: list[ContentPart] = []
    for attachment in attachments:
        attachment_type = str(attachment.get("type") or "")
        metadata = attachment.get("metadata") or {}
        if attachment_type == "image":
            if not include_images:
                continue
            parts.append(
                ContentPart(
                    type="image",
                    url=str(metadata.get("url") or ""),
                )
            )
            continue
        if attachment_type != "sticker":
            continue
        parts.append(
            ContentPart(
                type="sticker",
                sticker_id=str(attachment.get("resource_id") or ""),
                url=str(metadata.get("url") or ""),
            )
        )
    return tuple(parts)


def _history_sources(
    attachments: tuple[dict[str, object], ...],
) -> tuple[SourceReference, ...]:
    sources: list[SourceReference] = []
    for attachment in attachments:
        if attachment.get("type") != "source":
            continue
        metadata = attachment.get("metadata") or {}
        sources.append(
            SourceReference(
                title=str(metadata.get("title") or "来源"),
                url=str(metadata.get("url") or ""),
                snippet=str(metadata.get("snippet") or ""),
                published_at=(
                    str(metadata.get("published_at"))
                    if metadata.get("published_at")
                    else None
                ),
            )
        )
    return tuple(sources)


def _add_source_attachments(
    conn,
    user_id: str,
    message_id: str,
    sources: tuple[SourceReference, ...],
    position_offset: int = 0,
) -> None:
    if not sources:
        return
    with conn.cursor() as cursor:
        for index, source in enumerate(sources, start=position_offset):
            metadata = {
                "title": source.title,
                "url": source.url,
                "snippet": source.snippet,
                "published_at": source.published_at,
            }
            cursor.execute(
                """
                INSERT INTO chat_message_attachments (
                    attachment_id, message_id, user_id, attachment_type,
                    resource_id, position, metadata
                ) VALUES (%s, %s, %s, 'source', %s, %s, %s::jsonb)
                """,
                (
                    f"att_{uuid.uuid4().hex}",
                    message_id,
                    user_id,
                    source.url,
                    index,
                    json.dumps(metadata, ensure_ascii=False),
                ),
            )


def _render_message_content(
    content: str,
    attachments: tuple[dict[str, object], ...],
    *,
    include_sticker_descriptions: bool = True,
) -> str:
    sticker_lines: list[str] = []
    for attachment in attachments:
        if attachment.get("type") != "sticker":
            continue
        metadata = attachment.get("metadata") or {}
        description = str(metadata.get("description") or "").strip()
        tags = metadata.get("semantic_tags") or []
        tag_text = "、".join(str(tag) for tag in tags) or "未提供"
        if include_sticker_descriptions and description:
            sticker_lines.append(
                f"- 表情包 {attachment.get('resource_id')}：描述={description}；语义标签={tag_text}"
            )
        else:
            sticker_lines.append(f"- 表情包语义标签={tag_text}")
    if not sticker_lines:
        return content
    return "\n".join(
        [content, "", "[本条消息的可信结构化附件]", *sticker_lines]
    ).strip()


def claim_chat_request(
    user_id: str,
    request_id: str,
    request_fingerprint: str,
) -> tuple[str, dict[str, object] | None]:
    with transaction() as conn, conn.cursor() as cursor:
        cursor.execute(
            """
            INSERT INTO chat_request_results (
                user_id, request_id, request_fingerprint, status
            ) VALUES (%s, %s, %s, 'processing')
            ON CONFLICT (user_id, request_id) DO NOTHING
            """,
            (user_id, request_id, request_fingerprint),
        )
        if cursor.rowcount == 1:
            return "claimed", None

        cursor.execute(
            """
            SELECT request_fingerprint, status, response_payload
            FROM chat_request_results
            WHERE user_id = %s AND request_id = %s
            FOR UPDATE
            """,
            (user_id, request_id),
        )
        row = cursor.fetchone()
        if row is None:
            return "in_progress", None
        if row["request_fingerprint"] != request_fingerprint:
            return "conflict", None
        if row["status"] == "completed" and row["response_payload"] is not None:
            payload = row["response_payload"]
            if isinstance(payload, str):
                payload = json.loads(payload)
            return "completed", dict(payload)

        cursor.execute(
            """
            UPDATE chat_request_results
            SET status = 'processing', error_code = NULL, updated_at = NOW()
            WHERE user_id = %s
              AND request_id = %s
              AND status = 'processing'
              AND updated_at < NOW() - INTERVAL '5 minutes'
            """,
            (user_id, request_id),
        )
        return ("claimed", None) if cursor.rowcount == 1 else ("in_progress", None)


def complete_chat_request(
    user_id: str,
    request_id: str,
    request_fingerprint: str,
    response_payload: dict[str, object],
) -> None:
    with transaction() as conn, conn.cursor() as cursor:
        cursor.execute(
            """
            UPDATE chat_request_results
            SET status = 'completed', response_payload = %s::jsonb,
                error_code = NULL, updated_at = NOW()
            WHERE user_id = %s
              AND request_id = %s
              AND request_fingerprint = %s
              AND status = 'processing'
            """,
            (
                json.dumps(response_payload, ensure_ascii=False),
                user_id,
                request_id,
                request_fingerprint,
            ),
        )
        if cursor.rowcount != 1:
            raise RuntimeError("Chat request result could not be completed")


def abandon_chat_request(
    user_id: str,
    request_id: str,
    request_fingerprint: str,
) -> None:
    with transaction() as conn, conn.cursor() as cursor:
        cursor.execute(
            """
            DELETE FROM chat_request_results
            WHERE user_id = %s
              AND request_id = %s
              AND request_fingerprint = %s
              AND status = 'processing'
            """,
            (user_id, request_id, request_fingerprint),
        )
