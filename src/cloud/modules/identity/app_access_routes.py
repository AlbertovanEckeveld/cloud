"""/account/apps: the apps that hold one's own account, and taking it back.

HTTP only. Whose account comes from the session, never from the request.
"""

import uuid

from starlette.requests import Request
from starlette.responses import RedirectResponse, Response
from starlette.routing import Route

from cloud.core.auth import current_user
from cloud.core.db import Pool
from cloud.modules.identity import oidc_service
from cloud.modules.identity.oidc_routes import SCOPE_TEXT
from cloud.modules.identity.web import checked_form, client_ip, page


async def app_access(request: Request) -> Response:
    user = current_user(request)
    if user is None:
        return RedirectResponse("/login", status_code=303)
    pool: Pool = request.state.db_pool
    async with pool.connection() as conn:
        apps = await oidc_service.list_app_access(conn, user.id)
    context = {"apps": apps, "scope_text": SCOPE_TEXT}
    return page(request, "account_apps.html", context)


async def withdraw_app_access(request: Request) -> Response:
    user = current_user(request)
    if user is None:
        return RedirectResponse("/login", status_code=303)
    await checked_form(request)
    client_id: uuid.UUID = request.path_params["client_id"]
    pool: Pool = request.state.db_pool
    async with pool.connection() as conn:
        await oidc_service.withdraw_app_access(
            conn, user.id, client_id, ip=client_ip(request)
        )
    return RedirectResponse("/account/apps", status_code=303)


routes = [
    Route("/account/apps", app_access, methods=["GET"]),
    Route(
        "/account/apps/{client_id:uuid}/withdraw", withdraw_app_access, methods=["POST"]
    ),
]
