"""HTTP helpers shared by the identity pages: forms, pages, audit of refusals."""

import ipaddress
import uuid
from collections.abc import Mapping
from ipaddress import IPv4Address, IPv6Address
from pathlib import Path
from typing import NoReturn

from starlette.datastructures import FormData
from starlette.exceptions import HTTPException
from starlette.requests import Request
from starlette.responses import Response
from starlette.templating import Jinja2Templates

from cloud.core.auth import CurrentUser
from cloud.core.csrf import CSRF_FIELD, csrf_token, csrf_valid, set_csrf_cookie
from cloud.core.db import Pool
from cloud.modules.identity import service

templates = Jinja2Templates(directory=Path(__file__).parent / "templates")

MAX_USERNAME_INPUT = 100
MAX_PASSWORD_INPUT = 1024
MAX_NAME_INPUT = 200
TOO_MANY_ATTEMPTS = (
    "Te veel mislukte pogingen. Probeer het over {seconds} seconden opnieuw."
)
REAUTH_FAILED = "Het wachtwoord klopt niet."
NO_SUCH_USER = "Er is geen gebruiker met deze naam."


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
        await service.record_denied(
            conn,
            actor.id,
            attempted,
            target,
            ip=client_ip(request),
            target_type=target_type,
        )
    raise HTTPException(status_code=status_code)


async def checked_form(request: Request, max_part_size: int = 4096) -> FormData:
    """The form, if its CSRF token matches; small limits, no file uploads."""
    form = await request.form(max_files=0, max_fields=10, max_part_size=max_part_size)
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
