"""Login, logout and home through the real app: middleware, routes and database."""

import re
import uuid
from collections.abc import AsyncIterator, Mapping
from http.cookies import SimpleCookie
from urllib.parse import urlencode

import pytest
import pytest_asyncio
from psycopg import AsyncConnection
from starlette.applications import Starlette

from asgi_support import Response, call
from cloud.app import create_app
from cloud.core.config import Config, Environment, Secret
from cloud.modules.identity import passwords, repo, service
from identity_support import seed_user

PASSWORD = "correct horse battery staple"
ORIGIN = b"http://testserver"
HOST = b"testserver"


class Client:
    """A minimal browser: keeps cookies, sends Host and Origin like a real one."""

    def __init__(self, app: Starlette, state: Mapping[str, object]) -> None:
        self.app = app
        self.state = dict(state)
        self.cookies: dict[str, str] = {}

    async def get(self, path: str) -> Response:
        return await self._send("GET", path, b"", [])

    async def post(
        self,
        path: str,
        fields: dict[str, str],
        extra_headers: list[tuple[bytes, bytes]] | None = None,
    ) -> Response:
        body = urlencode(fields).encode()
        headers = [
            (b"content-type", b"application/x-www-form-urlencoded"),
            (b"content-length", str(len(body)).encode()),
            *(extra_headers if extra_headers is not None else [(b"origin", ORIGIN)]),
        ]
        return await self._send("POST", path, body, headers)

    async def _send(
        self, method: str, path: str, body: bytes, headers: list[tuple[bytes, bytes]]
    ) -> Response:
        all_headers = [(b"host", HOST), *headers]
        if self.cookies:
            cookie = "; ".join(f"{k}={v}" for k, v in self.cookies.items())
            all_headers.append((b"cookie", cookie.encode()))
        response = await call(
            self.app, method, path, headers=all_headers, state=self.state, body=body
        )
        for header in response.set_cookies:
            for name, morsel in SimpleCookie(header).items():
                if morsel["max-age"] == "0" or not morsel.value.strip('"'):
                    self.cookies.pop(name, None)
                else:
                    self.cookies[name] = morsel.value
        return response

    async def csrf(self) -> str:
        page = await self.get("/login")
        found = re.search(rb'name="csrf_token" value="([^"]+)"', page.body)
        assert found is not None
        return found.group(1).decode()

    async def login(self, username: str, password: str = PASSWORD) -> Response:
        token = await self.csrf()
        return await self.post(
            "/login",
            {"csrf_token": token, "username": username, "password": password},
        )


@pytest_asyncio.fixture
async def app_state(
    migrated_database: Secret,
) -> AsyncIterator[tuple[Starlette, Mapping[str, object]]]:
    config = Config(
        environment=Environment.DEVELOPMENT, debug=False, database_url=migrated_database
    )
    # Every test here logs in from 127.0.0.1 and commits; without a clean
    # table, earlier tests (or runs) would throttle the later ones.
    async with await AsyncConnection.connect(migrated_database.reveal()) as conn:
        await conn.execute("DELETE FROM login_failures")
        await conn.commit()
    app = create_app(config)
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
        await repo.set_password_hash(
            conn, user.id, await passwords.hash_password(PASSWORD)
        )
        await conn.commit()
    return name


def cookie_header(response: Response, name: str) -> str:
    return next(c for c in response.set_cookies if c.startswith(f"{name}="))


@pytest.mark.asyncio
async def test_anonymous_home_redirects_to_login(client: Client) -> None:
    response = await client.get("/")

    assert response.status == 303
    assert response.headers["location"] == "/login"


@pytest.mark.asyncio
async def test_login_page_sets_csrf_cookie_and_no_store(client: Client) -> None:
    response = await client.get("/login")

    assert response.status == 200
    assert response.headers["cache-control"] == "no-store"
    csrf = cookie_header(response, "__Host-csrf").lower()
    for attribute in ("secure", "httponly", "samesite=lax", "path=/"):
        assert attribute in csrf


@pytest.mark.asyncio
async def test_full_login_and_logout(client: Client, username: str) -> None:
    response = await client.login(username)

    assert response.status == 303
    assert response.headers["location"] == "/"
    session = cookie_header(response, "__Host-session").lower()
    for attribute in ("secure", "httponly", "samesite=lax", "path=/", "max-age="):
        assert attribute in session

    home = await client.get("/")
    assert home.status == 200
    assert b"Welkom" in home.body
    assert home.headers["cache-control"] == "no-store"

    # A logged-in user has no business on the login page.
    assert (await client.get("/login")).status == 303

    token = await _csrf_from(home)
    out = await client.post("/logout", {"csrf_token": token})
    assert out.status == 303
    assert out.headers["location"] == "/login"
    assert "__Host-session" not in client.cookies
    assert (await client.get("/")).status == 303


@pytest.mark.asyncio
async def test_logged_out_session_cookie_no_longer_works(
    client: Client, username: str
) -> None:
    await client.login(username)
    stolen = client.cookies["__Host-session"]
    home = await client.get("/")
    await client.post("/logout", {"csrf_token": await _csrf_from(home)})

    client.cookies["__Host-session"] = stolen

    assert (await client.get("/")).status == 303


@pytest.mark.asyncio
async def test_login_revokes_session_cookie_from_before(
    app_state: tuple[Starlette, Mapping[str, object]], username: str
) -> None:
    # Fixation: a session the browser carried before login must die with it.
    first = Client(*app_state)
    await first.login(username)
    planted = first.cookies["__Host-session"]

    victim = Client(*app_state)
    token = await victim.csrf()
    victim.cookies["__Host-session"] = planted
    await victim.post(
        "/login", {"csrf_token": token, "username": username, "password": PASSWORD}
    )

    assert victim.cookies["__Host-session"] != planted
    assert (await first.get("/")).status == 303
    assert (await victim.get("/")).status == 200


@pytest.mark.asyncio
async def test_wrong_password_and_unknown_user_look_the_same(
    client: Client, username: str
) -> None:
    wrong = await client.login(username, "not the right password")
    unknown = await client.login("nobody-here", PASSWORD)

    assert wrong.status == unknown.status == 400
    assert b"Gebruikersnaam of wachtwoord onjuist." in wrong.body
    # The pages differ only in their fresh CSRF token, never in the message.
    assert _without_csrf(wrong.body) == _without_csrf(unknown.body)
    assert "__Host-session" not in client.cookies


@pytest.mark.asyncio
async def test_too_many_failures_get_429_with_retry_after(
    client: Client, username: str
) -> None:
    for _ in range(service.FREE_FAILURES_PER_USERNAME):
        assert (await client.login(username, "not the right password")).status == 400

    response = await client.login(username)

    assert response.status == 429
    assert int(response.headers["retry-after"]) >= 1
    assert b"Te veel mislukte pogingen" in response.body
    assert "__Host-session" not in client.cookies


@pytest.mark.asyncio
async def test_missing_fields_are_a_failed_login(client: Client) -> None:
    token = await client.csrf()

    response = await client.post("/login", {"csrf_token": token})

    assert response.status == 400


@pytest.mark.asyncio
async def test_overlong_username_is_refused_without_lookup(client: Client) -> None:
    token = await client.csrf()

    response = await client.post(
        "/login", {"csrf_token": token, "username": "a" * 101, "password": PASSWORD}
    )

    assert response.status == 400


@pytest.mark.asyncio
@pytest.mark.parametrize("token", [None, "", "x" * 43])
async def test_login_without_valid_csrf_token_is_forbidden(
    client: Client, username: str, token: str | None
) -> None:
    await client.csrf()
    fields = {"username": username, "password": PASSWORD}
    if token is not None:
        fields["csrf_token"] = token

    response = await client.post("/login", fields)

    assert response.status == 403
    assert "__Host-session" not in client.cookies


@pytest.mark.asyncio
async def test_csrf_token_without_its_cookie_is_forbidden(
    client: Client, username: str
) -> None:
    token = await client.csrf()
    client.cookies.clear()

    response = await client.post(
        "/login", {"csrf_token": token, "username": username, "password": PASSWORD}
    )

    assert response.status == 403


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "headers",
    [
        [(b"origin", b"https://evil.example")],
        [(b"origin", b"null")],
        [(b"sec-fetch-site", b"cross-site")],
    ],
)
async def test_cross_site_login_is_forbidden(
    client: Client, username: str, headers: list[tuple[bytes, bytes]]
) -> None:
    token = await client.csrf()

    response = await client.post(
        "/login",
        {"csrf_token": token, "username": username, "password": PASSWORD},
        extra_headers=headers,
    )

    assert response.status == 403
    assert "__Host-session" not in client.cookies


@pytest.mark.asyncio
async def test_logout_without_csrf_token_keeps_the_session(
    client: Client, username: str
) -> None:
    # Otherwise any site could log a user out (login/logout CSRF).
    await client.login(username)

    response = await client.post("/logout", {})

    assert response.status == 403
    assert (await client.get("/")).status == 200


@pytest.mark.asyncio
async def test_oversized_body_is_refused(client: Client) -> None:
    token = await client.csrf()

    response = await client.post(
        "/login", {"csrf_token": token, "username": "x", "password": "p" * 70_000}
    )

    assert response.status == 413


@pytest.mark.asyncio
async def test_display_name_is_html_escaped(
    client: Client, migrated_database: Secret
) -> None:
    name = f"x{uuid.uuid4().hex[:12]}"
    async with await AsyncConnection.connect(migrated_database.reveal()) as conn:
        user = await seed_user(conn, name)
        await conn.execute(
            "UPDATE users SET display_name = %s WHERE id = %s",
            ("<script>alert(1)</script>", user.id),
        )
        await repo.set_password_hash(
            conn, user.id, await passwords.hash_password(PASSWORD)
        )
        await conn.commit()
    await client.login(name)

    home = await client.get("/")

    assert b"<script>alert(1)" not in home.body
    assert b"&lt;script&gt;" in home.body


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["/login", "/", "/healthz", "/does-not-exist"])
async def test_security_headers_on_every_response(client: Client, path: str) -> None:
    response = await client.get(path)

    assert "default-src 'self'" in response.headers["content-security-policy"]
    assert response.headers["x-content-type-options"] == "nosniff"
    assert response.headers["x-frame-options"] == "DENY"
    assert response.headers["referrer-policy"] == "same-origin"


async def _csrf_from(page: Response) -> str:
    found = re.search(rb'name="csrf_token" value="([^"]+)"', page.body)
    assert found is not None
    return found.group(1).decode()


def _without_csrf(body: bytes) -> bytes:
    return re.sub(rb'name="csrf_token" value="[^"]+"', b"", body)
