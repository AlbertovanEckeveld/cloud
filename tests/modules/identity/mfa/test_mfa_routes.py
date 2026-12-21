"""Setting up TOTP through the real app: /account/mfa."""

import re
import time
import uuid
from collections.abc import AsyncIterator

import pyotp
import pytest
import pytest_asyncio
from psycopg import AsyncConnection

from asgi_support import Response
from cloud.core.config import Secret
from cloud.modules.identity.accounts import credentials, passwords
from cloud.modules.identity.accounts import repo as accounts_repo
from identity_support import seed_user
from web_support import PASSWORD, Client, csrf_from
from webauthn_support import SoftAuthenticator


def secret_on(page: Response) -> str:
    found = re.search(rb'<code id="totp-secret">([A-Z2-7 ]+)</code>', page.body)
    assert found is not None
    return found.group(1).decode().replace(" ", "")


async def start_setup(client: Client) -> Response:
    # The status page always has a form, so always a CSRF token; the home
    # page would redirect an admin who still has to set up MFA.
    token = await csrf_from(await client.get("/account/mfa"))
    return await client.post("/account/mfa/setup", {"csrf_token": token})


async def confirm(client: Client, page: Response, code: str) -> Response:
    return await client.post(
        "/account/mfa/confirm", {"csrf_token": await csrf_from(page), "code": code}
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("method", ["GET", "POST"])
async def test_anonymous_users_are_sent_to_login(client: Client, method: str) -> None:
    if method == "GET":
        response = await client.get("/account/mfa")
    else:
        token = await client.csrf()
        response = await client.post("/account/mfa/setup", {"csrf_token": token})

    assert response.status == 303
    assert response.headers["location"] == "/login"


@pytest.mark.asyncio
async def test_status_page_offers_setup(client: Client, username: str) -> None:
    await client.login(username)

    page = await client.get("/account/mfa")

    assert page.status == 200
    assert b'action="/account/mfa/setup"' in page.body
    assert page.headers["cache-control"] == "no-store"


@pytest.mark.asyncio
async def test_setup_shows_qr_code_and_secret(client: Client, username: str) -> None:
    await client.login(username)

    page = await start_setup(client)

    assert page.status == 200
    assert b"<svg" in page.body
    assert len(secret_on(page)) == 32
    # The secret is on this page: it must not be kept in any cache.
    assert page.headers["cache-control"] == "no-store"


@pytest.mark.asyncio
async def test_setup_needs_a_csrf_token(client: Client, username: str) -> None:
    await client.login(username)

    response = await client.post("/account/mfa/setup", {})

    assert response.status == 403


@pytest.mark.asyncio
async def test_a_correct_code_turns_it_on(client: Client, username: str) -> None:
    await client.login(username)
    page = await start_setup(client)

    response = await confirm(client, page, pyotp.TOTP(secret_on(page)).now())

    # Turning it on shows the recovery codes, once (see test below).
    assert response.status == 200
    status = await client.get("/account/mfa")
    assert b"staat aan" in status.body
    assert b'action="/account/mfa/setup"' not in status.body


@pytest.mark.asyncio
async def test_a_wrong_code_shows_the_same_qr_code_again(
    client: Client, username: str
) -> None:
    # A typo must not force the user to scan a new code.
    await client.login(username)
    page = await start_setup(client)
    secret = secret_on(page)
    right = pyotp.TOTP(secret).now()
    wrong = f"{(int(right) + 1) % 1_000_000:06d}"

    response = await confirm(client, page, wrong)

    assert response.status == 400
    assert b'role="alert"' in response.body
    assert secret_on(response) == secret
    assert (await confirm(client, response, right)).status == 200


@pytest.mark.asyncio
async def test_an_overlong_code_is_refused(client: Client, username: str) -> None:
    await client.login(username)
    page = await start_setup(client)

    response = await confirm(client, page, "1" * 1000)

    assert response.status == 400


@pytest.mark.asyncio
async def test_setup_when_already_on_keeps_the_secret(
    client: Client, username: str
) -> None:
    await client.login(username)
    page = await start_setup(client)
    secret = secret_on(page)
    await confirm(client, page, pyotp.TOTP(secret).now())

    again = await start_setup(client)

    assert again.status == 303
    assert again.headers["location"] == "/account/mfa"
    assert secret.encode() not in again.body


@pytest.mark.asyncio
async def test_confirm_without_setup_is_refused(client: Client, username: str) -> None:
    await client.login(username)
    page = await client.get("/account/mfa")

    response = await confirm(client, page, "123456")

    assert response.status == 400


CODE = re.compile(rb"[0-9A-HJKMNP-TV-Z]{4}(?:-[0-9A-HJKMNP-TV-Z]{4}){3}")


async def turn_on(client: Client, username: str) -> Response:
    await client.login(username)
    page = await start_setup(client)
    return await confirm(client, page, pyotp.TOTP(secret_on(page)).now())


@pytest.mark.asyncio
async def test_turning_it_on_shows_ten_recovery_codes_once(
    client: Client, username: str
) -> None:
    page = await turn_on(client, username)

    assert len(set(CODE.findall(page.body))) == 10
    assert page.headers["cache-control"] == "no-store"
    status = await client.get("/account/mfa")
    assert not CODE.findall(status.body)
    assert b"10 herstelcodes" in status.body


async def new_codes(client: Client, password: str) -> Response:
    status = await client.get("/account/mfa")
    return await client.post(
        "/account/mfa/recovery-codes",
        {"csrf_token": await csrf_from(status), "password": password},
    )


@pytest.mark.asyncio
async def test_new_recovery_codes_with_the_password(
    client: Client, username: str
) -> None:
    first = set(CODE.findall((await turn_on(client, username)).body))

    page = await new_codes(client, PASSWORD)

    assert page.status == 200
    fresh = set(CODE.findall(page.body))
    assert len(fresh) == 10
    assert not fresh & first
    assert page.headers["cache-control"] == "no-store"


@pytest.mark.asyncio
async def test_new_recovery_codes_with_a_wrong_password_are_refused(
    client: Client, username: str
) -> None:
    await turn_on(client, username)

    page = await new_codes(client, "not the right password")

    assert page.status == 400
    assert b'role="alert"' in page.body
    assert not CODE.findall(page.body)


@pytest.mark.asyncio
async def test_new_recovery_codes_need_a_csrf_token(
    client: Client, username: str
) -> None:
    await turn_on(client, username)

    response = await client.post("/account/mfa/recovery-codes", {"password": PASSWORD})

    assert response.status == 403


@pytest.mark.asyncio
async def test_new_recovery_codes_need_a_login(client: Client) -> None:
    token = await client.csrf()

    response = await client.post(
        "/account/mfa/recovery-codes", {"csrf_token": token, "password": PASSWORD}
    )

    assert response.status == 303
    assert response.headers["location"] == "/login"


@pytest.mark.asyncio
async def test_new_recovery_codes_without_totp_go_back(
    client: Client, username: str
) -> None:
    await client.login(username)

    response = await new_codes(client, PASSWORD)

    assert response.status == 303
    assert response.headers["location"] == "/account/mfa"


@pytest.mark.asyncio
async def test_guessing_the_password_for_new_codes_gets_429(
    client: Client, username: str
) -> None:
    await turn_on(client, username)
    for _ in range(credentials.FREE_FAILURES_PER_USERNAME):
        assert (await new_codes(client, "not the right password")).status == 400

    response = await new_codes(client, PASSWORD)

    assert response.status == 429
    assert int(response.headers["retry-after"]) >= 1
    assert not CODE.findall(response.body)


async def turn_on_with_secret(client: Client, username: str) -> str:
    await client.login(username)
    page = await start_setup(client)
    secret = secret_on(page)
    # The previous step's code, so the current one stays unused.
    previous = pyotp.TOTP(secret).at(time.time() - 30)
    assert (await confirm(client, page, previous)).status == 200
    return secret


async def turn_off(client: Client, password: str, code: str) -> Response:
    status = await client.get("/account/mfa")
    return await client.post(
        "/account/mfa/disable",
        {"csrf_token": await csrf_from(status), "password": password, "code": code},
    )


@pytest.mark.asyncio
async def test_password_and_code_turn_it_off(client: Client, username: str) -> None:
    secret = await turn_on_with_secret(client, username)

    response = await turn_off(client, PASSWORD, pyotp.TOTP(secret).now())

    assert response.status == 303
    assert response.headers["location"] == "/account/mfa"
    status = await client.get("/account/mfa")
    assert b'action="/account/mfa/setup"' in status.body


@pytest.mark.asyncio
async def test_turning_off_with_a_wrong_password_is_refused(
    client: Client, username: str
) -> None:
    secret = await turn_on_with_secret(client, username)

    response = await turn_off(
        client, "not the right password", pyotp.TOTP(secret).now()
    )

    assert response.status == 400
    assert b'role="alert"' in response.body
    assert b"staat aan" in response.body


@pytest.mark.asyncio
async def test_turning_off_needs_a_csrf_token(client: Client, username: str) -> None:
    secret = await turn_on_with_secret(client, username)

    response = await client.post(
        "/account/mfa/disable",
        {"password": PASSWORD, "code": pyotp.TOTP(secret).now()},
    )

    assert response.status == 403


@pytest.mark.asyncio
async def test_turning_off_when_it_is_off_goes_back(
    client: Client, username: str
) -> None:
    await client.login(username)

    response = await turn_off(client, PASSWORD, "123456")

    assert response.status == 303
    assert response.headers["location"] == "/account/mfa"


# --- platform admins must set it up ------------------------------------------


@pytest_asyncio.fixture
async def admin_name(migrated_database: Secret) -> AsyncIterator[str]:
    """A committed platform admin, removed again afterwards: the create-admin
    tests need a database without any platform admin."""
    name = f"a{uuid.uuid4().hex[:12]}"
    url = migrated_database.reveal()
    async with await AsyncConnection.connect(url) as conn:
        user = await seed_user(conn, name, platform_admin=True)
        await accounts_repo.set_password_hash(
            conn, user.id, await passwords.hash_password(PASSWORD)
        )
        await conn.commit()
    try:
        yield name
    finally:
        async with await AsyncConnection.connect(url) as conn:
            await conn.execute("DELETE FROM users WHERE id = %s", [user.id])
            await conn.commit()


@pytest.mark.asyncio
async def test_an_admin_without_mfa_is_held_at_setup(
    client: Client, admin_name: str
) -> None:
    await client.login(admin_name)

    home = await client.get("/")

    assert home.status == 303
    assert home.headers["location"] == "/account/mfa"
    status = await client.get("/account/mfa")
    assert status.status == 200
    assert b"Als beheerder moet je" in status.body


@pytest.mark.asyncio
async def test_an_admin_who_set_it_up_can_go_on(
    client: Client, admin_name: str
) -> None:
    await client.login(admin_name)
    page = await start_setup(client)
    codes_page = await confirm(client, page, pyotp.TOTP(secret_on(page)).now())
    assert codes_page.status == 200  # the recovery codes are shown, not skipped

    assert (await client.get("/")).status == 200


@pytest.mark.asyncio
async def test_an_admin_held_at_setup_can_still_log_out(
    client: Client, admin_name: str
) -> None:
    await client.login(admin_name)
    status = await client.get("/account/mfa")

    response = await client.post("/logout", {"csrf_token": await csrf_from(status)})

    assert response.status == 303
    assert response.headers["location"] == "/login"
    assert "__Host-session" not in client.cookies


@pytest.mark.asyncio
async def test_an_admin_held_at_setup_gets_no_menu(
    client: Client, admin_name: str
) -> None:
    await client.login(admin_name)

    page = await client.get("/account/mfa")

    # Every menu link would only lead back here; logging out stays possible.
    assert b'class="sidebar"' not in page.body
    assert b'action="/logout"' in page.body
    assert b'<a href="/account/' not in page.body.split(b"<main")[0]


@pytest.mark.asyncio
async def test_an_admin_can_meet_the_rule_with_a_passkey(
    client: Client, admin_name: str
) -> None:
    await client.login(admin_name)
    # The setup page, its script and the passkey endpoints are all open.
    assert (await client.get("/static/identity/passkeys.js")).status == 200
    # And the shared styling, or the setup page would be unstyled.
    for asset in ("tokens.css", "base.css", "fonts/InterVariable.woff2"):
        assert (await client.get(f"/static/core/{asset}")).status == 200
    token = await csrf_from(await client.get("/account/mfa"))
    options = await client.post(
        "/account/passkeys/options", {"csrf_token": token, "password": PASSWORD}
    )
    assert options.status == 200
    device = SoftAuthenticator(origin="http://localhost:8000")
    added = await client.post(
        "/account/passkeys",
        {
            "csrf_token": token,
            "name": "Laptop",
            "response": device.register(options.body.decode()),
        },
    )
    assert added.status == 200

    assert (await client.get("/")).status == 200
