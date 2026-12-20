"""Error responses that never reveal internals (CLAUDE.md: fail securely).

The client gets a standard status phrase and, for a crash, the request id as
a reference. Tracebacks and exception messages go only to the server log.
"""

import logging
from http import HTTPStatus

from starlette.exceptions import HTTPException
from starlette.requests import Request
from starlette.responses import PlainTextResponse, Response
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from cloud.core.logging import current_request_id

logger = logging.getLogger("cloud.errors")


class ErrorMiddleware:
    """Turns an unexpected exception into a generic 500.

    It must sit inside RequestLogMiddleware: there the request id is still
    known, so the log line and the reference on the error page match.
    Starlette's own ServerErrorMiddleware always sits outermost, after the id
    is gone.
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        response_started = False

        async def tracking_send(message: Message) -> None:
            nonlocal response_started
            if message["type"] == "http.response.start":
                response_started = True
            await send(message)

        try:
            await self.app(scope, receive, tracking_send)
        except Exception:
            logger.exception("unhandled exception")
            if response_started:
                # Too late for an error page; let the server close the
                # connection.
                raise
            reference = current_request_id.get() or "unknown"
            body = f"Internal Server Error\nReference: {reference}\n"
            await PlainTextResponse(body, status_code=500)(scope, receive, send)


async def http_exception_handler(request: Request, exc: Exception) -> Response:
    """Sends only the standard phrase: `detail` may hold internal information.

    Headers are kept, because some are required (Allow on a 405).
    """
    if not isinstance(exc, HTTPException):
        raise exc
    phrase = HTTPStatus(exc.status_code).phrase
    return PlainTextResponse(phrase, status_code=exc.status_code, headers=exc.headers)
