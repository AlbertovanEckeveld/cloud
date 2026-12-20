"""Browser security headers on every response.

The policy is strict because the pages need nothing else: no scripts or
styles from elsewhere (offline requirement, ADR-0002), no framing
(clickjacking on the login page), forms only to this site.
"""

from starlette.types import ASGIApp, Message, Receive, Scope, Send

HEADERS = [
    (
        b"content-security-policy",
        b"default-src 'self'; frame-ancestors 'none'; form-action 'self';"
        b" base-uri 'none'; object-src 'none'",
    ),
    (b"x-content-type-options", b"nosniff"),
    # Not "no-referrer": then browsers send `Origin: null` on our own form
    # posts, which the CSRF origin check must refuse. "same-origin" sends
    # the referrer and origin only to this site, nothing to other sites.
    (b"referrer-policy", b"same-origin"),
    # Older browsers ignore frame-ancestors; this covers them.
    (b"x-frame-options", b"DENY"),
]


class SecurityHeadersMiddleware:
    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        async def send_with_headers(message: Message) -> None:
            if message["type"] == "http.response.start":
                message = {
                    **message,
                    "headers": [*message.get("headers", []), *HEADERS],
                }
            await send(message)

        await self.app(scope, receive, send_with_headers)
