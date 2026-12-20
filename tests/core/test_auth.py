import uuid

import pytest
from starlette.requests import Request
from starlette.responses import PlainTextResponse
from starlette.types import ASGIApp, Receive, Scope, Send

from asgi_support import call
from cloud.core.auth import SESSION_COOKIE, AuthMiddleware, CurrentUser, current_user
from cloud.core.db import Pool

# The fake resolver ignores the pool, but the middleware passes it on.
STATE: dict[str, object] = {"db_pool": object()}

ALICE = CurrentUser(
    id=uuid.uuid7(),
    username="alice",
    display_name="Alice",
    is_platform_admin=False,
    needs_mfa_setup=False,
)
# An admin who still has to set up MFA: only the setup pages are open.
ROOT = CurrentUser(
    id=uuid.uuid7(),
    username="root",
    display_name="Root",
    is_platform_admin=True,
    needs_mfa_setup=True,
)
SETUP_URL = "/account/mfa"
SETUP_PATHS = frozenset({"/account/mfa", "/account/mfa/setup", "/logout"})


class FakeResolver:
    def __init__(self) -> None:
        self.tokens: list[str] = []

    async def __call__(self, pool: Pool, token: str) -> CurrentUser | None:
        self.tokens.append(token)
        return {"good": ALICE, "root": ROOT}.get(token)


async def whoami(scope: Scope, receive: Receive, send: Send) -> None:
    user = current_user(Request(scope))
    body = "anonymous" if user is None else user.username
    await PlainTextResponse(body)(scope, receive, send)


def gated(app: ASGIApp, resolver: FakeResolver) -> AuthMiddleware:
    return AuthMiddleware(
        app, resolve=resolver, setup_url=SETUP_URL, setup_paths=SETUP_PATHS
    )


def cookie(value: str) -> list[tuple[bytes, bytes]]:
    return [(b"cookie", f"{SESSION_COOKIE}={value}".encode())]


@pytest.mark.asyncio
async def test_a_valid_session_cookie_identifies_the_user() -> None:
    resolver = FakeResolver()
    app = gated(whoami, resolver)

    response = await call(app, "GET", "/", headers=cookie("good"), state=STATE)

    assert response.body == b"alice"
    assert resolver.tokens == ["good"]


@pytest.mark.asyncio
async def test_an_invalid_cookie_means_anonymous() -> None:
    app = gated(whoami, FakeResolver())

    response = await call(app, "GET", "/", headers=cookie("forged"), state=STATE)

    assert response.body == b"anonymous"


@pytest.mark.asyncio
async def test_without_a_cookie_the_database_is_not_asked() -> None:
    resolver = FakeResolver()
    app = gated(whoami, resolver)

    response = await call(app, "GET", "/")

    assert response.body == b"anonymous"
    assert resolver.tokens == []


@pytest.mark.asyncio
async def test_a_cookie_with_another_name_is_ignored() -> None:
    # Only the __Host- cookie counts: a subdomain cannot set that one.
    resolver = FakeResolver()
    app = gated(whoami, resolver)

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

    await gated(lifespan_app, FakeResolver())({"type": "lifespan"}, receive, send)

    assert seen == ["lifespan"]


@pytest.mark.asyncio
@pytest.mark.parametrize("method", ["GET", "POST"])
@pytest.mark.parametrize("path", ["/", "/drive", "/account/mfa/disable"])
async def test_a_user_who_must_set_up_mfa_is_sent_to_setup(
    method: str, path: str
) -> None:
    app = gated(whoami, FakeResolver())

    response = await call(app, method, path, headers=cookie("root"), state=STATE)

    assert response.status == 303
    assert response.headers["location"] == SETUP_URL
    assert response.body != b"root"


@pytest.mark.asyncio
@pytest.mark.parametrize("path", sorted(SETUP_PATHS))
async def test_the_setup_pages_stay_open(path: str) -> None:
    app = gated(whoami, FakeResolver())

    response = await call(app, "GET", path, headers=cookie("root"), state=STATE)

    assert response.status == 200
    assert response.body == b"root"


@pytest.mark.asyncio
async def test_other_users_are_not_held_at_setup() -> None:
    app = gated(whoami, FakeResolver())

    response = await call(app, "GET", "/drive", headers=cookie("good"), state=STATE)

    assert response.body == b"alice"
