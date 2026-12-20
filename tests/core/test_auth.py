import uuid

import pytest
from starlette.requests import Request
from starlette.responses import PlainTextResponse
from starlette.types import Receive, Scope, Send

from asgi_support import call
from cloud.core.auth import SESSION_COOKIE, AuthMiddleware, CurrentUser, current_user
from cloud.core.db import Pool

# The fake resolver ignores the pool, but the middleware passes it on.
STATE: dict[str, object] = {"db_pool": object()}

ALICE = CurrentUser(
    id=uuid.uuid7(), username="alice", display_name="Alice", is_platform_admin=False
)


class FakeResolver:
    def __init__(self) -> None:
        self.tokens: list[str] = []

    async def __call__(self, pool: Pool, token: str) -> CurrentUser | None:
        self.tokens.append(token)
        return ALICE if token == "good" else None


async def whoami(scope: Scope, receive: Receive, send: Send) -> None:
    user = current_user(Request(scope))
    body = "anonymous" if user is None else user.username
    await PlainTextResponse(body)(scope, receive, send)


def cookie(value: str) -> list[tuple[bytes, bytes]]:
    return [(b"cookie", f"{SESSION_COOKIE}={value}".encode())]


@pytest.mark.asyncio
async def test_a_valid_session_cookie_identifies_the_user() -> None:
    resolver = FakeResolver()
    app = AuthMiddleware(whoami, resolve=resolver)

    response = await call(app, "GET", "/", headers=cookie("good"), state=STATE)

    assert response.body == b"alice"
    assert resolver.tokens == ["good"]


@pytest.mark.asyncio
async def test_an_invalid_cookie_means_anonymous() -> None:
    app = AuthMiddleware(whoami, resolve=FakeResolver())

    response = await call(app, "GET", "/", headers=cookie("forged"), state=STATE)

    assert response.body == b"anonymous"


@pytest.mark.asyncio
async def test_without_a_cookie_the_database_is_not_asked() -> None:
    resolver = FakeResolver()
    app = AuthMiddleware(whoami, resolve=resolver)

    response = await call(app, "GET", "/")

    assert response.body == b"anonymous"
    assert resolver.tokens == []


@pytest.mark.asyncio
async def test_a_cookie_with_another_name_is_ignored() -> None:
    # Only the __Host- cookie counts: a subdomain cannot set that one.
    resolver = FakeResolver()
    app = AuthMiddleware(whoami, resolve=resolver)

    response = await call(app, "GET", "/", headers=[(b"cookie", b"session=good")])

    assert response.body == b"anonymous"
    assert resolver.tokens == []


def test_current_user_is_none_outside_the_middleware() -> None:
    request = Request(
        {"type": "http", "method": "GET", "path": "/", "headers": [], "state": {}}
    )

    assert current_user(request) is None


@pytest.mark.asyncio
async def test_non_http_scopes_pass_through() -> None:
    seen: list[str] = []

    async def lifespan_app(scope: Scope, receive: Receive, send: Send) -> None:
        seen.append(scope["type"])

    async def receive() -> dict[str, str]:
        return {"type": "lifespan.startup"}

    async def send(message: object) -> None:
        pass

    await AuthMiddleware(lifespan_app, resolve=FakeResolver())(
        {"type": "lifespan"}, receive, send
    )

    assert seen == ["lifespan"]
