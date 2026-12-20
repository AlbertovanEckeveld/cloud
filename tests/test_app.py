import pytest
from starlette.applications import Starlette

from asgi_support import call
from cloud.app import build_app, create_app
from cloud.core.config import Config, Environment, Secret

DB_URL = Secret("postgresql://user:pw-not-real@db.invalid:5432/app")
PRODUCTION = Config(
    environment=Environment.PRODUCTION, debug=False, database_url=DB_URL
)


async def request(app: Starlette, method: str, path: str) -> tuple[int, bytes]:
    response = await call(app, method, path)
    return response.status, response.body


@pytest.mark.asyncio
async def test_healthz_answers_ok() -> None:
    assert await request(create_app(PRODUCTION), "GET", "/healthz") == (200, b"ok")


@pytest.mark.asyncio
@pytest.mark.parametrize("method", ["POST", "PUT", "DELETE"])
async def test_healthz_rejects_other_methods(method: str) -> None:
    status, _ = await request(create_app(PRODUCTION), method, "/healthz")

    assert status == 405


@pytest.mark.asyncio
async def test_unknown_path_is_not_found() -> None:
    status, _ = await request(create_app(PRODUCTION), "GET", "/admin")

    assert status == 404


def test_debug_follows_config() -> None:
    development = Config(
        environment=Environment.DEVELOPMENT, debug=True, database_url=DB_URL
    )

    assert create_app(development).debug is True
    assert create_app(PRODUCTION).debug is False


@pytest.mark.usefixtures("restore_logging")
def test_build_app_reads_the_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CLOUD_ENV", "development")
    monkeypatch.setenv("CLOUD_DEBUG", "true")
    monkeypatch.setenv("DATABASE_URL", DB_URL.reveal())

    assert build_app().debug is True


@pytest.mark.asyncio
async def test_lifespan_opens_and_closes_the_pool(test_database_url: Secret) -> None:
    config = Config(
        environment=Environment.DEVELOPMENT, debug=False, database_url=test_database_url
    )
    app = create_app(config)

    async with app.router.lifespan_context(app) as state:
        assert state is not None
        pool = state["db_pool"]
        async with pool.connection() as conn:
            await conn.execute("SELECT 1")

    assert pool.closed


@pytest.mark.asyncio
async def test_responses_carry_a_request_id() -> None:
    response = await call(create_app(PRODUCTION), "GET", "/healthz")

    assert len(response.headers["x-request-id"]) == 32
