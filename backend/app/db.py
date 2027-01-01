"""PostgreSQL access: one pool, and small helpers that return rows as dictionaries."""

from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from psycopg_pool import AsyncConnectionPool

from app.config import settings

_pool: AsyncConnectionPool | None = None
SCHEMA = Path(__file__).with_name("schema.sql")


def json(value: Any) -> Jsonb:
    return Jsonb(value)


async def open_pool() -> None:
    global _pool
    _pool = AsyncConnectionPool(
        settings().database_url,
        min_size=2,
        max_size=12,
        open=False,
        # Neon may drop idle connections, so test one before it is used.
        check=AsyncConnectionPool.check_connection,
        kwargs={"row_factory": dict_row, "autocommit": True},
    )
    await _pool.open(wait=True, timeout=30)
    async with _pool.connection() as connection:
        await connection.execute(SCHEMA.read_text())


async def close_pool() -> None:
    if _pool:
        await _pool.close()


@asynccontextmanager
async def transaction():
    """A connection whose statements succeed or fail together."""
    async with _pool.connection() as connection, connection.transaction():
        yield connection


@asynccontextmanager
async def snapshot():
    """A connection whose queries all see the same moment, whatever is written in between."""
    async with transaction() as connection:
        await connection.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
        yield connection


async def rows(query: str, *args: Any, **named: Any) -> list[dict]:
    async with _pool.connection() as connection:
        cursor = await connection.execute(query, named or args)
        return await cursor.fetchall()


async def row(query: str, *args: Any) -> dict | None:
    async with _pool.connection() as connection:
        cursor = await connection.execute(query, args)
        return await cursor.fetchone()


async def run(query: str, *args: Any) -> int:
    """Execute a statement and return how many rows it touched."""
    async with _pool.connection() as connection:
        return (await connection.execute(query, args)).rowcount
