"""JSON logging to stdout, and an access log that never records secrets.

Rules (CLAUDE.md): no personal data, tokens or passwords in logs. So the
access log records method, path, status and duration, but never the query
string (OAuth codes live there), headers or bodies.
"""

import json
import logging
import sys
import time
import uuid
from contextvars import ContextVar
from datetime import UTC, datetime

from starlette.types import ASGIApp, Message, Receive, Scope, Send

# Set per request by RequestLogMiddleware; every log line includes it, so all
# lines of one request can be found together.
current_request_id: ContextVar[str | None] = ContextVar("request_id", default=None)

# Only these `extra=` fields are written: a careless extra cannot leak data.
EXTRA_FIELDS = ("request_id", "method", "path", "status", "duration_ms")
MAX_LOGGED_PATH = 200

access_log = logging.getLogger("cloud.access")


class JsonFormatter(logging.Formatter):
    """One JSON object per line; json.dumps escapes newlines, which prevents
    forged log lines (log injection)."""

    def format(self, record: logging.LogRecord) -> str:
        entry: dict[str, object] = {
            "time": datetime.fromtimestamp(record.created, UTC).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
        }
        # A record may be formatted after its request ended (buffered or test
        # handlers), so an explicit request_id extra wins over the context.
        request_id = current_request_id.get()
        if request_id is not None:
            entry["request_id"] = request_id
        for field in EXTRA_FIELDS:
            if hasattr(record, field):
                entry[field] = getattr(record, field)
        if record.exc_info:
            entry["exception"] = self.formatException(record.exc_info)
        return json.dumps(entry, default=str)


def configure_logging(*, debug: bool) -> None:
    """Send all logging, uvicorn's included, through one JSON handler."""
    root = logging.getLogger()
    for handler in root.handlers[:]:
        if isinstance(handler.formatter, JsonFormatter):
            root.removeHandler(handler)
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(JsonFormatter())
    root.addHandler(handler)
    root.setLevel(logging.DEBUG if debug else logging.INFO)

    for name in ("uvicorn", "uvicorn.error"):
        uvicorn_logger = logging.getLogger(name)
        uvicorn_logger.handlers.clear()
        uvicorn_logger.propagate = True
    # uvicorn's access log includes the query string; ours replaces it. Also
    # pass --no-access-log to uvicorn; this is the second line of defense.
    logging.getLogger("uvicorn.access").disabled = True
    # Authlib logs whole tokens at DEBUG ("Issue token %r to %r") and
    # nothing we need below WARNING: even in debug mode only warnings pass.
    logging.getLogger("authlib").setLevel(logging.WARNING)
    # botocore logs request headers at DEBUG, the signature included.
    for name in ("boto3", "botocore", "s3transfer", "urllib3"):
        logging.getLogger(name).setLevel(logging.WARNING)


class RequestLogMiddleware:
    """Gives each request an id (also sent as X-Request-ID) and logs it once.

    A pure ASGI middleware: Starlette's BaseHTTPMiddleware has known problems
    with streaming responses and context variables.
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        # Always our own id: an incoming X-Request-ID is untrusted input.
        request_id = uuid.uuid4().hex
        token = current_request_id.set(request_id)
        status = 500  # what the client gets if the app crashes before responding
        started = time.perf_counter()

        async def send_with_id(message: Message) -> None:
            nonlocal status
            if message["type"] == "http.response.start":
                status = message["status"]
                headers = [
                    *message.get("headers", []),
                    (b"x-request-id", request_id.encode()),
                ]
                message = {**message, "headers": headers}
            await send(message)

        try:
            await self.app(scope, receive, send_with_id)
        finally:
            access_log.info(
                "request",
                extra={
                    "request_id": request_id,
                    "method": scope["method"],
                    "path": scope["path"][:MAX_LOGGED_PATH],
                    "status": status,
                    "duration_ms": round((time.perf_counter() - started) * 1000, 2),
                },
            )
            current_request_id.reset(token)
