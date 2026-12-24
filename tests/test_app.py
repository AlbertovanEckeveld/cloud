import asyncio
from collections.abc import Sequence
from pathlib import Path

import pytest
from psycopg import AsyncConnection
from starlette.applications import Starlette

from asgi_support import call
from cloud.app import build_app, create_app
from cloud.core.config import Environment, Secret
from cloud.core.db import Pool
from cloud.core.maintenance import Job
from cloud.core.migrations import SCHEMA_VERSION, MigrationError
from cloud.modules.identity.oidc.signing_keys import SigningKeyError
from config_support import make_config, random_mfa_key, signing_keys_for_tests
from storage_support import storage_nowhere

DB_URL = Secret("postgresql://user:pw-not-real@db.invalid:5432/app")
PRODUCTION = make_config(DB_URL)
NOWHERE = storage_nowhere()


async def request(app: Starlette, method: str, path: str) -> tuple[int, bytes]:
    response = await call(app, method, path)
    return response.status, response.body


@pytest.mark.asyncio
async def test_healthz_answers_ok() -> None:
    assert await request(create_app(PRODUCTION, NOWHERE), "GET", "/healthz") == (
        200,
        b"ok",
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("method", ["POST", "PUT", "DELETE"])
async def test_healthz_rejects_other_methods(method: str) -> None:
    status, _ = await request(create_app(PRODUCTION, NOWHERE), method, "/healthz")

    assert status == 405


@pytest.mark.asyncio
async def test_unknown_path_is_not_found() -> None:
    status, _ = await request(create_app(PRODUCTION, NOWHERE), "GET", "/admin")

    assert status == 404


def test_debug_follows_config() -> None:
    development = make_config(DB_URL, environment=Environment.DEVELOPMENT, debug=True)

    assert create_app(development, NOWHERE).debug is True
    assert create_app(PRODUCTION, NOWHERE).debug is False


@pytest.mark.usefixtures("restore_logging")
def test_build_app_reads_the_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CLOUD_ENV", "development")
    monkeypatch.setenv("CLOUD_DEBUG", "true")
    monkeypatch.setenv("DATABASE_URL", DB_URL.reveal())
    monkeypatch.setenv("CLOUD_MFA_KEY", random_mfa_key().reveal())
    monkeypatch.setenv("CLOUD_PUBLIC_ORIGIN", "http://localhost:8000")
    monkeypatch.setenv("CLOUD_SIGNING_KEYS_DIR", str(signing_keys_for_tests()))
    monkeypatch.setenv("CLOUD_S3_ENDPOINT", "http://127.0.0.1:9")
    monkeypatch.setenv("CLOUD_S3_ACCESS_KEY", "not-a-key")
    monkeypatch.setenv("CLOUD_S3_SECRET_KEY", "not-a-key")

    assert build_app().debug is True


@pytest.mark.asyncio
async def test_the_app_does_not_start_without_a_signing_key(
    test_database_url: Secret, tmp_path: Path
) -> None:
    config = make_config(test_database_url, signing_keys_dir=tmp_path)
    app = create_app(config, NOWHERE)

    with pytest.raises(SigningKeyError):
        async with app.router.lifespan_context(app):
            pass


@pytest.mark.asyncio
async def test_the_app_does_not_start_on_an_outdated_schema(
    migrated_database: Secret, monkeypatch: pytest.MonkeyPatch
) -> None:
    # As if the code had a migration the database has not run yet.
    monkeypatch.setattr("cloud.app.SCHEMA_VERSION", SCHEMA_VERSION + 1)
    app = create_app(make_config(migrated_database), NOWHERE)

    with pytest.raises(MigrationError, match="make migrate"):
        async with app.router.lifespan_context(app):
            pass


@pytest.mark.asyncio
async def test_lifespan_opens_and_closes_the_pool(migrated_database: Secret) -> None:
    config = make_config(migrated_database, environment=Environment.DEVELOPMENT)
    app = create_app(config, NOWHERE)

    async with app.router.lifespan_context(app) as state:
        assert state is not None
        pool = state["db_pool"]
        async with pool.connection() as conn:
            await conn.execute("SELECT 1")

    assert pool.closed


@pytest.mark.asyncio
async def test_the_daily_jobs_include_removing_note_objects(
    migrated_database: Secret, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The one job that needs storage too gets it from the app."""
    handed: list[Job] = []

    async def record(pool: Pool, jobs: Sequence[Job]) -> None:
        handed.extend(jobs)

    monkeypatch.setattr("cloud.app.run_daily", record)
    config = make_config(migrated_database, environment=Environment.DEVELOPMENT)
    app = create_app(config, NOWHERE)
    async with app.router.lifespan_context(app):
        await asyncio.sleep(0)  # the task starts: run_daily is called
    job = next(j for j in handed if j.__name__ == "remove_note_objects")

    async with await AsyncConnection.connect(migrated_database.reveal()) as conn:
        # Storage NOWHERE: whatever is queued stays; nothing is committed.
        await job(conn)
        await conn.rollback()


@pytest.mark.asyncio
async def test_responses_carry_a_request_id() -> None:
    response = await call(create_app(PRODUCTION, NOWHERE), "GET", "/healthz")

    assert len(response.headers["x-request-id"]) == 32
