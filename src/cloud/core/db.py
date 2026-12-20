"""PostgreSQL connection pool, shared by all modules through their repo.py."""

from psycopg import AsyncConnection
from psycopg.rows import TupleRow
from psycopg_pool import AsyncConnectionPool

from cloud.core.config import Secret

type Pool = AsyncConnectionPool[AsyncConnection[TupleRow]]

# Sized for ~20 concurrent users: requests hold a connection only briefly.
MIN_CONNECTIONS = 1
MAX_CONNECTIONS = 5
# Bounded queue: under overload, extra requests fail fast instead of piling
# up in memory (denial of service).
MAX_WAITING = 20
POOL_TIMEOUT_SECONDS = 10.0
CONNECT_TIMEOUT_SECONDS = 5
# A hung query must not hold one of the few connections forever.
STATEMENT_TIMEOUT = "30s"


def create_pool(url: Secret) -> Pool:
    """A closed pool; open it with `open_pool` at application startup."""
    return AsyncConnectionPool(
        url.reveal(),
        open=False,
        min_size=MIN_CONNECTIONS,
        max_size=MAX_CONNECTIONS,
        max_waiting=MAX_WAITING,
        timeout=POOL_TIMEOUT_SECONDS,
        # Drops connections the server closed (e.g. after a restart) before a
        # request gets them.
        check=AsyncConnectionPool.check_connection,
        kwargs={
            "connect_timeout": CONNECT_TIMEOUT_SECONDS,
            "options": f"-c statement_timeout={STATEMENT_TIMEOUT}",
        },
    )


async def open_pool(pool: Pool, timeout: float = POOL_TIMEOUT_SECONDS) -> None:
    """Open and wait for a working connection.

    An unreachable database then stops startup, instead of every request
    failing later.
    """
    await pool.open(wait=True, timeout=timeout)
