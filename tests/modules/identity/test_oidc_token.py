"""The token step of OIDC: a code in, an access token and an ID token out."""

import base64
import hashlib
import ipaddress
import secrets
from dataclasses import dataclass
from datetime import UTC, datetime
from urllib.parse import parse_qs, urlencode, urlsplit

import pytest
import pytest_asyncio
from joserfc import jwt
from joserfc.jwk import KeySet
from psycopg import AsyncConnection
from psycopg.rows import TupleRow

from cloud.modules.identity import oidc_service, passwords, repo, service, signing_keys
from cloud.modules.identity.models import OAuthClient, Status, User
from cloud.modules.identity.oauth_server import OAuthReply, OAuthRequest
from config_support import signing_keys_for_tests
from identity_support import seed_client, seed_user

type Conn = AsyncConnection[TupleRow]

ISSUER = "https://cloud.example"
REDIRECT = "https://app.example/callback"
PASSWORD = "correct horse battery staple"
IP = ipaddress.ip_address("192.0.2.41")
KEYS = signing_keys.load(signing_keys_for_tests())


@pytest_asyncio.fixture
async def alice(db: Conn) -> User:
    await db.execute("DELETE FROM login_failures")
    user = await seed_user(db, "alice")
    await repo.set_password_hash(db, user.id, await passwords.hash_password(PASSWORD))
    return user


@pytest_asyncio.fixture
async def session(db: Conn, alice: User) -> str:
    result = await service.login(db, "alice", PASSWORD, ip=IP, user_agent="test")
    assert isinstance(result, service.LoginResult)
    return result.token


@pytest_asyncio.fixture
async def app(db: Conn) -> OAuthClient:
    return await seed_client(db, redirect_uri=REDIRECT, first_party=True)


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
    digest = hashlib.sha256(verifier.encode()).digest()
    nonce = secrets.token_urlsafe(16)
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
    reply = await oidc_service.authorize(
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
    assert isinstance(reply, OAuthReply) and reply.location is not None
    code = parse_qs(urlsplit(reply.location).query)["code"][0]
    return Grant(code=code, verifier=verifier, nonce=nonce)


@pytest_asyncio.fixture
async def grant(db: Conn, alice: User, session: str, app: OAuthClient) -> Grant:
    return await grant_for(db, alice, session, app, "openid profile")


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


async def exchange(conn: Conn, form: list[tuple[str, str]]) -> OAuthReply:
    request = OAuthRequest(
        method="POST",
        uri=f"{ISSUER}/token",
        headers={"content-type": "application/x-www-form-urlencoded"},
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


def id_token_claims(reply: OAuthReply) -> dict[str, object]:
    value = body(reply)["id_token"]
    assert isinstance(value, str)
    public = KeySet.import_key_set(KEYS.jwks())
    token = jwt.decode(value, public, algorithms=["RS256"])
    assert token.header["kid"] == KEYS.active.kid
    return dict(token.claims)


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


# --- the good path --------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_valid_code_gives_an_access_token_and_an_id_token(
    db: Conn, app: OAuthClient, grant: Grant
) -> None:
    reply = await exchange(db, fields(app, grant))

    assert reply.status == 200
    found = body(reply)
    assert found["token_type"] == "Bearer"
    assert found["expires_in"] == 600
    assert found["scope"] == "openid profile"
    assert "refresh_token" not in found  # rotation follows in G3
    assert isinstance(found["access_token"], str)
    assert len(found["access_token"]) >= 43


@pytest.mark.asyncio
async def test_the_id_token_is_signed_and_names_issuer_client_and_user(
    db: Conn, alice: User, session: str, app: OAuthClient, grant: Grant
) -> None:
    reply = await exchange(db, fields(app, grant))

    claims = id_token_claims(reply)
    assert claims["iss"] == ISSUER
    assert claims["aud"] == app.client_id
    assert claims["sub"] == str(alice.id)
    assert claims["nonce"] == grant.nonce
    assert isinstance(claims["iat"], int) and isinstance(claims["exp"], int)
    assert claims["exp"] - claims["iat"] == 300
    assert abs(claims["iat"] - datetime.now(UTC).timestamp()) < 60
    assert "at_hash" in claims
    started = await repo.session_started_at(
        db, hashlib.sha256(session.encode()).digest()
    )
    assert started is not None
    assert claims["auth_time"] == int(started.timestamp())


@pytest.mark.asyncio
async def test_profile_gives_the_names_and_nothing_else(
    db: Conn, alice: User, app: OAuthClient, grant: Grant
) -> None:
    claims = id_token_claims(await exchange(db, fields(app, grant)))

    assert claims["name"] == alice.display_name
    assert claims["preferred_username"] == "alice"
    assert "email" not in claims


@pytest.mark.asyncio
async def test_openid_alone_gives_only_the_subject(
    db: Conn, alice: User, session: str, app: OAuthClient
) -> None:
    grant = await grant_for(db, alice, session, app, "openid")

    claims = id_token_claims(await exchange(db, fields(app, grant)))

    assert claims["sub"] == str(alice.id)
    assert "name" not in claims and "preferred_username" not in claims


@pytest.mark.asyncio
async def test_email_is_given_but_never_claimed_verified(
    db: Conn, alice: User, session: str, app: OAuthClient
) -> None:
    await db.execute(
        "UPDATE users SET email = 'alice@example.org' WHERE id = %s", [alice.id]
    )
    grant = await grant_for(db, alice, session, app, "openid email")

    claims = id_token_claims(await exchange(db, fields(app, grant)))

    assert claims["email"] == "alice@example.org"
    assert claims["email_verified"] is False  # no mail server ever checked it


@pytest.mark.asyncio
async def test_without_an_email_address_there_is_no_email_claim(
    db: Conn, alice: User, session: str, app: OAuthClient
) -> None:
    grant = await grant_for(db, alice, session, app, "openid email")

    claims = id_token_claims(await exchange(db, fields(app, grant)))

    assert "email" not in claims and "email_verified" not in claims


@pytest.mark.asyncio
async def test_only_a_hash_of_the_access_token_is_stored(
    db: Conn, alice: User, app: OAuthClient, grant: Grant
) -> None:
    reply = await exchange(db, fields(app, grant))
    token = body(reply)["access_token"]
    assert isinstance(token, str)

    cursor = await db.execute(
        "SELECT client_id, user_id, scope, expires_at - now() <= interval '10 minutes'"
        " FROM access_tokens WHERE token_hash = %s",
        [hashlib.sha256(token.encode()).digest()],
    )
    assert await cursor.fetchone() == (app.id, alice.id, "openid profile", True)
    cursor = await db.execute("SELECT * FROM access_tokens")
    assert token not in repr(await cursor.fetchall())


@pytest.mark.asyncio
async def test_issuing_is_audited_without_the_token(
    db: Conn, app: OAuthClient, grant: Grant
) -> None:
    reply = await exchange(db, fields(app, grant))

    assert await audit_count(db, "identity.oauth_token_issued") == 1
    cursor = await db.execute("SELECT * FROM audit_events")
    everything = repr(await cursor.fetchall())
    assert str(body(reply)["access_token"]) not in everything
    assert grant.code not in everything


@pytest.mark.asyncio
async def test_expired_access_tokens_are_purged(
    db: Conn, alice: User, session: str, app: OAuthClient, grant: Grant
) -> None:
    await exchange(db, fields(app, grant))
    await db.execute(
        "UPDATE access_tokens SET expires_at = now() - interval '1 second'"
    )
    second = await grant_for(db, alice, session, app, "openid")

    await exchange(db, fields(app, second))

    assert await access_tokens(db) == 1


# --- the code: once, for this client, this redirect and this verifier -----------


@pytest.mark.asyncio
async def test_a_code_works_only_once(db: Conn, app: OAuthClient, grant: Grant) -> None:
    assert (await exchange(db, fields(app, grant))).status == 200

    again = await exchange(db, fields(app, grant))

    assert error_of(again) == "invalid_grant"
    assert "access_token" not in body(again)
    assert await access_tokens(db) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("override", "error"),
    [
        ({"code_verifier": secrets.token_urlsafe(48)}, "invalid_grant"),
        ({"code_verifier": "-"}, "invalid_request"),
        ({"code_verifier": "short"}, "invalid_request"),
        ({"redirect_uri": "https://evil.example/callback"}, "invalid_grant"),
        ({"redirect_uri": "-"}, "invalid_grant"),
    ],
)
async def test_a_wrong_exchange_burns_the_code(
    db: Conn, app: OAuthClient, grant: Grant, override: dict[str, str], error: str
) -> None:
    # Whoever tries a code with the wrong proof has it: it is gone for good.
    failed = await exchange(db, fields(app, grant, **override))

    assert error_of(failed) == error
    assert error_of(await exchange(db, fields(app, grant))) == "invalid_grant"
    assert await access_tokens(db) == 0
    assert await audit_count(db, "identity.oauth_token_refused") >= 1


@pytest.mark.asyncio
async def test_another_client_cannot_use_the_code(
    db: Conn, app: OAuthClient, grant: Grant
) -> None:
    other = await seed_client(db, redirect_uri=REDIRECT, first_party=True)

    reply = await exchange(db, fields(other, grant))

    assert error_of(reply) == "invalid_grant"
    assert error_of(await exchange(db, fields(app, grant))) == "invalid_grant"


@pytest.mark.asyncio
async def test_an_expired_code_is_refused(
    db: Conn, app: OAuthClient, grant: Grant
) -> None:
    await db.execute(
        "UPDATE authorization_codes SET expires_at = now() - interval '1 second'"
    )

    assert error_of(await exchange(db, fields(app, grant))) == "invalid_grant"


@pytest.mark.asyncio
@pytest.mark.parametrize("code", [secrets.token_urlsafe(36), "x" * 5000, "-"])
async def test_an_unknown_code_is_refused(
    db: Conn, app: OAuthClient, grant: Grant, code: str
) -> None:
    reply = await exchange(db, fields(app, grant, code=code))

    assert error_of(reply) in ("invalid_grant", "invalid_request")
    assert await access_tokens(db) == 0


@pytest.mark.asyncio
async def test_a_disabled_user_gets_no_tokens(
    db: Conn, alice: User, app: OAuthClient, grant: Grant
) -> None:
    await repo.set_user_status(db, alice.id, Status.DISABLED)

    reply = await exchange(db, fields(app, grant))

    assert error_of(reply) == "invalid_grant"
    assert await access_tokens(db) == 0


# --- the client and the request ---------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "client_id", [secrets.token_urlsafe(16), "x" * 1000, "bad id!", "-"]
)
async def test_an_unknown_client_is_refused(
    db: Conn, app: OAuthClient, grant: Grant, client_id: str
) -> None:
    reply = await exchange(db, fields(app, grant, client_id=client_id))

    assert error_of(reply) == "invalid_client"
    # A guess at the client cannot burn someone else's code.
    assert (await exchange(db, fields(app, grant))).status == 200


@pytest.mark.asyncio
async def test_a_public_client_must_not_send_a_secret(
    db: Conn, app: OAuthClient, grant: Grant
) -> None:
    reply = await exchange(db, fields(app, grant, client_secret="guess"))

    assert error_of(reply) == "invalid_client"


@pytest.mark.asyncio
@pytest.mark.parametrize("grant_type", ["password", "client_credentials", "-"])
async def test_other_grant_types_are_not_supported(
    db: Conn, app: OAuthClient, grant: Grant, grant_type: str
) -> None:
    reply = await exchange(db, fields(app, grant, grant_type=grant_type))

    assert error_of(reply) == "unsupported_grant_type"


@pytest.mark.asyncio
async def test_a_repeated_parameter_is_refused_and_takes_no_code(
    db: Conn, app: OAuthClient, grant: Grant
) -> None:
    form = [*fields(app, grant), ("code", secrets.token_urlsafe(36))]

    reply = await exchange(db, form)

    assert error_of(reply) == "invalid_request"
    assert (await exchange(db, fields(app, grant))).status == 200


@pytest.mark.asyncio
async def test_the_code_of_a_deleted_client_is_gone(
    db: Conn, app: OAuthClient, grant: Grant
) -> None:
    await db.execute("DELETE FROM oauth_clients WHERE id = %s", [app.id])

    assert error_of(await exchange(db, fields(app, grant))) == "invalid_client"
