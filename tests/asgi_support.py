"""Calls an ASGI app directly, so tests need no HTTP client dependency."""

import asyncio
from dataclasses import dataclass, field

from starlette.types import ASGIApp, Message, Scope


@dataclass(frozen=True)
class Response:
    status: int
    headers: dict[str, str]
    body: bytes
    # Kept apart: a response may set several cookies, and a dict of headers
    # would keep only the last Set-Cookie.
    set_cookies: list[str]
    # Every header, in order: a dict keeps only the last of two with one name.
    all_headers: list[tuple[str, str]] = field(default_factory=list)


async def call(
    app: ASGIApp,
    method: str,
    path: str,
    query: bytes = b"",
    headers: list[tuple[bytes, bytes]] | None = None,
    state: dict[str, object] | None = None,
    body: bytes = b"",
) -> Response:
    """`state` plays the role of the lifespan state (for example db_pool)."""
    scope: Scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": method,
        "scheme": "http",
        "path": path,
        "raw_path": path.encode(),
        "root_path": "",
        "query_string": query,
        "headers": headers or [],
        "server": ("testserver", 80),
        "client": ("127.0.0.1", 50000),
        "state": dict(state or {}),
    }
    sent: list[Message] = []
    finished = asyncio.Event()
    body_given = False

    async def receive() -> Message:
        # Like a real server: the body once, then "disconnect" when the
        # response is done. Answering "http.request" forever would make
        # apps that listen for a disconnect (FileResponse) loop endlessly.
        nonlocal body_given
        if not body_given:
            body_given = True
            return {"type": "http.request", "body": body, "more_body": False}
        await finished.wait()
        return {"type": "http.disconnect"}

    async def send(message: Message) -> None:
        sent.append(message)
        if message["type"] == "http.response.body" and not message.get(
            "more_body", False
        ):
            finished.set()

    await app(scope, receive, send)
    start = next(m for m in sent if m["type"] == "http.response.start")
    chunks = [m for m in sent if m["type"] == "http.response.body"]
    raw_headers = [(k.decode(), v.decode()) for k, v in start.get("headers", [])]
    return Response(
        status=start["status"],
        headers=dict(raw_headers),
        body=b"".join(m.get("body", b"") for m in chunks),
        set_cookies=[v for k, v in raw_headers if k == "set-cookie"],
        all_headers=raw_headers,
    )
