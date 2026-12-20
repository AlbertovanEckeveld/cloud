import pytest
from psycopg.errors import QueryCanceled
from psycopg_pool import PoolTimeout

from cloud.core.config import Secret
from cloud.core.db import Pool, create_pool, open_pool


@pytest.mark.asyncio
async def test_pool_runs_queries_on_the_test_database(db_pool: Pool) -> None:
    async with db_pool.connection() as conn:
        cursor = await conn.execute("SELECT current_database()")
        row = await cursor.fetchone()

    assert row is not None
    assert str(row[0]).endswith("_test")


@pytest.mark.asyncio
async def test_connections_have_a_statement_timeout(db_pool: Pool) -> None:
    # A hung query must not hold one of the few connections forever.
    async with db_pool.connection() as conn:
        cursor = await conn.execute("SHOW statement_timeout")
        row = await cursor.fetchone()

    assert row == ("30s",)


@pytest.mark.asyncio
async def test_a_slow_query_is_cancelled(db_pool: Pool) -> None:
    async with db_pool.connection() as conn:
        await conn.execute("SET statement_timeout = '50ms'")
        with pytest.raises(QueryCanceled):
            await conn.execute("SELECT pg_sleep(1)")


@pytest.mark.asyncio
async def test_unreachable_database_fails_to_open_without_leaking() -> None:
    # Port 1 on localhost: nothing listens, so the connection is refused.
    pool = create_pool(Secret("postgresql://u:s3cr3t-pw@127.0.0.1:1/x_test"))
    try:
        with pytest.raises(PoolTimeout) as error:
            await open_pool(pool, timeout=0.5)
    finally:
        await pool.close()

    assert "s3cr3t-pw" not in str(error.value)
