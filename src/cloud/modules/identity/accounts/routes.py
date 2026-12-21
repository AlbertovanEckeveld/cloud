"""Logging in and out, and the start page: HTTP only, the rules are in
accounts/service.py.
"""

from datetime import timedelta

from starlette.requests import Request
from starlette.responses import RedirectResponse, Response
from starlette.routing import BaseRoute, Route

from cloud.core.auth import SESSION_COOKIE, current_user
from cloud.core.db import Pool
from cloud.modules.identity import common, errors, web
from cloud.modules.identity.accounts import service
from cloud.modules.identity.mfa import passkeys
from cloud.modules.identity.web import (
    MAX_PASSWORD_INPUT,
    MAX_USERNAME_INPUT,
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


LOGIN_EXPIRED = "Inloggen is verlopen. Log opnieuw in."


# __Host-: Secure, Path=/ and no Domain enforced by the browser, like the
# session cookie. Holds the challenge between password and code.
MFA_COOKIE = "__Host-mfa"


MFA_COOKIE_MAX_AGE = int(common.CHALLENGE_LIFETIME.total_seconds())


# The browser's claim to a passkey login challenge (like __Host-mfa).
PASSKEY_COOKIE = "__Host-passkey"


PASSKEY_LOGIN_FAILED = "Inloggen met deze passkey is niet gelukt."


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
    except errors.TooManyAttemptsError as error:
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
    if not isinstance(code, str) or len(code) > web.MAX_CODE_INPUT:
        return page(
            request, "login_mfa.html", {"error": web.WRONG_CODE}, status_code=400
        )
    pool: Pool = request.state.db_pool
    try:
        async with pool.connection() as conn:
            result = await service.complete_mfa(
                conn,
                web.mfa_key(request),
                challenge,
                code,
                ip=client_ip(request),
                user_agent=request.headers.get("user-agent", ""),
            )
    except errors.ChallengeExpiredError:
        response = page(
            request, "login.html", {"error": LOGIN_EXPIRED}, status_code=400
        )
        delete_cookie(response, MFA_COOKIE)
        return response
    except errors.TooManyAttemptsError as error:
        return _too_many_attempts(request, "login_mfa.html", error)
    if result is None:
        return page(
            request, "login_mfa.html", {"error": web.WRONG_CODE}, status_code=400
        )
    response = _logged_in(result)
    delete_cookie(response, MFA_COOKIE)
    return response


async def passkey_login_options(request: Request) -> Response:
    await checked_form(request)
    pool: Pool = request.state.db_pool
    async with pool.connection() as conn:
        started = await service.begin_passkey_login(conn, web.relying_party(request))
    response = Response(started.options, media_type="application/json")
    response.headers["Cache-Control"] = "no-store"
    set_cookie(response, PASSKEY_COOKIE, started.token, MFA_COOKIE_MAX_AGE)
    return response


async def passkey_login(request: Request) -> Response:
    form = await checked_form(request, max_part_size=passkeys.MAX_RESPONSE_LENGTH + 1)
    answer = form.get("response")
    if not isinstance(answer, str):
        return web.json_response({"error": PASSKEY_LOGIN_FAILED}, status_code=400)
    pool: Pool = request.state.db_pool
    try:
        async with pool.connection() as conn:
            result = await service.complete_passkey_login(
                conn,
                web.relying_party(request),
                request.cookies.get(PASSKEY_COOKIE, ""),
                answer,
                ip=client_ip(request),
                user_agent=request.headers.get("user-agent", ""),
                previous_token=request.cookies.get(SESSION_COOKIE),
            )
    except errors.ChallengeExpiredError:
        response = web.json_response({"error": LOGIN_EXPIRED}, status_code=400)
        delete_cookie(response, PASSKEY_COOKIE)
        return response
    except errors.TooManyAttemptsError as error:
        message = TOO_MANY_ATTEMPTS.format(seconds=error.retry_after)
        response = web.json_response({"error": message}, status_code=429)
        response.headers["Retry-After"] = str(error.retry_after)
        return response
    if result is None:
        return web.json_response({"error": PASSKEY_LOGIN_FAILED}, status_code=400)
    response = web.json_response({"ok": True})
    set_cookie(response, SESSION_COOKIE, result.token, COOKIE_MAX_AGE)
    delete_cookie(response, PASSKEY_COOKIE)
    return response


def _logged_in(result: service.LoginResult) -> Response:
    # Redirect to a fixed page, never to a URL from the request (open redirect).
    response = RedirectResponse("/", status_code=303)
    set_cookie(response, SESSION_COOKIE, result.token, COOKIE_MAX_AGE)
    return response


def _too_many_attempts(
    request: Request, template: str, error: errors.TooManyAttemptsError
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


routes: list[BaseRoute] = [
    Route("/", home, methods=["GET"]),
    Route("/login", login_page, methods=["GET"]),
    Route("/login", login_submit, methods=["POST"]),
    Route("/login/passkey/options", passkey_login_options, methods=["POST"]),
    Route("/login/passkey", passkey_login, methods=["POST"]),
    Route("/login/mfa", login_mfa_page, methods=["GET"]),
    Route("/login/mfa", login_mfa_submit, methods=["POST"]),
    Route("/logout", logout, methods=["POST"]),
]
