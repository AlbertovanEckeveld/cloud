"""/admin/organizations (platform admins) and /organizations (everyone)."""

import uuid

import pytest
from psycopg import AsyncConnection

from admin_support import as_admin, denied_events, user_id
from asgi_support import Response
from cloud.core.config import Secret
from web_support import Client, csrf_from


def new_slug() -> str:
    return f"o{uuid.uuid4().hex[:12]}"


async def owner_of(url: Secret, slug: str) -> list[str]:
    async with await AsyncConnection.connect(url.reveal()) as conn:
        cursor = await conn.execute(
            "SELECT u.username FROM organization_memberships m"
            " JOIN organizations o ON o.id = m.organization_id"
            " JOIN users u ON u.id = m.user_id"
            " WHERE o.slug = %s AND m.role = 'owner'",
            [slug],
        )
        return [row[0] for row in await cursor.fetchall()]


async def create(
    client: Client, token: str, slug: str, owner: str, name: str = "Ons gezin"
) -> Response:
    return await client.post(
        "/admin/organizations",
        {"csrf_token": token, "slug": slug, "name": name, "owner_username": owner},
    )


# --- /admin/organizations -----------------------------------------------------


@pytest.mark.asyncio
async def test_anonymous_users_are_sent_to_login(client: Client) -> None:
    response = await client.get("/admin/organizations")

    assert response.status == 303
    assert response.headers["location"] == "/login"


@pytest.mark.asyncio
async def test_the_admin_creates_an_organization_for_an_owner(
    client: Client, admin_with_mfa: str, username: str, migrated_database: Secret
) -> None:
    token = await as_admin(client, admin_with_mfa)
    slug = new_slug()

    response = await client.post(
        "/admin/organizations",
        {
            "csrf_token": token,
            "slug": slug,
            "name": "Ons gezin",
            "owner_username": username,
        },
    )

    assert response.status == 303
    assert response.headers["location"] == "/admin/organizations"
    assert await owner_of(migrated_database, slug) == [username]
    page = await client.get("/admin/organizations")
    assert slug.encode() in page.body


@pytest.mark.asyncio
async def test_an_unknown_owner_is_refused(client: Client, admin_with_mfa: str) -> None:
    token = await as_admin(client, admin_with_mfa)

    response = await client.post(
        "/admin/organizations",
        {
            "csrf_token": token,
            "slug": new_slug(),
            "name": "Ons gezin",
            "owner_username": "nobody-here",
        },
    )

    assert response.status == 400
    assert b"Er is geen gebruiker met deze naam." in response.body


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("slug", "name"),
    [("Not A Slug", "Ons gezin"), ("ok-slug", ""), ("x" * 300, "Ons gezin")],
)
async def test_invalid_input_is_refused(
    client: Client, admin_with_mfa: str, username: str, slug: str, name: str
) -> None:
    token = await as_admin(client, admin_with_mfa)

    response = await client.post(
        "/admin/organizations",
        {"csrf_token": token, "slug": slug, "name": name, "owner_username": username},
    )

    assert response.status == 400


@pytest.mark.asyncio
async def test_a_taken_slug_is_refused(
    client: Client, admin_with_mfa: str, username: str
) -> None:
    token = await as_admin(client, admin_with_mfa)
    slug = new_slug()
    fields = {
        "csrf_token": token,
        "slug": slug,
        "name": "Ons gezin",
        "owner_username": username,
    }
    await client.post("/admin/organizations", fields)

    assert (await client.post("/admin/organizations", fields)).status == 409


@pytest.mark.asyncio
async def test_creating_needs_a_csrf_token(
    client: Client, admin_with_mfa: str, username: str
) -> None:
    await as_admin(client, admin_with_mfa)

    response = await client.post(
        "/admin/organizations",
        {"slug": new_slug(), "name": "X", "owner_username": username},
    )

    assert response.status == 403


@pytest.mark.asyncio
async def test_a_member_cannot_see_every_organization(
    client: Client, username: str, migrated_database: Secret
) -> None:
    await client.login(username)

    response = await client.get("/admin/organizations")

    assert response.status == 403
    member = await user_id(migrated_database, username)
    assert await denied_events(migrated_database, member) == [
        "identity.organizations_listed"
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "fields",
    [
        {"slug": "gezin", "name": "Gezin", "owner_username": "someone"},
        {},  # an invalid form must not be a way around the check either
    ],
)
async def test_a_member_cannot_create_an_organization(
    client: Client,
    username: str,
    migrated_database: Secret,
    fields: dict[str, str],
) -> None:
    await client.login(username)
    token = await csrf_from(await client.get("/account/mfa"))

    response = await client.post(
        "/admin/organizations", {"csrf_token": token, **fields}
    )

    assert response.status == 403
    member = await user_id(migrated_database, username)
    assert await denied_events(migrated_database, member) == [
        "identity.organization_created"
    ]


# --- /organizations: your own --------------------------------------------------


@pytest.mark.asyncio
async def test_a_user_sees_their_organizations_and_role(
    client: Client, admin_with_mfa: str, username: str
) -> None:
    token = await as_admin(client, admin_with_mfa)
    slug = new_slug()
    await create(client, token, slug, username)
    member = Client(client.app, client.state)
    await member.login(username)

    page = await member.get("/organizations")

    assert page.status == 200
    assert slug.encode() in page.body
    assert b"eigenaar" in page.body


@pytest.mark.asyncio
async def test_a_user_does_not_see_other_organizations(
    client: Client, admin_with_mfa: str, username: str
) -> None:
    token = await as_admin(client, admin_with_mfa)
    slug = new_slug()
    await create(client, token, slug, admin_with_mfa)
    member = Client(client.app, client.state)
    await member.login(username)

    page = await member.get("/organizations")

    assert slug.encode() not in page.body


@pytest.mark.asyncio
async def test_organizations_need_a_login(client: Client) -> None:
    response = await client.get("/organizations")

    assert response.status == 303
    assert response.headers["location"] == "/login"


@pytest.mark.asyncio
async def test_the_home_page_links_to_organizations(
    client: Client, username: str
) -> None:
    await client.login(username)

    assert b'href="/organizations"' in (await client.get("/")).body
