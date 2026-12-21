"""The daily clean-up: every job in turn, a failure logged and not fatal."""

import asyncio
import logging

import psycopg
import pytest
from psycopg import AsyncConnection
from psycopg.rows import TupleRow

from cloud.core.db import Pool
from cloud.core.maintenance import run_daily, run_jobs

type Conn = AsyncConnection[TupleRow]


@pytest.mark.asyncio
async def test_every_job_runs_even_after_one_fails(
    db_pool: Pool, caplog: pytest.LogCaptureFixture
) -> None:
    ran: list[str] = []

    async def first(conn: Conn) -> None:
        ran.append("first")

    async def broken(conn: Conn) -> None:
        # A database message may quote values (a username, say): never logged.
        raise psycopg.errors.UniqueViolation("Key (username)=(alice) exists")

    async def last(conn: Conn) -> None:
        await conn.execute("SELECT 1")
        ran.append("last")

    with caplog.at_level(logging.ERROR, logger="cloud.maintenance"):
        await run_jobs(db_pool, [first, broken, last])

    assert ran == ["first", "last"]
    [line] = caplog.records
    assert "broken" in line.getMessage()
    assert "UniqueViolation" in line.getMessage()
    assert "alice" not in line.getMessage()
    assert line.exc_info is None  # no traceback: it could show the values


@pytest.mark.asyncio
async def test_a_failed_job_is_rolled_back(db_pool: Pool) -> None:
    async def half_done(conn: Conn) -> None:
        await conn.execute("CREATE TEMP TABLE half (id int)")
        raise psycopg.errors.QueryCanceled("stopped")

    await run_jobs(db_pool, [half_done])

    async with db_pool.connection() as conn:
        cursor = await conn.execute("SELECT to_regclass('pg_temp.half')")
        assert await cursor.fetchone() == (None,)


@pytest.mark.asyncio
async def test_it_waits_first_and_then_keeps_going(db_pool: Pool) -> None:
    runs = 0
    done = asyncio.Event()

    async def count(conn: Conn) -> None:
        nonlocal runs
        runs += 1
        if runs == 3:
            done.set()

    task = asyncio.create_task(
        run_daily(db_pool, [count], first_delay=0.01, interval=0.01)
    )
    try:
        await asyncio.wait_for(done.wait(), timeout=5)
    finally:
        task.cancel()
    assert runs >= 3
