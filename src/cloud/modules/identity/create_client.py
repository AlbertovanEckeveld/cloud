"""`make create-client`: register a public OIDC client from the server.

A stopgap until client management (G4): whoever can run this already has
the database URL, so it needs no login. Only public clients, which prove
themselves with PKCE; nothing secret is asked or printed.
"""

import asyncio
import os
import sys
from collections.abc import Mapping

import psycopg
from psycopg import AsyncConnection

from cloud.core.config import ConfigError, load_database_url
from cloud.modules.identity import oidc_service
from cloud.modules.identity.models import OAuthClient
from cloud.modules.identity.oauth_server import SCOPES_SUPPORTED
from cloud.modules.identity.service import IdentityError

# offline_access (refresh tokens) only when asked for: long-lived access is
# a choice, not a default.
DEFAULT_SCOPES = ("openid", "profile", "email")


def main(environ: Mapping[str, str]) -> int:
    try:
        database_url = load_database_url(environ)
        name = input("name (shown on the consent page): ")
        redirect_uris = input("redirect URIs (separated by spaces): ").split()
        scopes = input(
            f"scopes, out of {' '.join(SCOPES_SUPPORTED)}"
            f" [{' '.join(DEFAULT_SCOPES)}]: "
        ).split()
        first_party = input("first party, no consent page? [y/N]: ").strip() == "y"
        client = asyncio.run(
            _create(
                database_url.reveal(),
                name=name,
                redirect_uris=redirect_uris,
                scopes=scopes or list(DEFAULT_SCOPES),
                first_party=first_party,
            )
        )
    except (ConfigError, IdentityError, psycopg.Error) as error:
        print(f"create-client: {error}", file=sys.stderr)
        return 1
    print(f"created client {client.name!r}\nclient_id: {client.client_id}")
    return 0


async def _create(
    url: str,
    *,
    name: str,
    redirect_uris: list[str],
    scopes: list[str],
    first_party: bool,
) -> OAuthClient:
    async with await AsyncConnection.connect(url) as conn, conn.transaction():
        return await oidc_service.create_client(
            conn,
            name=name,
            redirect_uris=redirect_uris,
            scopes=scopes,
            first_party=first_party,
        )


if __name__ == "__main__":
    sys.exit(main(os.environ))
