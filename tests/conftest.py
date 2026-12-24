import logging
import os
import secrets
import uuid
from collections.abc import AsyncIterator, Iterator, Mapping
from pathlib import Path

import psycopg
import pytest
import pytest_asyncio
from psycopg import AsyncConnection
from psycopg.rows import TupleRow
from starlette.applications import Starlette

from cloud.app import create_app
from cloud.core.config import ConfigError, Environment, Secret, StorageConfig
from cloud.core.db import Pool, create_pool, open_pool
from cloud.core.migrations import main as run_migrations
from cloud.modules.identity.accounts import passwords
from cloud.modules.identity.accounts import repo as accounts_repo
from cloud.modules.identity.mfa import repo as mfa_repo
from config_support import make_config
from db_support import UnsafeTestDatabaseError, load_test_database_url
from identity_support import seed_user
from storage_support import (
    create_test_buckets,
    storage_config_for_tests,
    storage_for_tests,
)
from web_support import PASSWORD, Client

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


LOGGERS = ["", "uvicorn", "uvicorn.error", "uvicorn.access", "authlib"]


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


# --- the real app, with committed data (for HTTP tests) ------------------


@pytest.fixture(scope="session")
def test_storage_config() -> StorageConfig:
    """The real RustFS, in buckets ending in -test (made here, once)."""
    # Fail, never skip: a skipped test looks green while testing nothing.
    try:
        config = storage_config_for_tests(os.environ)
    except ConfigError as error:
        pytest.fail(f"{error} (see .env.example)")
    create_test_buckets(config)
    return config


@pytest_asyncio.fixture
async def app_state(
    migrated_database: Secret, test_storage_config: StorageConfig
) -> AsyncIterator[tuple[Starlette, Mapping[str, object]]]:
    config = make_config(migrated_database, environment=Environment.DEVELOPMENT)
    # Every test here logs in from 127.0.0.1 and commits; without a clean
    # table, earlier tests (or runs) would throttle the later ones.
    async with await AsyncConnection.connect(migrated_database.reveal()) as conn:
        await conn.execute("DELETE FROM login_failures")
        await conn.commit()
    app = create_app(config, storage_for_tests(test_storage_config))
    async with app.router.lifespan_context(app) as state:
        assert state is not None
        yield app, state


@pytest.fixture
def client(app_state: tuple[Starlette, Mapping[str, object]]) -> Client:
    return Client(*app_state)


@pytest_asyncio.fixture
async def username(migrated_database: Secret) -> str:
    """A committed user with a password: the app uses its own connections."""
    name = f"u{uuid.uuid4().hex[:12]}"
    async with await AsyncConnection.connect(migrated_database.reveal()) as conn:
        user = await seed_user(conn, name)
        await accounts_repo.set_password_hash(
            conn, user.id, await passwords.hash_password(PASSWORD)
        )
        await conn.commit()
    return name


@pytest_asyncio.fixture
async def admin_with_mfa(migrated_database: Secret) -> AsyncIterator[str]:
    """A committed platform admin with a passkey (so not held at MFA setup),
    removed afterwards: the create-admin tests need a database without one."""
    name = f"a{uuid.uuid4().hex[:12]}"
    url = migrated_database.reveal()
    async with await AsyncConnection.connect(url) as conn:
        user = await seed_user(conn, name, platform_admin=True)
        await accounts_repo.set_password_hash(
            conn, user.id, await passwords.hash_password(PASSWORD)
        )
        await mfa_repo.insert_passkey(
            conn, user.id, "Laptop", secrets.token_bytes(16), b"key", 0
        )
        await conn.commit()
    try:
        yield name
    finally:
        async with await AsyncConnection.connect(url) as conn:
            await conn.execute("DELETE FROM users WHERE id = %s", [user.id])
            await conn.commit()
