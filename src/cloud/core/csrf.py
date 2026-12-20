"""Cross-site request forgery protection, in two independent layers.

1. OriginCheckMiddleware refuses state-changing requests that a browser
   marks as coming from another site (Origin, or Sec-Fetch-Site).
2. Forms carry a token that must match the __Host-csrf cookie (double
   submit). A foreign site can neither read nor set that cookie.

SameSite=Lax on the session cookie is a third layer. The token works before
login too, which matters: a forged login (into the attacker's account) is
also an attack.
"""

import secrets
from urllib.parse import urlsplit

from starlette.requests import Request
from starlette.responses import PlainTextResponse, Response
from starlette.types import ASGIApp, Receive, Scope, Send

CSRF_COOKIE = "__Host-csrf"
CSRF_FIELD = "csrf_token"
TOKEN_LENGTH = 43  # secrets.token_urlsafe(32)
UNSAFE_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})
SAME_SITE_FETCHES = frozenset({"same-origin", "none"})


class OriginCheckMiddleware:
    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http" and scope["method"] in UNSAFE_METHODS:
            request = Request(scope)
            if not _same_site(request):
                await PlainTextResponse("Forbidden", status_code=403)(
                    scope, receive, send
                )
                return
        await self.app(scope, receive, send)


def _same_site(request: Request) -> bool:
    origin = request.headers.get("origin")
    if origin is not None:
        # Compare host and port only: behind the reverse proxy the app sees
        # plain HTTP while the browser uses HTTPS.
        origin_host = urlsplit(origin).netloc
        return origin != "null" and origin_host == request.headers.get("host")
    fetch_site = request.headers.get("sec-fetch-site")
    return fetch_site is None or fetch_site in SAME_SITE_FETCHES


def csrf_token(request: Request) -> str:
    """The browser's token, or a new one if it has none (or an odd one)."""
    existing = request.cookies.get(CSRF_COOKIE, "")
    if len(existing) == TOKEN_LENGTH:
        return existing
    return secrets.token_urlsafe(32)


def set_csrf_cookie(response: Response, token: str) -> None:
    response.set_cookie(
        CSRF_COOKIE, token, path="/", secure=True, httponly=True, samesite="lax"
    )


def csrf_valid(request: Request, submitted: str | None) -> bool:
    cookie = request.cookies.get(CSRF_COOKIE)
    if not cookie or not submitted:
        return False
    # Constant time: comparing secrets must not leak how much matched.
    return secrets.compare_digest(cookie.encode(), submitted.encode())
