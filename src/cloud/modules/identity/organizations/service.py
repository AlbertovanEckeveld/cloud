"""Organizations, their members and groups.

Every action locks the organization and reads the actor's role from the
database, never from what the caller says.
"""

import re
import uuid

from psycopg import AsyncConnection
from psycopg.rows import TupleRow

from cloud.modules.identity import common, errors
from cloud.modules.identity.accounts import repo as accounts_repo
from cloud.modules.identity.models import (
    Group,
    GroupWithMembers,
    Member,
    Membership,
    Organization,
    Role,
    Status,
)
from cloud.modules.identity.organizations import repo
from cloud.modules.identity.permissions import (
    OrganizationPermission,
    PlatformPermission,
    role_allows,
)

type Conn = AsyncConnection[TupleRow]


SLUG = re.compile(r"[a-z0-9][a-z0-9-]{1,39}", re.ASCII)


async def create_organization(
    conn: Conn, actor_id: uuid.UUID, *, slug: str, name: str, owner_id: uuid.UUID
) -> Organization:
    """Created with an owner, so an organization never exists without one."""
    await common.authorize_platform(
        conn, actor_id, PlatformPermission.ORGANIZATIONS_CREATE
    )
    if not SLUG.fullmatch(slug):
        raise errors.InvalidInputError(
            "slug must be 2-40 lowercase letters, digits or hyphens"
        )
    organization = Organization(
        id=uuid.uuid7(), slug=slug, name=common.check_name("name", name)
    )
    if await accounts_repo.get_user(conn, owner_id) is None:
        raise errors.InvalidInputError("owner does not exist")
    async with common.conflicts_as_errors(conn):
        await repo.insert_organization(conn, organization)
        await repo.insert_membership(conn, organization.id, owner_id, Role.OWNER)
    await common.audit(
        conn, "identity.organization_created", actor_id, "organization", organization.id
    )
    return organization


async def create_organization_with_owner(
    conn: Conn,
    actor_id: uuid.UUID,
    *,
    slug: str,
    name: str,
    owner_username: str,
) -> Organization:
    """For the admin pages, where the owner is typed as a username."""
    # Authorized before the lookup: otherwise the answer would tell anyone
    # which usernames exist.
    await common.authorize_platform(
        conn, actor_id, PlatformPermission.ORGANIZATIONS_CREATE
    )
    owner = await accounts_repo.get_user_by_username(
        conn, owner_username.lower()[: common.MAX_TOKEN_LENGTH]
    )
    if owner is None:
        raise errors.UnknownUserError
    return await create_organization(
        conn, actor_id, slug=slug, name=name, owner_id=owner.id
    )


async def list_organizations(conn: Conn, actor_id: uuid.UUID) -> list[Organization]:
    # Whoever creates organizations must see which exist (and which slugs
    # are taken); nobody else sees organizations they are not in.
    await common.authorize_platform(
        conn, actor_id, PlatformPermission.ORGANIZATIONS_CREATE
    )
    return await repo.list_organizations(conn)


async def my_organizations(conn: Conn, user_id: uuid.UUID) -> list[Membership]:
    return await repo.list_memberships(conn, user_id)


async def organization_for_member(
    conn: Conn, actor_id: uuid.UUID, slug: str
) -> Membership:
    """The organization and the actor's role in it, if the actor is in it."""
    organization = (
        await repo.get_organization_by_slug(conn, slug)
        if SLUG.fullmatch(slug)
        else None
    )
    if organization is None:
        raise errors.UnknownOrganizationError
    actor = await accounts_repo.get_user(conn, actor_id)
    role = await repo.get_role(conn, organization.id, actor_id)
    if actor is None or actor.status is not Status.ACTIVE or role is None:
        raise errors.UnknownOrganizationError(organization.id)
    return Membership(organization=organization, role=role)


async def list_members(
    conn: Conn, actor_id: uuid.UUID, organization_id: uuid.UUID
) -> list[Member]:
    actor_role = await _lock_and_get_actor_role(conn, actor_id, organization_id)
    _authorize(actor_role, OrganizationPermission.MEMBERS_VIEW)
    return await repo.list_members(conn, organization_id)


async def add_member_by_username(
    conn: Conn,
    actor_id: uuid.UUID,
    organization_id: uuid.UUID,
    username: str,
    role: Role,
) -> None:
    """For the member pages, where the new member is typed as a username."""
    # Authorized before the lookup, so only those who may add members learn
    # whether a username exists.
    actor_role = await _lock_and_get_actor_role(conn, actor_id, organization_id)
    _authorize(actor_role, OrganizationPermission.MEMBERS_MANAGE)
    user = await accounts_repo.get_user_by_username(
        conn, username.lower()[: common.MAX_TOKEN_LENGTH]
    )
    if user is None:
        raise errors.UnknownUserError
    await add_member(conn, actor_id, organization_id, user.id, role)


async def add_member(
    conn: Conn,
    actor_id: uuid.UUID,
    organization_id: uuid.UUID,
    user_id: uuid.UUID,
    role: Role,
) -> None:
    actor_role = await _lock_and_get_actor_role(conn, actor_id, organization_id)
    _authorize(actor_role, OrganizationPermission.MEMBERS_MANAGE)
    if role is Role.OWNER:
        _authorize(
            actor_role,
            OrganizationPermission.OWNERS_MANAGE,
            "only an owner can add an owner",
        )
    if await accounts_repo.get_user(conn, user_id) is None:
        raise errors.InvalidInputError("user does not exist")
    async with common.conflicts_as_errors(conn):
        await repo.insert_membership(conn, organization_id, user_id, role)
    await common.audit(
        conn, "identity.member_added", actor_id, "user", user_id, {"role": role.value}
    )


async def change_role(
    conn: Conn,
    actor_id: uuid.UUID,
    organization_id: uuid.UUID,
    user_id: uuid.UUID,
    role: Role,
) -> None:
    actor_role = await _lock_and_get_actor_role(conn, actor_id, organization_id)
    current = await _require_member(conn, organization_id, user_id)
    _authorize(actor_role, OrganizationPermission.MEMBERS_MANAGE)
    if Role.OWNER in (current, role):
        _authorize(
            actor_role,
            OrganizationPermission.OWNERS_MANAGE,
            "only an owner can change an owner",
        )
    if current is Role.OWNER and role is not Role.OWNER:
        await _refuse_last_owner(conn, organization_id)
    await repo.update_role(conn, organization_id, user_id, role)
    await common.audit(
        conn,
        "identity.member_role_changed",
        actor_id,
        "user",
        user_id,
        {"old_role": current.value, "new_role": role.value},
    )


async def remove_member(
    conn: Conn,
    actor_id: uuid.UUID,
    organization_id: uuid.UUID,
    user_id: uuid.UUID,
) -> None:
    """Owners and admins remove others; anyone may leave on their own."""
    actor_role = await _lock_and_get_actor_role(conn, actor_id, organization_id)
    current = await _require_member(conn, organization_id, user_id)
    if actor_id != user_id:
        _authorize(actor_role, OrganizationPermission.MEMBERS_MANAGE)
        if current is Role.OWNER:
            _authorize(
                actor_role,
                OrganizationPermission.OWNERS_MANAGE,
                "only an owner can remove an owner",
            )
    if current is Role.OWNER:
        await _refuse_last_owner(conn, organization_id)
    await repo.delete_membership(conn, organization_id, user_id)
    await common.audit(
        conn,
        "identity.member_removed",
        actor_id,
        "user",
        user_id,
        {"role": current.value},
    )


async def list_groups(
    conn: Conn, actor_id: uuid.UUID, organization_id: uuid.UUID
) -> list[GroupWithMembers]:
    """Every member may see them, as they see the member list."""
    actor_role = await _lock_and_get_actor_role(conn, actor_id, organization_id)
    _authorize(actor_role, OrganizationPermission.MEMBERS_VIEW)
    pairs = await repo.list_group_members(conn, organization_id)
    return [
        GroupWithMembers(
            group=group,
            members=tuple(member for gid, member in pairs if gid == group.id),
        )
        for group in await repo.list_groups(conn, organization_id)
    ]


async def create_group(
    conn: Conn, actor_id: uuid.UUID, organization_id: uuid.UUID, name: str
) -> Group:
    actor_role = await _lock_and_get_actor_role(conn, actor_id, organization_id)
    _authorize(actor_role, OrganizationPermission.GROUPS_MANAGE)
    if not SLUG.fullmatch(name):
        raise errors.InvalidInputError(
            "a group name is 2-40 lowercase letters, digits or hyphens"
        )
    group = Group(id=uuid.uuid7(), organization_id=organization_id, name=name)
    async with common.conflicts_as_errors(conn):
        await repo.insert_group(conn, group)
    await common.audit(
        conn, "identity.group_created", actor_id, "group", group.id, {"name": name}
    )
    return group


async def delete_group(
    conn: Conn,
    actor_id: uuid.UUID,
    organization_id: uuid.UUID,
    group_id: uuid.UUID,
) -> None:
    actor_role = await _lock_and_get_actor_role(conn, actor_id, organization_id)
    _authorize(actor_role, OrganizationPermission.GROUPS_MANAGE)
    group = await _require_group(conn, organization_id, group_id)
    if await repo.group_required_by_a_client(conn, group.id):
        # The database refuses as well (RESTRICT); this says why.
        raise errors.ConflictError("an app requires this group")
    await repo.delete_group(conn, organization_id, group.id)
    await common.audit(
        conn,
        "identity.group_deleted",
        actor_id,
        "group",
        group.id,
        {"name": group.name},
    )


async def add_group_member(
    conn: Conn,
    actor_id: uuid.UUID,
    organization_id: uuid.UUID,
    group_id: uuid.UUID,
    user_id: uuid.UUID,
) -> None:
    actor_role = await _lock_and_get_actor_role(conn, actor_id, organization_id)
    _authorize(actor_role, OrganizationPermission.GROUPS_MANAGE)
    group = await _require_group(conn, organization_id, group_id)
    await _require_member(conn, organization_id, user_id)
    async with common.conflicts_as_errors(conn):
        await repo.insert_group_membership(conn, organization_id, group.id, user_id)
    await common.audit(
        conn,
        "identity.group_member_added",
        actor_id,
        "user",
        user_id,
        {"group": str(group.id)},
    )


async def remove_group_member(
    conn: Conn,
    actor_id: uuid.UUID,
    organization_id: uuid.UUID,
    group_id: uuid.UUID,
    user_id: uuid.UUID,
) -> None:
    actor_role = await _lock_and_get_actor_role(conn, actor_id, organization_id)
    _authorize(actor_role, OrganizationPermission.GROUPS_MANAGE)
    group = await _require_group(conn, organization_id, group_id)
    if not await repo.delete_group_membership(conn, organization_id, group.id, user_id):
        raise errors.InvalidInputError("user is not in the group")
    await common.audit(
        conn,
        "identity.group_member_removed",
        actor_id,
        "user",
        user_id,
        {"group": str(group.id)},
    )


async def _require_group(
    conn: Conn, organization_id: uuid.UUID, group_id: uuid.UUID
) -> Group:
    group = await repo.get_group(conn, organization_id, group_id)
    if group is None:
        raise errors.InvalidInputError("no such group in this organization")
    return group


def _authorize(
    role: Role | None, permission: OrganizationPermission, message: str = "not allowed"
) -> None:
    if not role_allows(role, permission):
        raise errors.NotAllowedError(message)


async def _lock_and_get_actor_role(
    conn: Conn, actor_id: uuid.UUID, organization_id: uuid.UUID
) -> Role:
    # Lock first: every check below then sees a membership list that cannot
    # change until this transaction ends. An unknown organization gives the
    # same answer as one the actor is not in, so ids cannot be probed.
    if not await repo.lock_organization(conn, organization_id):
        raise errors.NotAllowedError("not allowed")
    actor = await accounts_repo.get_user(conn, actor_id)
    role = await repo.get_role(conn, organization_id, actor_id)
    if actor is None or actor.status is not Status.ACTIVE or role is None:
        raise errors.NotAllowedError("not allowed")
    return role


async def _require_member(
    conn: Conn, organization_id: uuid.UUID, user_id: uuid.UUID
) -> Role:
    role = await repo.get_role(conn, organization_id, user_id)
    if role is None:
        raise errors.InvalidInputError("user is not a member")
    return role


async def _refuse_last_owner(conn: Conn, organization_id: uuid.UUID) -> None:
    if await repo.count_owners(conn, organization_id) <= 1:
        raise errors.LastOwnerError
