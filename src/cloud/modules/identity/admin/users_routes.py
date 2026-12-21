"""/admin/users and /admin/organizations: for platform admins.

HTTP only: the service checks the rights on every action, and a refusal
is audited (web.denied).
"""

import uuid

from starlette.exceptions import HTTPException
from starlette.requests import Request
from starlette.responses import RedirectResponse, Response
from starlette.routing import Route

from cloud.core.auth import CurrentUser, current_user
from cloud.core.db import Pool
from cloud.modules.identity import errors
from cloud.modules.identity.accounts import service as accounts_service
from cloud.modules.identity.admin import service
from cloud.modules.identity.mfa import service as mfa_service
from cloud.modules.identity.models import Status
from cloud.modules.identity.organizations import service as organizations_service
from cloud.modules.identity.web import (
    MAX_NAME_INPUT,
    MAX_PASSWORD_INPUT,
    MAX_USERNAME_INPUT,
    NO_SUCH_USER,
    REAUTH_FAILED,
    TOO_MANY_ATTEMPTS,
    checked_form,
    client_ip,
    denied,
    page,
)

USER_NOT_CREATED = (
    "De gebruiker is niet aangemaakt. Gebruikersnaam: 3-32 tekens (a-z, 0-9,"
    " '.', '_' of '-'). Wachtwoord: minstens 12 tekens en niet makkelijk te raden."
)
USERNAME_TAKEN = "Deze gebruikersnaam bestaat al."
WEAK_NEW_LOGIN = (
    "Het nieuwe wachtwoord is niet ingesteld: minstens 12 tekens en niet"
    " makkelijk te raden."
)
INVALID_STATUS = "Kies actief of uitgeschakeld."
MAX_SLUG_INPUT = 100
ORGANIZATION_NOT_CREATED = (
    "De organisatie is niet aangemaakt. Korte naam: 2-40 tekens (a-z, 0-9 of"
    " '-'); naam: 1-100 tekens."
)
SLUG_TAKEN = "Deze korte naam bestaat al."


async def admin_users(request: Request) -> Response:
    actor = current_user(request)
    if actor is None:
        return RedirectResponse("/login", status_code=303)
    try:
        return await _users_page(request, actor)
    except errors.NotAllowedError:
        return await denied(request, actor, "identity.users_listed", None)


async def admin_create_user(request: Request) -> Response:
    actor = current_user(request)
    if actor is None:
        return RedirectResponse("/login", status_code=303)
    form = await checked_form(request)
    username, name = form.get("username"), form.get("display_name")
    password = form.get("password")
    if (
        not isinstance(username, str)
        or not isinstance(name, str)
        or not isinstance(password, str)
        or len(username) > MAX_USERNAME_INPUT
        or len(name) > MAX_NAME_INPUT
        or len(password) > MAX_PASSWORD_INPUT
    ):
        return await _create_failed(request, actor, USER_NOT_CREATED, 400)
    pool: Pool = request.state.db_pool
    try:
        # One transaction: a refused password leaves no user without one.
        async with pool.connection() as conn:
            user = await accounts_service.create_user(
                conn, actor.id, username=username, display_name=name
            )
            await accounts_service.set_password(conn, actor.id, user.id, password)
    except errors.NotAllowedError:
        return await denied(request, actor, "identity.user_created", None)
    except errors.ConflictError:
        return await _create_failed(request, actor, USERNAME_TAKEN, 409)
    except errors.InvalidInputError:
        return await _create_failed(request, actor, USER_NOT_CREATED, 400)
    return RedirectResponse(f"/admin/users/{user.id}", status_code=303)


async def admin_user(request: Request) -> Response:
    actor = current_user(request)
    if actor is None:
        return RedirectResponse("/login", status_code=303)
    target: uuid.UUID = request.path_params["user_id"]
    try:
        return await _user_page(request, actor, target)
    except errors.NotAllowedError:
        return await denied(request, actor, "identity.user_viewed", target)


async def admin_set_status(request: Request) -> Response:
    actor = current_user(request)
    if actor is None:
        return RedirectResponse("/login", status_code=303)
    target: uuid.UUID = request.path_params["user_id"]
    form = await checked_form(request)
    status = _parse_status(form.get("status"))
    admin_password = form.get("admin_password")
    attempted = (
        "identity.user_enabled" if status is Status.ACTIVE else "identity.user_disabled"
    )
    if status is None:
        return await _admin_form_failed(
            request, actor, target, attempted, INVALID_STATUS
        )
    if not isinstance(admin_password, str) or len(admin_password) > MAX_PASSWORD_INPUT:
        return await _admin_form_failed(
            request, actor, target, attempted, REAUTH_FAILED
        )
    pool: Pool = request.state.db_pool
    try:
        async with pool.connection() as conn:
            done = await service.set_user_status(
                conn, actor.id, target, status, admin_password, ip=client_ip(request)
            )
    except errors.IdentityError as error:
        return await _admin_action_failed(request, actor, target, attempted, error)
    return await _admin_action_done(request, actor, target, done)


async def admin_set_password(request: Request) -> Response:
    actor = current_user(request)
    if actor is None:
        return RedirectResponse("/login", status_code=303)
    target: uuid.UUID = request.path_params["user_id"]
    form = await checked_form(request)
    password, admin_password = form.get("password"), form.get("admin_password")
    attempted = "identity.password_set"
    if not isinstance(password, str) or len(password) > MAX_PASSWORD_INPUT:
        return await _admin_form_failed(
            request, actor, target, attempted, WEAK_NEW_LOGIN
        )
    if not isinstance(admin_password, str) or len(admin_password) > MAX_PASSWORD_INPUT:
        return await _admin_form_failed(
            request, actor, target, attempted, REAUTH_FAILED
        )
    pool: Pool = request.state.db_pool
    try:
        async with pool.connection() as conn:
            done = await service.admin_set_password(
                conn, actor.id, target, password, admin_password, ip=client_ip(request)
            )
    except errors.UnknownUserError:
        raise HTTPException(status_code=404) from None
    except errors.InvalidInputError:
        return await _admin_form_failed(
            request, actor, target, attempted, WEAK_NEW_LOGIN
        )
    except errors.IdentityError as error:
        return await _admin_action_failed(request, actor, target, attempted, error)
    return await _admin_action_done(request, actor, target, done)


async def admin_reset_mfa(request: Request) -> Response:
    actor = current_user(request)
    if actor is None:
        return RedirectResponse("/login", status_code=303)
    target: uuid.UUID = request.path_params["user_id"]
    form = await checked_form(request)
    admin_password = form.get("admin_password")
    attempted = "identity.mfa_reset"
    if not isinstance(admin_password, str) or len(admin_password) > MAX_PASSWORD_INPUT:
        return await _admin_form_failed(
            request, actor, target, attempted, REAUTH_FAILED
        )
    pool: Pool = request.state.db_pool
    try:
        async with pool.connection() as conn:
            done = await service.admin_reset_mfa(
                conn, actor.id, target, admin_password, ip=client_ip(request)
            )
    except errors.IdentityError as error:
        return await _admin_action_failed(request, actor, target, attempted, error)
    return await _admin_action_done(request, actor, target, done)


async def admin_organizations(request: Request) -> Response:
    actor = current_user(request)
    if actor is None:
        return RedirectResponse("/login", status_code=303)
    try:
        return await _organizations_admin_page(request, actor)
    except errors.NotAllowedError:
        return await denied(request, actor, "identity.organizations_listed", None)


async def admin_create_organization(request: Request) -> Response:
    actor = current_user(request)
    if actor is None:
        return RedirectResponse("/login", status_code=303)
    form = await checked_form(request)
    slug, name = form.get("slug"), form.get("name")
    owner = form.get("owner_username")
    if (
        not isinstance(slug, str)
        or not isinstance(name, str)
        or not isinstance(owner, str)
        or len(slug) > MAX_SLUG_INPUT
        or len(name) > MAX_NAME_INPUT
        or len(owner) > MAX_USERNAME_INPUT
    ):
        return await _organization_not_created(
            request, actor, ORGANIZATION_NOT_CREATED, 400
        )
    pool: Pool = request.state.db_pool
    try:
        async with pool.connection() as conn:
            await organizations_service.create_organization_with_owner(
                conn, actor.id, slug=slug, name=name, owner_username=owner
            )
    except errors.NotAllowedError:
        return await denied(request, actor, "identity.organization_created", None)
    except errors.ConflictError:
        return await _organization_not_created(request, actor, SLUG_TAKEN, 409)
    except errors.UnknownUserError:
        return await _organization_not_created(request, actor, NO_SUCH_USER, 400)
    except errors.InvalidInputError:
        return await _organization_not_created(
            request, actor, ORGANIZATION_NOT_CREATED, 400
        )
    return RedirectResponse("/admin/organizations", status_code=303)


async def _organization_not_created(
    request: Request, actor: CurrentUser, message: str, status_code: int
) -> Response:
    try:
        return await _organizations_admin_page(request, actor, message, status_code)
    except errors.NotAllowedError:
        return await denied(request, actor, "identity.organization_created", None)


async def _organizations_admin_page(
    request: Request,
    actor: CurrentUser,
    error: str | None = None,
    status_code: int = 200,
) -> Response:
    pool: Pool = request.state.db_pool
    async with pool.connection() as conn:
        found = await organizations_service.list_organizations(conn, actor.id)
    context = {"organizations": found, "error": error}
    return page(request, "admin_organizations.html", context, status_code=status_code)


async def _admin_action_done(
    request: Request, actor: CurrentUser, target: uuid.UUID, done: bool
) -> Response:
    if not done:
        return await _user_page(request, actor, target, REAUTH_FAILED, 400)
    return RedirectResponse(f"/admin/users/{target}", status_code=303)


async def _admin_action_failed(
    request: Request,
    actor: CurrentUser,
    target: uuid.UUID,
    attempted: str,
    error: errors.IdentityError,
) -> Response:
    if isinstance(error, errors.NotAllowedError):
        return await denied(request, actor, attempted, target)
    if isinstance(error, errors.TooManyAttemptsError):
        message = TOO_MANY_ATTEMPTS.format(seconds=error.retry_after)
        response = await _admin_form_failed(request, actor, target, attempted, message)
        response.status_code = 429
        response.headers["Retry-After"] = str(error.retry_after)
        return response
    if isinstance(error, errors.UnknownUserError):
        raise HTTPException(status_code=404)
    raise error


async def _admin_form_failed(
    request: Request,
    actor: CurrentUser,
    target: uuid.UUID,
    attempted: str,
    message: str,
) -> Response:
    try:
        return await _user_page(request, actor, target, message, 400)
    except errors.NotAllowedError:
        return await denied(request, actor, attempted, target)


async def _create_failed(
    request: Request, actor: CurrentUser, message: str, status_code: int
) -> Response:
    try:
        return await _users_page(request, actor, message, status_code)
    except errors.NotAllowedError:
        return await denied(request, actor, "identity.user_created", None)


async def _users_page(
    request: Request,
    actor: CurrentUser,
    error: str | None = None,
    status_code: int = 200,
) -> Response:
    pool: Pool = request.state.db_pool
    async with pool.connection() as conn:
        users = await service.list_users(conn, actor.id)
    context = {"users": users, "error": error}
    return page(request, "admin_users.html", context, status_code=status_code)


async def _user_page(
    request: Request,
    actor: CurrentUser,
    target: uuid.UUID,
    error: str | None = None,
    status_code: int = 200,
) -> Response:
    pool: Pool = request.state.db_pool
    async with pool.connection() as conn:
        try:
            user = await service.user_for_admin(conn, actor.id, target)
        except errors.UnknownUserError:
            raise HTTPException(status_code=404) from None
        has_mfa = await mfa_service.has_mfa(conn, user.id)
    context = {
        "user": user,
        "has_mfa": has_mfa,
        "is_self": user.id == actor.id,
        "error": error,
    }
    return page(request, "admin_user.html", context, status_code=status_code)


def _parse_status(value: object) -> Status | None:
    if not isinstance(value, str):
        return None
    try:
        return Status(value)
    except ValueError:
        return None


routes = [
    Route("/admin/users", admin_users, methods=["GET"]),
    Route("/admin/users", admin_create_user, methods=["POST"]),
    Route("/admin/users/{user_id:uuid}", admin_user, methods=["GET"]),
    Route("/admin/users/{user_id:uuid}/status", admin_set_status, methods=["POST"]),
    Route("/admin/users/{user_id:uuid}/password", admin_set_password, methods=["POST"]),
    Route("/admin/users/{user_id:uuid}/mfa-reset", admin_reset_mfa, methods=["POST"]),
    Route("/admin/organizations", admin_organizations, methods=["GET"]),
    Route("/admin/organizations", admin_create_organization, methods=["POST"]),
]
