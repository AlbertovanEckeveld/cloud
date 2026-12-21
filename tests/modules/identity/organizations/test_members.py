"""Seeing and managing the members of an organization, for the web pages."""

import ipaddress
import uuid
from dataclasses import dataclass

import pytest
import pytest_asyncio
from psycopg import AsyncConnection
from psycopg.rows import TupleRow

from cloud.modules.identity import errors
from cloud.modules.identity.admin import service as admin_service
from cloud.modules.identity.models import Member, Membership, Role, User
from cloud.modules.identity.organizations import service as organizations_service
from identity_support import seed_user

type Conn = AsyncConnection[TupleRow]

IP = ipaddress.ip_address("192.0.2.30")


@dataclass
class Family:
    org_id: uuid.UUID
    owner: User
    admin: User
    member: User
    outsider: User


@pytest_asyncio.fixture
async def family(db: Conn) -> Family:
    root = await seed_user(db, "root", platform_admin=True)
    owner = await seed_user(db, "olivia")
    org = await organizations_service.create_organization(
        db, root.id, slug="family", name="Family", owner_id=owner.id
    )
    org_admin = await seed_user(db, "adam")
    member = await seed_user(db, "mia")
    outsider = await seed_user(db, "oscar")
    await organizations_service.add_member(
        db, owner.id, org.id, org_admin.id, Role.ADMIN
    )
    await organizations_service.add_member(db, owner.id, org.id, member.id, Role.MEMBER)
    return Family(org.id, owner, org_admin, member, outsider)


# --- finding the organization -----------------------------------------------------


@pytest.mark.asyncio
async def test_a_member_finds_the_organization_and_their_role(
    db: Conn, family: Family
) -> None:
    found = await organizations_service.organization_for_member(
        db, family.member.id, "family"
    )

    assert isinstance(found, Membership)
    assert found.organization.id == family.org_id
    assert found.role is Role.MEMBER


@pytest.mark.asyncio
async def test_an_outsider_is_told_it_does_not_exist(db: Conn, family: Family) -> None:
    with pytest.raises(errors.UnknownOrganizationError) as caught:
        await organizations_service.organization_for_member(
            db, family.outsider.id, "family"
        )

    # The route audits it against the real organization, but shows a 404.
    assert caught.value.organization_id == family.org_id


@pytest.mark.asyncio
@pytest.mark.parametrize("slug", ["nope", "Not A Slug", "x" * 1000])
async def test_an_unknown_organization_does_not_exist(
    db: Conn, family: Family, slug: str
) -> None:
    with pytest.raises(errors.UnknownOrganizationError) as caught:
        await organizations_service.organization_for_member(db, family.member.id, slug)

    assert caught.value.organization_id is None


@pytest.mark.asyncio
async def test_a_disabled_member_is_an_outsider(db: Conn, family: Family) -> None:
    await db.execute(
        "UPDATE users SET status = 'disabled' WHERE id = %s", [family.member.id]
    )

    with pytest.raises(errors.UnknownOrganizationError):
        await organizations_service.organization_for_member(
            db, family.member.id, "family"
        )


# --- the member list ----------------------------------------------------------------


@pytest.mark.asyncio
async def test_every_member_sees_the_list_by_username(db: Conn, family: Family) -> None:
    found = await organizations_service.list_members(
        db, family.member.id, family.org_id
    )

    assert found == [
        Member(family.admin.id, "adam", "Adam", Role.ADMIN),
        Member(family.member.id, "mia", "Mia", Role.MEMBER),
        Member(family.owner.id, "olivia", "Olivia", Role.OWNER),
    ]


@pytest.mark.asyncio
async def test_an_outsider_cannot_see_the_list(db: Conn, family: Family) -> None:
    with pytest.raises(errors.NotAllowedError):
        await organizations_service.list_members(db, family.outsider.id, family.org_id)


# --- adding by username ---------------------------------------------------------------


@pytest.mark.asyncio
async def test_an_admin_adds_someone_by_username(db: Conn, family: Family) -> None:
    await organizations_service.add_member_by_username(
        db, family.admin.id, family.org_id, "Oscar", Role.MEMBER
    )

    found = await organizations_service.organization_for_member(
        db, family.outsider.id, "family"
    )
    assert found.role is Role.MEMBER


@pytest.mark.asyncio
async def test_adding_an_unknown_username_is_refused(db: Conn, family: Family) -> None:
    with pytest.raises(errors.UnknownUserError):
        await organizations_service.add_member_by_username(
            db, family.owner.id, family.org_id, "nobody", Role.MEMBER
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["oscar", "nobody"])
async def test_a_member_cannot_add_and_learns_nothing_about_usernames(
    db: Conn, family: Family, name: str
) -> None:
    # Refused before the lookup: the same answer for existing and unknown names.
    with pytest.raises(errors.NotAllowedError):
        await organizations_service.add_member_by_username(
            db, family.member.id, family.org_id, name, Role.MEMBER
        )


@pytest.mark.asyncio
async def test_an_admin_cannot_add_an_owner_by_username(
    db: Conn, family: Family
) -> None:
    with pytest.raises(errors.NotAllowedError):
        await organizations_service.add_member_by_username(
            db, family.admin.id, family.org_id, "oscar", Role.OWNER
        )


# --- the last owner -------------------------------------------------------------


@pytest.mark.asyncio
async def test_the_last_owner_cannot_leave_and_it_says_why(
    db: Conn, family: Family
) -> None:
    # A rule, not a missing right: the page explains it instead of a 403.
    with pytest.raises(errors.LastOwnerError):
        await organizations_service.remove_member(
            db, family.owner.id, family.org_id, family.owner.id
        )


@pytest.mark.asyncio
async def test_the_record_of_a_denied_action_can_name_the_organization(
    db: Conn, family: Family
) -> None:
    await admin_service.record_denied(
        db,
        family.member.id,
        "identity.member_added",
        family.org_id,
        ip=IP,
        target_type="organization",
    )

    cursor = await db.execute(
        "SELECT target_type, target_id FROM audit_events"
        " WHERE created_at = now() AND action = 'identity.admin_denied'"
    )
    assert await cursor.fetchone() == ("organization", str(family.org_id))
