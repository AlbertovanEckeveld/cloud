"""Composition root: builds the ASGI app from config and (later) the modules."""

import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import TypedDict

from starlette.applications import Starlette
from starlette.exceptions import HTTPException
from starlette.middleware import Middleware
from starlette.requests import Request
from starlette.responses import PlainTextResponse
from starlette.routing import Route

from cloud.core.config import Config, load_config
from cloud.core.db import Pool, create_pool, open_pool
from cloud.core.errors import ErrorMiddleware, http_exception_handler
from cloud.core.logging import RequestLogMiddleware, configure_logging


class AppState(TypedDict):
    """Shared resources, available to requests as `request.state`."""

    db_pool: Pool


async def healthz(request: Request) -> PlainTextResponse:
    # Deliberately says nothing about versions or internals: it is reachable
    # by the reverse proxy and must not help anyone fingerprint the app.
    return PlainTextResponse("ok")


def create_app(config: Config) -> Starlette:
    @asynccontextmanager
    async def lifespan(app: Starlette) -> AsyncIterator[AppState]:
        pool = create_pool(config.database_url)
        try:
            await open_pool(pool)
            yield {"db_pool": pool}
        finally:
            await pool.close()

    routes = [Route("/healthz", healthz, methods=["GET"])]
    return Starlette(
        debug=config.debug,
        routes=routes,
        # Order matters: ErrorMiddleware must run inside RequestLogMiddleware,
        # so a crash is reported with the request id still known.
        middleware=[Middleware(RequestLogMiddleware), Middleware(ErrorMiddleware)],
        exception_handlers={HTTPException: http_exception_handler},
        lifespan=lifespan,
    )


def build_app() -> Starlette:
    """Entry point for uvicorn (`--factory`): config comes from the environment."""
    config = load_config(os.environ)
    configure_logging(debug=config.debug)
    return create_app(config)
