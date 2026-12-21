"""/account/apps over HTTP: one's own apps only, a CSRF token to withdraw."""

import uuid
from collections.abc import AsyncIterator
from datetime import timedelta

import pytest
import pytest_asyncio
from psycopg import AsyncConnection

from admin_support import user_id
from cloud.core.config import Secret
from cloud.modules.identity.accounts import repo as accounts_repo
from cloud.modules.identity.models import OAuthClient
from cloud.modules.identity.oidc import repo as oidc_repo
from cloud.modules.identity.oidc import service as oidc_service
from identity_support import seed_client
from oidc_support import Tokens, digest, offline_tokens
from web_support import Client, csrf_from

ALL_SCOPES = frozenset({"openid", "profile", "email", "offline_access"})


@pytest_asyncio.fixture
async def app(migrated_database: Secret) -> AsyncIterator[OAuthClient]:
    name = f"t{uuid.uuid4().hex[:12]}"
    async with await AsyncConnection.connect(migrated_database.reveal()) as conn:
        client = await seed_client(conn, name=name, scopes=ALL_SCOPES)
        await conn.commit()
    yield client
    async with await AsyncConnection.connect(migrated_database.reveal()) as conn:
        await conn.execute("DELETE FROM oauth_clients WHERE id = %s", [client.id])
        await conn.commit()


async def grant(url: Secret, username: str, client: OAuthClient) -> Tokens:
    async with await AsyncConnection.connect(url.reveal()) as conn:
        user = await accounts_repo.get_user_by_username(conn, username)
        assert user is not None
        tokens = await offline_tokens(conn, user, client)
        await conn.commit()
    return tokens


async def refresh_live(url: Secret, tokens: Tokens) -> bool:
    async with await AsyncConnection.connect(url.reveal()) as conn:
        found = await oidc_repo.find_refresh_token(conn, digest(tokens.refresh))
    return found is not None and found.live


@pytest.mark.asyncio
async def test_anonymous_users_are_sent_to_login(client: Client) -> None:
    for response in (
        await client.get("/account/apps"),
        await client.post(
            f"/account/apps/{uuid.uuid7()}/withdraw",
            {"csrf_token": await client.csrf()},
        ),
    ):
        assert response.status == 303
        assert response.headers["location"] == "/login"


@pytest.mark.asyncio
async def test_the_user_sees_the_apps_with_access(
    client: Client, username: str, app: OAuthClient, migrated_database: Secret
) -> None:
    await grant(migrated_database, username, app)
    await client.login(username)

    page = await client.get("/account/apps")

    assert page.status == 200
    assert app.name.encode() in page.body
    assert b"Toegang houden als je niet bent ingelogd" in page.body
    assert page.headers["cache-control"] == "no-store"


@pytest.mark.asyncio
async def test_another_users_apps_are_not_shown(
    client: Client,
    username: str,
    admin_with_mfa: str,
    app: OAuthClient,
    migrated_database: Secret,
) -> None:
    await grant(migrated_database, admin_with_mfa, app)
    await client.login(username)

    assert app.name.encode() not in (await client.get("/account/apps")).body


@pytest.mark.asyncio
async def test_the_user_withdraws_an_apps_access(
    client: Client, username: str, app: OAuthClient, migrated_database: Secret
) -> None:
    tokens = await grant(migrated_database, username, app)
    await client.login(username)
    token = await csrf_from(await client.get("/account/apps"))

    response = await client.post(
        f"/account/apps/{app.id}/withdraw", {"csrf_token": token}
    )

    assert response.status == 303
    assert response.headers["location"] == "/account/apps"
    assert not await refresh_live(migrated_database, tokens)


@pytest.mark.asyncio
async def test_withdrawing_needs_the_csrf_token(
    client: Client, username: str, app: OAuthClient, migrated_database: Secret
) -> None:
    tokens = await grant(migrated_database, username, app)
    await client.login(username)

    response = await client.post(
        f"/account/apps/{app.id}/withdraw", {"csrf_token": "forged"}
    )

    assert response.status == 403
    assert await refresh_live(migrated_database, tokens)


@pytest.mark.asyncio
async def test_withdrawing_cannot_reach_another_users_access(
    client: Client,
    username: str,
    admin_with_mfa: str,
    app: OAuthClient,
    migrated_database: Secret,
) -> None:
    theirs = await grant(migrated_database, admin_with_mfa, app)
    await client.login(username)
    token = await csrf_from(await client.get("/account/mfa"))  # no apps, no form

    response = await client.post(
        f"/account/apps/{app.id}/withdraw", {"csrf_token": token}
    )

    assert response.status == 303  # the same answer: nothing is told
    assert await refresh_live(migrated_database, theirs)
    member = await user_id(migrated_database, username)
    async with await AsyncConnection.connect(migrated_database.reveal()) as conn:
        assert await oidc_service.list_app_access(conn, member) == []


@pytest.mark.asyncio
async def test_the_home_page_links_to_the_apps(client: Client, username: str) -> None:
    await client.login(username)

    assert b'href="/account/apps"' in (await client.get("/")).body


@pytest.mark.asyncio
async def test_a_remembered_consent_is_shown_and_withdrawn(
    client: Client, username: str, app: OAuthClient, migrated_database: Secret
) -> None:
    async with await AsyncConnection.connect(migrated_database.reveal()) as conn:
        user = await accounts_repo.get_user_by_username(conn, username)
        assert user is not None
        await oidc_repo.save_consent(
            conn, user.id, app.id, "openid profile", timedelta(days=365)
        )
        await conn.commit()
    await client.login(username)

    page = await client.get("/account/apps")
    assert app.name.encode() in page.body
    assert b"Toestemming onthouden tot" in page.body
    assert b"laatst gebruikt" not in page.body  # no tokens: never used yet

    token = await csrf_from(page)
    await client.post(f"/account/apps/{app.id}/withdraw", {"csrf_token": token})

    async with await AsyncConnection.connect(migrated_database.reveal()) as conn:
        assert await oidc_repo.get_consent_scope(conn, user.id, app.id) is None
