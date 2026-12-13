# ruff: noqa: E402, I001
"""A1 fencing 计数器迁移 CLI（只允许隔离库演练或停服后的受控执行）。"""

import argparse
import json
import os
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
BACKEND_ROOT = PROJECT_ROOT / "Echo-backend"
sys.path.insert(0, str(BACKEND_ROOT))

from db.a1_fencing_counters import (  # noqa: E402
    MIGRATION_STAGES,
    MigrationBlocked,
    MigrationDrainTimeout,
    MigrationError,
    MigrationStopped,
    run_migration,
    run_rollback,
    verify,
)


def _load_dotenv_if_available() -> None:
    try:
        from dotenv import load_dotenv
    except ImportError:
        return

    load_dotenv(BACKEND_ROOT / ".env")


def _print(payload: dict) -> None:
    print(json.dumps(payload, ensure_ascii=False, indent=2))


def main() -> int:
    _load_dotenv_if_available()
    parser = argparse.ArgumentParser(
        description="A1 fencing counters migration (stop the service first)."
    )
    parser.add_argument(
        "--database-url",
        default=os.getenv("A1_MIGRATION_DATABASE_URL", ""),
        help="目标库连接串；默认 A1_MIGRATION_DATABASE_URL。",
    )
    parser.add_argument(
        "--confirm-service-stopped",
        action="store_true",
        help="确认 API 与所有 worker 已停止；迁移脚本不做进程检查。",
    )
    parser.add_argument(
        "--rehearsal",
        action="store_true",
        help="仅允许隔离库（dbname 以 a1_test / echo_a1_test 开头）。",
    )
    parser.add_argument(
        "--stop-after",
        choices=MIGRATION_STAGES,
        default=None,
        help="执行到指定阶段后停止，用于中断恢复演练。",
    )
    parser.add_argument(
        "--rollback",
        action="store_true",
        help="回滚已回填但未写完成标记的迁移。",
    )
    parser.add_argument(
        "--verify-only",
        action="store_true",
        help="只读校验，不执行迁移。",
    )
    parser.add_argument(
        "--max-drain-wait",
        type=int,
        default=600,
        help="等待有效租约自然过期的秒数上限。",
    )
    parser.add_argument(
        "--no-wait-for-drain",
        action="store_true",
        help="存在有效租约时立即失败（默认等待其过期）。",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="只打印计划，不连接数据库。",
    )
    args = parser.parse_args()

    if args.dry_run:
        _print(
            {
                "mode": "dry-run",
                "stages": list(MIGRATION_STAGES),
                "stop_after": args.stop_after,
                "rollback": args.rollback,
            }
        )
        return 0
    if not args.database_url:
        raise SystemExit("--database-url 或 A1_MIGRATION_DATABASE_URL 必填。")

    try:
        if args.verify_only:
            result = verify(args.database_url)
            _print(result)
            return 0 if result["ok"] else 2
        if args.rollback:
            _print(
                run_rollback(
                    args.database_url,
                    rehearsal=args.rehearsal,
                    service_stopped=args.confirm_service_stopped,
                )
            )
            return 0
        result = run_migration(
            args.database_url,
            service_stopped=args.confirm_service_stopped,
            stop_after=args.stop_after,
            rehearsal=args.rehearsal,
            max_drain_wait=args.max_drain_wait,
            wait_for_drain=not args.no_wait_for_drain,
        )
        _print(result)
        return 0
    except MigrationStopped as exc:
        _print({"mode": "stopped", "message": str(exc), "exit_code": 3})
        return 3
    except MigrationDrainTimeout as exc:
        _print({"mode": "drain-timeout", "message": str(exc), "exit_code": 4})
        return 4
    except MigrationBlocked as exc:
        _print({"mode": "blocked", "message": str(exc), "exit_code": 5})
        return 5
    except MigrationError as exc:
        _print({"mode": "error", "message": str(exc), "exit_code": 6})
        return 6


if __name__ == "__main__":
    raise SystemExit(main())
