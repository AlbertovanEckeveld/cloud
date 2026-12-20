"""The /admin/users pages: only platform admins, every action audited."""

import secrets
import uuid
from collections.abc import AsyncIterator

import pytest
import pytest_asyncio
from psycopg import AsyncConnection

from cloud.core.config import Secret
from cloud.modules.identity import passwords, repo
from identity_support import seed_user
from web_support import PASSWORD, Client, csrf_from

NEW_PASSWORD = "a brand new passphrase"


@pytest_asyncio.fixture
async def admin_name(migrated_database: Secret) -> AsyncIterator[str]:
    """A committed platform admin with a passkey (so not held at MFA setup),
    removed afterwards: the create-admin tests need a database without one."""
    name = f"a{uuid.uuid4().hex[:12]}"
    url = migrated_database.reveal()
    async with await AsyncConnection.connect(url) as conn:
        user = await seed_user(conn, name, platform_admin=True)
        await repo.set_password_hash(
            conn, user.id, await passwords.hash_password(PASSWORD)
        )
        await repo.insert_passkey(
            conn, user.id, "Laptop", secrets.token_bytes(16), b"key", 0
        )
        await conn.commit()
    try:
        yield name
    finally:
        async with await AsyncConnection.connect(url) as conn:
            await conn.execute("DELETE FROM users WHERE id = %s", [user.id])
            await conn.commit()


async def user_id(url: Secret, name: str) -> uuid.UUID:
    async with await AsyncConnection.connect(url.reveal()) as conn:
        user = await repo.get_user_by_username(conn, name)
    assert user is not None
    return user.id


async def status_of(url: Secret, name: str) -> str:
    async with await AsyncConnection.connect(url.reveal()) as conn:
        user = await repo.get_user_by_username(conn, name)
    assert user is not None
    return user.status.value


async def denied_events(url: Secret, actor: uuid.UUID) -> list[str]:
    async with await AsyncConnection.connect(url.reveal()) as conn:
        cursor = await conn.execute(
            "SELECT details->>'attempted' FROM audit_events"
            " WHERE actor_id = %s AND outcome = 'denied' ORDER BY id",
            [actor],
        )
        return [row[0] for row in await cursor.fetchall()]


async def as_admin(client: Client, admin_name: str) -> str:
    """Log in as the admin; the CSRF token of the users page."""
    await client.login(admin_name)
    page = await client.get("/admin/users")
    assert page.status == 200
    return await csrf_from(page)


# --- who may come in ----------------------------------------------------------


@pytest.mark.asyncio
async def test_anonymous_users_are_sent_to_login(client: Client) -> None:
    response = await client.get("/admin/users")

    assert response.status == 303
    assert response.headers["location"] == "/login"


@pytest.mark.asyncio
async def test_a_member_is_refused_and_it_is_audited(
    client: Client, username: str, migrated_database: Secret
) -> None:
    await client.login(username)

    response = await client.get("/admin/users")

    assert response.status == 403
    member = await user_id(migrated_database, username)
    assert await denied_events(migrated_database, member) == ["identity.users_listed"]


@pytest.mark.asyncio
async def test_a_member_cannot_disable_anyone(
    client: Client, username: str, admin_name: str, migrated_database: Secret
) -> None:
    await client.login(username)
    token = await csrf_from(await client.get("/account/mfa"))
    target = await user_id(migrated_database, admin_name)

    response = await client.post(
        f"/admin/users/{target}/status",
        {"csrf_token": token, "status": "disabled", "admin_password": PASSWORD},
    )

    assert response.status == 403
    assert await status_of(migrated_database, admin_name) == "active"
    member = await user_id(migrated_database, username)
    assert await denied_events(migrated_database, member) == ["identity.user_disabled"]


@pytest.mark.asyncio
async def test_the_admin_sees_every_user(
    client: Client, admin_name: str, username: str
) -> None:
    await client.login(admin_name)

    page = await client.get("/admin/users")

    assert page.status == 200
    assert username.encode() in page.body
    assert page.headers["cache-control"] == "no-store"


@pytest.mark.asyncio
async def test_the_home_page_links_admins_to_the_users_page(
    client: Client, admin_name: str
) -> None:
    await client.login(admin_name)

    assert b'href="/admin/users"' in (await client.get("/")).body


@pytest.mark.asyncio
async def test_the_home_page_has_no_admin_link_for_members(
    client: Client, username: str
) -> None:
    await client.login(username)

    assert b"/admin/users" not in (await client.get("/")).body


# --- creating a user ----------------------------------------------------------


@pytest.mark.asyncio
async def test_the_admin_creates_a_user_who_can_log_in(
    client: Client, admin_name: str, migrated_database: Secret
) -> None:
    token = await as_admin(client, admin_name)
    name = f"n{uuid.uuid4().hex[:12]}"

    response = await client.post(
        "/admin/users",
        {
            "csrf_token": token,
            "username": name,
            "display_name": "Nieuw Lid",
            "password": NEW_PASSWORD,
        },
    )

    assert response.status == 303
    new_id = await user_id(migrated_database, name)
    assert response.headers["location"] == f"/admin/users/{new_id}"
    other = Client(client.app, client.state)
    assert (await other.login(name, NEW_PASSWORD)).headers["location"] == "/"


@pytest.mark.asyncio
async def test_a_user_with_a_weak_password_is_not_created(
    client: Client, admin_name: str
) -> None:
    token = await as_admin(client, admin_name)
    name = f"n{uuid.uuid4().hex[:12]}"

    response = await client.post(
        "/admin/users",
        {
            "csrf_token": token,
            "username": name,
            "display_name": "Nieuw Lid",
            "password": "short",
        },
    )

    assert response.status == 400
    assert name.encode() not in (await client.get("/admin/users")).body


@pytest.mark.asyncio
async def test_an_existing_username_is_refused(
    client: Client, admin_name: str, username: str
) -> None:
    token = await as_admin(client, admin_name)

    response = await client.post(
        "/admin/users",
        {
            "csrf_token": token,
            "username": username,
            "display_name": "Dubbel",
            "password": NEW_PASSWORD,
        },
    )

    assert response.status == 409


@pytest.mark.asyncio
async def test_creating_needs_a_csrf_token(client: Client, admin_name: str) -> None:
    await as_admin(client, admin_name)

    response = await client.post(
        "/admin/users",
        {"username": "nocsrf", "display_name": "X", "password": NEW_PASSWORD},
    )

    assert response.status == 403


# --- one user's page ----------------------------------------------------------


@pytest.mark.asyncio
async def test_the_admin_opens_a_users_page(
    client: Client, admin_name: str, username: str, migrated_database: Secret
) -> None:
    await as_admin(client, admin_name)
    target = await user_id(migrated_database, username)

    page = await client.get(f"/admin/users/{target}")

    assert page.status == 200
    assert username.encode() in page.body


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "path", ["/admin/users/not-a-uuid", f"/admin/users/{uuid.uuid7()}"]
)
async def test_an_unknown_user_is_not_found(
    client: Client, admin_name: str, path: str
) -> None:
    await as_admin(client, admin_name)

    assert (await client.get(path)).status == 404


# --- disabling and enabling ---------------------------------------------------


@pytest.mark.asyncio
async def test_disabling_logs_the_user_out(
    client: Client, admin_name: str, username: str, migrated_database: Secret
) -> None:
    victim = Client(client.app, client.state)
    await victim.login(username)
    token = await as_admin(client, admin_name)
    target = await user_id(migrated_database, username)

    response = await client.post(
        f"/admin/users/{target}/status",
        {"csrf_token": token, "status": "disabled", "admin_password": PASSWORD},
    )

    assert response.status == 303
    assert response.headers["location"] == f"/admin/users/{target}"
    assert await status_of(migrated_database, username) == "disabled"
    assert (await victim.get("/")).status == 303  # back to the login page


@pytest.mark.asyncio
async def test_enabling_again(
    client: Client, admin_name: str, username: str, migrated_database: Secret
) -> None:
    token = await as_admin(client, admin_name)
    target = await user_id(migrated_database, username)
    for status in ("disabled", "active"):
        await client.post(
            f"/admin/users/{target}/status",
            {"csrf_token": token, "status": status, "admin_password": PASSWORD},
        )

    assert await status_of(migrated_database, username) == "active"


@pytest.mark.asyncio
async def test_disabling_with_a_wrong_password_is_refused(
    client: Client, admin_name: str, username: str, migrated_database: Secret
) -> None:
    token = await as_admin(client, admin_name)
    target = await user_id(migrated_database, username)

    response = await client.post(
        f"/admin/users/{target}/status",
        {"csrf_token": token, "status": "disabled", "admin_password": "wrong one!"},
    )

    assert response.status == 400
    assert b"Het wachtwoord klopt niet." in response.body
    assert await status_of(migrated_database, username) == "active"


@pytest.mark.asyncio
async def test_guessing_the_admin_password_gets_429(
    client: Client, admin_name: str, username: str, migrated_database: Secret
) -> None:
    token = await as_admin(client, admin_name)
    target = await user_id(migrated_database, username)
    fields = {"csrf_token": token, "status": "disabled", "admin_password": "wrong!"}
    for _ in range(5):
        await client.post(f"/admin/users/{target}/status", fields)

    response = await client.post(f"/admin/users/{target}/status", fields)

    assert response.status == 429
    assert "retry-after" in response.headers


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["deleted", "", "x" * 50])
async def test_an_unknown_status_is_refused(
    client: Client,
    admin_name: str,
    username: str,
    migrated_database: Secret,
    status: str,
) -> None:
    token = await as_admin(client, admin_name)
    target = await user_id(migrated_database, username)

    response = await client.post(
        f"/admin/users/{target}/status",
        {"csrf_token": token, "status": status, "admin_password": PASSWORD},
    )

    assert response.status == 400
    assert await status_of(migrated_database, username) == "active"


@pytest.mark.asyncio
async def test_the_admin_cannot_disable_themselves(
    client: Client, admin_name: str, migrated_database: Secret
) -> None:
    token = await as_admin(client, admin_name)
    me = await user_id(migrated_database, admin_name)

    response = await client.post(
        f"/admin/users/{me}/status",
        {"csrf_token": token, "status": "disabled", "admin_password": PASSWORD},
    )

    assert response.status == 403
    assert await status_of(migrated_database, admin_name) == "active"
    assert await denied_events(migrated_database, me) == ["identity.user_disabled"]


@pytest.mark.asyncio
async def test_disabling_needs_a_csrf_token(
    client: Client, admin_name: str, username: str, migrated_database: Secret
) -> None:
    await as_admin(client, admin_name)
    target = await user_id(migrated_database, username)

    response = await client.post(
        f"/admin/users/{target}/status",
        {"status": "disabled", "admin_password": PASSWORD},
    )

    assert response.status == 403
    assert await status_of(migrated_database, username) == "active"


# --- password and MFA ---------------------------------------------------------


@pytest.mark.asyncio
async def test_the_admin_sets_a_new_password(
    client: Client, admin_name: str, username: str, migrated_database: Secret
) -> None:
    token = await as_admin(client, admin_name)
    target = await user_id(migrated_database, username)

    response = await client.post(
        f"/admin/users/{target}/password",
        {"csrf_token": token, "password": NEW_PASSWORD, "admin_password": PASSWORD},
    )

    assert response.status == 303
    other = Client(client.app, client.state)
    assert (await other.login(username, NEW_PASSWORD)).headers["location"] == "/"


@pytest.mark.asyncio
async def test_a_weak_new_password_is_refused(
    client: Client, admin_name: str, username: str, migrated_database: Secret
) -> None:
    token = await as_admin(client, admin_name)
    target = await user_id(migrated_database, username)

    response = await client.post(
        f"/admin/users/{target}/password",
        {"csrf_token": token, "password": "short", "admin_password": PASSWORD},
    )

    assert response.status == 400


@pytest.mark.asyncio
async def test_setting_a_password_with_a_wrong_admin_password_is_refused(
    client: Client, admin_name: str, username: str, migrated_database: Secret
) -> None:
    token = await as_admin(client, admin_name)
    target = await user_id(migrated_database, username)

    response = await client.post(
        f"/admin/users/{target}/password",
        {"csrf_token": token, "password": NEW_PASSWORD, "admin_password": "wrong!"},
    )

    assert response.status == 400
    other = Client(client.app, client.state)
    assert (await other.login(username)).headers["location"] == "/"


@pytest.mark.asyncio
async def test_the_admin_resets_mfa(
    client: Client, admin_name: str, username: str, migrated_database: Secret
) -> None:
    token = await as_admin(client, admin_name)
    target = await user_id(migrated_database, username)

    response = await client.post(
        f"/admin/users/{target}/mfa-reset",
        {"csrf_token": token, "admin_password": PASSWORD},
    )

    assert response.status == 303
    assert response.headers["location"] == f"/admin/users/{target}"


@pytest.mark.asyncio
async def test_the_admin_cannot_reset_their_own_mfa(
    client: Client, admin_name: str, migrated_database: Secret
) -> None:
    token = await as_admin(client, admin_name)
    me = await user_id(migrated_database, admin_name)

    response = await client.post(
        f"/admin/users/{me}/mfa-reset",
        {"csrf_token": token, "admin_password": PASSWORD},
    )

    assert response.status == 403
    assert await denied_events(migrated_database, me) == ["identity.mfa_reset"]


# --- abuse and odd input ------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["status", "password", "mfa-reset"])
async def test_anonymous_posts_are_sent_to_login(client: Client, action: str) -> None:
    token = await client.csrf()

    response = await client.post(
        f"/admin/users/{uuid.uuid7()}/{action}", {"csrf_token": token}
    )

    assert response.status == 303
    assert response.headers["location"] == "/login"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "fields",
    [
        {"username": "newbie", "display_name": "N", "password": NEW_PASSWORD},
        {},  # an invalid form must not be a way around the check either
    ],
)
async def test_a_member_cannot_create_users(
    client: Client,
    username: str,
    migrated_database: Secret,
    fields: dict[str, str],
) -> None:
    await client.login(username)
    token = await csrf_from(await client.get("/account/mfa"))

    response = await client.post("/admin/users", {"csrf_token": token, **fields})

    assert response.status == 403
    member = await user_id(migrated_database, username)
    assert await denied_events(migrated_database, member) == ["identity.user_created"]


@pytest.mark.asyncio
async def test_a_member_cannot_open_a_users_page(
    client: Client, username: str, admin_name: str, migrated_database: Secret
) -> None:
    await client.login(username)
    target = await user_id(migrated_database, admin_name)

    assert (await client.get(f"/admin/users/{target}")).status == 403


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["status", "password", "mfa-reset"])
async def test_an_action_without_the_admin_password_is_refused(
    client: Client,
    admin_name: str,
    username: str,
    migrated_database: Secret,
    action: str,
) -> None:
    token = await as_admin(client, admin_name)
    target = await user_id(migrated_database, username)

    response = await client.post(
        f"/admin/users/{target}/{action}",
        {"csrf_token": token, "status": "disabled", "password": NEW_PASSWORD},
    )

    assert response.status == 400
    assert await status_of(migrated_database, username) == "active"


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["status", "password", "mfa-reset"])
async def test_an_action_on_an_unknown_user_is_not_found(
    client: Client, admin_name: str, action: str
) -> None:
    token = await as_admin(client, admin_name)

    response = await client.post(
        f"/admin/users/{uuid.uuid7()}/{action}",
        {
            "csrf_token": token,
            "status": "disabled",
            "password": NEW_PASSWORD,
            "admin_password": PASSWORD,
        },
    )

    assert response.status == 404


@pytest.mark.asyncio
async def test_an_overlong_username_is_refused(client: Client, admin_name: str) -> None:
    token = await as_admin(client, admin_name)

    response = await client.post(
        "/admin/users",
        {
            "csrf_token": token,
            "username": "x" * 101,
            "display_name": "N",
            "password": NEW_PASSWORD,
        },
    )

    assert response.status == 400
