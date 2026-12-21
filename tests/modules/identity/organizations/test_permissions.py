"""The authorization model: which role may do what. Deny unless listed."""

import pytest

from cloud.modules.identity.models import Role
from cloud.modules.identity.permissions import (
    OrganizationPermission,
    PlatformPermission,
    platform_allows,
    role_allows,
)

# Written out here on purpose, apart from the code's own table: a change in
# permissions.py must show up as a deliberate change in this test as well.
ORGANIZATION_MATRIX: dict[OrganizationPermission, set[Role]] = {
    OrganizationPermission.MEMBERS_VIEW: {Role.OWNER, Role.ADMIN, Role.MEMBER},
    OrganizationPermission.MEMBERS_MANAGE: {Role.OWNER, Role.ADMIN},
    OrganizationPermission.OWNERS_MANAGE: {Role.OWNER},
    OrganizationPermission.GROUPS_MANAGE: {Role.OWNER, Role.ADMIN},
}
PLATFORM_ADMIN_ONLY = {
    PlatformPermission.USERS_MANAGE,
    PlatformPermission.ORGANIZATIONS_CREATE,
    PlatformPermission.CLIENTS_MANAGE,
}


def test_every_organization_permission_is_in_the_matrix() -> None:
    # A new permission without a row here fails, instead of going untested.
    assert set(OrganizationPermission) == set(ORGANIZATION_MATRIX)


def test_every_platform_permission_is_listed() -> None:
    assert set(PlatformPermission) == PLATFORM_ADMIN_ONLY


@pytest.mark.parametrize("permission", list(OrganizationPermission))
@pytest.mark.parametrize("role", list(Role))
def test_organization_roles_get_exactly_their_permissions(
    role: Role, permission: OrganizationPermission
) -> None:
    assert role_allows(role, permission) is (role in ORGANIZATION_MATRIX[permission])


@pytest.mark.parametrize("permission", list(OrganizationPermission))
def test_no_membership_means_no_permission(permission: OrganizationPermission) -> None:
    assert role_allows(None, permission) is False


@pytest.mark.parametrize("permission", list(PlatformPermission))
def test_platform_admins_have_the_platform_permissions(
    permission: PlatformPermission,
) -> None:
    assert platform_allows(is_platform_admin=True, permission=permission) is True


@pytest.mark.parametrize("permission", list(PlatformPermission))
def test_other_users_have_no_platform_permissions(
    permission: PlatformPermission,
) -> None:
    assert platform_allows(is_platform_admin=False, permission=permission) is False


def test_being_owner_of_an_organization_gives_no_platform_rights() -> None:
    # The two scopes never mix: an organization role is not a platform role.
    assert not any(
        platform_allows(is_platform_admin=False, permission=p)
        for p in PlatformPermission
    )
