"""The code step of logging in, through the real app: /login/mfa."""

import time
import uuid
from collections.abc import Mapping

import pyotp
import pytest
import pytest_asyncio
from psycopg import AsyncConnection
from starlette.applications import Starlette

from asgi_support import Response
from cloud.core.config import Secret
from cloud.modules.identity.accounts import credentials, passwords
from cloud.modules.identity.accounts import repo as accounts_repo
from cloud.modules.identity.mfa import service as mfa_service
from cloud.modules.identity.mfa import totp
from identity_support import seed_user
from web_support import PASSWORD, Client, csrf_from

MFA_COOKIE = "__Host-mfa"


@pytest_asyncio.fixture
async def user_with_totp(
    migrated_database: Secret, app_state: tuple[Starlette, Mapping[str, object]]
) -> tuple[str, str]:
    """(username, TOTP secret), committed, with the app's own MFA key."""
    _, state = app_state
    key = state["mfa_key"]
    assert isinstance(key, Secret)
    name = f"m{uuid.uuid4().hex[:12]}"
    async with await AsyncConnection.connect(migrated_database.reveal()) as conn:
        user = await seed_user(conn, name)
        await accounts_repo.set_password_hash(
            conn, user.id, await passwords.hash_password(PASSWORD)
        )
        enrollment = await mfa_service.begin_totp(conn, key, user.id)
        # The previous step's code: the current one stays unused for login.
        previous = pyotp.TOTP(enrollment.secret).at(time.time() - totp.STEP_SECONDS)
        await mfa_service.confirm_totp(conn, key, user.id, previous)
        await conn.commit()
    return name, enrollment.secret


def cookie_header(response: Response, name: str) -> str:
    return next(c for c in response.set_cookies if c.startswith(f"{name}="))


async def send_code(client: Client, code: str) -> Response:
    page = await client.get("/login/mfa")
    return await client.post(
        "/login/mfa", {"csrf_token": await csrf_from(page), "code": code}
    )


@pytest.mark.asyncio
async def test_password_leads_to_the_code_step(
    client: Client, user_with_totp: tuple[str, str]
) -> None:
    name, _ = user_with_totp

    response = await client.login(name)

    assert response.status == 303
    assert response.headers["location"] == "/login/mfa"
    assert "__Host-session" not in client.cookies
    mfa = cookie_header(response, MFA_COOKIE).lower()
    for attribute in ("secure", "httponly", "samesite=lax", "path=/", "max-age=300"):
        assert attribute in mfa
    # Not logged in yet.
    assert (await client.get("/")).status == 303


@pytest.mark.asyncio
async def test_code_page_without_challenge_goes_back_to_login(client: Client) -> None:
    response = await client.get("/login/mfa")

    assert response.status == 303
    assert response.headers["location"] == "/login"


@pytest.mark.asyncio
async def test_the_right_code_logs_in(
    client: Client, user_with_totp: tuple[str, str]
) -> None:
    name, secret = user_with_totp
    await client.login(name)

    response = await send_code(client, pyotp.TOTP(secret).now())

    assert response.status == 303
    assert response.headers["location"] == "/"
    assert "__Host-session" in client.cookies
    assert MFA_COOKIE not in client.cookies
    assert (await client.get("/")).status == 200


@pytest.mark.asyncio
async def test_a_wrong_code_shows_the_form_again(
    client: Client, user_with_totp: tuple[str, str]
) -> None:
    name, secret = user_with_totp
    await client.login(name)
    wrong = f"{(int(pyotp.TOTP(secret).now()) + 1) % 1_000_000:06d}"

    response = await send_code(client, wrong)

    assert response.status == 400
    assert b'role="alert"' in response.body
    assert "__Host-session" not in client.cookies
    assert MFA_COOKIE in client.cookies


@pytest.mark.asyncio
async def test_code_step_needs_a_csrf_token(
    client: Client, user_with_totp: tuple[str, str]
) -> None:
    name, secret = user_with_totp
    await client.login(name)

    response = await client.post("/login/mfa", {"code": pyotp.TOTP(secret).now()})

    assert response.status == 403
    assert "__Host-session" not in client.cookies


@pytest.mark.asyncio
async def test_a_made_up_challenge_starts_over(client: Client) -> None:
    client.cookies[MFA_COOKIE] = "made-up"

    response = await send_code(client, "123456")

    assert response.status == 400
    assert b'action="/login"' in response.body
    assert MFA_COOKIE not in client.cookies


@pytest.mark.asyncio
async def test_an_overlong_code_is_a_wrong_code(
    client: Client, user_with_totp: tuple[str, str]
) -> None:
    name, _ = user_with_totp
    await client.login(name)

    response = await send_code(client, "1" * 1000)

    assert response.status == 400
    assert "__Host-session" not in client.cookies


@pytest.mark.asyncio
async def test_too_many_wrong_codes_get_429(
    client: Client, user_with_totp: tuple[str, str]
) -> None:
    name, secret = user_with_totp
    await client.login(name)
    wrong = f"{(int(pyotp.TOTP(secret).now()) + 1) % 1_000_000:06d}"
    for _ in range(credentials.FREE_FAILURES_PER_USERNAME):
        await send_code(client, wrong)

    response = await send_code(client, pyotp.TOTP(secret).now())

    assert response.status == 429
    assert int(response.headers["retry-after"]) >= 1


@pytest.mark.asyncio
async def test_logged_in_users_skip_the_code_page(
    client: Client, username: str
) -> None:
    await client.login(username)

    response = await client.get("/login/mfa")

    assert response.status == 303
    assert response.headers["location"] == "/"


@pytest.mark.asyncio
async def test_a_recovery_code_logs_in(
    client: Client, migrated_database: Secret, user_with_totp: tuple[str, str]
) -> None:
    name, _ = user_with_totp
    async with await AsyncConnection.connect(migrated_database.reveal()) as conn:
        user = await accounts_repo.get_user_by_username(conn, name)
        assert user is not None
        codes = await mfa_service.regenerate_recovery_codes(
            conn, user.id, PASSWORD, ip=None
        )
        await conn.commit()
    assert codes is not None
    await client.login(name)

    response = await send_code(client, codes[0])

    assert response.status == 303
    assert (await client.get("/")).status == 200
