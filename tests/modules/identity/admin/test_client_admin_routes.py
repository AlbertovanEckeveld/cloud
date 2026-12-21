"""The /admin/clients pages: only platform admins, every change re-authenticated."""

import hashlib
import re
import uuid
from collections.abc import AsyncIterator

import pytest
import pytest_asyncio
from psycopg import AsyncConnection

from admin_support import as_admin, denied_events, user_id
from cloud.core.config import Secret
from cloud.modules.identity.accounts import credentials
from cloud.modules.identity.models import OAuthClient, Organization, Role
from cloud.modules.identity.oidc import repo as oidc_repo
from identity_support import seed_client, seed_organization
from web_support import PASSWORD, Client, csrf_from

GOOD = "https://app.example/callback"
LOOPBACK = "http://127.0.0.1:8765/callback"


@pytest_asyncio.fixture
async def name(migrated_database: Secret) -> AsyncIterator[str]:
    """A unique client name; whatever the app committed under it is removed."""
    value = f"t{uuid.uuid4().hex[:12]}"
    yield value
    async with await AsyncConnection.connect(migrated_database.reveal()) as conn:
        await conn.execute("DELETE FROM oauth_clients WHERE name = %s", [value])
        await conn.commit()


@pytest_asyncio.fixture
async def app(migrated_database: Secret, name: str) -> OAuthClient:
    async with await AsyncConnection.connect(migrated_database.reveal()) as conn:
        client = await seed_client(conn, name=name)
        await conn.commit()
    return client


@pytest_asyncio.fixture
async def family(migrated_database: Secret) -> AsyncIterator[Organization]:
    """A committed organization; its apps go first (the database insists)."""
    slug = f"o{uuid.uuid4().hex[:12]}"
    async with await AsyncConnection.connect(migrated_database.reveal()) as conn:
        organization = await seed_organization(conn, slug)
        await conn.commit()
    yield organization
    async with await AsyncConnection.connect(migrated_database.reveal()) as conn:
        await conn.execute(
            "DELETE FROM oauth_clients WHERE organization_id = %s", [organization.id]
        )
        await conn.execute("DELETE FROM organizations WHERE id = %s", [organization.id])
        await conn.commit()


async def by_name(url: Secret, name: str) -> list[OAuthClient]:
    async with await AsyncConnection.connect(url.reveal()) as conn:
        return [c for c in await oidc_repo.list_oauth_clients(conn) if c.name == name]


async def stored(url: Secret, client: OAuthClient) -> OAuthClient | None:
    async with await AsyncConnection.connect(url.reveal()) as conn:
        return await oidc_repo.get_oauth_client_by_id(conn, client.id)


def client_form(
    token: str,
    name: str,
    *,
    uris: str = f"{GOOD}\r\n{LOOPBACK}\r\n",
    scopes: tuple[str, ...] = ("openid", "profile"),
    first_party: bool = False,
    password: str = PASSWORD,
    access: str = "everyone",
    minimum_role: str = "member",
) -> list[tuple[str, str]]:
    fields = [
        ("csrf_token", token),
        ("name", name),
        ("redirect_uris", uris),
        *(("scope", scope) for scope in scopes),
        ("access", access),
        ("minimum_role", minimum_role),
        ("admin_password", password),
    ]
    return [*fields, ("first_party", "on")] if first_party else fields


async def as_member(client: Client, username: str) -> str:
    await client.login(username)
    return await csrf_from(await client.get("/account/mfa"))


# --- who may come in ----------------------------------------------------------


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("GET", "/admin/clients"),
        ("POST", "/admin/clients"),
        ("GET", f"/admin/clients/{uuid.uuid7()}"),
        ("POST", f"/admin/clients/{uuid.uuid7()}"),
        ("POST", f"/admin/clients/{uuid.uuid7()}/delete"),
    ],
)
@pytest.mark.asyncio
async def test_anonymous_users_are_sent_to_login(
    client: Client, method: str, path: str
) -> None:
    if method == "GET":
        response = await client.get(path)
    else:
        response = await client.post(path, {"csrf_token": await client.csrf()})

    assert response.status == 303
    assert response.headers["location"] == "/login"


@pytest.mark.asyncio
async def test_a_member_cannot_see_the_clients(
    client: Client, username: str, app: OAuthClient, migrated_database: Secret
) -> None:
    await client.login(username)

    assert (await client.get("/admin/clients")).status == 403
    assert (await client.get(f"/admin/clients/{app.id}")).status == 403

    member = await user_id(migrated_database, username)
    assert await denied_events(migrated_database, member) == [
        "identity.oauth_clients_listed",
        "identity.oauth_client_viewed",
    ]


@pytest.mark.asyncio
async def test_a_member_cannot_create_change_or_delete_a_client(
    client: Client,
    username: str,
    name: str,
    app: OAuthClient,
    migrated_database: Secret,
) -> None:
    token = await as_member(client, username)
    evil = client_form(token, name, uris="https://evil.example/cb")

    assert (await client.post("/admin/clients", evil)).status == 403
    assert (await client.post(f"/admin/clients/{app.id}", evil)).status == 403
    deleted = await client.post(
        f"/admin/clients/{app.id}/delete",
        {"csrf_token": token, "admin_password": PASSWORD},
    )

    assert deleted.status == 403
    assert await by_name(migrated_database, name) == [app]
    member = await user_id(migrated_database, username)
    assert await denied_events(migrated_database, member) == [
        "identity.oauth_client_created",
        "identity.oauth_client_updated",
        "identity.oauth_client_deleted",
    ]


@pytest.mark.asyncio
async def test_a_form_without_the_csrf_token_is_refused(
    client: Client, admin_with_mfa: str, name: str, migrated_database: Secret
) -> None:
    await as_admin(client, admin_with_mfa)

    response = await client.post("/admin/clients", client_form("forged", name))

    assert response.status == 403
    assert await by_name(migrated_database, name) == []


# --- list and view ----------------------------------------------------------------


@pytest.mark.asyncio
async def test_the_admin_sees_every_client(
    client: Client, admin_with_mfa: str, app: OAuthClient
) -> None:
    await client.login(admin_with_mfa)

    page = await client.get("/admin/clients")

    assert page.status == 200
    assert app.name.encode() in page.body
    assert f'href="/admin/clients/{app.id}"'.encode() in page.body
    assert page.headers["cache-control"] == "no-store"


@pytest.mark.asyncio
async def test_the_admin_sees_the_client_id_to_configure_the_app_with(
    client: Client, admin_with_mfa: str, app: OAuthClient
) -> None:
    await client.login(admin_with_mfa)

    page = await client.get(f"/admin/clients/{app.id}")

    assert page.status == 200
    assert app.client_id.encode() in page.body
    assert GOOD.encode() in page.body


@pytest.mark.asyncio
async def test_an_unknown_client_is_not_found(
    client: Client, admin_with_mfa: str
) -> None:
    await client.login(admin_with_mfa)

    assert (await client.get(f"/admin/clients/{uuid.uuid7()}")).status == 404


@pytest.mark.asyncio
async def test_the_home_page_links_admins_to_the_clients(
    client: Client, admin_with_mfa: str
) -> None:
    await client.login(admin_with_mfa)

    assert b'href="/admin/clients"' in (await client.get("/")).body


# --- create -----------------------------------------------------------------------


@pytest.mark.asyncio
async def test_the_admin_creates_a_client(
    client: Client, admin_with_mfa: str, name: str, migrated_database: Secret
) -> None:
    token = await as_admin(client, admin_with_mfa)

    response = await client.post(
        "/admin/clients", client_form(token, name, first_party=True)
    )

    [created] = await by_name(migrated_database, name)
    assert response.status == 303
    assert response.headers["location"] == f"/admin/clients/{created.id}"
    assert created.redirect_uris == (GOOD, LOOPBACK)  # blank lines dropped
    assert created.scopes == frozenset({"openid", "profile"})
    assert created.first_party


@pytest.mark.asyncio
async def test_a_wrong_password_creates_nothing(
    client: Client, admin_with_mfa: str, name: str, migrated_database: Secret
) -> None:
    token = await as_admin(client, admin_with_mfa)

    response = await client.post(
        "/admin/clients", client_form(token, name, password="wrong password!")
    )

    assert response.status == 400
    assert "Het wachtwoord klopt niet." in response.body.decode()
    assert await by_name(migrated_database, name) == []


@pytest.mark.parametrize(
    ("uris", "scopes"),
    [
        ("https://evil.example/cb#fragment", ("openid",)),
        ("http://localhost/cb", ("openid",)),
        ("", ("openid",)),
        (GOOD, ("profile",)),  # no openid
        (GOOD, ("openid", "admin")),  # not a scope we know
        (GOOD, ("openid", "openid")),
    ],
)
@pytest.mark.asyncio
async def test_a_bad_client_is_not_created(
    client: Client,
    admin_with_mfa: str,
    name: str,
    migrated_database: Secret,
    uris: str,
    scopes: tuple[str, ...],
) -> None:
    token = await as_admin(client, admin_with_mfa)

    response = await client.post(
        "/admin/clients", client_form(token, name, uris=uris, scopes=scopes)
    )

    assert response.status == 400
    assert "De app is niet opgeslagen" in response.body.decode()
    assert await by_name(migrated_database, name) == []


@pytest.mark.asyncio
async def test_a_far_too_long_field_is_refused_by_the_form_parser(
    client: Client, admin_with_mfa: str, name: str, migrated_database: Secret
) -> None:
    token = await as_admin(client, admin_with_mfa)
    uris = "https://app.example/" + "a" * 30_000

    response = await client.post("/admin/clients", client_form(token, name, uris=uris))

    assert response.status == 400
    assert await by_name(migrated_database, name) == []


@pytest.mark.asyncio
async def test_a_refused_form_keeps_what_was_typed(
    client: Client, admin_with_mfa: str, name: str
) -> None:
    # Ten redirect URIs should not have to be typed twice.
    token = await as_admin(client, admin_with_mfa)

    response = await client.post(
        "/admin/clients", client_form(token, name, password="wrong password!")
    )

    assert name.encode() in response.body
    assert LOOPBACK.encode() in response.body


# --- change -----------------------------------------------------------------------


@pytest.mark.asyncio
async def test_the_admin_changes_a_client(
    client: Client, admin_with_mfa: str, app: OAuthClient, migrated_database: Secret
) -> None:
    token = await as_admin(client, admin_with_mfa)

    response = await client.post(
        f"/admin/clients/{app.id}",
        client_form(token, app.name, uris=LOOPBACK, scopes=("openid", "email")),
    )

    assert response.status == 303
    assert response.headers["location"] == f"/admin/clients/{app.id}"
    changed = await stored(migrated_database, app)
    assert changed is not None
    assert changed.client_id == app.client_id
    assert changed.redirect_uris == (LOOPBACK,)
    assert changed.scopes == frozenset({"openid", "email"})


@pytest.mark.asyncio
async def test_a_wrong_password_changes_nothing(
    client: Client, admin_with_mfa: str, app: OAuthClient, migrated_database: Secret
) -> None:
    token = await as_admin(client, admin_with_mfa)

    response = await client.post(
        f"/admin/clients/{app.id}",
        client_form(token, app.name, uris=LOOPBACK, password="wrong password!"),
    )

    assert response.status == 400
    assert await stored(migrated_database, app) == app


@pytest.mark.asyncio
async def test_a_bad_change_is_refused(
    client: Client, admin_with_mfa: str, app: OAuthClient, migrated_database: Secret
) -> None:
    token = await as_admin(client, admin_with_mfa)

    response = await client.post(
        f"/admin/clients/{app.id}",
        client_form(token, app.name, uris="https://app.example\\@evil.example/"),
    )

    assert response.status == 400
    assert await stored(migrated_database, app) == app


@pytest.mark.asyncio
async def test_changing_an_unknown_client_is_not_found(
    client: Client, admin_with_mfa: str, name: str
) -> None:
    token = await as_admin(client, admin_with_mfa)

    response = await client.post(
        f"/admin/clients/{uuid.uuid7()}", client_form(token, name)
    )

    assert response.status == 404


# --- delete -----------------------------------------------------------------------


@pytest.mark.asyncio
async def test_the_admin_deletes_a_client(
    client: Client, admin_with_mfa: str, app: OAuthClient, migrated_database: Secret
) -> None:
    token = await as_admin(client, admin_with_mfa)

    response = await client.post(
        f"/admin/clients/{app.id}/delete",
        {"csrf_token": token, "admin_password": PASSWORD},
    )

    assert response.status == 303
    assert response.headers["location"] == "/admin/clients"
    assert await stored(migrated_database, app) is None


@pytest.mark.asyncio
async def test_deleting_with_a_wrong_password_is_refused_then_throttled(
    client: Client, admin_with_mfa: str, app: OAuthClient, migrated_database: Secret
) -> None:
    token = await as_admin(client, admin_with_mfa)
    wrong = {"csrf_token": token, "admin_password": "wrong password!"}
    path = f"/admin/clients/{app.id}/delete"

    for _ in range(credentials.FREE_FAILURES_PER_USERNAME):
        assert (await client.post(path, wrong)).status == 400

    response = await client.post(path, {**wrong, "admin_password": PASSWORD})
    assert response.status == 429
    assert int(response.headers["retry-after"]) > 0
    assert await stored(migrated_database, app) == app


@pytest.mark.asyncio
async def test_deleting_an_unknown_client_is_not_found(
    client: Client, admin_with_mfa: str
) -> None:
    token = await as_admin(client, admin_with_mfa)

    response = await client.post(
        f"/admin/clients/{uuid.uuid7()}/delete",
        {"csrf_token": token, "admin_password": PASSWORD},
    )

    assert response.status == 404


# --- forms that are not even well-formed ------------------------------------------


@pytest.mark.asyncio
async def test_a_form_without_redirect_uris_is_refused(
    client: Client, admin_with_mfa: str, name: str, app: OAuthClient
) -> None:
    token = await as_admin(client, admin_with_mfa)
    fields = {"csrf_token": token, "name": name, "admin_password": PASSWORD}

    created = await client.post("/admin/clients", fields)
    changed = await client.post(f"/admin/clients/{app.id}", fields)
    deleted = await client.post(
        f"/admin/clients/{app.id}/delete", {"csrf_token": token}
    )

    assert (created.status, changed.status, deleted.status) == (400, 400, 400)
    assert "De app is niet opgeslagen" in changed.body.decode()


@pytest.mark.asyncio
async def test_a_member_sending_a_broken_form_is_still_refused_and_audited(
    client: Client,
    username: str,
    app: OAuthClient,
    migrated_database: Secret,
) -> None:
    # The error page itself is admin-only: it must not become a way in.
    token = await as_member(client, username)

    created = await client.post("/admin/clients", {"csrf_token": token})
    changed = await client.post(f"/admin/clients/{app.id}", {"csrf_token": token})

    assert (created.status, changed.status) == (403, 403)
    member = await user_id(migrated_database, username)
    assert await denied_events(migrated_database, member) == [
        "identity.oauth_client_created",
        "identity.oauth_client_updated",
    ]


@pytest.mark.asyncio
async def test_guessing_the_password_while_creating_is_throttled(
    client: Client, admin_with_mfa: str, name: str, migrated_database: Secret
) -> None:
    token = await as_admin(client, admin_with_mfa)
    wrong = client_form(token, name, password="wrong password!")

    for _ in range(credentials.FREE_FAILURES_PER_USERNAME):
        assert (await client.post("/admin/clients", wrong)).status == 400

    response = await client.post("/admin/clients", client_form(token, name))
    assert response.status == 429
    assert "retry-after" in response.headers
    assert await by_name(migrated_database, name) == []


# --- who may log in ---------------------------------------------------------------


@pytest.mark.parametrize(
    ("access", "minimum_role"),
    [("", "member"), ("-", "member"), ("not-a-uuid", "member"), ("ORG", "boss")],
)
@pytest.mark.asyncio
async def test_who_may_log_in_must_be_chosen(
    client: Client,
    admin_with_mfa: str,
    name: str,
    family: Organization,
    migrated_database: Secret,
    access: str,
    minimum_role: str,
) -> None:
    # No default: leaving it out must not quietly mean "everyone".
    token = await as_admin(client, admin_with_mfa)
    typed = str(family.id) if access == "ORG" else access
    form = client_form(token, name, access=typed, minimum_role=minimum_role)
    if access == "-":
        form = [(k, v) for k, v in form if k != "access"]

    response = await client.post("/admin/clients", form)

    assert response.status == 400
    assert "Kies wie mag inloggen" in response.body.decode()
    assert await by_name(migrated_database, name) == []


@pytest.mark.asyncio
async def test_the_admin_creates_an_app_for_one_organization(
    client: Client,
    admin_with_mfa: str,
    name: str,
    family: Organization,
    migrated_database: Secret,
) -> None:
    token = await as_admin(client, admin_with_mfa)

    response = await client.post(
        "/admin/clients",
        client_form(token, name, access=str(family.id), minimum_role="admin"),
    )

    assert response.status == 303
    [created] = await by_name(migrated_database, name)
    assert (created.organization_id, created.minimum_role) == (family.id, Role.ADMIN)
    page = (await client.get(f"/admin/clients/{created.id}")).body.decode()
    assert f"leden van {family.name}, vanaf de rol beheerder" in page


@pytest.mark.asyncio
async def test_the_list_is_grouped_by_organization(
    client: Client,
    admin_with_mfa: str,
    name: str,
    family: Organization,
    migrated_database: Secret,
) -> None:
    async with await AsyncConnection.connect(migrated_database.reveal()) as conn:
        await seed_client(conn, name=name, organization=family)
        await conn.commit()
    await client.login(admin_with_mfa)

    page = (await client.get("/admin/clients")).body.decode()

    # Headings may carry a class (styling); the text is what counts.
    heading = re.search(rf"<h2[^>]*>{family.name}</h2>", page)
    new_app = re.search(r"<h2[^>]*>Nieuwe app</h2>", page)
    assert heading is not None and new_app is not None
    assert heading.end() < page.index(name, heading.end()) < new_app.start()


@pytest.mark.asyncio
async def test_the_admin_opens_an_organization_app_to_everyone(
    client: Client,
    admin_with_mfa: str,
    name: str,
    family: Organization,
    migrated_database: Secret,
) -> None:
    async with await AsyncConnection.connect(migrated_database.reveal()) as conn:
        app = await seed_client(conn, name=name, organization=family)
        await conn.commit()
    token = await as_admin(client, admin_with_mfa)

    response = await client.post(f"/admin/clients/{app.id}", client_form(token, name))

    assert response.status == 303
    changed = await stored(migrated_database, app)
    assert changed is not None
    assert (changed.organization_id, changed.minimum_role) == (None, None)


@pytest.mark.asyncio
async def test_a_page_with_a_bound_app_shows_the_choice_made(
    client: Client,
    admin_with_mfa: str,
    name: str,
    family: Organization,
    migrated_database: Secret,
) -> None:
    async with await AsyncConnection.connect(migrated_database.reveal()) as conn:
        app = await seed_client(
            conn, name=name, organization=family, minimum_role=Role.OWNER
        )
        await conn.commit()
    await client.login(admin_with_mfa)

    page = (await client.get(f"/admin/clients/{app.id}")).body.decode()

    assert f'<option value="{family.id}" selected>' in page
    assert '<option value="owner" selected>' in page


# --- confidential clients ------------------------------------------------------------


def secret_on(page: str) -> str:
    found = re.search(r"<p><code>([A-Za-z0-9_-]{43})</code></p>", page)
    assert found is not None
    return found.group(1)


async def secret_hash_of(url: Secret, client_id: uuid.UUID) -> str | None:
    async with await AsyncConnection.connect(url.reveal()) as conn:
        return await oidc_repo.get_oauth_client_secret_hash(conn, client_id)


@pytest.mark.asyncio
async def test_the_secret_is_shown_once_right_after_creating(
    client: Client, admin_with_mfa: str, name: str, migrated_database: Secret
) -> None:
    token = await as_admin(client, admin_with_mfa)

    response = await client.post(
        "/admin/clients",
        [*client_form(token, name), ("client_type", "confidential")],
    )

    assert response.status == 200
    assert response.headers["cache-control"] == "no-store"
    secret = secret_on(response.body.decode())
    [created] = await by_name(migrated_database, name)
    digest = hashlib.sha256(secret.encode()).hexdigest()
    assert await secret_hash_of(migrated_database, created.id) == digest
    again = await client.get(f"/admin/clients/{created.id}")
    assert secret.encode() not in again.body


@pytest.mark.asyncio
async def test_a_public_client_is_created_without_a_secret(
    client: Client, admin_with_mfa: str, name: str, migrated_database: Secret
) -> None:
    token = await as_admin(client, admin_with_mfa)

    response = await client.post(
        "/admin/clients", [*client_form(token, name), ("client_type", "public")]
    )

    assert response.status == 303
    [created] = await by_name(migrated_database, name)
    assert await secret_hash_of(migrated_database, created.id) is None


@pytest_asyncio.fixture
async def server_app(migrated_database: Secret, name: str) -> OAuthClient:
    async with await AsyncConnection.connect(migrated_database.reveal()) as conn:
        client = await seed_client(conn, name=name, secret="s" * 43)
        await conn.commit()
    return client


@pytest.mark.asyncio
async def test_the_admin_rotates_the_secret(
    client: Client,
    admin_with_mfa: str,
    server_app: OAuthClient,
    migrated_database: Secret,
) -> None:
    token = await as_admin(client, admin_with_mfa)
    before = await secret_hash_of(migrated_database, server_app.id)

    response = await client.post(
        f"/admin/clients/{server_app.id}/secret",
        {"csrf_token": token, "admin_password": PASSWORD},
    )

    assert response.status == 200
    secret = secret_on(response.body.decode())
    after = await secret_hash_of(migrated_database, server_app.id)
    assert after != before
    assert after == hashlib.sha256(secret.encode()).hexdigest()


@pytest.mark.asyncio
async def test_rotating_with_a_wrong_password_keeps_the_secret(
    client: Client,
    admin_with_mfa: str,
    server_app: OAuthClient,
    migrated_database: Secret,
) -> None:
    token = await as_admin(client, admin_with_mfa)
    before = await secret_hash_of(migrated_database, server_app.id)

    response = await client.post(
        f"/admin/clients/{server_app.id}/secret",
        {"csrf_token": token, "admin_password": "wrong password!"},
    )

    assert response.status == 400
    assert await secret_hash_of(migrated_database, server_app.id) == before


@pytest.mark.asyncio
async def test_a_member_cannot_rotate_a_secret(
    client: Client,
    username: str,
    server_app: OAuthClient,
    migrated_database: Secret,
) -> None:
    token = await as_member(client, username)
    before = await secret_hash_of(migrated_database, server_app.id)

    response = await client.post(
        f"/admin/clients/{server_app.id}/secret",
        {"csrf_token": token, "admin_password": PASSWORD},
    )

    assert response.status == 403
    assert await secret_hash_of(migrated_database, server_app.id) == before
    member = await user_id(migrated_database, username)
    assert await denied_events(migrated_database, member) == [
        "identity.oauth_client_secret_rotated"
    ]


@pytest.mark.asyncio
async def test_a_public_client_has_no_secret_to_rotate(
    client: Client, admin_with_mfa: str, app: OAuthClient
) -> None:
    token = await as_admin(client, admin_with_mfa)
    page = await client.get(f"/admin/clients/{app.id}")
    assert b"/secret" not in page.body

    response = await client.post(
        f"/admin/clients/{app.id}/secret",
        {"csrf_token": token, "admin_password": PASSWORD},
    )

    assert response.status == 400
