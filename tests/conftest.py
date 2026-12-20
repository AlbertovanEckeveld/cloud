import logging
import os
from collections.abc import AsyncIterator, Iterator
from pathlib import Path

import psycopg
import pytest
import pytest_asyncio
from psycopg import AsyncConnection
from psycopg.rows import TupleRow

from cloud.core.config import Secret
from cloud.core.db import Pool, create_pool, open_pool
from cloud.core.migrations import main as run_migrations
from db_support import UnsafeTestDatabaseError, load_test_database_url

MIGRATIONS_DIR = Path(__file__).parent.parent / "migrations"


@pytest.fixture(scope="session")
def test_database_url() -> Secret:
    # Fail, never skip: CLAUDE.md requires tests against a real database, and a
    # skipped database test looks green while testing nothing.
    try:
        return load_test_database_url(os.environ)
    except UnsafeTestDatabaseError as error:
        pytest.fail(str(error))


@pytest_asyncio.fixture
async def db_pool(test_database_url: Secret) -> AsyncIterator[Pool]:
    pool = create_pool(test_database_url)
    await open_pool(pool)
    try:
        yield pool
    finally:
        await pool.close()


@pytest.fixture(scope="session")
def migrated_database(test_database_url: Secret) -> Secret:
    """The test database, emptied and rebuilt from migrations/ once per run.

    Rebuilding from scratch also tests the real migrations themselves.
    """
    url = test_database_url.reveal()
    with psycopg.connect(url, autocommit=True) as conn:
        conn.execute("DROP SCHEMA public CASCADE")
        conn.execute("CREATE SCHEMA public")
    if run_migrations(MIGRATIONS_DIR, {"DATABASE_URL": url}) != 0:
        pytest.fail("migrations failed on the test database (see output above)")
    return test_database_url


@pytest_asyncio.fixture
async def db(migrated_database: Secret) -> AsyncIterator[AsyncConnection[TupleRow]]:
    """A connection whose changes are rolled back after the test."""
    url = migrated_database.reveal()
    async with await AsyncConnection.connect(url) as conn:
        try:
            yield conn
        finally:
            await conn.rollback()


LOGGERS = ["", "uvicorn", "uvicorn.error", "uvicorn.access"]


@pytest.fixture
def restore_logging() -> Iterator[None]:
    """configure_logging changes global state; put it back for other tests."""
    saved = [
        (
            logging.getLogger(n),
            logging.getLogger(n).handlers[:],
            logging.getLogger(n).level,
            logging.getLogger(n).propagate,
            logging.getLogger(n).disabled,
        )
        for n in LOGGERS
    ]
    yield
    for logger, handlers, level, propagate, disabled in saved:
        logger.handlers[:] = handlers
        logger.setLevel(level)
        logger.propagate = propagate
        logger.disabled = disabled
