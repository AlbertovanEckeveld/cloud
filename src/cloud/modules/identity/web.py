"""HTTP helpers shared by the identity pages: forms, pages, audit of refusals."""

import base64
import ipaddress
import uuid
from collections.abc import Mapping
from ipaddress import IPv4Address, IPv6Address
from pathlib import Path
from typing import NoReturn

from starlette.datastructures import FormData
from starlette.exceptions import HTTPException
from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from cloud.core import ui
from cloud.core.auth import CurrentUser
from cloud.core.config import Secret
from cloud.core.csrf import CSRF_FIELD, csrf_token, csrf_valid, set_csrf_cookie
from cloud.core.db import Pool
from cloud.modules.identity.admin import service as admin_service
from cloud.modules.identity.mfa import passkeys

templates = ui.templates_for(Path(__file__).parent / "templates")

MAX_USERNAME_INPUT = 100
MAX_PASSWORD_INPUT = 1024
MAX_NAME_INPUT = 200
TOO_MANY_ATTEMPTS = (
    "Te veel mislukte pogingen. Probeer het over {seconds} seconden opnieuw."
)
REAUTH_FAILED = "Het wachtwoord klopt niet."
NO_SUCH_USER = "Er is geen gebruiker met deze naam."
# Where to go after logging in: an /authorize request that found nobody
# logged in. Only ever such a local path (no open redirect).
RETURN_COOKIE = "__Host-return"
RETURN_PREFIX = "/authorize?"
MAX_RETURN_LENGTH = 2048
RETURN_MAX_AGE = 600


async def denied(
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
        await admin_service.record_denied(
            conn,
            actor.id,
            attempted,
            target,
            ip=client_ip(request),
            target_type=target_type,
        )
    raise HTTPException(status_code=status_code)


async def checked_form(
    request: Request, max_part_size: int = 4096, max_fields: int = 10
) -> FormData:
    """The form, if its CSRF token matches; small limits, no file uploads."""
    form = await request.form(
        max_files=0, max_fields=max_fields, max_part_size=max_part_size
    )
    submitted = form.get(CSRF_FIELD)
    if not isinstance(submitted, str) or not csrf_valid(request, submitted):
        raise HTTPException(status_code=403)
    return form


def page(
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


def client_ip(request: Request) -> IPv4Address | IPv6Address | None:
    # Behind Traefik this is only the real client if uvicorn trusts the proxy
    # (FORWARDED_ALLOW_IPS); otherwise it is the proxy's address.
    if request.client is None:
        return None
    try:
        return ipaddress.ip_address(request.client.host)
    except ValueError:
        return None


def set_cookie(response: Response, name: str, value: str, max_age: int) -> None:
    response.set_cookie(
        name,
        value,
        max_age=max_age,
        path="/",
        secure=True,
        httponly=True,
        samesite="lax",
    )


def delete_cookie(response: Response, name: str) -> None:
    # Secure is required: a browser only removes a __Host- cookie with it.
    response.delete_cookie(name, path="/", secure=True, httponly=True)


def remember_return_path(response: Response, path: str) -> None:
    """Have the home page send the user to `path` after the next login."""
    if _valid_return_path(path):
        # base64url: query characters never clash with the cookie syntax.
        encoded = base64.urlsafe_b64encode(path.encode()).decode()
        set_cookie(response, RETURN_COOKIE, encoded, RETURN_MAX_AGE)


def take_return_path(request: Request) -> str | None:
    """The remembered path, checked again: the cookie is input like any other."""
    encoded = request.cookies.get(RETURN_COOKIE, "")
    if not encoded or len(encoded) > 2 * MAX_RETURN_LENGTH:
        return None
    try:
        path = base64.urlsafe_b64decode(encoded.encode("ascii")).decode("ascii")
    except ValueError, UnicodeError:
        return None
    return path if _valid_return_path(path) else None


def _valid_return_path(path: str) -> bool:
    # Visible ASCII only: no spaces, control characters or backslashes that
    # a browser might read as part of another URL.
    return (
        path.startswith(RETURN_PREFIX)
        and len(path) <= MAX_RETURN_LENGTH
        and all("!" <= c <= "~" and c != "\\" for c in path)
    )


MAX_CODE_INPUT = 20


WRONG_CODE = "De code klopt niet. Probeer het opnieuw."


def json_response(data: dict[str, object], status_code: int = 200) -> Response:
    response = JSONResponse(data, status_code=status_code)
    response.headers["Cache-Control"] = "no-store"
    return response


def relying_party(request: Request) -> passkeys.RelyingParty:
    origin: str = request.state.public_origin
    return passkeys.relying_party(origin)


def mfa_key(request: Request) -> Secret:
    key: Secret = request.state.mfa_key
    return key
