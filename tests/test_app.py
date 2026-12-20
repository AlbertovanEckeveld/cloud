import pytest
from starlette.applications import Starlette
from starlette.types import Message, Scope

from cloud.app import build_app, create_app
from cloud.core.config import Config, Environment, Secret

DB_URL = Secret("postgresql://user:pw-not-real@db.invalid:5432/app")
PRODUCTION = Config(
    environment=Environment.PRODUCTION, debug=False, database_url=DB_URL
)


async def request(app: Starlette, method: str, path: str) -> tuple[int, bytes]:
    """Call the ASGI app directly: no HTTP client dependency needed."""
    scope: Scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": method,
        "scheme": "http",
        "path": path,
        "raw_path": path.encode(),
        "root_path": "",
        "query_string": b"",
        "headers": [],
        "server": ("testserver", 80),
        "client": ("127.0.0.1", 50000),
    }
    sent: list[Message] = []

    async def receive() -> Message:
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message: Message) -> None:
        sent.append(message)

    await app(scope, receive, send)
    status = next(m["status"] for m in sent if m["type"] == "http.response.start")
    chunks = [m for m in sent if m["type"] == "http.response.body"]
    body = b"".join(m.get("body", b"") for m in chunks)
    return status, body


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
