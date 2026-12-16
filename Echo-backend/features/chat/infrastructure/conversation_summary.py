import logging
import re

from providers.llm_provider import get_llm_provider
from shared.config import settings

from features.chat.infrastructure import postgres_repositories

logger = logging.getLogger(__name__)

# 摘要只接受两种区块，每条事实必须严格写成
# `- source_message_id=<稳定ID> | <事实>`。格式不对或来源越界的条目整条丢弃。
_BLOCK = re.compile(r"\[(USER_FACTS|DORMANT_TOPICS)\](.*?)\[/\1\]", re.S)
_ENTRY = re.compile(r"^-\s*source_message_id=(msg_[A-Za-z0-9]+)\s*\|\s*(.+)$")
_SOURCE_ID = re.compile(r"source_message_id=(msg_[A-Za-z0-9]+)")


def _extract_summary_ids(summary: str) -> set[str]:
    return set(_SOURCE_ID.findall(summary))


def _sanitize_summary(summary: str, allowed_ids: set[str]) -> str:
    """按区块重建摘要，只保留格式合规且来源合法的条目。

    采用「重建」而不是「删除某些行」：`- source_message_id = 99 | ...`
    这类等号带空格的变体无法通过严格匹配，会连同内容一起被丢掉，
    避免越界事实换个写法就绕过去。
    """
    blocks: list[str] = []
    for name, body in _BLOCK.findall(summary):
        entries: list[str] = []
        for raw_line in body.splitlines():
            match = _ENTRY.match(raw_line.strip())
            if not match:
                continue
            message_id, fact = match.group(1), match.group(2).strip()
            if message_id not in allowed_ids or not fact:
                continue
            entries.append(f"- source_message_id={message_id} | {fact}")
        if entries:
            blocks.append(f"[{name}]\n" + "\n".join(entries) + f"\n[/{name}]")
    return "\n".join(blocks).strip()



def _allowed_source_ids(
    *,
    user_id: str,
    conversation_id: str,
    existing_summary: str,
    messages_to_summarize: list[dict[str, object]],
) -> set[str]:
    """本次允许引用的来源 ID。

    新引用必须来自本次候选；旧摘要里已有的引用要先确认消息仍存在、
    属于当前账号和会话且不是 internal，否则别的账号、已删除消息或
    内部留痕会被带进新摘要。
    """
    candidates = {
        str(message.get("stable_message_id") or "")
        for message in messages_to_summarize
    }
    candidates.discard("")
    legacy = _extract_summary_ids(existing_summary) - candidates
    verified_legacy = (
        postgres_repositories.filter_owned_message_ids(
            user_id=user_id,
            conversation_id=conversation_id,
            message_ids=legacy,
        )
        if legacy
        else set()
    )
    return candidates | verified_legacy


def load_sanitized_conversation_summary(
    user_id: str, conversation_id: str
) -> dict[str, object]:
    """读取供模型使用的会话摘要：按稳定 ID 复核来源并过滤 internal/失效条目。

    摘要更新不一定每次都会触发，已落库的旧摘要可能仍引用内部留痕。读取时
    复用来源校验与重建逻辑，只返回当前仍属该账号/会话可见消息支撑的事实；
    不修改数据库中的摘要文本与游标。
    """
    summary_state = postgres_repositories.get_conversation_summary(user_id, conversation_id)
    summary = str(summary_state["summary"] or "")
    if not summary:
        return summary_state
    allowed_ids = _allowed_source_ids(
        user_id=user_id,
        conversation_id=conversation_id,
        existing_summary=summary,
        messages_to_summarize=[],
    )
    return {
        "summary": _sanitize_summary(summary, allowed_ids),
        "summary_message_id": int(summary_state["summary_message_id"] or 0),
    }


def _format_messages_for_summary(messages: list[dict[str, object]]) -> str:
    lines = []
    for message in messages:
        role = message.get("role", "")
        content = str(message.get("content", "")).strip()
        if content:
            message_id = str(message.get("stable_message_id") or "").strip()
            if not message_id:
                continue
            lines.append(f"message_id={message_id} role={role}: {content}")
    return "\n".join(lines)


def _build_summary_messages(
    existing_summary: str, messages_to_summarize: list[dict[str, object]]
) -> list[dict]:
    conversation_text = _format_messages_for_summary(messages_to_summarize)
    prompt = (
        "你是 Echo 后端的会话摘要模块。请把下面的历史对话压缩为后续对话可用的中文摘要。\n"
        "要求：\n"
        "1. 只把 role=user 的原话归纳为用户事实、偏好、称呼、目标或边界；"
        "每条必须附 source_message_id，且只能使用输入里出现过的 message_id。\n"
        "2. 保留必要的情绪脉络，但不要夸大或诊断。\n"
        "3. role=assistant 只用于理解指代，不得转写成用户事实；不要加入用户没有说过的信息。\n"
        "4. 如果已有旧摘要，请把新内容合并进去，输出一份更新后的完整摘要。\n"
        "5. 未完成话题放入 DORMANT_TOPICS，只表示历史状态，不能写成下一轮应主动追问的待办。\n"
        "6. 若旧摘要与带 message_id 的原话冲突，以原话为准并删除错误归属。\n"
        "7. 控制在 500 字以内，严格使用以下两个区块：\n"
        "[USER_FACTS]\n- source_message_id=<id> | <事实>\n[/USER_FACTS]\n"
        "[DORMANT_TOPICS]\n- source_message_id=<id> | <历史未完成话题>\n[/DORMANT_TOPICS]\n\n"
        f"已有摘要：\n{existing_summary or '无'}\n\n"
        f"需要合并的新对话：\n{conversation_text}"
    )
    return [
        {"role": "system", "content": "你负责为长期对话生成准确、克制、可用于上下文注入的摘要。"},
        {"role": "user", "content": prompt},
    ]


async def maybe_update_conversation_summary(user_id: str, conversation_id: str) -> bool:
    summary_state = postgres_repositories.get_conversation_summary(user_id, conversation_id)
    existing_summary = str(summary_state["summary"])
    summary_message_id = int(summary_state["summary_message_id"])

    unsummarized_messages = postgres_repositories.get_conversation_messages(
        user_id,
        conversation_id,
        after_message_id=summary_message_id,
        exclude_internal=True,
    )

    trigger_messages = max(settings.conversation_summary_trigger_messages, 1)
    keep_recent_messages = max(settings.conversation_summary_keep_recent_messages, 0)

    if len(unsummarized_messages) <= trigger_messages:
        return False

    messages_to_summarize = (
        unsummarized_messages[:-keep_recent_messages]
        if keep_recent_messages
        else unsummarized_messages
    )
    if not messages_to_summarize:
        return False

    # 游标按原始窗口的最后一条推进，避免尾部的空消息被反复重试。
    new_summary_boundary = int(messages_to_summarize[-1]["id"])
    # 允许集合必须和真正喂给模型的候选是同一份数据：
    # 空正文或没有稳定 ID 的消息不会出现在 prompt 里，就不能成为合法来源。
    messages_to_summarize = [
        message
        for message in messages_to_summarize
        if str(message.get("stable_message_id") or "").strip()
        and str(message.get("content") or "").strip()
    ]
    if not messages_to_summarize:
        return False

    # 先确定本次允许引用的来源，并把旧摘要里 internal/失效来源的条目清掉，
    # 避免旧内部事实随“已有摘要”再次进入摘要模型请求。
    allowed_ids = _allowed_source_ids(
        user_id=user_id,
        conversation_id=conversation_id,
        existing_summary=existing_summary,
        messages_to_summarize=messages_to_summarize,
    )
    cleaned_existing_summary = _sanitize_summary(existing_summary, allowed_ids)
    messages = _build_summary_messages(cleaned_existing_summary, messages_to_summarize)
    llm_provider = get_llm_provider()
    updated_summary = (
        await llm_provider.chat_completion(
            messages,
            temperature=settings.conversation_summary_temperature,
            max_tokens=settings.conversation_summary_max_tokens,
        )
    ).strip()

    if not updated_summary:
        logger.warning(
            "Conversation summary returned empty content for conversation_id=%s", conversation_id
        )
        return False

    sanitized_summary = _sanitize_summary(updated_summary, allowed_ids)
    if not sanitized_summary:
        logger.warning(
            "Conversation summary dropped every entry for conversation_id=%s", conversation_id
        )
        return False
    if sanitized_summary != updated_summary.strip():
        logger.info(
            "Conversation summary pruned unsupported entries conversation_id=%s",
            conversation_id,
        )
    updated_summary = sanitized_summary

    postgres_repositories.update_conversation_summary(
        user_id=user_id,
        conversation_id=conversation_id,
        summary=updated_summary,
        summary_message_id=new_summary_boundary,
    )
    logger.info(
        "Conversation summary updated for user_id=%s conversation_id=%s boundary=%s",
        user_id,
        conversation_id,
        new_summary_boundary,
    )
    return True
