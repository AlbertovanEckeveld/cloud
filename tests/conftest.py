import os
from collections.abc import AsyncIterator

import pytest
import pytest_asyncio

from cloud.core.config import Secret
from cloud.core.db import Pool, create_pool, open_pool
from db_support import UnsafeTestDatabaseError, load_test_database_url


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
