"""The shared look of every page: base template, styling and the theme.

Lives in core so that every module gets the same shell; core still knows
no module. A module's own templates come first, then these.
"""

from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from starlette.requests import Request
from starlette.responses import Response
from starlette.templating import Jinja2Templates

from cloud.core.auth import CurrentUser, current_user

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


@dataclass(frozen=True, slots=True)
class NavItem:
    href: str  # a page that exists; never a placeholder
    label: str
    icon: str  # a symbol id in static/icons/icons.svg


@dataclass(frozen=True, slots=True)
class NavGroup:
    label: str | None
    items: tuple[NavItem, ...]
    admin_only: bool = False


@dataclass(frozen=True, slots=True)
class ShownItem:
    item: NavItem
    current: bool


@dataclass(frozen=True, slots=True)
class ShownGroup:
    label: str | None
    items: tuple[ShownItem, ...]


def navigation_for(
    navigation: Sequence[NavGroup], user: CurrentUser | None, path: str
) -> list[ShownGroup]:
    """The menu this user may see, with the current page marked.

    Hiding a link is only convenience: every page checks access itself.
    """
    if user is None or user.needs_mfa_setup:
        return []
    return [
        ShownGroup(
            group.label,
            tuple(
                ShownItem(item, _is_current(item.href, path)) for item in group.items
            ),
        )
        for group in navigation
        if user.is_platform_admin or not group.admin_only
    ]


def _is_current(href: str, path: str) -> bool:
    # "/" is only the start page itself, or it would mark every page.
    return path == href or (href != "/" and path.startswith(f"{href}/"))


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
        context_processors=[_shell_context],
    )


def _shell_context(request: Request) -> dict[str, object]:
    # These names win over a page's own (Starlette merges them last), hence
    # a prefix no page uses.
    user = current_user(request)
    navigation: Sequence[NavGroup] = getattr(request.state, "navigation", ())
    account: NavGroup | None = getattr(request.state, "account_menu", None)
    path = request.url.path
    shown_account = navigation_for((account,) if account else (), user, path)
    return {
        "theme": theme_of(request),
        "shell_user": user,
        "shell_nav": navigation_for(navigation, user, path),
        "shell_account": shown_account[0].items if shown_account else (),
    }
