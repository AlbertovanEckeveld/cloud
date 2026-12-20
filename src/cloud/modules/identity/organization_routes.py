"""/organizations: one's own organizations and their member lists.

HTTP only: the service checks the role on every action.
"""

import uuid
from collections.abc import Awaitable, Callable
from typing import NoReturn

from starlette.exceptions import HTTPException
from starlette.requests import Request
from starlette.responses import RedirectResponse, Response
from starlette.routing import Route

from cloud.core.auth import CurrentUser, current_user
from cloud.core.db import Pool
from cloud.modules.identity import service
from cloud.modules.identity.models import Role
from cloud.modules.identity.permissions import OrganizationPermission, role_allows
from cloud.modules.identity.web import (
    MAX_USERNAME_INPUT,
    NO_SUCH_USER,
    checked_form,
    denied,
    page,
)

LAST_OWNER = (
    "De laatste eigenaar kan niet weg of een andere rol krijgen. Maak eerst"
    " iemand anders eigenaar."
)
ALREADY_MEMBER = "Deze gebruiker is al lid."
NOT_A_MEMBER = "Deze gebruiker is geen lid."
INVALID_MEMBER_INPUT = "Vul een gebruikersnaam in en kies een rol."

# One change to the member list, run once the actor is known to be a member.
type MemberAction = Callable[[service.Conn, uuid.UUID], Awaitable[None]]


async def organizations(request: Request) -> Response:
    user = current_user(request)
    if user is None:
        return RedirectResponse("/login", status_code=303)
    pool: Pool = request.state.db_pool
    async with pool.connection() as conn:
        memberships = await service.my_organizations(conn, user.id)
    return page(request, "organizations.html", {"memberships": memberships})


async def organization_page(request: Request) -> Response:
    actor = current_user(request)
    if actor is None:
        return RedirectResponse("/login", status_code=303)
    return await _members_page(request, actor, "identity.members_listed")


async def member_add(request: Request) -> Response:
    actor = current_user(request)
    if actor is None:
        return RedirectResponse("/login", status_code=303)
    form = await checked_form(request)
    username, role = form.get("username"), _parse_role(form.get("role"))
    attempted = "identity.member_added"
    if (
        role is None
        or not isinstance(username, str)
        or len(username) > MAX_USERNAME_INPUT
    ):
        return await _members_page(request, actor, attempted, INVALID_MEMBER_INPUT, 400)

    async def add(conn: service.Conn, organization_id: uuid.UUID) -> None:
        await service.add_member_by_username(
            conn, actor.id, organization_id, username, role
        )

    done = f"/organizations/{request.path_params['slug']}"
    return await _member_action(request, actor, attempted, add, done)


async def member_change_role(request: Request) -> Response:
    actor = current_user(request)
    if actor is None:
        return RedirectResponse("/login", status_code=303)
    target: uuid.UUID = request.path_params["user_id"]
    form = await checked_form(request)
    role = _parse_role(form.get("role"))
    attempted = "identity.member_role_changed"
    if role is None:
        return await _members_page(request, actor, attempted, INVALID_MEMBER_INPUT, 400)

    async def change(conn: service.Conn, organization_id: uuid.UUID) -> None:
        await service.change_role(conn, actor.id, organization_id, target, role)

    done = f"/organizations/{request.path_params['slug']}"
    return await _member_action(request, actor, attempted, change, done)


async def member_remove(request: Request) -> Response:
    actor = current_user(request)
    if actor is None:
        return RedirectResponse("/login", status_code=303)
    target: uuid.UUID = request.path_params["user_id"]
    await checked_form(request)

    async def remove(conn: service.Conn, organization_id: uuid.UUID) -> None:
        await service.remove_member(conn, actor.id, organization_id, target)

    # Whoever leaves can no longer see the organization's page.
    done = (
        "/organizations"
        if target == actor.id
        else f"/organizations/{request.path_params['slug']}"
    )
    return await _member_action(request, actor, "identity.member_removed", remove, done)


async def _member_action(
    request: Request,
    actor: CurrentUser,
    attempted: str,
    action: MemberAction,
    done: str,
) -> Response:
    slug: str = request.path_params["slug"]
    pool: Pool = request.state.db_pool
    organization_id = None
    try:
        async with pool.connection() as conn:
            membership = await service.organization_for_member(conn, actor.id, slug)
            organization_id = membership.organization.id
            await action(conn, organization_id)
    except service.UnknownOrganizationError as error:
        return await _organization_not_found(request, actor, attempted, error)
    except service.LastOwnerError:
        return await _members_page(request, actor, attempted, LAST_OWNER, 400)
    except service.NotAllowedError:
        return await denied(
            request, actor, attempted, organization_id, target_type="organization"
        )
    except service.ConflictError:
        return await _members_page(request, actor, attempted, ALREADY_MEMBER, 409)
    except service.UnknownUserError:
        return await _members_page(request, actor, attempted, NO_SUCH_USER, 400)
    except service.InvalidInputError:
        return await _members_page(request, actor, attempted, NOT_A_MEMBER, 400)
    return RedirectResponse(done, status_code=303)


async def _members_page(
    request: Request,
    actor: CurrentUser,
    attempted: str,
    error: str | None = None,
    status_code: int = 200,
) -> Response:
    slug: str = request.path_params["slug"]
    pool: Pool = request.state.db_pool
    try:
        async with pool.connection() as conn:
            membership = await service.organization_for_member(conn, actor.id, slug)
            members = await service.list_members(
                conn, actor.id, membership.organization.id
            )
    except service.UnknownOrganizationError as unknown:
        return await _organization_not_found(request, actor, attempted, unknown)
    role = membership.role
    # Only which forms to show: the service checks every action again.
    context = {
        "organization": membership.organization,
        "role": role,
        "members": members,
        "actor_id": actor.id,
        "can_manage": role_allows(role, OrganizationPermission.MEMBERS_MANAGE),
        "can_manage_owners": role_allows(role, OrganizationPermission.OWNERS_MANAGE),
        "error": error,
    }
    return page(request, "organization.html", context, status_code=status_code)


async def _organization_not_found(
    request: Request,
    actor: CurrentUser,
    attempted: str,
    error: service.UnknownOrganizationError,
) -> NoReturn:
    # The same 404 for "does not exist" and "not yours"; only an attempt on a
    # real organization is worth an audit event.
    if error.organization_id is not None:
        await denied(
            request,
            actor,
            attempted,
            error.organization_id,
            target_type="organization",
            status_code=404,
        )
    raise HTTPException(status_code=404)


def _parse_role(value: object) -> Role | None:
    if not isinstance(value, str):
        return None
    try:
        return Role(value)
    except ValueError:
        return None


routes = [
    Route("/organizations", organizations, methods=["GET"]),
    Route("/organizations/{slug}", organization_page, methods=["GET"]),
    Route("/organizations/{slug}/members", member_add, methods=["POST"]),
    Route(
        "/organizations/{slug}/members/{user_id:uuid}/role",
        member_change_role,
        methods=["POST"],
    ),
    Route(
        "/organizations/{slug}/members/{user_id:uuid}/remove",
        member_remove,
        methods=["POST"],
    ),
]
