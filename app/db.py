"""Small PostgreSQL connection pool used by the operational store."""
from __future__ import annotations

from contextlib import contextmanager
from threading import Lock
from typing import Iterator

from psycopg2.pool import ThreadedConnectionPool

from .config import DATABASE_URL

_pool: ThreadedConnectionPool | None = None
_pool_lock = Lock()


def _get_pool() -> ThreadedConnectionPool:
    global _pool
    if not DATABASE_URL:
        raise RuntimeError("DATABASE_URL is not configured")
    if _pool is None:
        with _pool_lock:
            if _pool is None:
                _pool = ThreadedConnectionPool(
                    minconn=1,
                    maxconn=8,
                    dsn=DATABASE_URL,
                    connect_timeout=8,
                    application_name="metrooffice-api",
                )
    return _pool


@contextmanager
def connection() -> Iterator:
    """Borrow one pooled connection and commit or roll back one short unit of work."""
    pool = _get_pool()
    conn = pool.getconn()
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        pool.putconn(conn, close=bool(conn.closed))


def close_pool() -> None:
    """Close pooled connections during process shutdown."""
    global _pool
    with _pool_lock:
        if _pool is not None:
            _pool.closeall()
            _pool = None
