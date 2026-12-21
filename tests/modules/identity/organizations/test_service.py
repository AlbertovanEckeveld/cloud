import asyncio
import uuid

import psycopg
import pytest
import pytest_asyncio
from psycopg import AsyncConnection
from psycopg.rows import TupleRow

from cloud.core.config import Secret
from cloud.modules.identity.accounts import service as accounts_service
from cloud.modules.identity.errors import (
    ConflictError,
    InvalidInputError,
    NotAllowedError,
)
from cloud.modules.identity.models import Role, Status, User
from cloud.modules.identity.organizations import service as organizations_service
from identity_support import seed_user

type Conn = AsyncConnection[TupleRow]


@pytest_asyncio.fixture
async def admin(db: Conn) -> User:
    return await seed_user(db, "root", platform_admin=True)


async def audit_actions(conn: Conn) -> list[str]:
    # Only this transaction's events: committed tests leave events behind,
    # and those can never be deleted. now() is the transaction's start time,
    # which the timestamps trigger also uses for created_at.
    cursor = await conn.execute(
        "SELECT action FROM audit_events WHERE created_at = now() ORDER BY id"
    )
    return [row[0] for row in await cursor.fetchall()]


async def role_of(conn: Conn, org_id: uuid.UUID, user_id: uuid.UUID) -> str | None:
    cursor = await conn.execute(
        "SELECT role FROM organization_memberships"
        " WHERE organization_id = %s AND user_id = %s",
        [org_id, user_id],
    )
    row = await cursor.fetchone()
    return None if row is None else str(row[0])


# --- create_user ------------------------------------------------------------


@pytest.mark.asyncio
async def test_platform_admin_creates_a_user(db: Conn, admin: User) -> None:
    user = await accounts_service.create_user(
        db, admin.id, username="Alice", display_name="Alice", email="Alice@Example.org"
    )

    assert user.username == "alice"
    assert user.email == "alice@example.org"
    assert user.status is Status.ACTIVE
    assert user.is_platform_admin is False
    assert await audit_actions(db) == ["identity.user_created"]


@pytest.mark.asyncio
async def test_a_regular_user_cannot_create_users(db: Conn) -> None:
    bob = await seed_user(db, "bob")

    with pytest.raises(NotAllowedError):
        await accounts_service.create_user(
            db, bob.id, username="mallory", display_name="M"
        )


@pytest.mark.asyncio
async def test_a_disabled_admin_cannot_create_users(db: Conn) -> None:
    old_admin = await seed_user(db, "oldroot", platform_admin=True, disabled=True)

    with pytest.raises(NotAllowedError):
        await accounts_service.create_user(
            db, old_admin.id, username="mallory", display_name="M"
        )


@pytest.mark.asyncio
async def test_an_unknown_actor_is_not_allowed(db: Conn) -> None:
    with pytest.raises(NotAllowedError):
        await accounts_service.create_user(
            db, uuid.uuid7(), username="mallory", display_name="M"
        )


@pytest.mark.parametrize(
    "username",
    [
        "ab",  # too short
        "a" * 33,  # too long
        "-alice",  # must start with a letter or digit
        "alice smith",
        "alice@home",
        "аlice",  # Cyrillic а: looks like alice
        "İlker",  # lowercases to a non-ASCII i
    ],
)
@pytest.mark.asyncio
async def test_rejects_invalid_usernames(db: Conn, admin: User, username: str) -> None:
    with pytest.raises(InvalidInputError, match="username"):
        await accounts_service.create_user(
            db, admin.id, username=username, display_name="X"
        )


@pytest.mark.parametrize("name", ["", "x" * 101, "Bob\nAdmin", "Bob\x00"])
@pytest.mark.asyncio
async def test_rejects_invalid_display_names(db: Conn, admin: User, name: str) -> None:
    with pytest.raises(InvalidInputError, match="display name"):
        await accounts_service.create_user(
            db, admin.id, username="bob", display_name=name
        )


@pytest.mark.parametrize(
    "email",
    ["no-at-sign", "a@b", "two@@example.org", "a b@example.org", "x" * 250 + "@ex.org"],
)
@pytest.mark.asyncio
async def test_rejects_invalid_emails(db: Conn, admin: User, email: str) -> None:
    with pytest.raises(InvalidInputError, match="email"):
        await accounts_service.create_user(
            db, admin.id, username="bob", display_name="Bob", email=email
        )


@pytest.mark.asyncio
async def test_usernames_are_unique_regardless_of_case(db: Conn, admin: User) -> None:
    await accounts_service.create_user(db, admin.id, username="bob", display_name="Bob")

    with pytest.raises(ConflictError, match="username"):
        await accounts_service.create_user(
            db, admin.id, username="BOB", display_name="Bob 2"
        )

    # The conflict must not break the caller's transaction.
    assert await audit_actions(db) == ["identity.user_created"]


@pytest.mark.asyncio
async def test_emails_are_unique(db: Conn, admin: User) -> None:
    email = "bob@example.org"
    await accounts_service.create_user(
        db, admin.id, username="bob", display_name="B", email=email
    )

    with pytest.raises(ConflictError, match="email"):
        await accounts_service.create_user(
            db, admin.id, username="bob2", display_name="B", email="BOB@example.org"
        )


@pytest.mark.asyncio
async def test_database_rejects_an_invalid_username(db: Conn) -> None:
    with pytest.raises(psycopg.errors.CheckViolation):
        await db.execute(
            "INSERT INTO users (id, username, display_name, created_at, updated_at)"
            " VALUES (%s, 'Not Valid', 'x', now(), now())",
            [uuid.uuid7()],
        )


# --- create_organization ----------------------------------------------------


@pytest.mark.asyncio
async def test_platform_admin_creates_an_organization_with_an_owner(
    db: Conn, admin: User
) -> None:
    alice = await seed_user(db, "alice")

    org = await organizations_service.create_organization(
        db, admin.id, slug="family", name="Family", owner_id=alice.id
    )

    assert org.slug == "family"
    assert await role_of(db, org.id, alice.id) == "owner"
    assert await audit_actions(db) == ["identity.organization_created"]


@pytest.mark.asyncio
async def test_a_regular_user_cannot_create_organizations(db: Conn) -> None:
    bob = await seed_user(db, "bob")

    with pytest.raises(NotAllowedError):
        await organizations_service.create_organization(
            db, bob.id, slug="bobs", name="Bob's", owner_id=bob.id
        )


@pytest.mark.parametrize("slug", ["a", "-family", "Family", "fam ily", "f" * 41])
@pytest.mark.asyncio
async def test_rejects_invalid_slugs(db: Conn, admin: User, slug: str) -> None:
    with pytest.raises(InvalidInputError, match="slug"):
        await organizations_service.create_organization(
            db, admin.id, slug=slug, name="X", owner_id=admin.id
        )


@pytest.mark.asyncio
async def test_rejects_an_unknown_owner(db: Conn, admin: User) -> None:
    with pytest.raises(InvalidInputError, match="owner"):
        await organizations_service.create_organization(
            db, admin.id, slug="family", name="Family", owner_id=uuid.uuid7()
        )


@pytest.mark.asyncio
async def test_slugs_are_unique(db: Conn, admin: User) -> None:
    await organizations_service.create_organization(
        db, admin.id, slug="family", name="F", owner_id=admin.id
    )

    with pytest.raises(ConflictError, match="slug"):
        await organizations_service.create_organization(
            db, admin.id, slug="family", name="F2", owner_id=admin.id
        )


# --- memberships ------------------------------------------------------------


class Family:
    """An organization with one user per role, plus an outsider."""

    def __init__(
        self, org_id: uuid.UUID, owner: User, admin: User, member: User, outsider: User
    ):
        self.org_id = org_id
        self.owner = owner
        self.admin = admin
        self.member = member
        self.outsider = outsider


@pytest_asyncio.fixture
async def family(db: Conn, admin: User) -> Family:
    owner = await seed_user(db, "olivia")
    org = await organizations_service.create_organization(
        db, admin.id, slug="family", name="Family", owner_id=owner.id
    )
    org_admin = await seed_user(db, "adam")
    member = await seed_user(db, "mia")
    outsider = await seed_user(db, "oscar")
    await organizations_service.add_member(
        db, owner.id, org.id, org_admin.id, Role.ADMIN
    )
    await organizations_service.add_member(db, owner.id, org.id, member.id, Role.MEMBER)
    return Family(org.id, owner, org_admin, member, outsider)


@pytest.mark.asyncio
async def test_owner_and_admin_can_add_members(db: Conn, family: Family) -> None:
    newcomer = await seed_user(db, "nina")

    await organizations_service.add_member(
        db, family.admin.id, family.org_id, newcomer.id, Role.MEMBER
    )

    assert await role_of(db, family.org_id, newcomer.id) == "member"


@pytest.mark.asyncio
async def test_only_an_owner_can_make_someone_owner(db: Conn, family: Family) -> None:
    with pytest.raises(NotAllowedError):
        await organizations_service.add_member(
            db, family.admin.id, family.org_id, family.outsider.id, Role.OWNER
        )

    await organizations_service.add_member(
        db, family.owner.id, family.org_id, family.outsider.id, Role.OWNER
    )
    assert await role_of(db, family.org_id, family.outsider.id) == "owner"


@pytest.mark.parametrize("actor", ["member", "outsider"])
@pytest.mark.asyncio
async def test_members_and_outsiders_cannot_add_anyone(
    db: Conn, family: Family, actor: str
) -> None:
    newcomer = await seed_user(db, "nina")

    with pytest.raises(NotAllowedError):
        await organizations_service.add_member(
            db, getattr(family, actor).id, family.org_id, newcomer.id, Role.MEMBER
        )


@pytest.mark.asyncio
async def test_an_unknown_organization_looks_like_no_access(
    db: Conn, family: Family
) -> None:
    # Same answer as for an organization you are not in: no probing for ids.
    with pytest.raises(NotAllowedError):
        await organizations_service.add_member(
            db, family.owner.id, uuid.uuid7(), family.outsider.id, Role.MEMBER
        )


@pytest.mark.asyncio
async def test_adding_an_existing_member_is_a_conflict(
    db: Conn, family: Family
) -> None:
    with pytest.raises(ConflictError, match="member"):
        await organizations_service.add_member(
            db, family.owner.id, family.org_id, family.member.id, Role.ADMIN
        )


@pytest.mark.asyncio
async def test_adding_an_unknown_user_is_invalid(db: Conn, family: Family) -> None:
    with pytest.raises(InvalidInputError, match="user"):
        await organizations_service.add_member(
            db, family.owner.id, family.org_id, uuid.uuid7(), Role.MEMBER
        )


@pytest.mark.asyncio
async def test_admin_cannot_promote_themselves_to_owner(
    db: Conn, family: Family
) -> None:
    with pytest.raises(NotAllowedError):
        await organizations_service.change_role(
            db, family.admin.id, family.org_id, family.admin.id, Role.OWNER
        )


@pytest.mark.asyncio
async def test_member_cannot_promote_themselves(db: Conn, family: Family) -> None:
    with pytest.raises(NotAllowedError):
        await organizations_service.change_role(
            db, family.member.id, family.org_id, family.member.id, Role.ADMIN
        )


@pytest.mark.asyncio
async def test_admin_cannot_demote_an_owner(db: Conn, family: Family) -> None:
    with pytest.raises(NotAllowedError):
        await organizations_service.change_role(
            db, family.admin.id, family.org_id, family.owner.id, Role.MEMBER
        )


@pytest.mark.asyncio
async def test_admin_can_change_a_member(db: Conn, family: Family) -> None:
    await organizations_service.change_role(
        db, family.admin.id, family.org_id, family.member.id, Role.ADMIN
    )

    assert await role_of(db, family.org_id, family.member.id) == "admin"
    assert (await audit_actions(db))[-1] == "identity.member_role_changed"


@pytest.mark.asyncio
async def test_the_last_owner_cannot_step_down(db: Conn, family: Family) -> None:
    with pytest.raises(NotAllowedError, match="last owner"):
        await organizations_service.change_role(
            db, family.owner.id, family.org_id, family.owner.id, Role.ADMIN
        )


@pytest.mark.asyncio
async def test_an_owner_can_step_down_when_another_owner_exists(
    db: Conn, family: Family
) -> None:
    await organizations_service.change_role(
        db, family.owner.id, family.org_id, family.admin.id, Role.OWNER
    )

    await organizations_service.change_role(
        db, family.owner.id, family.org_id, family.owner.id, Role.MEMBER
    )

    assert await role_of(db, family.org_id, family.owner.id) == "member"


@pytest.mark.asyncio
async def test_changing_the_role_of_a_non_member_is_invalid(
    db: Conn, family: Family
) -> None:
    with pytest.raises(InvalidInputError, match="member"):
        await organizations_service.change_role(
            db, family.owner.id, family.org_id, family.outsider.id, Role.ADMIN
        )


@pytest.mark.asyncio
async def test_the_last_owner_cannot_be_removed(db: Conn, family: Family) -> None:
    with pytest.raises(NotAllowedError, match="last owner"):
        await organizations_service.remove_member(
            db, family.owner.id, family.org_id, family.owner.id
        )


@pytest.mark.asyncio
async def test_admin_cannot_remove_an_owner(db: Conn, family: Family) -> None:
    with pytest.raises(NotAllowedError):
        await organizations_service.remove_member(
            db, family.admin.id, family.org_id, family.owner.id
        )


@pytest.mark.asyncio
async def test_a_member_can_leave_but_not_remove_others(
    db: Conn, family: Family
) -> None:
    with pytest.raises(NotAllowedError):
        await organizations_service.remove_member(
            db, family.member.id, family.org_id, family.admin.id
        )

    await organizations_service.remove_member(
        db, family.member.id, family.org_id, family.member.id
    )

    assert await role_of(db, family.org_id, family.member.id) is None
    assert (await audit_actions(db))[-1] == "identity.member_removed"


@pytest.mark.asyncio
async def test_owner_removes_an_admin(db: Conn, family: Family) -> None:
    await organizations_service.remove_member(
        db, family.owner.id, family.org_id, family.admin.id
    )

    assert await role_of(db, family.org_id, family.admin.id) is None


# --- concurrency: never zero owners -----------------------------------------


@pytest.mark.asyncio
async def test_two_owners_removing_each_other_leave_one_owner(
    migrated_database: Secret,
) -> None:
    # Without a lock both would see two owners, both removals would succeed,
    # and the organization would be left without an owner.
    url = migrated_database.reveal()
    async with await AsyncConnection.connect(url, autocommit=True) as setup:
        root = await seed_user(
            setup, f"root{uuid.uuid4().hex[:8]}", platform_admin=True
        )
        anna = await seed_user(setup, f"anna{uuid.uuid4().hex[:8]}")
        ben = await seed_user(setup, f"ben{uuid.uuid4().hex[:8]}")
        org = await organizations_service.create_organization(
            setup,
            root.id,
            slug=f"race-{uuid.uuid4().hex[:8]}",
            name="Race",
            owner_id=anna.id,
        )
        await organizations_service.add_member(
            setup, anna.id, org.id, ben.id, Role.OWNER
        )

    async with (
        await AsyncConnection.connect(url) as first,
        await AsyncConnection.connect(url) as second,
    ):
        await organizations_service.remove_member(first, anna.id, org.id, ben.id)
        # `second` must wait for `first`'s lock on the organization.
        pending = asyncio.create_task(
            organizations_service.remove_member(second, ben.id, org.id, anna.id)
        )
        await asyncio.sleep(0.2)
        assert not pending.done()
        await first.commit()

        # Ben was removed, so he is no longer allowed to remove anyone.
        with pytest.raises(NotAllowedError):
            await pending
        await second.rollback()

    async with await AsyncConnection.connect(url) as check:
        assert await role_of(check, org.id, anna.id) == "owner"
