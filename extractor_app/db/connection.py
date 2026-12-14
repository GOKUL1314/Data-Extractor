"""Shared PostgreSQL connection pool and database initialization utilities."""

from __future__ import annotations

from contextlib import contextmanager
import threading
from typing import Any, Iterator

import psycopg2
from psycopg2 import sql
from psycopg2.extras import RealDictCursor
from psycopg2.pool import ThreadedConnectionPool

from app import config


class DatabaseConnectionError(RuntimeError):
    """Raised when PostgreSQL cannot be reached or configured."""


_pool_lock = threading.Lock()
_pool: ThreadedConnectionPool | None = None


def _sanitize_error(exc: Exception) -> str:
    """Redacts password from any database error message before logging or raising."""
    msg = str(exc)
    if config.DB_PASSWORD:
        msg = msg.replace(config.DB_PASSWORD, "***")
    return msg


def ensure_database_exists() -> bool:
    """
    Inspects existing PostgreSQL databases and creates `DB_NAME` only if missing.
    Never drops or overwrites an existing database. Returns True if created, False if already present.
    """
    config.validate_db_config()
    conn = None
    try:
        conn = psycopg2.connect(
            host=config.DB_HOST,
            port=config.DB_PORT,
            dbname="postgres",
            user=config.DB_USER,
            password=config.DB_PASSWORD,
            connect_timeout=config.DB_CONNECT_TIMEOUT,
        )
        conn.autocommit = True
        with conn.cursor() as cur:
            cur.execute(
                "SELECT 1 FROM pg_database WHERE datname = %s",
                (config.DB_NAME,),
            )
            exists = cur.fetchone() is not None
            if exists:
                return False
            cur.execute(
                sql.SQL("CREATE DATABASE {}").format(sql.Identifier(config.DB_NAME))
            )
            return True
    except psycopg2.Error as exc:
        raise DatabaseConnectionError(
            f"Failed to verify/create PostgreSQL database '{config.DB_NAME}': {_sanitize_error(exc)}"
        ) from exc
    finally:
        if conn is not None:
            conn.close()


def _get_pool() -> ThreadedConnectionPool:
    global _pool
    if _pool is not None:
        return _pool
    with _pool_lock:
        if _pool is not None:
            return _pool
        config.validate_db_config()
        try:
            _pool = ThreadedConnectionPool(
                minconn=config.DB_POOL_MIN,
                maxconn=config.DB_POOL_MAX,
                host=config.DB_HOST,
                port=config.DB_PORT,
                dbname=config.DB_NAME,
                user=config.DB_USER,
                password=config.DB_PASSWORD,
                connect_timeout=config.DB_CONNECT_TIMEOUT,
            )
            return _pool
        except psycopg2.Error as exc:
            raise DatabaseConnectionError(
                f"PostgreSQL connection pool failed for '{config.DB_NAME}': {_sanitize_error(exc)}"
            ) from exc


def close_pool() -> None:
    """Closes all pooled PostgreSQL connections cleanly on shutdown."""
    global _pool
    with _pool_lock:
        if _pool is not None:
            _pool.closeall()
            _pool = None


@contextmanager
def get_connection() -> Iterator[Any]:
    """
    Checks out a pooled PostgreSQL connection, wraps work in a transaction,
    commits on clean exit, rolls back on error, and returns connection to pool.
    """
    pool = _get_pool()
    conn = pool.getconn()
    try:
        # Verify stale connection before use
        if conn.closed:
            pool.putconn(conn, close=True)
            conn = pool.getconn()
        yield conn
        conn.commit()
    except Exception:
        try:
            conn.rollback()
        except Exception:
            pass
        raise
    finally:
        pool.putconn(conn)


@contextmanager
def get_cursor(dict_cursor: bool = False) -> Iterator[Any]:
    """Convenience context manager yielding a transactional cursor."""
    cursor_factory = RealDictCursor if dict_cursor else None
    with get_connection() as conn:
        with conn.cursor(cursor_factory=cursor_factory) as cur:
            yield cur


def check_connection() -> dict[str, Any]:
    """Verifies PostgreSQL connectivity and returns safe metadata (never secrets)."""
    with get_cursor() as cur:
        cur.execute("SELECT current_database(), version()")
        dbname, version = cur.fetchone()
    return {"database": dbname, "version": version}
