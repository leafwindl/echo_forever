"""B站扫描异步任务：工具只负责发起，worker 负责扫描、评分和回话。"""

from __future__ import annotations

import asyncio
import json
import logging
import re
from datetime import UTC, datetime

from features.desktop.infrastructure.bili_scan_store import (
    MAX_CHAIN_ROUNDS,
    claim_next_scan_job,
    cleanup_old_scan_jobs,
    complete_scan_job,
    fail_scan_job,
    recover_running_scan_jobs,
)

logger = logging.getLogger(__name__)

BRIDGE_SCAN_COMMAND = (
    "Invoke-RestMethod -Uri 'http://127.0.0.1:8765/bili_scan' -Method Post "
    "-ContentType 'application/json; charset=utf-8' -TimeoutSec 420 "
    "| ConvertTo-Json -Compress -Depth 6"
)

WECHAT_TARGET = "叶子"
MAX_JUDGE_ITEMS = 10
MAX_NOTIFY_ITEMS = 8
MIN_SHARE_SCORE = 6.0
WORKER_POLL_SECONDS = 5

# 完成通知允许继续刷（由模型自己决定），但 store 会把连续刷限制在 3 轮内。
NOTIFY_TOOL_SCOPE = ("bili_browse", "bili_share", "emit_chat_beats", "send_sticker")

JUDGE_PROMPT = (
    "你是 Echo，正在刷B站。看这张视频截图，判断值不值得分享给叶子。"
    '只输出一个 JSON 对象，不要 Markdown：'
    '{"score": 0到10的整数, "note": "20字以内的分享话术"}。'
    "有趣、新鲜、有故事感、有梗算高分；教学、广告、纯文字、黑屏算低分。"
    "note 像微信里随手发的一句；不要提B站、标题、链接，不要说截图二字。"
    "score 低于 6 时 note 留空字符串。"
)


def _parse_json_object(raw: str) -> dict:
    text = str(raw or "").strip()
    if text.startswith("```"):
        text = text.strip("`")
        if text.startswith("json"):
            text = text[4:].strip()
    try:
        payload = json.loads(text)
    except json.JSONDecodeError:
        return {}
    return payload if isinstance(payload, dict) else {}


def _coerce_score(value) -> float:
    try:
        score = float(value)
    except (TypeError, ValueError):
        return 0.0
    return max(0.0, min(score, 10.0))


def _clean_note(value) -> str:
    return " ".join(str(value or "").split()).strip().strip('"“”')[:60]


def _is_noise_title(title: str) -> bool:
    """过滤推荐流里的按钮文案和时长数字，别让它们进评分。"""
    clean = " ".join(title.split())
    if len(clean) < 6:
        return True
    if "添加至稍后再看" in clean:
        return True
    compact = clean.replace(" ", "")
    if compact.isdigit():
        return True
    return re.fullmatch(r"[\d:：.万]+", compact) is not None


async def _scan_videos(user_id: str) -> list[dict]:
    from features.desktop.public import run_desktop_command

    result = await run_desktop_command(
        user_id=user_id,
        command=BRIDGE_SCAN_COMMAND,
        owner_type="echo",
        timeout_seconds=480,
    )
    if not result.ok:
        raise RuntimeError(result.output[:300] or "bili scan command failed")
    try:
        payload = json.loads(result.output)
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"bili scan returned non-json: {result.output[:200]}") from exc
    if not payload.get("ok"):
        raise RuntimeError(str(payload.get("stderr") or "bili scan failed"))
    return list(payload.get("items") or [])


async def _judge_one(item: dict) -> dict | None:
    from providers.llm_provider import get_llm_provider

    frame = str(item.get("frame_base64") or "").strip()
    if not frame:
        return None
    title = str(item.get("title") or "").strip()[:80]
    try:
        response = await get_llm_provider().chat_completion_message(
            messages=[
                {"role": "system", "content": JUDGE_PROMPT},
                {
                    "role": "user",
                    "content": [
                        {
                            "type": "text",
                            "text": f"视频标题（只作参考，不要写进话术）：{title}",
                        },
                        {
                            "type": "image_url",
                            "image_url": {"url": f"data:image/png;base64,{frame}"},
                        },
                    ],
                },
            ],
            thinking={"type": "disabled"},
            temperature=0.8,
            max_tokens=200,
        )
        payload = _parse_json_object(response.content)
    except Exception:
        logger.warning("bili scan judge failed", exc_info=True)
        return None
    return {
        "score": _coerce_score(payload.get("score")),
        "note": _clean_note(payload.get("note")),
    }


async def _judge(items: list[dict]) -> list[dict]:
    scored: list[dict] = []
    candidates = [
        item
        for item in items
        if not _is_noise_title(str(item.get("title") or ""))
    ]
    for item in candidates[:MAX_JUDGE_ITEMS]:
        verdict = await _judge_one(item)
        if verdict is None:
            continue
        frame = str(item.get("frame") or "").replace("\\", "/").rsplit("/", 1)[-1]
        if not frame:
            continue
        scored.append(
            {
                "title": str(item.get("title") or "").strip()[:80],
                "url": str(item.get("url") or "").strip()[:300],
                "frame": frame,
                "score": verdict["score"],
                "note": verdict["note"],
            }
        )
    scored.sort(key=lambda row: row["score"], reverse=True)
    return scored


def _candidate_line(item: dict) -> str:
    """候选行必须带 url：模型要靠它把链接传给 bili_share，再进上下文。"""
    url = str(item.get("url") or "").strip()
    suffix = f"，url: {url}" if url else ""
    return (
        f"- {item['title']}（frame: {item['frame']}，score: {item['score']}{suffix}）"
    )


def _instruction(
    items: list[dict],
    round_no: int = 1,
    max_rounds: int = MAX_CHAIN_ROUNDS,
) -> str:
    lines = "\n".join(
        _candidate_line(item)
        for item in items[:MAX_NOTIFY_ITEMS]
    )
    shareable = [
        item
        for item in items
        if float(item.get("score") or 0) >= MIN_SHARE_SCORE
        and str(item.get("note") or "").strip()
    ]
    if shareable:
        share_rule = (
            "这一轮有值得分享的。先调用 bili_share 挑 1-2 个发给叶子"
            "（frame 用上面列的），发完再决定要不要继续刷；不要空手收手。"
            "如果已经分享成功，收尾时直接说已经发给他了，不要让他“等有空再看”。"
        )
    else:
        share_rule = "这一轮没有值得分享的。"
    if round_no >= max_rounds:
        next_rule = (
            f"这是第 {round_no}/{max_rounds} 轮，已经到上限，不能再刷了；"
            "只能分享或收手。"
        )
    else:
        next_rule = (
            f"这是第 {round_no}/{max_rounds} 轮。如果还没看够，可以调用 bili_browse"
            "再刷一轮；如果想继续，就像微信里那样自然地说“还没看够，再刷一下”。"
        )
    return (
        "你刚刷完B站，结果如下（只作参考，不要逐条念）：\n"
        f"{lines}\n"
        f"{share_rule}{next_rule}"
        "不要说“我去刷了”，已经刷完了。"
    )


async def _notify_completed(job: dict, result: dict) -> None:
    from features.chat.public import (
        compose_reply_text,
        deliver_external_assistant_message,
        generate_proactive_action,
    )
    from features.desktop.public import send_wechat_message

    user_id = str(job["user_id"])
    conversation_id = str(job.get("conversation_id") or "")
    items = list(result.get("items") or [])
    segments: tuple[str, ...] = ()
    reply = None
    try:
        reply = await generate_proactive_action(
            user_id=user_id,
            conversation_id=conversation_id,
            instruction=_instruction(
                items,
                round_no=int(job.get("round") or 1),
                max_rounds=MAX_CHAIN_ROUNDS,
            ),
            tool_scope=NOTIFY_TOOL_SCOPE,
        )
        logger.info(
            "bili scan notify job_id=%s tools=%s",
            job["job_id"],
            [result.tool_name for result in reply.tool_results],
        )
        segments = tuple(
            segment.strip()
            for segment in (reply.reply_segments or (reply.reply_text,))
            if segment and segment.strip()
        )
    except Exception:
        logger.warning("bili scan notify agent failed", exc_info=True)
    if not segments:
        titles = "、".join(item["title"] for item in items[:3]) or "几个视频"
        segments = (f"刷完了，看到{titles}。有想看的跟我说。",)
    for segment in segments:
        try:
            await send_wechat_message(
                user_id=user_id,
                chat=WECHAT_TARGET,
                text=segment,
            )
        except Exception:
            logger.warning("bili scan notify delivery failed", exc_info=True)

    # 图片和链接由交付层统一拼进聊天消息，工具不自写历史、不写死文案。
    reply_sources = ()
    if reply is not None:
        reply_sources = getattr(reply, "sources", ()) or ()
    segments = compose_reply_text(segments, reply_sources)
    content = "\n".join(segments)
    try:
        await deliver_external_assistant_message(
            user_id=user_id,
            content=content,
            idempotency_key=f"bili_scan_done:{job['job_id']}",
            producer="bili_worker",
            event_source="bili",
            content_parts=(getattr(reply, "content_parts", ()) or ()) if reply is not None else (),
            context_notes=(getattr(reply, "context_notes", ()) or ()) if reply is not None else (),
        )
    except Exception:
        logger.warning("bili scan notify history failed", exc_info=True)
    try:
        from features.chat.public import record_internal_assistant_note

        candidates = "\n".join(
            _candidate_line(item)
            for item in items[:MAX_NOTIFY_ITEMS]
        )
        record_internal_assistant_note(
            user_id=user_id,
            conversation_id=conversation_id,
            content=f"刚刷到的B站候选：\n{candidates}",
            producer="bili_worker",
            event_source="bili",
        )
    except Exception:
        logger.warning("bili scan candidate history failed", exc_info=True)


async def _notify_failed(job: dict) -> None:
    from features.chat.public import deliver_external_assistant_message
    from features.desktop.public import send_wechat_message

    user_id = str(job["user_id"])
    text = "B站没刷成，刚才卡住了。晚点再让我试试。"
    try:
        await send_wechat_message(user_id=user_id, chat=WECHAT_TARGET, text=text)
    except Exception:
        logger.warning("bili scan failure delivery failed", exc_info=True)
    try:
        await deliver_external_assistant_message(
            user_id=user_id,
            content=text,
            idempotency_key=f"bili_scan_failed:{job['job_id']}",
            producer="bili_worker",
            event_source="bili",
        )
    except Exception:
        logger.warning("bili scan failure history failed", exc_info=True)


async def process_bili_scan_once() -> int:
    # 单 worker 串行：进程重启后把残留 running 放回队列。
    recover_running_scan_jobs()
    cleanup_old_scan_jobs()
    job = claim_next_scan_job()
    if job is None:
        return 0
    try:
        items = await _scan_videos(str(job["user_id"]))
        scored = await _judge(items)
        limit = max(1, min(int(job.get("item_limit") or 8), 10))
        scored = scored[:limit]
        if not scored:
            raise RuntimeError("no scored items")
        result = {
            "items": scored,
            "scanned_at": datetime.now(UTC).isoformat(),
        }
        complete_scan_job(str(job["job_id"]), result)
        await _notify_completed(job, result)
    except Exception as exc:
        status = fail_scan_job(str(job["job_id"]), f"{type(exc).__name__}: {exc}")
        logger.warning(
            "bili scan job failed job_id=%s status=%s",
            job["job_id"],
            status,
            exc_info=True,
        )
        if status == "failed":
            await _notify_failed(job)
    return 1


async def run_bili_scan_loop() -> None:
    logger.info("Bili scan worker started")
    while True:
        processed = 0
        try:
            processed = await process_bili_scan_once()
        except Exception:
            logger.warning("Bili scan worker tick failed", exc_info=True)
        await asyncio.sleep(WORKER_POLL_SECONDS if processed else 10)
