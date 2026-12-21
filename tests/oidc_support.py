"""Shared steps of the OIDC tests: get a code, exchange it, read the reply."""

import base64
import hashlib
import secrets
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from urllib.parse import parse_qs, urlencode, urlsplit

from psycopg import AsyncConnection
from psycopg.rows import TupleRow

from cloud.modules.identity.models import (
    NewAccessToken,
    NewRefreshToken,
    OAuthClient,
    User,
)
from cloud.modules.identity.oidc import repo as oidc_repo
from cloud.modules.identity.oidc import service as oidc_service
from cloud.modules.identity.oidc import signing_keys
from cloud.modules.identity.oidc.oauth_server import OAuthReply, OAuthRequest
from config_support import signing_keys_for_tests

type Conn = AsyncConnection[TupleRow]

ISSUER = "https://cloud.example"
REDIRECT = "https://app.example/callback"
KEYS = signing_keys.load(signing_keys_for_tests())
OFFLINE = "openid profile offline_access"


@dataclass(frozen=True, slots=True)
class Grant:
    """What the client holds after /authorize."""

    code: str
    verifier: str
    nonce: str


async def grant_for(
    conn: Conn, user: User, session: str, client: OAuthClient, scope: str
) -> Grant:
    verifier = secrets.token_urlsafe(48)
    nonce = secrets.token_urlsafe(16)
    reply = await authorize_as(conn, user, session, client, scope, verifier, nonce)
    assert isinstance(reply, OAuthReply) and reply.location is not None
    code = parse_qs(urlsplit(reply.location).query)["code"][0]
    return Grant(code=code, verifier=verifier, nonce=nonce)


async def authorize_as(
    conn: Conn,
    user: User,
    session: str,
    client: OAuthClient,
    scope: str,
    verifier: str = "v" * 43,
    nonce: str = "n",
) -> oidc_service.ConsentNeeded | OAuthReply:
    """A valid /authorize request of `user`, as first opened (no decision)."""
    digest = hashlib.sha256(verifier.encode()).digest()
    query = {
        "response_type": "code",
        "client_id": client.client_id,
        "redirect_uri": REDIRECT,
        "scope": scope,
        "state": "xyz",
        "nonce": nonce,
        "code_challenge": base64.urlsafe_b64encode(digest).rstrip(b"=").decode(),
        "code_challenge_method": "S256",
    }
    return await oidc_service.authorize(
        conn,
        OAuthRequest(
            method="GET",
            uri=f"{ISSUER}/authorize?{urlencode(query)}",
            headers={},
            query=list(query.items()),
            form=[],
            from_query=True,
        ),
        user_id=user.id,
        session_token=session,
        decision=None,
    )


def fields(
    client: OAuthClient, grant: Grant, **overrides: str
) -> list[tuple[str, str]]:
    values = {
        "grant_type": "authorization_code",
        "code": grant.code,
        "redirect_uri": REDIRECT,
        "client_id": client.client_id,
        "code_verifier": grant.verifier,
        **overrides,
    }
    return [(k, v) for k, v in values.items() if v != "-"]  # "-": leave it out


def basic(client: OAuthClient, secret: str) -> dict[str, str]:
    """client_secret_basic (RFC 6749 2.3.1), with the header name as sent."""
    pair = f"{client.client_id}:{secret}".encode()
    return {"authorization": "Basic " + base64.b64encode(pair).decode()}


async def exchange(
    conn: Conn, form: list[tuple[str, str]], headers: dict[str, str] | None = None
) -> OAuthReply:
    request = OAuthRequest(
        method="POST",
        uri=f"{ISSUER}/token",
        headers={
            "content-type": "application/x-www-form-urlencoded",
            **(headers or {}),
        },
        query=[],
        form=form,
        from_query=False,
    )
    return await oidc_service.token(conn, request, keys=KEYS, issuer=ISSUER)


def body(reply: OAuthReply) -> dict[str, object]:
    assert isinstance(reply.body, dict)
    return reply.body


def error_of(reply: OAuthReply) -> object:
    assert reply.status in (400, 401)
    return body(reply)["error"]


async def audit_count(conn: Conn, action: str) -> int:
    cursor = await conn.execute(
        "SELECT count(*) FROM audit_events WHERE created_at = now() AND action = %s",
        [action],
    )
    row = await cursor.fetchone()
    assert row is not None
    return int(row[0])


async def access_tokens(conn: Conn) -> int:
    cursor = await conn.execute("SELECT count(*) FROM access_tokens")
    row = await cursor.fetchone()
    assert row is not None
    return int(row[0])


@dataclass(frozen=True, slots=True)
class Tokens:
    refresh: str
    access: str


def digest(value: str) -> bytes:
    return hashlib.sha256(value.encode()).digest()


async def offline_tokens(conn: Conn, user: User, client: OAuthClient) -> Tokens:
    """A refresh family with one refresh and one access token, as /token makes."""
    family = uuid.uuid7()
    refresh = secrets.token_urlsafe(32)
    access = secrets.token_urlsafe(32)
    await oidc_repo.insert_refresh_family(
        conn,
        NewRefreshToken(
            token=refresh,
            family_id=family,
            new_family=True,
            client_id=client.id,
            user_id=user.id,
            scope=OFFLINE,
            auth_time=datetime.now(UTC),
        ),
        timedelta(days=30),
    )
    await oidc_repo.insert_refresh_token(
        conn, family, digest(refresh), timedelta(days=14)
    )
    await oidc_repo.insert_access_token(
        conn,
        NewAccessToken(
            token=access,
            client_id=client.id,
            user_id=user.id,
            scope=OFFLINE,
            family_id=family,
        ),
        digest(access),
        timedelta(minutes=10),
    )
    return Tokens(refresh=refresh, access=access)
