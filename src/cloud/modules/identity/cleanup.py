"""The daily clean-up of identity: whatever can no longer be used."""

from psycopg import AsyncConnection
from psycopg.rows import TupleRow

from cloud.modules.identity.accounts import credentials
from cloud.modules.identity.accounts import repo as accounts_repo
from cloud.modules.identity.mfa import repo as mfa_repo
from cloud.modules.identity.oidc import repo as oidc_repo

type Conn = AsyncConnection[TupleRow]


async def purge_expired(conn: Conn) -> None:
    """The daily clean-up of identity: whatever can no longer be used.

    Most of these are also purged on the way, when new rows are written; this
    catches the tables nobody writes to for a while.
    """
    await accounts_repo.purge_sessions(conn)
    await mfa_repo.purge_challenges(conn)
    await mfa_repo.purge_passkey_login_challenges(conn)
    await accounts_repo.purge_login_failures(conn, credentials.THROTTLE_WINDOW)
    await oidc_repo.purge_authorization_codes(conn)
    await oidc_repo.purge_access_tokens(conn)
    await oidc_repo.purge_refresh_families(conn)
    await oidc_repo.purge_consents(conn)
