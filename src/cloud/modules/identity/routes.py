"""All identity pages for the app: each part's routes, the menu, and the
pages an admin without MFA may still reach.

The pages themselves are in the sub-packages (accounts, mfa, organizations,
admin, oidc, settings); this only puts them together.
"""

from pathlib import Path

from starlette.routing import BaseRoute, Mount
from starlette.staticfiles import StaticFiles

from cloud.core import ui
from cloud.modules.identity.accounts import routes as accounts_routes
from cloud.modules.identity.admin import clients_routes, users_routes
from cloud.modules.identity.mfa import routes as mfa_routes
from cloud.modules.identity.oidc import app_access_routes
from cloud.modules.identity.organizations import routes as organizations_routes
from cloud.modules.identity.settings import routes as settings_routes

# This module's part of the menu: only pages that exist. Each page checks
# access itself; the admin group is merely hidden from others.
NAVIGATION = (
    ui.NavGroup(
        None,
        (
            ui.NavItem("/", "Start", "house"),
            ui.NavItem("/organizations", "Organisaties", "building"),
        ),
    ),
)

# Last in the menu, after every module's pages.
ADMIN_NAVIGATION = (
    ui.NavGroup(
        "Beheer",
        (
            ui.NavItem("/admin/users", "Gebruikers", "users"),
            ui.NavItem("/admin/organizations", "Organisaties", "building"),
            ui.NavItem("/admin/clients", "Apps (OIDC)", "key-round"),
        ),
        admin_only=True,
    ),
)

# One's own account: under the name in the topbar, not in the sidebar.
ACCOUNT_MENU = ui.NavGroup(
    None,
    (
        ui.NavItem("/account/mfa", "Beveiliging", "shield-check"),
        ui.NavItem("/account/apps", "Apps met toegang", "app-window"),
        ui.NavItem("/account/appearance", "Weergave", "palette"),
    ),
)

# Where a platform admin without MFA is held, and the only pages they can
# reach until it is set up (see core.auth.AuthMiddleware).
MFA_SETUP_URL = "/account/mfa"
MFA_SETUP_PATHS = frozenset(
    {
        "/account/mfa",
        "/account/mfa/setup",
        "/account/mfa/confirm",
        "/account/passkeys/options",
        "/account/passkeys",
        "/static/identity/passkeys.js",
        "/logout",
    }
)

routes: list[BaseRoute] = [
    *accounts_routes.routes,
    *mfa_routes.routes,
    *users_routes.routes,
    *clients_routes.routes,
    *app_access_routes.routes,
    *settings_routes.routes,
    *organizations_routes.routes,
    # Only this module's own files; StaticFiles refuses paths outside it.
    Mount(
        "/static/identity",
        app=StaticFiles(directory=Path(__file__).parent / "static"),
    ),
]
