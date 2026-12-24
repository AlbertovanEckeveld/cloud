"""HTTP helpers for every module's pages: checked forms and uncached pages."""

from collections.abc import Mapping

from starlette.datastructures import FormData
from starlette.exceptions import HTTPException
from starlette.requests import Request
from starlette.responses import Response
from starlette.templating import Jinja2Templates

from cloud.core.csrf import CSRF_FIELD, csrf_token, csrf_valid, set_csrf_cookie


async def checked_form(
    request: Request, *, max_fields: int = 10, max_part_size: int = 4096
) -> FormData:
    """The form, if its CSRF token matches; small limits, no file uploads."""
    form = await request.form(
        max_files=0, max_fields=max_fields, max_part_size=max_part_size
    )
    submitted = form.get(CSRF_FIELD)
    if not isinstance(submitted, str) or not csrf_valid(request, submitted):
        raise HTTPException(status_code=403)
    return form


async def checked_upload(
    request: Request, *, max_fields: int = 2, max_part_size: int = 4096
) -> FormData:
    """A multipart form with at most one file, if its CSRF token matches.

    The route bounds the whole body (max_body_size): Starlette puts the file
    on disk past 1 MiB, so without that bound it could fill the disk. Only
    behind a login: an anonymous request never gets this far.
    """
    form = await request.form(
        max_files=1, max_fields=max_fields, max_part_size=max_part_size
    )
    submitted = form.get(CSRF_FIELD)
    if not isinstance(submitted, str) or not csrf_valid(request, submitted):
        await form.close()
        raise HTTPException(status_code=403)
    return form


def page(
    templates: Jinja2Templates,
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
    # Pages with personal data must not be kept in any cache.
    response.headers["Cache-Control"] = "no-store"
    return response
