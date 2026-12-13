from collections.abc import Iterator
from contextlib import contextmanager

from shared.config import settings


def get_database_url() -> str:
    database_url = settings.database_url.strip()
    if not database_url:
        raise RuntimeError("DATABASE_URL is required")
    if database_url.startswith("postgresql+psycopg://"):
        return database_url.replace("postgresql+psycopg://", "postgresql://", 1)
    return database_url


@contextmanager
def get_connection(database_url: str | None = None) -> Iterator:
    import psycopg
    from psycopg.rows import dict_row

    with psycopg.connect(
        database_url or get_database_url(),
        row_factory=dict_row,
    ) as conn:
        yield conn


@contextmanager
def transaction(database_url: str | None = None) -> Iterator:
    with get_connection(database_url) as conn:
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
