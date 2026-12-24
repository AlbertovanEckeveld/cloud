import logging

import pytest
from starlette.applications import Starlette
from starlette.exceptions import HTTPException
from starlette.requests import Request
from starlette.responses import Response
from starlette.routing import Route
from starlette.types import Receive, Scope, Send

from asgi_support import call
from cloud.app import create_app
from cloud.core.config import Secret
from cloud.core.errors import ErrorMiddleware, http_exception_handler
from config_support import make_config
from storage_support import storage_nowhere

PRODUCTION = make_config(Secret("postgresql://u:p@db.invalid/app"))
INTERNAL = "s3cr3t internal detail"


async def crash(request: Request) -> Response:
    raise RuntimeError(INTERNAL)


async def refuse(request: Request) -> Response:
    raise HTTPException(status_code=403, detail=INTERNAL)


def app_with_test_routes() -> Starlette:
    """The real app (real middleware and handlers) plus routes that fail."""
    app = create_app(PRODUCTION, storage_nowhere())
    app.router.routes.append(Route("/crash", crash))
    app.router.routes.append(Route("/refuse", refuse))
    return app


# --- unexpected exceptions ------------------------------------------------


@pytest.mark.asyncio
async def test_a_crash_gives_a_generic_500_with_a_reference() -> None:
    response = await call(app_with_test_routes(), "GET", "/crash")

    request_id = response.headers["x-request-id"]
    assert response.status == 500
    assert response.body == f"Internal Server Error\nReference: {request_id}\n".encode()
    assert INTERNAL.encode() not in response.body
    assert b"Traceback" not in response.body


@pytest.mark.asyncio
async def test_a_crash_is_logged_with_traceback_and_request_id(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO)

    response = await call(app_with_test_routes(), "GET", "/crash")

    [error] = [r for r in caplog.records if r.levelno == logging.ERROR]
    assert isinstance(error.exc_info, tuple)
    assert INTERNAL in str(error.exc_info[1])
    [access] = [r for r in caplog.records if r.name == "cloud.access"]
    assert access.__dict__["status"] == 500
    assert access.__dict__["request_id"] == response.headers["x-request-id"]


@pytest.mark.asyncio
async def test_a_crash_after_the_response_started_is_reraised() -> None:
    # Headers already went out: a 500 can no longer be sent, so the server
    # must see the error and close the connection.
    async def half_sent(scope: Scope, receive: Receive, send: Send) -> None:
        await send({"type": "http.response.start", "status": 200, "headers": []})
        raise RuntimeError(INTERNAL)

    with pytest.raises(RuntimeError):
        await call(ErrorMiddleware(half_sent), "GET", "/x")


@pytest.mark.asyncio
async def test_non_http_scopes_pass_through() -> None:
    seen: list[str] = []

    async def lifespan_app(scope: Scope, receive: Receive, send: Send) -> None:
        seen.append(scope["type"])

    async def receive() -> dict[str, str]:
        return {"type": "lifespan.startup"}

    async def send(message: object) -> None:
        pass

    await ErrorMiddleware(lifespan_app)({"type": "lifespan"}, receive, send)

    assert seen == ["lifespan"]


# --- HTTP errors ----------------------------------------------------------


@pytest.mark.asyncio
async def test_http_exception_detail_never_reaches_the_client() -> None:
    response = await call(app_with_test_routes(), "GET", "/refuse")

    assert response.status == 403
    assert response.body == b"Forbidden"


@pytest.mark.asyncio
async def test_unknown_path_gives_a_bare_404() -> None:
    response = await call(app_with_test_routes(), "GET", "/nope")

    assert (response.status, response.body) == (404, b"Not Found")


@pytest.mark.asyncio
async def test_wrong_method_gives_405_and_keeps_the_allow_header() -> None:
    response = await call(app_with_test_routes(), "POST", "/healthz")

    assert (response.status, response.body) == (405, b"Method Not Allowed")
    assert "GET" in response.headers["allow"]


@pytest.mark.asyncio
async def test_handler_reraises_anything_but_http_exceptions() -> None:
    # Starlette types handlers as taking any Exception; only HTTPException
    # is registered, but a wrong registration must not hide the error.
    request = Request({"type": "http", "method": "GET", "path": "/", "headers": []})

    with pytest.raises(ValueError):
        await http_exception_handler(request, ValueError(INTERNAL))
