"""Composition root: builds the ASGI app from config and (later) the modules."""

import os

from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import PlainTextResponse
from starlette.routing import Route

from cloud.core.config import Config, load_config


async def healthz(request: Request) -> PlainTextResponse:
    # Deliberately says nothing about versions or internals: it is reachable
    # by the reverse proxy and must not help anyone fingerprint the app.
    return PlainTextResponse("ok")


def create_app(config: Config) -> Starlette:
    routes = [Route("/healthz", healthz, methods=["GET"])]
    return Starlette(debug=config.debug, routes=routes)


def build_app() -> Starlette:
    """Entry point for uvicorn (`--factory`): config comes from the environment."""
    return create_app(load_config(os.environ))
