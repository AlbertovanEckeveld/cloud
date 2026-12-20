"""Login, logout and the home page: HTTP only, the rules are in service.py."""

import ipaddress
import uuid
from collections.abc import Awaitable, Callable, Mapping
from datetime import timedelta
from ipaddress import IPv4Address, IPv6Address
from pathlib import Path
from typing import NoReturn

from markupsafe import Markup
from starlette.datastructures import FormData
from starlette.exceptions import HTTPException
from starlette.requests import Request
from starlette.responses import JSONResponse, RedirectResponse, Response
from starlette.routing import Mount, Route
from starlette.staticfiles import StaticFiles
from starlette.templating import Jinja2Templates

from cloud.core.auth import SESSION_COOKIE, CurrentUser, current_user
from cloud.core.config import Secret
from cloud.core.csrf import CSRF_FIELD, csrf_token, csrf_valid, set_csrf_cookie
from cloud.core.db import Pool
from cloud.modules.identity import passkeys, service, totp
from cloud.modules.identity.models import Role, Status
from cloud.modules.identity.permissions import OrganizationPermission, role_allows

templates = Jinja2Templates(directory=Path(__file__).parent / "templates")

MAX_USERNAME_INPUT = 100
MAX_PASSWORD_INPUT = 1024
# Same text for every failure: it must not tell which part was wrong.
LOGIN_FAILED = "Gebruikersnaam of wachtwoord onjuist."
TOO_MANY_ATTEMPTS = (
    "Te veel mislukte pogingen. Probeer het over {seconds} seconden opnieuw."
)
MAX_CODE_INPUT = 20
WRONG_CODE = "De code klopt niet. Probeer het opnieuw."
REAUTH_FAILED = "Het wachtwoord klopt niet."
PASSKEY_FAILED = "De passkey kon niet worden gecontroleerd. Probeer het opnieuw."
PASSKEY_EXISTS = "Deze passkey is al toegevoegd."
REMOVE_FAILED = "De passkey kon niet worden verwijderd: klopt het wachtwoord?"
MAX_UUID_INPUT = 36
LOG_IN_AGAIN = "Log opnieuw in."
DISABLE_FAILED = "Het wachtwoord of de code klopt niet."
LOGIN_EXPIRED = "Inloggen is verlopen. Log opnieuw in."
# __Host-: Secure, Path=/ and no Domain enforced by the browser, like the
# session cookie. Holds the challenge between password and code.
MFA_COOKIE = "__Host-mfa"
MFA_COOKIE_MAX_AGE = int(service.CHALLENGE_LIFETIME.total_seconds())
# The browser's claim to a passkey login challenge (like __Host-mfa).
PASSKEY_COOKIE = "__Host-passkey"
PASSKEY_LOGIN_FAILED = "Inloggen met deze passkey is niet gelukt."
# Where a platform admin without MFA is held, and the only pages they can
# reach until it is set up (see core.auth.AuthMiddleware).
MFA_SETUP_URL = "/account/mfa"
MFA_SETUP_PATHS = frozenset(
    {
        "/account/mfa",
        "/account/mfa/setup",
        "/account/mfa/confirm",
        "/account/passkeys/options",
        "/account/passkeys",
        "/static/identity/passkeys.js",
        "/logout",
    }
)
COOKIE_MAX_AGE = int(timedelta(days=30).total_seconds())
MAX_NAME_INPUT = 200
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
NO_SUCH_USER = "Er is geen gebruiker met deze naam."
LAST_OWNER = (
    "De laatste eigenaar kan niet weg of een andere rol krijgen. Maak eerst"
    " iemand anders eigenaar."
)
ALREADY_MEMBER = "Deze gebruiker is al lid."
NOT_A_MEMBER = "Deze gebruiker is geen lid."
INVALID_MEMBER_INPUT = "Vul een gebruikersnaam in en kies een rol."

# One change to the member list, run once the actor is known to be a member.
type MemberAction = Callable[[service.Conn, uuid.UUID], Awaitable[None]]


async def home(request: Request) -> Response:
    user = current_user(request)
    if user is None:
        return RedirectResponse("/login", status_code=303)
    return _page(request, "home.html", {"user": user})


async def login_page(request: Request) -> Response:
    if current_user(request) is not None:
        return RedirectResponse("/", status_code=303)
    return _page(request, "login.html", {"error": None})


async def login_submit(request: Request) -> Response:
    form = await _checked_form(request)
    username = form.get("username")
    password = form.get("password")
    if (
        not isinstance(username, str)
        or not isinstance(password, str)
        or len(username) > MAX_USERNAME_INPUT
        or len(password) > MAX_PASSWORD_INPUT
    ):
        return _page(request, "login.html", {"error": LOGIN_FAILED}, status_code=400)

    pool: Pool = request.state.db_pool
    try:
        async with pool.connection() as conn:
            result = await service.login(
                conn,
                username,
                password,
                ip=_client_ip(request),
                user_agent=request.headers.get("user-agent", ""),
                previous_token=request.cookies.get(SESSION_COOKIE),
            )
    except service.TooManyAttemptsError as error:
        return _too_many_attempts(request, "login.html", error)
    if result is None:
        return _page(request, "login.html", {"error": LOGIN_FAILED}, status_code=400)
    if isinstance(result, service.MfaChallenge):
        response = RedirectResponse("/login/mfa", status_code=303)
        _set_cookie(response, MFA_COOKIE, result.challenge_token, MFA_COOKIE_MAX_AGE)
        return response
    return _logged_in(result)


async def login_mfa_page(request: Request) -> Response:
    if current_user(request) is not None:
        return RedirectResponse("/", status_code=303)
    if not request.cookies.get(MFA_COOKIE):
        return RedirectResponse("/login", status_code=303)
    return _page(request, "login_mfa.html", {"error": None})


async def login_mfa_submit(request: Request) -> Response:
    form = await _checked_form(request)
    code = form.get("code")
    challenge = request.cookies.get(MFA_COOKIE, "")
    if not isinstance(code, str) or len(code) > MAX_CODE_INPUT:
        return _page(request, "login_mfa.html", {"error": WRONG_CODE}, status_code=400)
    pool: Pool = request.state.db_pool
    try:
        async with pool.connection() as conn:
            result = await service.complete_mfa(
                conn,
                _mfa_key(request),
                challenge,
                code,
                ip=_client_ip(request),
                user_agent=request.headers.get("user-agent", ""),
            )
    except service.ChallengeExpiredError:
        response = _page(
            request, "login.html", {"error": LOGIN_EXPIRED}, status_code=400
        )
        _delete_cookie(response, MFA_COOKIE)
        return response
    except service.TooManyAttemptsError as error:
        return _too_many_attempts(request, "login_mfa.html", error)
    if result is None:
        return _page(request, "login_mfa.html", {"error": WRONG_CODE}, status_code=400)
    response = _logged_in(result)
    _delete_cookie(response, MFA_COOKIE)
    return response


async def passkey_login_options(request: Request) -> Response:
    await _checked_form(request)
    pool: Pool = request.state.db_pool
    async with pool.connection() as conn:
        started = await service.begin_passkey_login(conn, _relying_party(request))
    response = Response(started.options, media_type="application/json")
    response.headers["Cache-Control"] = "no-store"
    _set_cookie(response, PASSKEY_COOKIE, started.token, MFA_COOKIE_MAX_AGE)
    return response


async def passkey_login(request: Request) -> Response:
    form = await _checked_form(request, max_part_size=passkeys.MAX_RESPONSE_LENGTH + 1)
    answer = form.get("response")
    if not isinstance(answer, str):
        return _json({"error": PASSKEY_LOGIN_FAILED}, status_code=400)
    pool: Pool = request.state.db_pool
    try:
        async with pool.connection() as conn:
            result = await service.complete_passkey_login(
                conn,
                _relying_party(request),
                request.cookies.get(PASSKEY_COOKIE, ""),
                answer,
                ip=_client_ip(request),
                user_agent=request.headers.get("user-agent", ""),
                previous_token=request.cookies.get(SESSION_COOKIE),
            )
    except service.ChallengeExpiredError:
        response = _json({"error": LOGIN_EXPIRED}, status_code=400)
        _delete_cookie(response, PASSKEY_COOKIE)
        return response
    except service.TooManyAttemptsError as error:
        message = TOO_MANY_ATTEMPTS.format(seconds=error.retry_after)
        response = _json({"error": message}, status_code=429)
        response.headers["Retry-After"] = str(error.retry_after)
        return response
    if result is None:
        return _json({"error": PASSKEY_LOGIN_FAILED}, status_code=400)
    response = _json({"ok": True})
    _set_cookie(response, SESSION_COOKIE, result.token, COOKIE_MAX_AGE)
    _delete_cookie(response, PASSKEY_COOKIE)
    return response


def _logged_in(result: service.LoginResult) -> Response:
    # Redirect to a fixed page, never to a URL from the request (open redirect).
    response = RedirectResponse("/", status_code=303)
    _set_cookie(response, SESSION_COOKIE, result.token, COOKIE_MAX_AGE)
    return response


def _too_many_attempts(
    request: Request, template: str, error: service.TooManyAttemptsError
) -> Response:
    message = TOO_MANY_ATTEMPTS.format(seconds=error.retry_after)
    response = _page(request, template, {"error": message}, status_code=429)
    response.headers["Retry-After"] = str(error.retry_after)
    return response


def _set_cookie(response: Response, name: str, value: str, max_age: int) -> None:
    response.set_cookie(
        name,
        value,
        max_age=max_age,
        path="/",
        secure=True,
        httponly=True,
        samesite="lax",
    )


def _delete_cookie(response: Response, name: str) -> None:
    # Secure is required: a browser only removes a __Host- cookie with it.
    response.delete_cookie(name, path="/", secure=True, httponly=True)


async def logout(request: Request) -> Response:
    await _checked_form(request)
    token = request.cookies.get(SESSION_COOKIE)
    if token:
        pool: Pool = request.state.db_pool
        async with pool.connection() as conn:
            await service.logout(conn, token)
    response = RedirectResponse("/login", status_code=303)
    _delete_cookie(response, SESSION_COOKIE)
    return response


async def mfa_status(request: Request) -> Response:
    user = current_user(request)
    if user is None:
        return RedirectResponse("/login", status_code=303)
    return await _mfa_status_page(request, user)


async def mfa_setup(request: Request) -> Response:
    user = current_user(request)
    if user is None:
        return RedirectResponse("/login", status_code=303)
    await _checked_form(request)
    pool: Pool = request.state.db_pool
    async with pool.connection() as conn:
        try:
            enrollment = await service.begin_totp(conn, _mfa_key(request), user.id)
        except service.ConflictError:
            return RedirectResponse("/account/mfa", status_code=303)
    return _setup_page(request, enrollment)


async def mfa_confirm(request: Request) -> Response:
    user = current_user(request)
    if user is None:
        return RedirectResponse("/login", status_code=303)
    form = await _checked_form(request)
    code = form.get("code")
    pool: Pool = request.state.db_pool
    async with pool.connection() as conn:
        if isinstance(code, str) and len(code) <= MAX_CODE_INPUT:
            try:
                codes = await service.confirm_totp(
                    conn, _mfa_key(request), user.id, code
                )
                return _page(request, "recovery_codes.html", {"codes": codes})
            except service.InvalidInputError:
                pass
        pending = await service.pending_totp(conn, _mfa_key(request), user.id)
    if pending is None:
        return await _mfa_status_page(request, user, error=WRONG_CODE)
    return _setup_page(request, pending, error=WRONG_CODE)


async def new_recovery_codes(request: Request) -> Response:
    user = current_user(request)
    if user is None:
        return RedirectResponse("/login", status_code=303)
    form = await _checked_form(request)
    password = form.get("password")
    if not isinstance(password, str) or len(password) > MAX_PASSWORD_INPUT:
        return await _mfa_status_page(request, user, error=REAUTH_FAILED)
    pool: Pool = request.state.db_pool
    try:
        async with pool.connection() as conn:
            codes = await service.regenerate_recovery_codes(
                conn, user.id, password, ip=_client_ip(request)
            )
    except service.InvalidInputError:
        return RedirectResponse("/account/mfa", status_code=303)
    except service.TooManyAttemptsError as error:
        return await _throttled_status_page(request, user, error)
    if codes is None:
        return await _mfa_status_page(request, user, error=REAUTH_FAILED)
    return _page(request, "recovery_codes.html", {"codes": codes})


async def mfa_disable(request: Request) -> Response:
    user = current_user(request)
    if user is None:
        return RedirectResponse("/login", status_code=303)
    form = await _checked_form(request)
    password, code = form.get("password"), form.get("code")
    if (
        not isinstance(password, str)
        or not isinstance(code, str)
        or len(password) > MAX_PASSWORD_INPUT
        or len(code) > MAX_CODE_INPUT
    ):
        return await _mfa_status_page(request, user, error=DISABLE_FAILED)
    pool: Pool = request.state.db_pool
    try:
        async with pool.connection() as conn:
            done = await service.disable_totp(
                conn, _mfa_key(request), user.id, password, code, ip=_client_ip(request)
            )
    except service.InvalidInputError:
        return RedirectResponse("/account/mfa", status_code=303)
    except service.TooManyAttemptsError as error:
        return await _throttled_status_page(request, user, error)
    if not done:
        return await _mfa_status_page(request, user, error=DISABLE_FAILED)
    return RedirectResponse("/account/mfa", status_code=303)


async def passkey_options(request: Request) -> Response:
    user = current_user(request)
    if user is None:
        return _json({"error": LOG_IN_AGAIN}, status_code=401)
    form = await _checked_form(request)
    password = form.get("password")
    if not isinstance(password, str) or len(password) > MAX_PASSWORD_INPUT:
        return _json({"error": REAUTH_FAILED}, status_code=400)
    pool: Pool = request.state.db_pool
    try:
        async with pool.connection() as conn:
            options = await service.begin_passkey(
                conn, _relying_party(request), user.id, password, ip=_client_ip(request)
            )
    except service.TooManyAttemptsError as error:
        message = TOO_MANY_ATTEMPTS.format(seconds=error.retry_after)
        response = _json({"error": message}, status_code=429)
        response.headers["Retry-After"] = str(error.retry_after)
        return response
    if options is None:
        return _json({"error": REAUTH_FAILED}, status_code=400)
    response = Response(options, media_type="application/json")
    response.headers["Cache-Control"] = "no-store"
    return response


async def passkey_add(request: Request) -> Response:
    user = current_user(request)
    if user is None:
        return _json({"error": LOG_IN_AGAIN}, status_code=401)
    form = await _checked_form(request, max_part_size=passkeys.MAX_RESPONSE_LENGTH + 1)
    name, answer = form.get("name"), form.get("response")
    if not isinstance(name, str) or not isinstance(answer, str):
        return _json({"error": PASSKEY_FAILED}, status_code=400)
    pool: Pool = request.state.db_pool
    try:
        async with pool.connection() as conn:
            await service.finish_passkey(
                conn, _relying_party(request), user.id, name, answer
            )
    except service.ConflictError:
        return _json({"error": PASSKEY_EXISTS}, status_code=409)
    except service.InvalidInputError:
        return _json({"error": PASSKEY_FAILED}, status_code=400)
    return _json({"ok": True})


async def passkey_remove(request: Request) -> Response:
    user = current_user(request)
    if user is None:
        return RedirectResponse("/login", status_code=303)
    form = await _checked_form(request)
    raw_id, password = form.get("passkey_id"), form.get("password")
    passkey_id = _parse_uuid(raw_id)
    if (
        passkey_id is None
        or not isinstance(password, str)
        or len(password) > MAX_PASSWORD_INPUT
    ):
        return await _mfa_status_page(request, user, error=REMOVE_FAILED)
    pool: Pool = request.state.db_pool
    try:
        async with pool.connection() as conn:
            removed = await service.remove_passkey(
                conn, user.id, passkey_id, password, ip=_client_ip(request)
            )
    except service.InvalidInputError:
        return await _mfa_status_page(request, user, error=REMOVE_FAILED)
    except service.TooManyAttemptsError as error:
        return await _throttled_status_page(request, user, error)
    if not removed:
        return await _mfa_status_page(request, user, error=REMOVE_FAILED)
    return RedirectResponse("/account/mfa", status_code=303)


# --- /admin/users: platform admins (the service checks the rights) --------


async def admin_users(request: Request) -> Response:
    actor = current_user(request)
    if actor is None:
        return RedirectResponse("/login", status_code=303)
    try:
        return await _users_page(request, actor)
    except service.NotAllowedError:
        return await _denied(request, actor, "identity.users_listed", None)


async def admin_create_user(request: Request) -> Response:
    actor = current_user(request)
    if actor is None:
        return RedirectResponse("/login", status_code=303)
    form = await _checked_form(request)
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
            user = await service.create_user(
                conn, actor.id, username=username, display_name=name
            )
            await service.set_password(conn, actor.id, user.id, password)
    except service.NotAllowedError:
        return await _denied(request, actor, "identity.user_created", None)
    except service.ConflictError:
        return await _create_failed(request, actor, USERNAME_TAKEN, 409)
    except service.InvalidInputError:
        return await _create_failed(request, actor, USER_NOT_CREATED, 400)
    return RedirectResponse(f"/admin/users/{user.id}", status_code=303)


async def admin_user(request: Request) -> Response:
    actor = current_user(request)
    if actor is None:
        return RedirectResponse("/login", status_code=303)
    target: uuid.UUID = request.path_params["user_id"]
    try:
        return await _user_page(request, actor, target)
    except service.NotAllowedError:
        return await _denied(request, actor, "identity.user_viewed", target)


async def admin_set_status(request: Request) -> Response:
    actor = current_user(request)
    if actor is None:
        return RedirectResponse("/login", status_code=303)
    target: uuid.UUID = request.path_params["user_id"]
    form = await _checked_form(request)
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
                conn, actor.id, target, status, admin_password, ip=_client_ip(request)
            )
    except service.IdentityError as error:
        return await _admin_action_failed(request, actor, target, attempted, error)
    return await _admin_action_done(request, actor, target, done)


async def admin_set_password(request: Request) -> Response:
    actor = current_user(request)
    if actor is None:
        return RedirectResponse("/login", status_code=303)
    target: uuid.UUID = request.path_params["user_id"]
    form = await _checked_form(request)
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
                conn, actor.id, target, password, admin_password, ip=_client_ip(request)
            )
    except service.UnknownUserError:
        raise HTTPException(status_code=404) from None
    except service.InvalidInputError:
        return await _admin_form_failed(
            request, actor, target, attempted, WEAK_NEW_LOGIN
        )
    except service.IdentityError as error:
        return await _admin_action_failed(request, actor, target, attempted, error)
    return await _admin_action_done(request, actor, target, done)


async def admin_reset_mfa(request: Request) -> Response:
    actor = current_user(request)
    if actor is None:
        return RedirectResponse("/login", status_code=303)
    target: uuid.UUID = request.path_params["user_id"]
    form = await _checked_form(request)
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
                conn, actor.id, target, admin_password, ip=_client_ip(request)
            )
    except service.IdentityError as error:
        return await _admin_action_failed(request, actor, target, attempted, error)
    return await _admin_action_done(request, actor, target, done)


async def admin_organizations(request: Request) -> Response:
    actor = current_user(request)
    if actor is None:
        return RedirectResponse("/login", status_code=303)
    try:
        return await _organizations_admin_page(request, actor)
    except service.NotAllowedError:
        return await _denied(request, actor, "identity.organizations_listed", None)


async def admin_create_organization(request: Request) -> Response:
    actor = current_user(request)
    if actor is None:
        return RedirectResponse("/login", status_code=303)
    form = await _checked_form(request)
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
            await service.create_organization_with_owner(
                conn, actor.id, slug=slug, name=name, owner_username=owner
            )
    except service.NotAllowedError:
        return await _denied(request, actor, "identity.organization_created", None)
    except service.ConflictError:
        return await _organization_not_created(request, actor, SLUG_TAKEN, 409)
    except service.UnknownUserError:
        return await _organization_not_created(request, actor, NO_SUCH_USER, 400)
    except service.InvalidInputError:
        return await _organization_not_created(
            request, actor, ORGANIZATION_NOT_CREATED, 400
        )
    return RedirectResponse("/admin/organizations", status_code=303)


async def organizations(request: Request) -> Response:
    user = current_user(request)
    if user is None:
        return RedirectResponse("/login", status_code=303)
    pool: Pool = request.state.db_pool
    async with pool.connection() as conn:
        memberships = await service.my_organizations(conn, user.id)
    return _page(request, "organizations.html", {"memberships": memberships})


async def organization_page(request: Request) -> Response:
    actor = current_user(request)
    if actor is None:
        return RedirectResponse("/login", status_code=303)
    return await _members_page(request, actor, "identity.members_listed")


async def member_add(request: Request) -> Response:
    actor = current_user(request)
    if actor is None:
        return RedirectResponse("/login", status_code=303)
    form = await _checked_form(request)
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
    form = await _checked_form(request)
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
    await _checked_form(request)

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
        return await _denied(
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
    return _page(request, "organization.html", context, status_code=status_code)


async def _organization_not_found(
    request: Request,
    actor: CurrentUser,
    attempted: str,
    error: service.UnknownOrganizationError,
) -> NoReturn:
    # The same 404 for "does not exist" and "not yours"; only an attempt on a
    # real organization is worth an audit event.
    if error.organization_id is not None:
        await _denied(
            request,
            actor,
            attempted,
            error.organization_id,
            target_type="organization",
            status_code=404,
        )
    raise HTTPException(status_code=404)


async def _organization_not_created(
    request: Request, actor: CurrentUser, message: str, status_code: int
) -> Response:
    try:
        return await _organizations_admin_page(request, actor, message, status_code)
    except service.NotAllowedError:
        return await _denied(request, actor, "identity.organization_created", None)


async def _organizations_admin_page(
    request: Request,
    actor: CurrentUser,
    error: str | None = None,
    status_code: int = 200,
) -> Response:
    pool: Pool = request.state.db_pool
    async with pool.connection() as conn:
        found = await service.list_organizations(conn, actor.id)
    context = {"organizations": found, "error": error}
    return _page(request, "admin_organizations.html", context, status_code=status_code)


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
    error: service.IdentityError,
) -> Response:
    if isinstance(error, service.NotAllowedError):
        return await _denied(request, actor, attempted, target)
    if isinstance(error, service.TooManyAttemptsError):
        message = TOO_MANY_ATTEMPTS.format(seconds=error.retry_after)
        response = await _admin_form_failed(request, actor, target, attempted, message)
        response.status_code = 429
        response.headers["Retry-After"] = str(error.retry_after)
        return response
    if isinstance(error, service.UnknownUserError):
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
    except service.NotAllowedError:
        return await _denied(request, actor, attempted, target)


async def _create_failed(
    request: Request, actor: CurrentUser, message: str, status_code: int
) -> Response:
    try:
        return await _users_page(request, actor, message, status_code)
    except service.NotAllowedError:
        return await _denied(request, actor, "identity.user_created", None)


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
    return _page(request, "admin_users.html", context, status_code=status_code)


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
        except service.UnknownUserError:
            raise HTTPException(status_code=404) from None
        has_mfa = await service.has_mfa(conn, user.id)
    context = {
        "user": user,
        "has_mfa": has_mfa,
        "is_self": user.id == actor.id,
        "error": error,
    }
    return _page(request, "admin_user.html", context, status_code=status_code)


async def _denied(
    request: Request,
    actor: CurrentUser,
    attempted: str,
    target: uuid.UUID | None,
    *,
    target_type: str = "user",
    status_code: int = 403,
) -> NoReturn:
    # A connection of its own: the refused action was rolled back.
    pool: Pool = request.state.db_pool
    async with pool.connection() as conn:
        await service.record_denied(
            conn,
            actor.id,
            attempted,
            target,
            ip=_client_ip(request),
            target_type=target_type,
        )
    raise HTTPException(status_code=status_code)


def _parse_role(value: object) -> Role | None:
    if not isinstance(value, str):
        return None
    try:
        return Role(value)
    except ValueError:
        return None


def _parse_status(value: object) -> Status | None:
    if not isinstance(value, str):
        return None
    try:
        return Status(value)
    except ValueError:
        return None


def _parse_uuid(value: object) -> uuid.UUID | None:
    if not isinstance(value, str) or len(value) > MAX_UUID_INPUT:
        return None
    try:
        return uuid.UUID(value)
    except ValueError:
        return None


def _json(data: dict[str, object], status_code: int = 200) -> Response:
    response = JSONResponse(data, status_code=status_code)
    response.headers["Cache-Control"] = "no-store"
    return response


def _relying_party(request: Request) -> passkeys.RelyingParty:
    origin: str = request.state.public_origin
    return passkeys.relying_party(origin)


async def _throttled_status_page(
    request: Request, user: CurrentUser, error: service.TooManyAttemptsError
) -> Response:
    message = TOO_MANY_ATTEMPTS.format(seconds=error.retry_after)
    response = await _mfa_status_page(request, user, error=message)
    response.status_code = 429
    response.headers["Retry-After"] = str(error.retry_after)
    return response


async def _mfa_status_page(
    request: Request, user: CurrentUser, error: str | None = None
) -> Response:
    pool: Pool = request.state.db_pool
    async with pool.connection() as conn:
        active = await service.has_totp(conn, user.id)
        codes_left = await service.recovery_codes_left(conn, user.id)
        passkey_list = await service.list_passkeys(conn, user.id)
    status_code = 200 if error is None else 400
    context = {
        "active": active,
        "codes_left": codes_left,
        "passkeys": passkey_list,
        "required": user.needs_mfa_setup,
        "error": error,
    }
    return _page(request, "mfa.html", context, status_code=status_code)


def _setup_page(
    request: Request, enrollment: service.TotpEnrollment, error: str | None = None
) -> Response:
    secret = enrollment.secret
    # Safe unescaped: segno draws the data as <path> shapes and never puts it
    # in as text (test_totp checks this with a hostile input).
    svg = totp.qr_svg(enrollment.uri)
    qr = Markup(svg)  # noqa: S704  # nosec B704
    context = {
        "qr_svg": qr,
        "secret_groups": " ".join(secret[i : i + 4] for i in range(0, len(secret), 4)),
        "error": error,
    }
    status_code = 200 if error is None else 400
    return _page(request, "mfa_setup.html", context, status_code=status_code)


def _mfa_key(request: Request) -> Secret:
    key: Secret = request.state.mfa_key
    return key


async def _checked_form(request: Request, max_part_size: int = 4096) -> FormData:
    """The form, if its CSRF token matches; small limits, no file uploads."""
    form = await request.form(max_files=0, max_fields=10, max_part_size=max_part_size)
    submitted = form.get(CSRF_FIELD)
    if not isinstance(submitted, str) or not csrf_valid(request, submitted):
        raise HTTPException(status_code=403)
    return form


def _page(
    request: Request,
    template: str,
    context: Mapping[str, object],
    status_code: int = 200,
) -> Response:
    token = csrf_token(request)
    response = templates.TemplateResponse(
        request, template, {**context, "csrf_token": token}, status_code=status_code
    )
    set_csrf_cookie(response, token)
    # Pages with personal data or tokens must not be kept in any cache.
    response.headers["Cache-Control"] = "no-store"
    return response


def _client_ip(request: Request) -> IPv4Address | IPv6Address | None:
    # Behind Traefik this is only the real client if uvicorn trusts the proxy
    # (FORWARDED_ALLOW_IPS); otherwise it is the proxy's address.
    if request.client is None:
        return None
    try:
        return ipaddress.ip_address(request.client.host)
    except ValueError:
        return None


routes = [
    Route("/", home, methods=["GET"]),
    Route("/login", login_page, methods=["GET"]),
    Route("/login", login_submit, methods=["POST"]),
    Route("/login/passkey/options", passkey_login_options, methods=["POST"]),
    Route("/login/passkey", passkey_login, methods=["POST"]),
    Route("/login/mfa", login_mfa_page, methods=["GET"]),
    Route("/login/mfa", login_mfa_submit, methods=["POST"]),
    Route("/logout", logout, methods=["POST"]),
    Route("/account/mfa", mfa_status, methods=["GET"]),
    Route("/account/mfa/setup", mfa_setup, methods=["POST"]),
    Route("/account/mfa/confirm", mfa_confirm, methods=["POST"]),
    Route("/account/mfa/recovery-codes", new_recovery_codes, methods=["POST"]),
    Route("/account/mfa/disable", mfa_disable, methods=["POST"]),
    Route("/account/passkeys/options", passkey_options, methods=["POST"]),
    Route("/account/passkeys", passkey_add, methods=["POST"]),
    Route("/account/passkeys/remove", passkey_remove, methods=["POST"]),
    Route("/admin/users", admin_users, methods=["GET"]),
    Route("/admin/organizations", admin_organizations, methods=["GET"]),
    Route("/admin/organizations", admin_create_organization, methods=["POST"]),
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
    Route("/admin/users", admin_create_user, methods=["POST"]),
    Route("/admin/users/{user_id:uuid}", admin_user, methods=["GET"]),
    Route("/admin/users/{user_id:uuid}/status", admin_set_status, methods=["POST"]),
    Route("/admin/users/{user_id:uuid}/password", admin_set_password, methods=["POST"]),
    Route("/admin/users/{user_id:uuid}/mfa-reset", admin_reset_mfa, methods=["POST"]),
    # Only this module's own files; StaticFiles refuses paths outside it.
    Mount(
        "/static/identity",
        app=StaticFiles(directory=Path(__file__).parent / "static"),
    ),
]
