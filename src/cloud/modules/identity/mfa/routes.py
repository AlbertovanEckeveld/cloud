"""Two-step verification of one's own account over HTTP: TOTP, recovery
codes and passkeys. The rules are in mfa/service.py.
"""

import uuid

from markupsafe import Markup
from starlette.requests import Request
from starlette.responses import RedirectResponse, Response
from starlette.routing import BaseRoute, Route

from cloud.core.auth import CurrentUser, current_user
from cloud.core.db import Pool
from cloud.modules.identity import errors, web
from cloud.modules.identity.mfa import passkeys, service, totp
from cloud.modules.identity.web import (
    MAX_PASSWORD_INPUT,
    REAUTH_FAILED,
    TOO_MANY_ATTEMPTS,
    checked_form,
    client_ip,
    page,
)

PASSKEY_FAILED = "De passkey kon niet worden gecontroleerd. Probeer het opnieuw."


PASSKEY_EXISTS = "Deze passkey is al toegevoegd."


REMOVE_FAILED = "De passkey kon niet worden verwijderd: klopt het wachtwoord?"


MAX_UUID_INPUT = 36


LOG_IN_AGAIN = "Log opnieuw in."


DISABLE_FAILED = "Het wachtwoord of de code klopt niet."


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
            enrollment = await service.begin_totp(conn, web.mfa_key(request), user.id)
        except errors.ConflictError:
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
        if isinstance(code, str) and len(code) <= web.MAX_CODE_INPUT:
            try:
                codes = await service.confirm_totp(
                    conn, web.mfa_key(request), user.id, code
                )
                return page(request, "recovery_codes.html", {"codes": codes})
            except errors.InvalidInputError:
                pass
        pending = await service.pending_totp(conn, web.mfa_key(request), user.id)
    if pending is None:
        return await _mfa_status_page(request, user, error=web.WRONG_CODE)
    return _setup_page(request, pending, error=web.WRONG_CODE)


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
    except errors.InvalidInputError:
        return RedirectResponse("/account/mfa", status_code=303)
    except errors.TooManyAttemptsError as error:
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
        or len(code) > web.MAX_CODE_INPUT
    ):
        return await _mfa_status_page(request, user, error=DISABLE_FAILED)
    pool: Pool = request.state.db_pool
    try:
        async with pool.connection() as conn:
            done = await service.disable_totp(
                conn,
                web.mfa_key(request),
                user.id,
                password,
                code,
                ip=client_ip(request),
            )
    except errors.InvalidInputError:
        return RedirectResponse("/account/mfa", status_code=303)
    except errors.TooManyAttemptsError as error:
        return await _throttled_status_page(request, user, error)
    if not done:
        return await _mfa_status_page(request, user, error=DISABLE_FAILED)
    return RedirectResponse("/account/mfa", status_code=303)


async def passkey_options(request: Request) -> Response:
    user = current_user(request)
    if user is None:
        return web.json_response({"error": LOG_IN_AGAIN}, status_code=401)
    form = await checked_form(request)
    password = form.get("password")
    if not isinstance(password, str) or len(password) > MAX_PASSWORD_INPUT:
        return web.json_response({"error": REAUTH_FAILED}, status_code=400)
    pool: Pool = request.state.db_pool
    try:
        async with pool.connection() as conn:
            options = await service.begin_passkey(
                conn,
                web.relying_party(request),
                user.id,
                password,
                ip=client_ip(request),
            )
    except errors.TooManyAttemptsError as error:
        message = TOO_MANY_ATTEMPTS.format(seconds=error.retry_after)
        response = web.json_response({"error": message}, status_code=429)
        response.headers["Retry-After"] = str(error.retry_after)
        return response
    if options is None:
        return web.json_response({"error": REAUTH_FAILED}, status_code=400)
    response = Response(options, media_type="application/json")
    response.headers["Cache-Control"] = "no-store"
    return response


async def passkey_add(request: Request) -> Response:
    user = current_user(request)
    if user is None:
        return web.json_response({"error": LOG_IN_AGAIN}, status_code=401)
    form = await checked_form(request, max_part_size=passkeys.MAX_RESPONSE_LENGTH + 1)
    name, answer = form.get("name"), form.get("response")
    if not isinstance(name, str) or not isinstance(answer, str):
        return web.json_response({"error": PASSKEY_FAILED}, status_code=400)
    pool: Pool = request.state.db_pool
    try:
        async with pool.connection() as conn:
            await service.finish_passkey(
                conn, web.relying_party(request), user.id, name, answer
            )
    except errors.ConflictError:
        return web.json_response({"error": PASSKEY_EXISTS}, status_code=409)
    except errors.InvalidInputError:
        return web.json_response({"error": PASSKEY_FAILED}, status_code=400)
    return web.json_response({"ok": True})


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
    except errors.InvalidInputError:
        return await _mfa_status_page(request, user, error=REMOVE_FAILED)
    except errors.TooManyAttemptsError as error:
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


async def _throttled_status_page(
    request: Request, user: CurrentUser, error: errors.TooManyAttemptsError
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


routes: list[BaseRoute] = [
    Route("/account/mfa", mfa_status, methods=["GET"]),
    Route("/account/mfa/setup", mfa_setup, methods=["POST"]),
    Route("/account/mfa/confirm", mfa_confirm, methods=["POST"]),
    Route("/account/mfa/recovery-codes", new_recovery_codes, methods=["POST"]),
    Route("/account/mfa/disable", mfa_disable, methods=["POST"]),
    Route("/account/passkeys/options", passkey_options, methods=["POST"]),
    Route("/account/passkeys", passkey_add, methods=["POST"]),
    Route("/account/passkeys/remove", passkey_remove, methods=["POST"]),
]
