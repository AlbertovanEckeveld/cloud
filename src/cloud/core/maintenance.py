"""Daily clean-up inside the app: expired rows and old audit events.

Knows no modules: app.py hands it the jobs. Each job runs in its own
transaction; one that fails is rolled back and logged, and the others still
run, as does the app.
"""

import asyncio
import logging
from collections.abc import Awaitable, Callable, Sequence

import psycopg
from psycopg import AsyncConnection
from psycopg.rows import TupleRow

from cloud.core.db import Pool

type Job = Callable[[AsyncConnection[TupleRow]], Awaitable[None]]

logger = logging.getLogger("cloud.maintenance")
DAY = 24 * 60 * 60
# Not at startup itself: a starting app has other work, and a restart loop
# should not hammer the database.
FIRST_DELAY = 60


async def run_jobs(pool: Pool, jobs: Sequence[Job]) -> None:
    for job in jobs:
        try:
            async with pool.connection() as conn, conn.transaction():
                await job(conn)
        except psycopg.Error as error:
            # Only the type: a database message may quote values (personal
            # data), and a traceback could show them too.
            logger.error(
                "maintenance job %s failed: %s", job.__name__, type(error).__name__
            )


async def run_daily(
    pool: Pool,
    jobs: Sequence[Job],
    *,
    first_delay: float = FIRST_DELAY,
    interval: float = DAY,
) -> None:
    """Runs until cancelled (at shutdown)."""
    await asyncio.sleep(first_delay)
    while True:
        await run_jobs(pool, jobs)
        await asyncio.sleep(interval)
