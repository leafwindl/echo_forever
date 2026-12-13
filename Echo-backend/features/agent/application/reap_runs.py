"""收敛遗留的 running Run（A4 两阶段启动协议）。

依据《规范 v2.1.3》§3.4 与 `doc/A4_BINDING_REDESIGN.md`：

- 只以**所属队列行**为事实源；不读 `heartbeat_at`、不看 Run 年龄、不使用绑定标记；
- 队列有效且指向本 Run → 保留；
- 队列有效但指向别的 Run → 收敛（本 Run 是被覆盖的旧执行）；
- 队列终态 / queued / collecting → 收敛；
- 队列租约过期 → 保留，等所属队列自己的回收机制；
- 无归属指针 → **保留并计入人工清单**，不按任何时间阈值直接失败；
- 收敛只写终态与错误码，不覆盖进度、不刷新心跳；
- 单条失败被隔离，不中断整批，也不影响服务启动。
"""

from __future__ import annotations

import logging
from collections.abc import Callable

from features.agent.domain.repositories import AgentRunRepository

logger = logging.getLogger(__name__)

# 分页扫描上限，避免异常数据导致无限循环。
MAX_REAP_PAGES = 1000

# owner 探测：返回 True=仍有效、False=确认失效、None=无法判定（保持原状）。
OwnerStatusLookup = Callable[[str, str, str], bool | None]


def _new_stats() -> dict[str, int]:
    return {
        "scanned": 0,
        "kept": 0,
        "reaped_owner_terminated": 0,
        "failed_to_write": 0,
        "skipped_unknown_owner": 0,
        "skipped_missing_started_at": 0,
        "needs_review": 0,
        "errors": 0,
    }


def _reap_one(
    repository: AgentRunRepository,
    row: dict,
    *,
    owner_active: OwnerStatusLookup | None,
    stats: dict[str, int],
) -> None:
    run_id = str(row["run_id"])
    owner_kind = row.get("owner_kind")
    owner_ref = row.get("owner_ref")

    if not (owner_kind and owner_ref):
        # 旧数据或同步路径：无法确定所属队列，保留并进人工清单。
        stats["needs_review"] += 1
        logger.warning(
            "Agent run without owner needs review run_id=%s user_id=%s",
            run_id,
            row.get("user_id"),
        )
        return

    if owner_active is None:
        stats["skipped_unknown_owner"] += 1
        return

    active = owner_active(str(owner_kind), str(owner_ref), run_id)
    if active is True or active is None:
        stats["kept"] += 1
        return
    if repository.mark_reaped(run_id, "owner_terminated"):
        stats["reaped_owner_terminated"] += 1
    else:
        stats["failed_to_write"] += 1


def reap_abandoned_runs(
    repository: AgentRunRepository,
    *,
    owner_active: OwnerStatusLookup | None = None,
    page_size: int = 200,
) -> dict[str, int]:
    """分页扫完全部 running Run；单条异常隔离。"""
    stats = _new_stats()
    after_id = 0
    for _ in range(MAX_REAP_PAGES):
        try:
            rows = repository.list_running(after_id=after_id, limit=page_size)
        except Exception:
            logger.warning("Agent run reap scan failed", exc_info=True)
            stats["errors"] += 1
            break
        if not rows:
            break
        after_id = int(rows[-1]["id"])
        for row in rows:
            stats["scanned"] += 1
            try:
                _reap_one(
                    repository,
                    row,
                    owner_active=owner_active,
                    stats=stats,
                )
            except Exception:
                stats["errors"] += 1
                logger.warning(
                    "Agent run reap failed run_id=%s", row.get("run_id"), exc_info=True
                )

    if any(
        stats[key]
        for key in (
            "reaped_owner_terminated",
            "failed_to_write",
            "needs_review",
            "errors",
        )
    ):
        logger.info("Reaped abandoned agent runs stats=%s", stats)
    return stats
