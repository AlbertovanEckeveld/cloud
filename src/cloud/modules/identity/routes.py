"""Login, logout and one's own account: HTTP only, the rules are in service.py.

The admin and organization pages are in admin_routes.py and
organization_routes.py; `routes` below collects them all for the app.
"""

import uuid
from datetime import timedelta
from pathlib import Path

from markupsafe import Markup
from starlette.requests import Request
from starlette.responses import JSONResponse, RedirectResponse, Response
from starlette.routing import BaseRoute, Mount, Route
from starlette.staticfiles import StaticFiles

from cloud.core import ui
from cloud.core.auth import SESSION_COOKIE, CurrentUser, current_user
from cloud.core.config import Secret
from cloud.core.db import Pool
from cloud.modules.identity import (
    admin_client_routes,
    admin_routes,
    app_access_routes,
    appearance_routes,
    organization_routes,
    passkeys,
    service,
    totp,
)
from cloud.modules.identity.web import (
    MAX_PASSWORD_INPUT,
    MAX_USERNAME_INPUT,
    REAUTH_FAILED,
    RETURN_COOKIE,
    TOO_MANY_ATTEMPTS,
    checked_form,
    client_ip,
    delete_cookie,
    page,
    set_cookie,
    take_return_path,
)

# Same text for every failure: it must not tell which part was wrong.
LOGIN_FAILED = "Gebruikersnaam of wachtwoord onjuist."
MAX_CODE_INPUT = 20
WRONG_CODE = "De code klopt niet. Probeer het opnieuw."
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
# This module's part of the menu: only pages that exist. Each page checks
# access itself; the admin group is merely hidden from others.
NAVIGATION = (
    ui.NavGroup(
        None,
        (
            ui.NavItem("/", "Start", "house"),
            ui.NavItem("/organizations", "Organisaties", "building"),
        ),
    ),
    ui.NavGroup(
        "Account",
        (
            ui.NavItem("/account/mfa", "Beveiliging", "shield-check"),
            ui.NavItem("/account/apps", "Apps met toegang", "app-window"),
            ui.NavItem("/account/appearance", "Weergave", "palette"),
        ),
    ),
    ui.NavGroup(
        "Beheer",
        (
            ui.NavItem("/admin/users", "Gebruikers", "users"),
            ui.NavItem("/admin/organizations", "Organisaties", "building"),
            ui.NavItem("/admin/clients", "Apps (OIDC)", "key-round"),
        ),
        admin_only=True,
    ),
)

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


async def home(request: Request) -> Response:
    user = current_user(request)
    if user is None:
        return RedirectResponse("/login", status_code=303)
    # Every way of logging in ends here; an app waiting at /authorize for
    # this login gets the user back (see web.remember_return_path).
    back = take_return_path(request)
    if back is not None:
        response: Response = RedirectResponse(back, status_code=303)
        delete_cookie(response, RETURN_COOKIE)
        return response
    return page(request, "home.html", {"user": user})


async def login_page(request: Request) -> Response:
    if current_user(request) is not None:
        return RedirectResponse("/", status_code=303)
    return page(request, "login.html", {"error": None})


async def login_submit(request: Request) -> Response:
    form = await checked_form(request)
    username = form.get("username")
    password = form.get("password")
    if (
        not isinstance(username, str)
        or not isinstance(password, str)
        or len(username) > MAX_USERNAME_INPUT
        or len(password) > MAX_PASSWORD_INPUT
    ):
        return page(request, "login.html", {"error": LOGIN_FAILED}, status_code=400)

    pool: Pool = request.state.db_pool
    try:
        async with pool.connection() as conn:
            result = await service.login(
                conn,
                username,
                password,
                ip=client_ip(request),
                user_agent=request.headers.get("user-agent", ""),
                previous_token=request.cookies.get(SESSION_COOKIE),
            )
    except service.TooManyAttemptsError as error:
        return _too_many_attempts(request, "login.html", error)
    if result is None:
        return page(request, "login.html", {"error": LOGIN_FAILED}, status_code=400)
    if isinstance(result, service.MfaChallenge):
        response = RedirectResponse("/login/mfa", status_code=303)
        set_cookie(response, MFA_COOKIE, result.challenge_token, MFA_COOKIE_MAX_AGE)
        return response
    return _logged_in(result)


async def login_mfa_page(request: Request) -> Response:
    if current_user(request) is not None:
        return RedirectResponse("/", status_code=303)
    if not request.cookies.get(MFA_COOKIE):
        return RedirectResponse("/login", status_code=303)
    return page(request, "login_mfa.html", {"error": None})


async def login_mfa_submit(request: Request) -> Response:
    form = await checked_form(request)
    code = form.get("code")
    challenge = request.cookies.get(MFA_COOKIE, "")
    if not isinstance(code, str) or len(code) > MAX_CODE_INPUT:
        return page(request, "login_mfa.html", {"error": WRONG_CODE}, status_code=400)
    pool: Pool = request.state.db_pool
    try:
        async with pool.connection() as conn:
            result = await service.complete_mfa(
                conn,
                _mfa_key(request),
                challenge,
                code,
                ip=client_ip(request),
                user_agent=request.headers.get("user-agent", ""),
            )
    except service.ChallengeExpiredError:
        response = page(
            request, "login.html", {"error": LOGIN_EXPIRED}, status_code=400
        )
        delete_cookie(response, MFA_COOKIE)
        return response
    except service.TooManyAttemptsError as error:
        return _too_many_attempts(request, "login_mfa.html", error)
    if result is None:
        return page(request, "login_mfa.html", {"error": WRONG_CODE}, status_code=400)
    response = _logged_in(result)
    delete_cookie(response, MFA_COOKIE)
    return response


async def passkey_login_options(request: Request) -> Response:
    await checked_form(request)
    pool: Pool = request.state.db_pool
    async with pool.connection() as conn:
        started = await service.begin_passkey_login(conn, _relying_party(request))
    response = Response(started.options, media_type="application/json")
    response.headers["Cache-Control"] = "no-store"
    set_cookie(response, PASSKEY_COOKIE, started.token, MFA_COOKIE_MAX_AGE)
    return response


async def passkey_login(request: Request) -> Response:
    form = await checked_form(request, max_part_size=passkeys.MAX_RESPONSE_LENGTH + 1)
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
                ip=client_ip(request),
                user_agent=request.headers.get("user-agent", ""),
                previous_token=request.cookies.get(SESSION_COOKIE),
            )
    except service.ChallengeExpiredError:
        response = _json({"error": LOGIN_EXPIRED}, status_code=400)
        delete_cookie(response, PASSKEY_COOKIE)
        return response
    except service.TooManyAttemptsError as error:
        message = TOO_MANY_ATTEMPTS.format(seconds=error.retry_after)
        response = _json({"error": message}, status_code=429)
        response.headers["Retry-After"] = str(error.retry_after)
        return response
    if result is None:
        return _json({"error": PASSKEY_LOGIN_FAILED}, status_code=400)
    response = _json({"ok": True})
    set_cookie(response, SESSION_COOKIE, result.token, COOKIE_MAX_AGE)
    delete_cookie(response, PASSKEY_COOKIE)
    return response


def _logged_in(result: service.LoginResult) -> Response:
    # Redirect to a fixed page, never to a URL from the request (open redirect).
    response = RedirectResponse("/", status_code=303)
    set_cookie(response, SESSION_COOKIE, result.token, COOKIE_MAX_AGE)
    return response


def _too_many_attempts(
    request: Request, template: str, error: service.TooManyAttemptsError
) -> Response:
    message = TOO_MANY_ATTEMPTS.format(seconds=error.retry_after)
    response = page(request, template, {"error": message}, status_code=429)
    response.headers["Retry-After"] = str(error.retry_after)
    return response


async def logout(request: Request) -> Response:
    await checked_form(request)
    token = request.cookies.get(SESSION_COOKIE)
    if token:
        pool: Pool = request.state.db_pool
        async with pool.connection() as conn:
            await service.logout(conn, token)
    response = RedirectResponse("/login", status_code=303)
    delete_cookie(response, SESSION_COOKIE)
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
    await checked_form(request)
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
    form = await checked_form(request)
    code = form.get("code")
    pool: Pool = request.state.db_pool
    async with pool.connection() as conn:
        if isinstance(code, str) and len(code) <= MAX_CODE_INPUT:
            try:
                codes = await service.confirm_totp(
                    conn, _mfa_key(request), user.id, code
                )
                return page(request, "recovery_codes.html", {"codes": codes})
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
    form = await checked_form(request)
    password = form.get("password")
    if not isinstance(password, str) or len(password) > MAX_PASSWORD_INPUT:
        return await _mfa_status_page(request, user, error=REAUTH_FAILED)
    pool: Pool = request.state.db_pool
    try:
        async with pool.connection() as conn:
            codes = await service.regenerate_recovery_codes(
                conn, user.id, password, ip=client_ip(request)
            )
    except service.InvalidInputError:
        return RedirectResponse("/account/mfa", status_code=303)
    except service.TooManyAttemptsError as error:
        return await _throttled_status_page(request, user, error)
    if codes is None:
        return await _mfa_status_page(request, user, error=REAUTH_FAILED)
    return page(request, "recovery_codes.html", {"codes": codes})


async def mfa_disable(request: Request) -> Response:
    user = current_user(request)
    if user is None:
        return RedirectResponse("/login", status_code=303)
    form = await checked_form(request)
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
                conn, _mfa_key(request), user.id, password, code, ip=client_ip(request)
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
    form = await checked_form(request)
    password = form.get("password")
    if not isinstance(password, str) or len(password) > MAX_PASSWORD_INPUT:
        return _json({"error": REAUTH_FAILED}, status_code=400)
    pool: Pool = request.state.db_pool
    try:
        async with pool.connection() as conn:
            options = await service.begin_passkey(
                conn, _relying_party(request), user.id, password, ip=client_ip(request)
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
    form = await checked_form(request, max_part_size=passkeys.MAX_RESPONSE_LENGTH + 1)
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
    form = await checked_form(request)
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
                conn, user.id, passkey_id, password, ip=client_ip(request)
            )
    except service.InvalidInputError:
        return await _mfa_status_page(request, user, error=REMOVE_FAILED)
    except service.TooManyAttemptsError as error:
        return await _throttled_status_page(request, user, error)
    if not removed:
        return await _mfa_status_page(request, user, error=REMOVE_FAILED)
    return RedirectResponse("/account/mfa", status_code=303)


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
    return page(request, "mfa.html", context, status_code=status_code)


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
    return page(request, "mfa_setup.html", context, status_code=status_code)


def _mfa_key(request: Request) -> Secret:
    key: Secret = request.state.mfa_key
    return key


routes: list[BaseRoute] = [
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
    *admin_routes.routes,
    *admin_client_routes.routes,
    *app_access_routes.routes,
    *appearance_routes.routes,
    *organization_routes.routes,
    # Only this module's own files; StaticFiles refuses paths outside it.
    Mount(
        "/static/identity",
        app=StaticFiles(directory=Path(__file__).parent / "static"),
    ),
]
