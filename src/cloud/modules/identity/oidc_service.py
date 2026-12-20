"""OpenID Connect: the rules around Authlib, with the database.

Loads what oauth_server.py will ask for, lets it decide, writes what it
produced, and audits the outcome, all in the caller's transaction. Codes
are stored only as hashes.
"""

import hashlib
import re
import uuid
from dataclasses import dataclass
from datetime import timedelta

from psycopg import AsyncConnection
from psycopg.rows import TupleRow

from cloud.core.audit import AuditEvent, Outcome, record
from cloud.modules.identity import repo
from cloud.modules.identity.oauth_server import (
    MAX_NONCE_LENGTH,
    Context,
    OAuthReply,
    OAuthRequest,
    check_authorization,
)
from cloud.modules.identity.service import NotAllowedError

type Conn = AsyncConnection[TupleRow]

# Short-lived on purpose: the client exchanges it within seconds (RFC 9700).
CODE_LIFETIME = timedelta(seconds=60)
CLIENT_ID = re.compile(r"[A-Za-z0-9_-]{16,64}")
MAX_SESSION_TOKEN = 100


@dataclass(frozen=True, slots=True)
class ConsentNeeded:
    """Show the consent page: which app, and what it would get."""

    client_name: str
    scope: tuple[str, ...]


async def authorize(
    conn: Conn,
    request: OAuthRequest,
    *,
    user_id: uuid.UUID,
    session_token: str,
    decision: bool | None,
) -> ConsentNeeded | OAuthReply:
    """One /authorize request of a logged-in user.

    `decision` is None when the page is first opened, then True or False
    from the consent form. The whole request is validated again each time,
    so a decision can never apply to a request that was not checked.
    """
    if not session_token or len(session_token) > MAX_SESSION_TOKEN:
        raise NotAllowedError("not allowed")
    auth_time = await repo.session_started_at(conn, _digest(session_token))
    if auth_time is None:
        raise NotAllowedError("not allowed")
    data = request.payload.data
    client_id = data.get("client_id", "")
    client = (
        await repo.get_oauth_client(conn, client_id)
        if CLIENT_ID.fullmatch(client_id)
        else None
    )
    nonce = data.get("nonce", "")
    nonce_in_use = (
        client is not None
        and 0 < len(nonce) <= MAX_NONCE_LENGTH
        and await repo.nonce_in_use(conn, client.id, nonce)
    )
    context = Context(
        client=client, user_id=user_id, auth_time=auth_time, nonce_in_use=nonce_in_use
    )
    pending = check_authorization(context, request)
    if isinstance(pending, OAuthReply):
        return pending
    if client is None:  # refused by check_authorization already; never trust that
        raise NotAllowedError("not allowed")
    if decision is None and not client.first_party:
        if pending.silent:
            return pending.consent_required()
        return ConsentNeeded(client_name=client.name, scope=pending.scope)
    approved = decision is True or (decision is None and client.first_party)
    reply = pending.decide(approved)
    await repo.purge_authorization_codes(conn)
    for code in context.new_codes:
        await repo.insert_authorization_code(
            conn, code, _digest(code.code), CODE_LIFETIME
        )
    await record(
        conn,
        AuditEvent(
            action="identity.oauth_authorized" if approved else "identity.oauth_denied",
            outcome=Outcome.SUCCESS,
            actor_id=user_id,
            target_type="oauth_client",
            target_id=client.client_id,
            details={"scope": " ".join(pending.scope)},
        ),
    )
    return reply


def _digest(value: str) -> bytes:
    return hashlib.sha256(value.encode()).digest()
