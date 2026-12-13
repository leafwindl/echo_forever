# ruff: noqa: E402, I001
import argparse
import os
import sys
from pathlib import Path


PROJECT_ROOT = Path(__file__).resolve().parents[1]
BACKEND_ROOT = PROJECT_ROOT / "Echo-backend"
sys.path.insert(0, str(BACKEND_ROOT))

from db.postgres_schema import (  # noqa: E402
    SchemaStartupError,
    build_postgres_schema_text,
    init_db,
)


def _load_dotenv_if_available() -> None:
    try:
        from dotenv import load_dotenv
    except ImportError:
        return

    load_dotenv(BACKEND_ROOT / ".env")


def _create_schema(database_url: str, vector_dimension: int) -> None:
    try:
        init_db(database_url=database_url, vector_dimension=vector_dimension)
    except SchemaStartupError as exc:
        raise SystemExit(
            f"拒绝初始化：{exc}\n"
            "本脚本只用于全新数据库；旧库请先停服并执行 A1 迁移脚本，"
            "禁止用启动期 DDL 绕过迁移与备份。"
        ) from exc
    except ImportError as exc:
        raise SystemExit(
            "Missing dependency: psycopg. Install requirements before initializing PostgreSQL."
        ) from exc


def main() -> int:
    _load_dotenv_if_available()

    parser = argparse.ArgumentParser(
        description="Initialize a fresh Echo PostgreSQL + pgvector schema."
    )
    parser.add_argument("--database-url", default=os.getenv("DATABASE_URL", ""))
    parser.add_argument(
        "--vector-dimension",
        type=int,
        default=int(os.getenv("EMBEDDING_VECTOR_DIMENSION", "1024")),
    )
    parser.add_argument(
        "--print-sql",
        action="store_true",
        help="Print schema SQL instead of executing it.",
    )
    args = parser.parse_args()

    if args.print_sql:
        print(build_postgres_schema_text(args.vector_dimension))
        return 0

    if not args.database_url:
        raise SystemExit("DATABASE_URL is required unless --print-sql is used.")

    _create_schema(args.database_url, args.vector_dimension)
    print("PostgreSQL schema initialized (fresh database)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
