import asyncio
import logging
import time
from contextlib import asynccontextmanager, suppress
from pathlib import Path

from db.postgres_schema import SchemaStartupError, init_db
from dotenv import load_dotenv
from fastapi import FastAPI, Request
from fastapi.staticfiles import StaticFiles
from features.agent.application.long_tasks import LongTaskWorker, ReadOnlyPaperComparison
from features.agent.application.reap_runs import reap_abandoned_runs
from features.agent.infrastructure.long_task_repository import PostgresLongTaskRepository
from features.agent.infrastructure.model import ProviderAgentConversationModel
from features.agent.infrastructure.postgres_repository import PostgresAgentRunRepository
from features.agent.interface.long_task_router import create_long_task_router
from features.agent.public import long_tasks_available
from features.assistant_persona.public import get_assistant_persona
from features.auth.interface.router import router as auth_router
from features.chat.interface.router import router as chat_router
from features.chat.public import (
    deliver_external_assistant_message,
    get_turn_owner_state,
    process_pending_chat_delivery_once,
    process_pending_chat_turn_once,
    reap_expired_chat_deliveries_once,
    resolve_long_task_conversation,
    run_chat_reaper_db_call,
)
from features.desktop.infrastructure.bili_scan_worker import run_bili_scan_loop
from features.desktop.interface.router import router as desktop_router
from features.host_isolation.interface.router import router as host_isolation_router
from features.devices.interface.router import router as devices_router
from features.devices.interface.speaker_router import router as speaker_router
from features.letters.interface.router import router as letters_router
from features.letters.public import generate_due_letters, publish_due_letters
from features.memory.interface.router import router as memory_router
from features.memory.public import resume_pending_memory_extraction_jobs
from features.mobile_agent.interface.router import router as mobile_agent_router
from features.persona.interface.router import router as persona_router
from features.presence.infrastructure.bili_share_worker import run_bili_share_loop
from features.presence.interface.router import router as presence_router
from features.presence.public import process_presence_once
from features.proactive_chat.interface.router import router as proactive_chat_router
from features.proactive_chat.public import get_job_owner_state, process_proactive_chat_once
from features.push.interface.router import router as push_router
from features.push.public import send_pending_notification_once
from features.relationship.interface.router import router as relationship_router
from features.releases.interface.router import router as releases_router
from features.stickers.interface.router import router as stickers_router
from features.stickers.public import backfill_sticker_embeddings, generate_pending_stickers
from features.study_focus.interface.router import router as study_focus_router
from features.system.interface.router import router as health_router
from features.voice.interface.router import router as voice_router
from features.voice.public import cleanup_expired_voice_audio
from shared.config import settings
from shared.security import install_sensitive_data_filter

load_dotenv()

logging.basicConfig(level=logging.INFO)
install_sensitive_data_filter()
logger = logging.getLogger(__name__)

BASE_DIR = Path(__file__).resolve().parent
STATIC_DIR = BASE_DIR / "static"


async def run_voice_audio_cleanup_once() -> None:
    try:
        result = await asyncio.to_thread(cleanup_expired_voice_audio)
    except Exception:
        logger.warning("Voice audio cleanup failed", exc_info=True)
        return

    if result.deleted or result.failed:
        logger.info(
            "Voice audio cleanup finished scanned=%s deleted=%s failed=%s released_bytes=%s",
            result.scanned,
            result.deleted,
            result.failed,
            result.released_bytes,
        )


async def run_voice_audio_cleanup_loop() -> None:
    interval_seconds = settings.voice_cleanup_interval_seconds
    while True:
        await asyncio.sleep(interval_seconds)
        await run_voice_audio_cleanup_once()


async def run_daily_letter_loop() -> None:
    while True:
        try:
            created = await generate_due_letters()
            if created:
                logger.info("Daily letter generation finished created=%s", created)
            published = await asyncio.to_thread(publish_due_letters)
            if published:
                logger.info("Daily letter publication finished published=%s", published)
        except Exception:
            logger.warning("Daily letter worker failed", exc_info=True)
        await asyncio.sleep(settings.daily_letter_worker_interval_seconds)


async def run_sticker_generation_loop() -> None:
    while True:
        try:
            generated = await generate_pending_stickers()
            if generated:
                await backfill_sticker_embeddings()
        except Exception:
            logger.warning("Sticker generation worker failed", exc_info=True)
        await asyncio.sleep(10)


async def run_sticker_embedding_backfill_once() -> None:
    try:
        await backfill_sticker_embeddings()
    except Exception:
        logger.warning("Sticker embedding backfill failed", exc_info=True)


async def run_chat_turn_loop() -> None:
    idle_delay = settings.chat_worker_poll_interval_ms / 1000
    while True:
        try:
            processed = await process_pending_chat_turn_once()
        except Exception:
            logger.warning("Async chat worker failed", exc_info=True)
            processed = False
        if not processed:
            await asyncio.sleep(idle_delay)
        else:
            await asyncio.sleep(0)


async def _run_chat_delivery_worker() -> None:
    idle_delay = settings.chat_delivery_poll_interval_ms / 1000
    while True:
        try:
            processed = await process_pending_chat_delivery_once()
        except Exception:
            logger.warning("Async chat delivery worker failed", exc_info=True)
            processed = False
        if not processed:
            await asyncio.sleep(idle_delay)
        else:
            await asyncio.sleep(0)


async def run_chat_delivery_loop() -> None:
    """A3：独立投递循环，只领取 outbound_deliveries 的 pending/retry。

    与 run_chat_turn_loop 是两个独立 Task，互不 await。worker 数量受
    CHAT_DELIVERY_MAX_CONCURRENCY 限制；慢渠道调用只占住自己的协程，其它
    worker 继续推进。同步数据库调用经与生成共用的受限线程池
    （CHAT_DB_MAX_WORKERS）执行，不会阻塞事件循环；回收由独立的
    run_chat_delivery_reaper_loop 调度，并使用自己的单线程池。
    """
    worker_count = max(1, settings.chat_delivery_max_concurrency)
    await asyncio.gather(*(_run_chat_delivery_worker() for _ in range(worker_count)))


async def run_chat_delivery_reaper_loop() -> None:
    """A2：租约过期 sending 的回收独立调度，不依赖投递 worker 或共享池是否空闲。"""
    interval = max(0.01, settings.chat_delivery_reaper_interval_seconds)
    while True:
        try:
            await run_chat_reaper_db_call(reap_expired_chat_deliveries_once)
        except Exception:
            logger.warning("Chat delivery reaper failed", exc_info=True)
        await asyncio.sleep(interval)


async def run_presence_loop() -> None:
    while True:
        try:
            processed = await process_presence_once()
            if processed:
                logger.info("Presence heartbeat created thoughts=%s", processed)
        except Exception:
            logger.warning("Presence heartbeat failed", exc_info=True)
        await asyncio.sleep(settings.presence_tick_interval_seconds)


async def run_proactive_chat_loop() -> None:
    while True:
        try:
            processed = await process_proactive_chat_once()
        except Exception:
            logger.warning("Proactive chat worker failed", exc_info=True)
            processed = False
        if not processed:
            await asyncio.sleep(settings.proactive_chat_worker_interval_seconds)
        else:
            await asyncio.sleep(0)


async def run_push_notification_loop() -> None:
    while True:
        try:
            processed = await send_pending_notification_once()
        except Exception:
            logger.warning("Push notification worker failed", exc_info=True)
            processed = False
        if not processed:
            await asyncio.sleep(settings.push_worker_interval_seconds)
        else:
            await asyncio.sleep(0)


AGENT_RUN_REAP_INTERVAL_SECONDS = 60


async def run_agent_run_reaper_loop() -> None:
    """周期收敛遗留 Run。

    启动时只扫一次不足以覆盖"重启后队列才回收/重领"的情况；这里按固定间隔
    分页扫完全部 running Run，用所属队列的事实在下一次复查时收敛。
    """
    while True:
        await asyncio.sleep(AGENT_RUN_REAP_INTERVAL_SECONDS)
        try:
            stats = await asyncio.to_thread(
                reap_abandoned_runs,
                PostgresAgentRunRepository(),
                owner_active=_make_agent_run_owner_probe(),
            )
            if any(stats.values()):
                logger.info("Periodic agent run reap stats=%s", stats)
        except Exception:
            logger.warning("Periodic agent run reap failed", exc_info=True)


def _agent_run_owner_state(owner_kind: str, owner_ref: str):
    if owner_kind == "chat_turn":
        return get_turn_owner_state(owner_ref)
    if owner_kind == "proactive_job":
        return get_job_owner_state(owner_ref)
    if owner_kind == "task":
        return PostgresLongTaskRepository().owner_state(owner_ref)
    return None


def _make_agent_run_owner_probe():
    """构造归属探针（只读队列行，不做任何时间推断）。

    - 队列 running、租约未过期、且绑定的就是本 Run → 保留；
    - 队列 running 但绑定了别的 Run → 收敛（本 Run 是旧执行）；
    - 队列终态 / queued / collecting → 收敛；
    - 租约过期 → 无法判定（保留，等队列自己回收）；
    - 无法识别的 owner_kind → 无法判定（保留）。
    """

    def probe(owner_kind: str, owner_ref: str, run_id: str) -> bool | None:
        if owner_kind not in ("chat_turn", "proactive_job", "task"):
            return None
        state = _agent_run_owner_state(owner_kind, owner_ref)
        if state is None:
            return False
        status, lease_expired = state[0], state[1]
        if status != "running":
            return False
        if lease_expired:
            return None
        bound_run = state[2] if len(state) > 2 else ""
        return bound_run == run_id

    return probe


async def _deliver_long_task_completion(
    user_id: str, conversation_id: str | None, idempotency_key: str
) -> None:
    await deliver_external_assistant_message(
        user_id=user_id,
        content="论文比较已完成。你可以在任务工作台查看结果。",
        idempotency_key=idempotency_key,
        producer="system",
        event_source="agent_long_task",
        origin_conversation_id=conversation_id,
    )


async def _run_long_tasks() -> None:
    worker = LongTaskWorker(
        PostgresLongTaskRepository(),
        ReadOnlyPaperComparison(
            ProviderAgentConversationModel(max_tokens=1800, disable_thinking=True)
        ),
        _deliver_long_task_completion,
    )
    await worker.run()


@asynccontextmanager
async def lifespan(_app: FastAPI):
    # Uvicorn installs its handlers after importing the app, so attach the filter again here.
    install_sensitive_data_filter()
    logger.info("Echo Backend 启动中...")
    try:
        init_db()
    except SchemaStartupError as exc:
        logger.error(
            "Database schema is not ready for startup; refusing to start: %s",
            exc,
        )
        raise
    logger.info("Database provider: PostgreSQL + pgvector")
    logger.info("Prompt version: %s", settings.prompt_version)
    try:
        run_reap_stats = reap_abandoned_runs(
            PostgresAgentRunRepository(),
            owner_active=_make_agent_run_owner_probe(),
        )
        if any(run_reap_stats.values()):
            logger.info("Startup agent run reap stats=%s", run_reap_stats)
    except Exception:
        # 收敛失败不能阻断服务启动；由周期复查继续尝试。
        logger.warning("Startup agent run reap failed", exc_info=True)
    assistant_persona = get_assistant_persona(settings.assistant_persona_version)
    logger.info("Assistant persona version: %s", assistant_persona.version)
    resumed_count = resume_pending_memory_extraction_jobs()
    if resumed_count:
        logger.info("Resumed %s pending memory extraction jobs", resumed_count)

    await run_voice_audio_cleanup_once()
    voice_cleanup_task: asyncio.Task[None] | None = None
    daily_letter_task: asyncio.Task[None] | None = None
    sticker_generation_task: asyncio.Task[None] | None = None
    chat_turn_task: asyncio.Task[None] | None = None
    chat_delivery_task: asyncio.Task[None] | None = None
    chat_delivery_reaper_task: asyncio.Task[None] | None = None
    proactive_chat_task: asyncio.Task[None] | None = None
    presence_task: asyncio.Task[None] | None = None
    bili_share_task: asyncio.Task[None] | None = None
    bili_scan_task: asyncio.Task[None] | None = None
    push_notification_task: asyncio.Task[None] | None = None
    agent_run_reaper_task: asyncio.Task[None] | None = None
    long_task_worker: asyncio.Task[None] | None = None
    sticker_embedding_backfill_task = asyncio.create_task(
        run_sticker_embedding_backfill_once()
    )
    if settings.voice_cleanup_interval_seconds > 0:
        voice_cleanup_task = asyncio.create_task(run_voice_audio_cleanup_loop())
    if settings.daily_letter_enabled:
        daily_letter_task = asyncio.create_task(run_daily_letter_loop())
    if settings.sticker_generation_enabled:
        sticker_generation_task = asyncio.create_task(run_sticker_generation_loop())
    if settings.chat_async_enabled:
        chat_turn_task = asyncio.create_task(run_chat_turn_loop())
        chat_delivery_task = asyncio.create_task(run_chat_delivery_loop())
        chat_delivery_reaper_task = asyncio.create_task(run_chat_delivery_reaper_loop())
    if settings.proactive_chat_enabled:
        proactive_chat_task = asyncio.create_task(run_proactive_chat_loop())
    if settings.presence_enabled:
        presence_task = asyncio.create_task(run_presence_loop())
    if settings.bili_share_user_id and settings.bili_share_loop_enabled:
        bili_share_task = asyncio.create_task(run_bili_share_loop())
    bili_scan_task = asyncio.create_task(run_bili_scan_loop())
    if settings.push_enabled:
        push_notification_task = asyncio.create_task(run_push_notification_loop())
    if settings.agent_enabled:
        agent_run_reaper_task = asyncio.create_task(run_agent_run_reaper_loop())
    if long_tasks_available():
        long_task_worker = asyncio.create_task(_run_long_tasks())

    try:
        yield
    finally:
        if voice_cleanup_task:
            voice_cleanup_task.cancel()
            with suppress(asyncio.CancelledError):
                await voice_cleanup_task
        if daily_letter_task:
            daily_letter_task.cancel()
            with suppress(asyncio.CancelledError):
                await daily_letter_task
        if sticker_generation_task:
            sticker_generation_task.cancel()
            with suppress(asyncio.CancelledError):
                await sticker_generation_task
        if chat_turn_task:
            chat_turn_task.cancel()
            with suppress(asyncio.CancelledError):
                await chat_turn_task
        if chat_delivery_task:
            chat_delivery_task.cancel()
            with suppress(asyncio.CancelledError):
                await chat_delivery_task
        if chat_delivery_reaper_task:
            chat_delivery_reaper_task.cancel()
            with suppress(asyncio.CancelledError):
                await chat_delivery_reaper_task
        if proactive_chat_task:
            proactive_chat_task.cancel()
            with suppress(asyncio.CancelledError):
                await proactive_chat_task
        if presence_task:
            presence_task.cancel()
            with suppress(asyncio.CancelledError):
                await presence_task
        if bili_share_task:
            bili_share_task.cancel()
            with suppress(asyncio.CancelledError):
                await bili_share_task
        if bili_scan_task:
            bili_scan_task.cancel()
            with suppress(asyncio.CancelledError):
                await bili_scan_task
        if push_notification_task:
            push_notification_task.cancel()
            with suppress(asyncio.CancelledError):
                await push_notification_task
        if agent_run_reaper_task:
            agent_run_reaper_task.cancel()
            with suppress(asyncio.CancelledError):
                await agent_run_reaper_task
        if long_task_worker:
            long_task_worker.cancel()
            with suppress(asyncio.CancelledError):
                await long_task_worker
        if not sticker_embedding_backfill_task.done():
            sticker_embedding_backfill_task.cancel()
        with suppress(asyncio.CancelledError):
            await sticker_embedding_backfill_task
        logger.info("Echo Backend 已停止。")


def create_app() -> FastAPI:
    app = FastAPI(
        title="Echo AI Backend",
        lifespan=lifespan,
        docs_url="/docs" if settings.enable_api_docs else None,
        redoc_url="/redoc" if settings.enable_api_docs else None,
        openapi_url="/openapi.json" if settings.enable_api_docs else None,
    )

    @app.middleware("http")
    async def log_http_request(request: Request, call_next):
        started_at = time.perf_counter()
        try:
            response = await call_next(request)
        except Exception:
            duration_ms = (time.perf_counter() - started_at) * 1000
            logger.exception(
                "HTTP request failed method=%s path=%s duration_ms=%.1f",
                request.method,
                request.url.path,
                duration_ms,
            )
            raise

        duration_ms = (time.perf_counter() - started_at) * 1000
        log_level = logging.WARNING if response.status_code >= 500 else logging.INFO
        logger.log(
            log_level,
            "HTTP request method=%s path=%s status=%s duration_ms=%.1f",
            request.method,
            request.url.path,
            response.status_code,
            duration_ms,
        )
        response.headers["X-Echo-Version"] = settings.app_version
        return response

    app.include_router(health_router)
    app.include_router(auth_router)
    app.include_router(chat_router)
    app.include_router(create_long_task_router(resolve_long_task_conversation))
    app.include_router(desktop_router)
    app.include_router(host_isolation_router)
    app.include_router(mobile_agent_router)
    app.include_router(presence_router)
    app.include_router(devices_router)
    app.include_router(speaker_router)
    app.include_router(memory_router)
    app.include_router(persona_router)
    app.include_router(proactive_chat_router)
    app.include_router(push_router)
    app.include_router(relationship_router)
    app.include_router(voice_router)
    app.include_router(letters_router)
    app.include_router(stickers_router)
    app.include_router(study_focus_router)
    app.include_router(releases_router)
    STATIC_DIR.mkdir(parents=True, exist_ok=True)
    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")
    return app


app = create_app()
