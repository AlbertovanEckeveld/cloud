"""The shared look of every page: base template, styling and the theme.

Lives in core so that every module gets the same shell; core still knows
no module. A module's own templates come first, then these.
"""

from pathlib import Path

from starlette.requests import Request
from starlette.responses import Response
from starlette.templating import Jinja2Templates

CORE_DIR = Path(__file__).parent
STATIC_DIR = CORE_DIR / "static"
STATIC_PREFIX = "/static/core"

THEMES = ("system", "light", "dark")
# __Host-: only ever set by this site over HTTPS, never by a subdomain.
THEME_COOKIE = "__Host-theme"
THEME_MAX_AGE = 365 * 24 * 60 * 60

# Public files with nothing personal in them, so they are also open to an
# admin who is held at MFA setup: otherwise that page would be unstyled.
ASSET_PATHS = frozenset(
    f"{STATIC_PREFIX}/{path.relative_to(STATIC_DIR).as_posix()}"
    for path in STATIC_DIR.rglob("*")
    if path.is_file()
)


def theme_of(request: Request) -> str:
    """The browser's chosen theme; anything unknown follows the system."""
    # It goes into an HTML attribute: only the known words, never the input.
    chosen = request.cookies.get(THEME_COOKIE)
    return chosen if chosen in THEMES else "system"


def set_theme(response: Response, theme: str) -> None:
    if theme not in THEMES:
        raise ValueError("unknown theme")
    response.set_cookie(
        THEME_COOKIE,
        theme,
        max_age=THEME_MAX_AGE,
        path="/",
        secure=True,
        httponly=True,  # read by the server only; no script needs it
        samesite="lax",
    )


def templates_for(directory: Path) -> Jinja2Templates:
    """A module's templates, with the shared ones (base.html) behind them."""
    return Jinja2Templates(
        directory=[directory, CORE_DIR / "templates"],
        context_processors=[_theme_context],
    )


def _theme_context(request: Request) -> dict[str, object]:
    return {"theme": theme_of(request)}
