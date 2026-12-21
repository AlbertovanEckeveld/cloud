"""The authorization model: which role may do what; no SQL, no HTTP.

Two scopes that never mix: the platform (platform admins) and an
organization (owner, admin, member). Everything not listed here is denied.
The tables are code, not data, on purpose: a change of rights is then a
reviewed commit, and nobody can grant rights through the app itself.

Rules that depend on more than the role (the last owner stays, someone may
leave on their own) stay in organizations/service.py, next to the data they
need.
"""

from collections.abc import Mapping
from enum import StrEnum

from cloud.modules.identity.models import Role


class PlatformPermission(StrEnum):
    # Create users, set passwords, disable them, reset their MFA.
    USERS_MANAGE = "users.manage"
    ORGANIZATIONS_CREATE = "organizations.create"
    # Register, change and delete the apps that may log users in (OIDC).
    CLIENTS_MANAGE = "clients.manage"


class OrganizationPermission(StrEnum):
    MEMBERS_VIEW = "members.view"
    # Add and remove admins and members, and change their roles.
    MEMBERS_MANAGE = "members.manage"
    # The same for owners: only owners may touch owners.
    OWNERS_MANAGE = "owners.manage"
    # Create and delete groups, and put members in them or take them out.
    GROUPS_MANAGE = "groups.manage"


PLATFORM_ADMIN_PERMISSIONS: frozenset[PlatformPermission] = frozenset(
    PlatformPermission
)

ROLE_PERMISSIONS: Mapping[Role, frozenset[OrganizationPermission]] = {
    Role.OWNER: frozenset(
        {
            OrganizationPermission.MEMBERS_VIEW,
            OrganizationPermission.MEMBERS_MANAGE,
            OrganizationPermission.OWNERS_MANAGE,
            OrganizationPermission.GROUPS_MANAGE,
        }
    ),
    Role.ADMIN: frozenset(
        {
            OrganizationPermission.MEMBERS_VIEW,
            OrganizationPermission.MEMBERS_MANAGE,
            OrganizationPermission.GROUPS_MANAGE,
        }
    ),
    Role.MEMBER: frozenset({OrganizationPermission.MEMBERS_VIEW}),
}


def platform_allows(*, is_platform_admin: bool, permission: PlatformPermission) -> bool:
    return is_platform_admin and permission in PLATFORM_ADMIN_PERMISSIONS


def role_allows(role: Role | None, permission: OrganizationPermission) -> bool:
    """None (not a member) is allowed nothing."""
    if role is None:
        return False
    return permission in ROLE_PERMISSIONS.get(role, frozenset())


# Each role can do what the ones after it can (ROLE_PERMISSIONS above).
_ROLE_RANK: Mapping[Role, int] = {Role.MEMBER: 1, Role.ADMIN: 2, Role.OWNER: 3}


def role_at_least(role: Role | None, minimum: Role) -> bool:
    """None (not a member) is never enough."""
    return role is not None and _ROLE_RANK[role] >= _ROLE_RANK[minimum]
