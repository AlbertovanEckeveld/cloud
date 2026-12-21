"""`make reset-mfa`: remove someone's second factor, from the server itself.

For a lost phone without recovery codes, including a platform admin's own
(admins cannot reset themselves in the app). Whoever runs this already has
the database credentials, so it acts as the operator: the audit event has no
actor. The user is logged out everywhere.
"""

import asyncio
import os
import sys
from collections.abc import Mapping

import psycopg
from psycopg import AsyncConnection

from cloud.core.config import ConfigError, load_database_url
from cloud.modules.identity import errors
from cloud.modules.identity.accounts import service as accounts_service
from cloud.modules.identity.errors import IdentityError
from cloud.modules.identity.mfa import service as mfa_service


class CancelledError(Exception):
    pass


async def run(environ: Mapping[str, str]) -> int:
    try:
        database_url = load_database_url(environ)
        username = input("username: ")
        answer = input(
            f"reset two-step verification of {username} and log them out"
            " everywhere? type 'yes': "
        )
        if answer != "yes":
            raise CancelledError("cancelled")
        await _reset(database_url.reveal(), username)
    except (ConfigError, CancelledError, IdentityError, psycopg.Error) as error:
        print(f"reset-mfa: {error}", file=sys.stderr)
        return 1
    print(f"reset two-step verification of {username}")
    return 0


async def _reset(url: str, username: str) -> None:
    async with await AsyncConnection.connect(url) as conn, conn.transaction():
        user = await accounts_service.find_user(conn, username)
        if user is None:
            raise errors.InvalidInputError("user does not exist")
        await mfa_service.reset_mfa(conn, None, user.id)


if __name__ == "__main__":
    sys.exit(asyncio.run(run(os.environ)))
