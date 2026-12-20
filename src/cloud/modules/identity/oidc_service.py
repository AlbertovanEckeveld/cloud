"""OpenID Connect: the rules around Authlib, with the database.

Loads what oauth_server.py will ask for, lets it decide, writes what it
produced, and audits the outcome, all in the caller's transaction. Codes
and tokens are stored only as hashes.
"""

import hashlib
import re
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import timedelta

from psycopg import AsyncConnection
from psycopg.rows import TupleRow

from cloud.core.audit import AuditEvent, Outcome, record
from cloud.modules.identity import repo
from cloud.modules.identity.models import AuthorizationCode, OAuthClient, Status
from cloud.modules.identity.oauth_server import (
    ACCESS_TOKEN_LIFETIME,
    MAX_NONCE_LENGTH,
    Context,
    IdTokenSigner,
    OAuthReply,
    OAuthRequest,
    check_authorization,
    issue_token,
    user_claims,
)
from cloud.modules.identity.service import NotAllowedError
from cloud.modules.identity.signing_keys import SigningKeys

type Conn = AsyncConnection[TupleRow]

# Short-lived on purpose: the client exchanges it within seconds (RFC 9700).
CODE_LIFETIME = timedelta(seconds=60)
CLIENT_ID = re.compile(r"[A-Za-z0-9_-]{16,64}")
MAX_SESSION_TOKEN = 100
MAX_CODE_LENGTH = 100  # ours are 48 characters
MAX_ACCESS_TOKEN_LENGTH = 100  # ours are 43 characters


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
    client = await _client(conn, data.get("client_id", ""))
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


async def token(
    conn: Conn, request: OAuthRequest, *, keys: SigningKeys, issuer: str
) -> OAuthReply:
    """One /token request: a code exchanged for tokens, at most once.

    The code is taken out of the database before any check, so a wrong
    verifier or redirect URI burns it: whoever tried it has it. A code
    is only taken for a known client, so a guess at the client cannot
    burn someone else's code.
    """
    client = code = user = None
    if not request.repeats_a_parameter:  # refused by issue_token
        data = request.payload.data
        client = await _client(conn, data.get("client_id", ""))
        value = data.get("code", "")
        if client is not None and 0 < len(value) <= MAX_CODE_LENGTH:
            code = await repo.take_authorization_code(conn, _digest(value))
        if code is not None:
            user = await repo.get_user(conn, code.user_id)
    context = Context(
        client=client, code=code, user=user, signer=IdTokenSigner(keys.active, issuer)
    )
    reply = issue_token(context, request)
    if reply.status == 200:  # stored only if handed out
        await repo.purge_access_tokens(conn)
        for new in context.new_access_tokens:
            await repo.insert_access_token(
                conn, new, _digest(new.token), ACCESS_TOKEN_LIFETIME
            )
    if client is not None and code is not None:
        await _audit_exchange(conn, client, code, reply)
    return reply


async def userinfo(conn: Conn, access_token: str) -> dict[str, object] | None:
    """The claims for a live access token of an active user; None otherwise.

    One answer for every refusal, so a caller learns nothing about why.
    """
    if not 0 < len(access_token) <= MAX_ACCESS_TOKEN_LENGTH:
        return None
    found = await repo.get_access_token(conn, _digest(access_token))
    # Only OpenID Connect tokens are issued; checked anyway.
    if found is None or "openid" not in found.scope.split():
        return None
    user = await repo.get_user(conn, found.user_id)
    if user is None or user.status is not Status.ACTIVE:
        return None
    return user_claims(user, found.scope)


async def _client(conn: Conn, client_id: str) -> OAuthClient | None:
    if not CLIENT_ID.fullmatch(client_id):
        return None
    return await repo.get_oauth_client(conn, client_id)


async def _audit_exchange(
    conn: Conn, client: OAuthClient, code: AuthorizationCode, reply: OAuthReply
) -> None:
    """Every use of a real code: a refused one may be a stolen code."""
    issued = reply.status == 200
    error = reply.body.get("error") if isinstance(reply.body, Mapping) else None
    await record(
        conn,
        AuditEvent(
            action=(
                "identity.oauth_token_issued"
                if issued
                else "identity.oauth_token_refused"
            ),
            outcome=Outcome.SUCCESS if issued else Outcome.FAILURE,
            actor_id=code.user_id,
            target_type="oauth_client",
            target_id=client.client_id,
            details={"scope": code.scope} if issued else {"error": str(error)},
        ),
    )


def _digest(value: str) -> bytes:
    return hashlib.sha256(value.encode()).digest()
