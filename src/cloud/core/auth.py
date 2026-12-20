"""Who is making a request, from the session cookie.

core does not know the identity module (CLAUDE.md): app.py passes in the
function that turns a session token into a user.
"""

import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from starlette.requests import Request
from starlette.responses import RedirectResponse
from starlette.types import ASGIApp, Receive, Scope, Send

from cloud.core.db import Pool

# __Host-: the browser only accepts it with Secure, Path=/ and no Domain, so
# a subdomain cannot set or overwrite it.
SESSION_COOKIE = "__Host-session"


@dataclass(frozen=True, slots=True)
class CurrentUser:
    id: uuid.UUID
    username: str
    display_name: str
    is_platform_admin: bool
    # Logged in, but must set up a second factor before anything else (a
    # platform admin without MFA): only the setup pages are open.
    needs_mfa_setup: bool


type SessionResolver = Callable[[Pool, str], Awaitable[CurrentUser | None]]


class AuthMiddleware:
    """Sets the request's user (or None) from the session cookie."""

    def __init__(
        self,
        app: ASGIApp,
        resolve: SessionResolver,
        *,
        setup_url: str,
        setup_paths: frozenset[str],
    ) -> None:
        self.app = app
        self.resolve = resolve
        self.setup_url = setup_url
        # Exact paths, no prefixes: a new route is closed until listed here.
        self.setup_paths = setup_paths

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http":
            token = Request(scope).cookies.get(SESSION_COOKIE)
            user = None
            if token:
                user = await self.resolve(scope["state"]["db_pool"], token)
            # scope["state"] is a fresh copy for every request (ASGI lifespan
            # state), so a user can never leak into another request.
            scope["state"]["user"] = user
            if (
                user is not None
                and user.needs_mfa_setup
                and scope["path"] not in self.setup_paths
            ):
                response = RedirectResponse(self.setup_url, status_code=303)
                await response(scope, receive, send)
                return
        await self.app(scope, receive, send)


def current_user(request: Request) -> CurrentUser | None:
    user = getattr(request.state, "user", None)
    return user if isinstance(user, CurrentUser) else None
