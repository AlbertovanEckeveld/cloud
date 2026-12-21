"""/admin/clients: the apps that may log users in (OIDC), for platform admins.

HTTP only: the service checks the rights and the admin's password on
every change, and a refusal is audited (web.denied).
"""

import uuid
from dataclasses import dataclass

from starlette.datastructures import FormData
from starlette.exceptions import HTTPException
from starlette.requests import Request
from starlette.responses import RedirectResponse, Response
from starlette.routing import Route

from cloud.core.auth import CurrentUser, current_user
from cloud.core.db import Pool
from cloud.modules.identity import errors
from cloud.modules.identity.models import (
    ClientType,
    Group,
    OAuthClient,
    Organization,
    Role,
)
from cloud.modules.identity.oidc import service as oidc_service
from cloud.modules.identity.oidc.oauth_server import SCOPES_SUPPORTED
from cloud.modules.identity.web import (
    MAX_NAME_INPUT,
    MAX_PASSWORD_INPUT,
    REAUTH_FAILED,
    TOO_MANY_ATTEMPTS,
    checked_form,
    client_ip,
    denied,
    page,
)

# Ten URIs of at most 2000 characters, one per line (CR LF).
MAX_REDIRECT_URIS_INPUT = 10 * 2002
MAX_SCOPE_INPUT = 32
CLIENT_NOT_SAVED = (
    "De app is niet opgeslagen. Naam: 1-100 tekens. Redirect-URI's: 1 tot 10"
    " verschillende, één per regel, elk https (of http op 127.0.0.1 of [::1]),"
    " zonder '#', gebruikersnaam of hoofdletters in de host. Scopes: altijd openid."
    " Kies wie mag inloggen: iedereen, of een organisatie met een minimale rol."
    " Een vereiste groep en de scope groups alleen bij een app van een"
    " organisatie, en dan een groep van die organisatie."
)
EVERYONE = "everyone"
MAX_ACCESS_INPUT = 36  # a UUID
# csrf, name, redirect URIs, five scopes, first party, access, role, group,
# type, password.
MAX_CLIENT_FIELDS = 15
CONFIDENTIAL = "confidential"

# Organization, minimum role and required group.
type AccessRule = tuple[uuid.UUID | None, Role | None, uuid.UUID | None]


@dataclass(frozen=True, slots=True)
class ClientForm:
    """What the admin typed, shown again on an error: never the password."""

    name: str
    redirect_uris: tuple[str, ...]
    scopes: tuple[str, ...]
    first_party: bool
    # As typed: "" (not chosen yet), EVERYONE or an organization's id.
    access: str
    minimum_role: str
    required_group: str  # "" for none, or a group's id
    # Only read when creating: a client keeps its type.
    confidential: bool


async def admin_clients(request: Request) -> Response:
    actor = current_user(request)
    if actor is None:
        return RedirectResponse("/login", status_code=303)
    try:
        return await _clients_page(request, actor)
    except errors.NotAllowedError:
        return await _denied(request, actor, "identity.oauth_clients_listed", None)


async def admin_create_client(request: Request) -> Response:
    actor = current_user(request)
    if actor is None:
        return RedirectResponse("/login", status_code=303)
    attempted = "identity.oauth_client_created"
    parsed = _parse_client_form(await _checked_client_form(request))
    if parsed is None:
        return await _clients_page_or_denied(
            request, actor, attempted, CLIENT_NOT_SAVED, 400, None
        )
    form, admin_password = parsed
    rule = _access_rule(form)
    if rule is None:
        return await _clients_page_or_denied(
            request, actor, attempted, CLIENT_NOT_SAVED, 400, form
        )
    pool: Pool = request.state.db_pool
    try:
        async with pool.connection() as conn:
            created = await oidc_service.admin_create_client(
                conn,
                actor.id,
                name=form.name,
                redirect_uris=form.redirect_uris,
                scopes=form.scopes,
                first_party=form.first_party,
                organization_id=rule[0],
                minimum_role=rule[1],
                required_group_id=rule[2],
                confidential=form.confidential,
                admin_password=admin_password,
                ip=client_ip(request),
            )
    except errors.NotAllowedError:
        return await _denied(request, actor, attempted, None)
    except errors.TooManyAttemptsError as error:
        return _throttled(
            await _clients_page_or_denied(
                request, actor, attempted, _too_many(error), 429, form
            ),
            error,
        )
    except errors.InvalidInputError:
        return await _clients_page_or_denied(
            request, actor, attempted, CLIENT_NOT_SAVED, 400, form
        )
    if created is None:
        return await _clients_page_or_denied(
            request, actor, attempted, REAUTH_FAILED, 400, form
        )
    if created.secret is not None:
        # Shown once, in this answer (no-store): it is not kept anywhere.
        return await _client_page(
            request, actor, created.client.id, new_secret=created.secret
        )
    return RedirectResponse(f"/admin/clients/{created.client.id}", status_code=303)


async def admin_client(request: Request) -> Response:
    actor = current_user(request)
    if actor is None:
        return RedirectResponse("/login", status_code=303)
    target: uuid.UUID = request.path_params["client_id"]
    try:
        return await _client_page(request, actor, target)
    except errors.NotAllowedError:
        return await _denied(request, actor, "identity.oauth_client_viewed", target)


async def admin_update_client(request: Request) -> Response:
    actor = current_user(request)
    if actor is None:
        return RedirectResponse("/login", status_code=303)
    target: uuid.UUID = request.path_params["client_id"]
    attempted = "identity.oauth_client_updated"
    parsed = _parse_client_form(await _checked_client_form(request))
    if parsed is None:
        return await _client_page_or_denied(
            request, actor, target, attempted, CLIENT_NOT_SAVED, 400
        )
    form, admin_password = parsed
    rule = _access_rule(form)
    if rule is None:
        return await _client_page_or_denied(
            request, actor, target, attempted, CLIENT_NOT_SAVED, 400, form
        )
    pool: Pool = request.state.db_pool
    try:
        async with pool.connection() as conn:
            done = await oidc_service.admin_update_client(
                conn,
                actor.id,
                target,
                name=form.name,
                redirect_uris=form.redirect_uris,
                scopes=form.scopes,
                first_party=form.first_party,
                organization_id=rule[0],
                minimum_role=rule[1],
                required_group_id=rule[2],
                admin_password=admin_password,
                ip=client_ip(request),
            )
    except errors.IdentityError as error:
        return await _change_failed(request, actor, target, attempted, error, form)
    if not done:
        return await _client_page_or_denied(
            request, actor, target, attempted, REAUTH_FAILED, 400, form
        )
    return RedirectResponse(f"/admin/clients/{target}", status_code=303)


async def admin_rotate_secret(request: Request) -> Response:
    actor = current_user(request)
    if actor is None:
        return RedirectResponse("/login", status_code=303)
    target: uuid.UUID = request.path_params["client_id"]
    attempted = "identity.oauth_client_secret_rotated"
    admin_password = (await checked_form(request)).get("admin_password")
    if not isinstance(admin_password, str) or len(admin_password) > MAX_PASSWORD_INPUT:
        return await _client_page_or_denied(
            request, actor, target, attempted, REAUTH_FAILED, 400
        )
    pool: Pool = request.state.db_pool
    try:
        async with pool.connection() as conn:
            secret = await oidc_service.admin_rotate_secret(
                conn,
                actor.id,
                target,
                admin_password=admin_password,
                ip=client_ip(request),
            )
    except errors.IdentityError as error:
        return await _change_failed(request, actor, target, attempted, error, None)
    if secret is None:
        return await _client_page_or_denied(
            request, actor, target, attempted, REAUTH_FAILED, 400
        )
    return await _client_page(request, actor, target, new_secret=secret)


async def admin_delete_client(request: Request) -> Response:
    actor = current_user(request)
    if actor is None:
        return RedirectResponse("/login", status_code=303)
    target: uuid.UUID = request.path_params["client_id"]
    attempted = "identity.oauth_client_deleted"
    admin_password = (await checked_form(request)).get("admin_password")
    if not isinstance(admin_password, str) or len(admin_password) > MAX_PASSWORD_INPUT:
        return await _client_page_or_denied(
            request, actor, target, attempted, REAUTH_FAILED, 400
        )
    pool: Pool = request.state.db_pool
    try:
        async with pool.connection() as conn:
            done = await oidc_service.admin_delete_client(
                conn,
                actor.id,
                target,
                admin_password=admin_password,
                ip=client_ip(request),
            )
    except errors.IdentityError as error:
        return await _change_failed(request, actor, target, attempted, error, None)
    if not done:
        return await _client_page_or_denied(
            request, actor, target, attempted, REAUTH_FAILED, 400
        )
    return RedirectResponse("/admin/clients", status_code=303)


async def _checked_client_form(request: Request) -> FormData:
    # A bigger part than the default: up to ten redirect URIs in one field.
    return await checked_form(
        request, max_part_size=MAX_REDIRECT_URIS_INPUT, max_fields=MAX_CLIENT_FIELDS
    )


def _parse_client_form(form: FormData) -> tuple[ClientForm, str] | None:
    """Types and lengths only; the service checks what they mean."""
    name, uris = form.get("name"), form.get("redirect_uris")
    admin_password = form.get("admin_password")
    scopes = form.getlist("scope")
    access, role = form.get("access", ""), form.get("minimum_role", "")
    group = form.get("required_group", "")
    if (
        not isinstance(name, str)
        or not isinstance(uris, str)
        or not isinstance(admin_password, str)
        or not isinstance(access, str)
        or not isinstance(role, str)
        or not isinstance(group, str)
        or len(group) > MAX_ACCESS_INPUT
        or len(access) > MAX_ACCESS_INPUT
        or len(role) > MAX_ACCESS_INPUT
        or len(name) > MAX_NAME_INPUT
        or len(uris) > MAX_REDIRECT_URIS_INPUT
        or len(admin_password) > MAX_PASSWORD_INPUT
        or not all(isinstance(s, str) and len(s) <= MAX_SCOPE_INPUT for s in scopes)
    ):
        return None
    typed = ClientForm(
        name=name,
        # One per line; blank lines (a trailing newline) are not a URI.
        redirect_uris=tuple(line.strip() for line in uris.splitlines() if line.strip()),
        scopes=tuple(str(s) for s in scopes),
        first_party=form.get("first_party") == "on",
        access=access,
        minimum_role=role,
        required_group=group,
        confidential=form.get("client_type") == CONFIDENTIAL,
    )
    return typed, admin_password


def _access_rule(form: ClientForm) -> AccessRule | None:
    """None if no valid choice was made: there is no default on purpose."""
    try:
        group = uuid.UUID(form.required_group) if form.required_group else None
        if form.access == EVERYONE:
            return None, None, group  # a group here is refused by the service
        return uuid.UUID(form.access), Role(form.minimum_role), group
    except ValueError:
        return None


async def _change_failed(
    request: Request,
    actor: CurrentUser,
    target: uuid.UUID,
    attempted: str,
    error: errors.IdentityError,
    form: ClientForm | None,
) -> Response:
    if isinstance(error, errors.NotAllowedError):
        return await _denied(request, actor, attempted, target)
    if isinstance(error, oidc_service.UnknownClientError):
        raise HTTPException(status_code=404)
    if isinstance(error, errors.TooManyAttemptsError):
        response = await _client_page_or_denied(
            request, actor, target, attempted, _too_many(error), 429, form
        )
        return _throttled(response, error)
    if isinstance(error, errors.InvalidInputError):
        return await _client_page_or_denied(
            request, actor, target, attempted, CLIENT_NOT_SAVED, 400, form
        )
    raise error


async def _clients_page_or_denied(
    request: Request,
    actor: CurrentUser,
    attempted: str,
    error: str,
    status_code: int,
    form: ClientForm | None,
) -> Response:
    try:
        return await _clients_page(request, actor, error, status_code, form)
    except errors.NotAllowedError:
        return await _denied(request, actor, attempted, None)


async def _client_page_or_denied(
    request: Request,
    actor: CurrentUser,
    target: uuid.UUID,
    attempted: str,
    error: str,
    status_code: int,
    form: ClientForm | None = None,
) -> Response:
    try:
        return await _client_page(request, actor, target, error, status_code, form)
    except errors.NotAllowedError:
        return await _denied(request, actor, attempted, target)


async def _clients_page(
    request: Request,
    actor: CurrentUser,
    error: str | None = None,
    status_code: int = 200,
    form: ClientForm | None = None,
) -> Response:
    pool: Pool = request.state.db_pool
    async with pool.connection() as conn:
        clients = await oidc_service.list_clients(conn, actor.id)
        organizations = await oidc_service.organizations_for_clients(conn, actor.id)
        groups = await oidc_service.groups_for_clients(conn, actor.id)
    context = {
        "groups": _grouped(clients, organizations),
        "all_groups": _group_choices(groups, organizations),
        "organizations": organizations,
        "draft": form or _NEW_CLIENT,
        "scopes_supported": SCOPES_SUPPORTED,
        "roles": ROLES,
        "everyone": EVERYONE,
        "error": error,
    }
    return page(request, "admin_clients.html", context, status_code=status_code)


async def _client_page(
    request: Request,
    actor: CurrentUser,
    target: uuid.UUID,
    error: str | None = None,
    status_code: int = 200,
    form: ClientForm | None = None,
    new_secret: str | None = None,
) -> Response:
    pool: Pool = request.state.db_pool
    async with pool.connection() as conn:
        try:
            client = await oidc_service.client_for_admin(conn, actor.id, target)
        except oidc_service.UnknownClientError:
            raise HTTPException(status_code=404) from None
        organizations = await oidc_service.organizations_for_clients(conn, actor.id)
        groups = await oidc_service.groups_for_clients(conn, actor.id)
    names = {o.id: o.name for o in organizations}
    group_names = {g.id: g.name for g in groups}
    context = {
        "client": client,
        "organization_name": names.get(client.organization_id)
        if client.organization_id
        else None,
        "required_group_name": group_names.get(client.required_group_id)
        if client.required_group_id
        else None,
        "organizations": organizations,
        "all_groups": _group_choices(groups, organizations),
        "draft": form or _draft_of(client),
        "scopes_supported": SCOPES_SUPPORTED,
        "roles": ROLES,
        "everyone": EVERYONE,
        "new_secret": new_secret,
        "error": error,
    }
    return page(request, "admin_client.html", context, status_code=status_code)


async def _denied(
    request: Request, actor: CurrentUser, attempted: str, target: uuid.UUID | None
) -> Response:
    return await denied(request, actor, attempted, target, target_type="oauth_client")


def _too_many(error: errors.TooManyAttemptsError) -> str:
    return TOO_MANY_ATTEMPTS.format(seconds=error.retry_after)


def _throttled(response: Response, error: errors.TooManyAttemptsError) -> Response:
    response.headers["Retry-After"] = str(error.retry_after)
    return response


def _draft_of(client: OAuthClient) -> ClientForm:
    return ClientForm(
        name=client.name,
        redirect_uris=client.redirect_uris,
        scopes=tuple(client.scopes),
        first_party=client.first_party,
        access=EVERYONE
        if client.organization_id is None
        else str(client.organization_id),
        minimum_role="" if client.minimum_role is None else client.minimum_role,
        required_group=""
        if client.required_group_id is None
        else str(client.required_group_id),
        confidential=client.client_type is ClientType.CONFIDENTIAL,
    )


def _group_choices(
    groups: list[Group], organizations: list[Organization]
) -> list[tuple[str, str]]:
    """(id, "organization / group") for the select: which group of which."""
    names = {o.id: o.name for o in organizations}
    return [
        (str(g.id), f"{names.get(g.organization_id, '?')} / {g.name}") for g in groups
    ]


def _grouped(
    clients: list[OAuthClient], organizations: list[Organization]
) -> list[tuple[str, list[OAuthClient]]]:
    """For everyone first, then per organization; empty groups left out."""
    groups = [("Voor iedereen", [c for c in clients if c.organization_id is None])]
    for organization in organizations:
        bound = [c for c in clients if c.organization_id == organization.id]
        groups.append((organization.name, bound))
    return [(title, members) for title, members in groups if members]


# The scopes most apps need; the admin ticks offline_access on purpose.
_NEW_CLIENT = ClientForm(
    name="",
    redirect_uris=(),
    scopes=("openid", "profile", "email"),
    first_party=False,
    access="",  # no default: the admin chooses who may log in
    minimum_role=Role.MEMBER,
    required_group="",
    confidential=False,
)
ROLES = (
    (Role.MEMBER, "lid"),
    (Role.ADMIN, "beheerder"),
    (Role.OWNER, "eigenaar"),
)

routes = [
    Route("/admin/clients", admin_clients, methods=["GET"]),
    Route("/admin/clients", admin_create_client, methods=["POST"]),
    Route("/admin/clients/{client_id:uuid}", admin_client, methods=["GET"]),
    Route("/admin/clients/{client_id:uuid}", admin_update_client, methods=["POST"]),
    Route(
        "/admin/clients/{client_id:uuid}/delete", admin_delete_client, methods=["POST"]
    ),
    Route(
        "/admin/clients/{client_id:uuid}/secret", admin_rotate_secret, methods=["POST"]
    ),
]
