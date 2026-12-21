"""`make create-admin`: create the first platform admin on a fresh install.

Only works while no platform admin exists; after that, admins create users
through the service. The password is read with getpass: never from argv or
an environment variable, where it would end up in shell history or `ps`.
"""

import asyncio
import getpass
import os
import sys
from collections.abc import Mapping

import psycopg
from psycopg import AsyncConnection

from cloud.core.config import ConfigError, load_database_url
from cloud.modules.identity.accounts import service as accounts_service
from cloud.modules.identity.errors import IdentityError


class BootstrapInputError(Exception):
    pass


def main(environ: Mapping[str, str]) -> int:
    try:
        database_url = load_database_url(environ)
        username = input("username: ")
        display_name = input("display name: ")
        password = getpass.getpass("password: ")
        if getpass.getpass("repeat password: ") != password:
            raise BootstrapInputError("passwords do not match")
        created = asyncio.run(
            _create(database_url.reveal(), username, display_name, password)
        )
    except (ConfigError, BootstrapInputError, IdentityError, psycopg.Error) as error:
        print(f"create-admin: {error}", file=sys.stderr)
        return 1
    print(f"created platform admin {created}")
    return 0


async def _create(url: str, username: str, display_name: str, password: str) -> str:
    async with await AsyncConnection.connect(url) as conn, conn.transaction():
        user = await accounts_service.bootstrap_admin(
            conn, username=username, display_name=display_name, password=password
        )
    return user.username


if __name__ == "__main__":
    sys.exit(main(os.environ))
