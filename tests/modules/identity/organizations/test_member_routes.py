"""/organizations/{slug}: the member list, and managing it."""

import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass

import pytest
import pytest_asyncio
from psycopg import AsyncConnection

from admin_support import denied_events
from asgi_support import Response
from cloud.core.config import Secret
from cloud.modules.identity.accounts import passwords
from cloud.modules.identity.accounts import repo as accounts_repo
from cloud.modules.identity.models import Group, Organization, Role
from cloud.modules.identity.organizations import repo as organizations_repo
from identity_support import seed_user
from web_support import PASSWORD, Client, csrf_from


@dataclass
class Family:
    slug: str
    org_id: uuid.UUID
    owner: str
    admin: str
    member: str
    outsider: str
    ids: dict[str, uuid.UUID]


@pytest_asyncio.fixture
async def family(migrated_database: Secret) -> AsyncIterator[Family]:
    """A committed organization with one user per role, plus an outsider."""
    tag = uuid.uuid4().hex[:8]
    names = {k: f"{k[0]}{tag}{k}" for k in ("owner", "admin", "member", "outsider")}
    org = Organization(id=uuid.uuid7(), slug=f"f{tag}", name="Familie")
    ids: dict[str, uuid.UUID] = {}
    url = migrated_database.reveal()
    async with await AsyncConnection.connect(url) as conn:
        hashed = await passwords.hash_password(PASSWORD)
        for name in names.values():
            user = await seed_user(conn, name)
            await accounts_repo.set_password_hash(conn, user.id, hashed)
            ids[name] = user.id
        await organizations_repo.insert_organization(conn, org)
        for role in (Role.OWNER, Role.ADMIN, Role.MEMBER):
            await organizations_repo.insert_membership(
                conn, org.id, ids[names[role.value]], role
            )
        await conn.commit()
    try:
        yield Family(
            slug=org.slug,
            org_id=org.id,
            owner=names["owner"],
            admin=names["admin"],
            member=names["member"],
            outsider=names["outsider"],
            ids=ids,
        )
    finally:
        async with await AsyncConnection.connect(url) as conn:
            await conn.execute("DELETE FROM organizations WHERE id = %s", [org.id])
            await conn.execute(
                "DELETE FROM users WHERE id = ANY(%s)", [list(ids.values())]
            )
            await conn.commit()


async def page_as(client: Client, name: str, slug: str) -> Response:
    await client.login(name)
    return await client.get(f"/organizations/{slug}")


async def role_of(url: Secret, org_id: uuid.UUID, user_id: uuid.UUID) -> str | None:
    async with await AsyncConnection.connect(url.reveal()) as conn:
        role = await organizations_repo.get_role(conn, org_id, user_id)
    return None if role is None else role.value


# --- seeing the list ---------------------------------------------------------------


@pytest.mark.asyncio
async def test_anonymous_users_are_sent_to_login(
    client: Client, family: Family
) -> None:
    response = await client.get(f"/organizations/{family.slug}")

    assert response.status == 303
    assert response.headers["location"] == "/login"


@pytest.mark.asyncio
async def test_a_member_sees_everyone_but_cannot_manage(
    client: Client, family: Family
) -> None:
    page = await page_as(client, family.member, family.slug)

    assert page.status == 200
    for name in (family.owner, family.admin, family.member):
        assert name.encode() in page.body
    # Only the form to leave, for their own row; no role changes.
    assert page.body.count(b"/remove") == 1
    assert b"/role" not in page.body
    assert b'name="username"' not in page.body
    assert page.headers["cache-control"] == "no-store"


@pytest.mark.asyncio
async def test_an_admin_gets_the_forms(client: Client, family: Family) -> None:
    page = await page_as(client, family.admin, family.slug)

    assert b'name="username"' in page.body


@pytest.mark.asyncio
async def test_an_outsider_gets_not_found_and_it_is_audited(
    client: Client, family: Family, migrated_database: Secret
) -> None:
    page = await page_as(client, family.outsider, family.slug)

    assert page.status == 404
    outsider = family.ids[family.outsider]
    assert await denied_events(migrated_database, outsider) == [
        "identity.members_listed"
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("slug", ["does-not-exist", "Not%20A%20Slug"])
async def test_an_unknown_organization_is_not_found(
    client: Client, family: Family, slug: str
) -> None:
    assert (await page_as(client, family.member, slug)).status == 404


# --- adding -----------------------------------------------------------------------


async def add(
    client: Client, family: Family, actor: str, username: str, role: str
) -> Response:
    token = await csrf_from(await page_as(client, actor, family.slug))
    return await client.post(
        f"/organizations/{family.slug}/members",
        {"csrf_token": token, "username": username, "role": role},
    )


@pytest.mark.asyncio
async def test_an_admin_adds_a_member_by_username(
    client: Client, family: Family, migrated_database: Secret
) -> None:
    response = await add(client, family, family.admin, family.outsider, "member")

    assert response.status == 303
    assert response.headers["location"] == f"/organizations/{family.slug}"
    outsider = family.ids[family.outsider]
    assert await role_of(migrated_database, family.org_id, outsider) == "member"


@pytest.mark.asyncio
async def test_adding_an_unknown_username_says_so(
    client: Client, family: Family
) -> None:
    response = await add(client, family, family.owner, "nobody-here", "member")

    assert response.status == 400
    assert b"Er is geen gebruiker met deze naam." in response.body


@pytest.mark.asyncio
async def test_adding_someone_twice_is_refused(client: Client, family: Family) -> None:
    response = await add(client, family, family.owner, family.member, "member")

    assert response.status == 409


@pytest.mark.asyncio
@pytest.mark.parametrize("role", ["king", "", "x" * 100])
async def test_an_unknown_role_is_refused(
    client: Client, family: Family, role: str
) -> None:
    response = await add(client, family, family.owner, family.outsider, role)

    assert response.status == 400


@pytest.mark.asyncio
async def test_a_member_cannot_add_and_it_is_audited(
    client: Client, family: Family, migrated_database: Secret
) -> None:
    response = await add(client, family, family.member, family.outsider, "member")

    assert response.status == 403
    member = family.ids[family.member]
    assert await denied_events(migrated_database, member) == ["identity.member_added"]


@pytest.mark.asyncio
async def test_an_admin_cannot_add_an_owner(
    client: Client, family: Family, migrated_database: Secret
) -> None:
    response = await add(client, family, family.admin, family.outsider, "owner")

    assert response.status == 403
    outsider = family.ids[family.outsider]
    assert await role_of(migrated_database, family.org_id, outsider) is None


@pytest.mark.asyncio
async def test_an_outsider_cannot_add_and_gets_not_found(
    client: Client, family: Family
) -> None:
    await client.login(family.outsider)
    token = await csrf_from(await client.get("/account/mfa"))

    response = await client.post(
        f"/organizations/{family.slug}/members",
        {"csrf_token": token, "username": family.outsider, "role": "owner"},
    )

    assert response.status == 404


@pytest.mark.asyncio
async def test_adding_needs_a_csrf_token(client: Client, family: Family) -> None:
    await page_as(client, family.owner, family.slug)

    response = await client.post(
        f"/organizations/{family.slug}/members",
        {"username": family.outsider, "role": "member"},
    )

    assert response.status == 403


# --- changing a role ----------------------------------------------------------------


async def change(
    client: Client, family: Family, actor: str, target: str, role: str
) -> Response:
    token = await csrf_from(await page_as(client, actor, family.slug))
    return await client.post(
        f"/organizations/{family.slug}/members/{family.ids[target]}/role",
        {"csrf_token": token, "role": role},
    )


@pytest.mark.asyncio
async def test_the_owner_changes_a_role(
    client: Client, family: Family, migrated_database: Secret
) -> None:
    response = await change(client, family, family.owner, family.member, "admin")

    assert response.status == 303
    member = family.ids[family.member]
    assert await role_of(migrated_database, family.org_id, member) == "admin"


@pytest.mark.asyncio
async def test_the_last_owner_cannot_step_down_and_is_told_why(
    client: Client, family: Family, migrated_database: Secret
) -> None:
    response = await change(client, family, family.owner, family.owner, "member")

    assert response.status == 400
    assert b"laatste eigenaar" in response.body
    owner = family.ids[family.owner]
    assert await role_of(migrated_database, family.org_id, owner) == "owner"


@pytest.mark.asyncio
async def test_an_admin_cannot_demote_the_owner(
    client: Client, family: Family, migrated_database: Secret
) -> None:
    response = await change(client, family, family.admin, family.owner, "member")

    assert response.status == 403
    admin = family.ids[family.admin]
    assert await denied_events(migrated_database, admin) == [
        "identity.member_role_changed"
    ]


@pytest.mark.asyncio
async def test_changing_the_role_of_a_non_member_is_refused(
    client: Client, family: Family
) -> None:
    response = await change(client, family, family.owner, family.outsider, "admin")

    assert response.status == 400


# --- removing and leaving -------------------------------------------------------------


async def remove(client: Client, family: Family, actor: str, target: str) -> Response:
    token = await csrf_from(await page_as(client, actor, family.slug))
    return await client.post(
        f"/organizations/{family.slug}/members/{family.ids[target]}/remove",
        {"csrf_token": token},
    )


@pytest.mark.asyncio
async def test_an_admin_removes_a_member(
    client: Client, family: Family, migrated_database: Secret
) -> None:
    response = await remove(client, family, family.admin, family.member)

    assert response.status == 303
    assert response.headers["location"] == f"/organizations/{family.slug}"
    member = family.ids[family.member]
    assert await role_of(migrated_database, family.org_id, member) is None


@pytest.mark.asyncio
async def test_a_member_may_leave(
    client: Client, family: Family, migrated_database: Secret
) -> None:
    response = await remove(client, family, family.member, family.member)

    assert response.status == 303
    assert response.headers["location"] == "/organizations"
    member = family.ids[family.member]
    assert await role_of(migrated_database, family.org_id, member) is None


@pytest.mark.asyncio
async def test_a_member_cannot_remove_others(
    client: Client, family: Family, migrated_database: Secret
) -> None:
    response = await remove(client, family, family.member, family.admin)

    assert response.status == 403
    admin = family.ids[family.admin]
    assert await role_of(migrated_database, family.org_id, admin) == "admin"


@pytest.mark.asyncio
async def test_the_last_owner_cannot_leave(client: Client, family: Family) -> None:
    response = await remove(client, family, family.owner, family.owner)

    assert response.status == 400
    assert b"laatste eigenaar" in response.body


# --- odd requests -----------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "action", ["members", "members/{id}/role", "members/{id}/remove"]
)
async def test_anonymous_posts_are_sent_to_login(
    client: Client, family: Family, action: str
) -> None:
    token = await client.csrf()
    path = action.replace("{id}", str(family.ids[family.member]))

    response = await client.post(
        f"/organizations/{family.slug}/{path}", {"csrf_token": token}
    )

    assert response.status == 303
    assert response.headers["location"] == "/login"


@pytest.mark.asyncio
async def test_changing_to_an_unknown_role_is_refused(
    client: Client, family: Family, migrated_database: Secret
) -> None:
    response = await change(client, family, family.owner, family.member, "king")

    assert response.status == 400
    member = family.ids[family.member]
    assert await role_of(migrated_database, family.org_id, member) == "member"


# --- groups --------------------------------------------------------------------------


async def groups_of(url: Secret, org_id: uuid.UUID) -> dict[str, list[uuid.UUID]]:
    async with await AsyncConnection.connect(url.reveal()) as conn:
        groups = await organizations_repo.list_groups(conn, org_id)
        pairs = await organizations_repo.list_group_members(conn, org_id)
    return {
        g.name: [member.user_id for gid, member in pairs if gid == g.id] for g in groups
    }


async def group_id(url: Secret, org_id: uuid.UUID, name: str) -> uuid.UUID:
    async with await AsyncConnection.connect(url.reveal()) as conn:
        [group] = [
            g
            for g in await organizations_repo.list_groups(conn, org_id)
            if g.name == name
        ]
    return group.id


@pytest.mark.asyncio
async def test_an_admin_creates_a_group_and_fills_it(
    client: Client, family: Family, migrated_database: Secret
) -> None:
    token = await csrf_from(await page_as(client, family.admin, family.slug))
    base = f"/organizations/{family.slug}/groups"

    created = await client.post(base, {"csrf_token": token, "name": "kids"})
    kids = await group_id(migrated_database, family.org_id, "kids")
    member = family.ids[family.member]
    added = await client.post(
        f"{base}/{kids}/members", {"csrf_token": token, "user_id": str(member)}
    )

    assert (created.status, added.status) == (303, 303)
    assert await groups_of(migrated_database, family.org_id) == {"kids": [member]}
    page = await client.get(f"/organizations/{family.slug}")
    assert b"<h3>kids</h3>" in page.body

    removed = await client.post(
        f"{base}/{kids}/members/{member}/remove", {"csrf_token": token}
    )
    deleted = await client.post(f"{base}/{kids}/delete", {"csrf_token": token})
    assert (removed.status, deleted.status) == (303, 303)
    assert await groups_of(migrated_database, family.org_id) == {}


@pytest.mark.asyncio
async def test_a_member_sees_groups_but_cannot_manage_them(
    client: Client, family: Family, migrated_database: Secret
) -> None:
    kids = uuid.uuid7()
    async with await AsyncConnection.connect(migrated_database.reveal()) as conn:
        await organizations_repo.insert_group(conn, Group(kids, family.org_id, "kids"))
        await conn.commit()
    member = family.ids[family.member]

    page = await page_as(client, family.member, family.slug)
    token = await csrf_from(page)
    added = await client.post(
        f"/organizations/{family.slug}/groups/{kids}/members",
        {"csrf_token": token, "user_id": str(member)},
    )

    assert b"<h3>kids</h3>" in page.body
    assert b"/groups/" not in page.body  # no forms
    assert added.status == 403
    assert await groups_of(migrated_database, family.org_id) == {"kids": []}
    assert await denied_events(migrated_database, member) == [
        "identity.group_member_added"
    ]


@pytest.mark.asyncio
async def test_an_outsider_cannot_be_put_in_a_group(
    client: Client, family: Family, migrated_database: Secret
) -> None:
    token = await csrf_from(await page_as(client, family.owner, family.slug))
    await client.post(
        f"/organizations/{family.slug}/groups", {"csrf_token": token, "name": "kids"}
    )
    kids = await group_id(migrated_database, family.org_id, "kids")

    response = await client.post(
        f"/organizations/{family.slug}/groups/{kids}/members",
        {"csrf_token": token, "user_id": str(family.ids[family.outsider])},
    )

    assert response.status == 400
    assert "hoort niet bij deze organisatie" in response.body.decode()
    assert await groups_of(migrated_database, family.org_id) == {"kids": []}


@pytest.mark.parametrize("name", ["Kids", "x", "kids!", "a" * 101])
@pytest.mark.asyncio
async def test_a_bad_group_name_is_refused(
    client: Client, family: Family, migrated_database: Secret, name: str
) -> None:
    token = await csrf_from(await page_as(client, family.owner, family.slug))

    response = await client.post(
        f"/organizations/{family.slug}/groups", {"csrf_token": token, "name": name}
    )

    assert response.status == 400
    assert await groups_of(migrated_database, family.org_id) == {}


@pytest.mark.asyncio
async def test_a_taken_group_name_is_a_conflict(client: Client, family: Family) -> None:
    token = await csrf_from(await page_as(client, family.owner, family.slug))
    url = f"/organizations/{family.slug}/groups"

    await client.post(url, {"csrf_token": token, "name": "kids"})
    response = await client.post(url, {"csrf_token": token, "name": "kids"})

    assert response.status == 409


@pytest.mark.asyncio
async def test_a_broken_user_id_is_refused(
    client: Client, family: Family, migrated_database: Secret
) -> None:
    token = await csrf_from(await page_as(client, family.owner, family.slug))
    await client.post(
        f"/organizations/{family.slug}/groups", {"csrf_token": token, "name": "kids"}
    )
    kids = await group_id(migrated_database, family.org_id, "kids")

    response = await client.post(
        f"/organizations/{family.slug}/groups/{kids}/members",
        {"csrf_token": token, "user_id": "not-a-uuid"},
    )

    assert response.status == 400


@pytest.mark.asyncio
async def test_an_outsider_cannot_touch_the_groups(
    client: Client, family: Family, migrated_database: Secret
) -> None:
    await client.login(family.outsider)
    token = await csrf_from(await client.get("/account/mfa"))

    response = await client.post(
        f"/organizations/{family.slug}/groups", {"csrf_token": token, "name": "mine"}
    )

    assert response.status == 404  # as if the organization did not exist
    assert await groups_of(migrated_database, family.org_id) == {}
