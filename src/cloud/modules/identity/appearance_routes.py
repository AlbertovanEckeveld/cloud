"""/account/appearance: light, dark or the system's theme, for this browser.

HTTP only, and nothing stored server-side: the choice is a cookie that
core.ui reads back on every page.
"""

from starlette.exceptions import HTTPException
from starlette.requests import Request
from starlette.responses import RedirectResponse, Response
from starlette.routing import Route

from cloud.core import ui
from cloud.core.auth import current_user
from cloud.modules.identity.web import checked_form, page

THEME_TEXT = {"system": "Systeem", "light": "Licht", "dark": "Donker"}


async def appearance(request: Request) -> Response:
    if current_user(request) is None:
        return RedirectResponse("/login", status_code=303)
    return page(request, "appearance.html", {"themes": THEME_TEXT})


async def choose_theme(request: Request) -> Response:
    if current_user(request) is None:
        return RedirectResponse("/login", status_code=303)
    form = await checked_form(request)
    theme = form.get("theme")
    if not isinstance(theme, str) or theme not in ui.THEMES:
        raise HTTPException(status_code=400)
    response = RedirectResponse("/account/appearance", status_code=303)
    ui.set_theme(response, theme)
    return response


routes = [
    Route("/account/appearance", appearance, methods=["GET"]),
    Route("/account/appearance", choose_theme, methods=["POST"]),
]
