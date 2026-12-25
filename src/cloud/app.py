"""Composition root: builds the ASGI app from config and the modules."""

import asyncio
import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress
from typing import TypedDict
from zoneinfo import ZoneInfo

from psycopg import AsyncConnection
from psycopg.rows import TupleRow
from starlette.applications import Starlette
from starlette.exceptions import HTTPException
from starlette.middleware import Middleware
from starlette.requests import Request
from starlette.responses import PlainTextResponse
from starlette.routing import Mount, Route
from starlette.staticfiles import StaticFiles

from cloud.core import ui
from cloud.core.audit import purge_old_events
from cloud.core.auth import AuthMiddleware, CurrentUser
from cloud.core.config import Config, Secret, load_config, load_storage_config
from cloud.core.csrf import OriginCheckMiddleware
from cloud.core.db import Pool, create_pool, open_pool
from cloud.core.errors import ErrorMiddleware, http_exception_handler
from cloud.core.logging import RequestLogMiddleware, configure_logging
from cloud.core.maintenance import run_daily
from cloud.core.migrations import SCHEMA_VERSION, check_schema_version
from cloud.core.security_headers import SecurityHeadersMiddleware
from cloud.core.storage import Storage, create_storage
from cloud.modules.identity import cleanup as identity_cleanup
from cloud.modules.identity import routes as identity_routes
from cloud.modules.identity.accounts import passwords
from cloud.modules.identity.accounts import service as accounts_service
from cloud.modules.identity.mfa import service as mfa_service
from cloud.modules.identity.oidc import routes as oidc_routes
from cloud.modules.identity.oidc import signing_keys
from cloud.modules.notes import folder_routes as notes_folder_routes
from cloud.modules.notes import graph_routes as notes_graph_routes
from cloud.modules.notes import routes as notes_routes
from cloud.modules.notes import service as notes_service
from cloud.modules.notes import version_routes as notes_version_routes

# Forms here are small; anything larger is refused (413) before it is parsed.
# Uploads get their own limit on their own routes (Route max_body_size).
MAX_BODY_SIZE = 64 * 1024


class AppState(TypedDict):
    """Shared resources, available to requests as `request.state`."""

    db_pool: Pool
    mfa_key: Secret
    public_origin: str
    timezone: ZoneInfo  # "today" and "now" for everyone (Config.timezone)
    signing_keys: signing_keys.SigningKeys
    navigation: tuple[ui.NavGroup, ...]
    account_menu: ui.NavGroup
    storage: Storage


async def healthz(request: Request) -> PlainTextResponse:
    # Deliberately says nothing about versions or internals: it is reachable
    # by the reverse proxy and must not help anyone fingerprint the app.
    return PlainTextResponse("ok")


async def resolve_user(pool: Pool, token: str) -> CurrentUser | None:
    """Adapter for core.auth, which may not import the identity module."""
    async with pool.connection() as conn:
        user = await accounts_service.resolve_session(conn, token)
        # MFA is required for platform admins (docs/adr/0003): until it is
        # set up, their session only opens the setup pages.
        needs_mfa_setup = user is not None and (
            user.is_platform_admin and not await mfa_service.has_mfa(conn, user.id)
        )
    if user is None:
        return None
    return CurrentUser(
        id=user.id,
        username=user.username,
        display_name=user.display_name,
        is_platform_admin=user.is_platform_admin,
        needs_mfa_setup=needs_mfa_setup,
    )


def create_app(config: Config, storage: Storage) -> Starlette:
    # A job gets only a connection (maintenance knows no storage).
    async def remove_note_objects(conn: AsyncConnection[TupleRow]) -> None:
        await notes_service.remove_queued_objects(conn, storage)

    @asynccontextmanager
    async def lifespan(app: Starlette) -> AsyncIterator[AppState]:
        # First: without a usable signing key the app must not start at all.
        keys = signing_keys.load(config.signing_keys_dir)
        pool = create_pool(config.database_url)
        cleanup: asyncio.Task[None] | None = None
        try:
            await open_pool(pool)
            # Before any request: a half-migrated database gives errors at
            # best and skipped checks at worst (fail securely).
            async with pool.connection() as conn:
                await check_schema_version(conn, SCHEMA_VERSION)
            await passwords.prewarm()
            cleanup = asyncio.create_task(
                run_daily(
                    pool,
                    [
                        purge_old_events,
                        identity_cleanup.purge_expired,
                        notes_service.purge_old_trash,
                        remove_note_objects,
                    ],
                )
            )
            yield {
                "db_pool": pool,
                "mfa_key": config.mfa_key,
                "public_origin": config.public_origin,
                "timezone": config.timezone,
                "signing_keys": keys,
                # The menu: each module's part, in this order.
                "navigation": (
                    *identity_routes.NAVIGATION,
                    *notes_routes.NAVIGATION,
                    *identity_routes.ADMIN_NAVIGATION,
                ),
                "account_menu": identity_routes.ACCOUNT_MENU,
                "storage": storage,
            }
        finally:
            if cleanup is not None:
                cleanup.cancel()
                with suppress(asyncio.CancelledError):
                    await cleanup
            await pool.close()

    routes = [
        Route("/healthz", healthz, methods=["GET"]),
        # The shared look; StaticFiles refuses paths outside the folder.
        Mount(ui.STATIC_PREFIX, app=StaticFiles(directory=ui.STATIC_DIR)),
        *identity_routes.routes,
        *oidc_routes.routes,
        *notes_routes.routes,
        *notes_folder_routes.routes,
        *notes_version_routes.routes,
        *notes_graph_routes.routes,
    ]
    return Starlette(
        debug=config.debug,
        routes=routes,
        # Order matters, outermost first. ErrorMiddleware runs inside
        # RequestLogMiddleware, so a crash is logged with its request id;
        # security headers are added to error pages too; cross-site requests
        # are refused before any session is looked up.
        middleware=[
            Middleware(RequestLogMiddleware),
            Middleware(ErrorMiddleware),
            Middleware(SecurityHeadersMiddleware),
            Middleware(OriginCheckMiddleware),
            Middleware(
                AuthMiddleware,
                resolve=resolve_user,
                setup_url=identity_routes.MFA_SETUP_URL,
                setup_paths=identity_routes.MFA_SETUP_PATHS | ui.ASSET_PATHS,
            ),
        ],
        exception_handlers={HTTPException: http_exception_handler},
        lifespan=lifespan,
        max_body_size=MAX_BODY_SIZE,
    )


def build_app() -> Starlette:
    """Entry point for uvicorn (`--factory`): config comes from the environment."""
    config = load_config(os.environ)
    configure_logging(debug=config.debug)
    # Required: without it the app does not start (fail securely), rather
    # than failing at the first upload.
    storage = create_storage(load_storage_config(os.environ))
    return create_app(config, storage)
