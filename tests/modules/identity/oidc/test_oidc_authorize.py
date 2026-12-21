"""The authorization step of OIDC: validate, ask consent, hand out a code."""

import base64
import hashlib
import ipaddress
import secrets
from urllib.parse import parse_qs, urlencode, urlsplit

import pytest
import pytest_asyncio
from psycopg import AsyncConnection
from psycopg.rows import TupleRow

from cloud.modules.identity import errors
from cloud.modules.identity.accounts import passwords
from cloud.modules.identity.accounts import repo as accounts_repo
from cloud.modules.identity.accounts import service as accounts_service
from cloud.modules.identity.models import OAuthClient, User
from cloud.modules.identity.oidc import service as oidc_service
from cloud.modules.identity.oidc.oauth_server import OAuthReply, OAuthRequest
from identity_support import seed_client, seed_user

type Conn = AsyncConnection[TupleRow]

ORIGIN = "https://cloud.example"
REDIRECT = "https://app.example/callback"
PASSWORD = "correct horse battery staple"
IP = ipaddress.ip_address("192.0.2.40")


@pytest_asyncio.fixture
async def alice(db: Conn) -> User:
    await db.execute("DELETE FROM login_failures")
    user = await seed_user(db, "alice")
    await accounts_repo.set_password_hash(
        db, user.id, await passwords.hash_password(PASSWORD)
    )
    return user


@pytest_asyncio.fixture
async def session(db: Conn, alice: User) -> str:
    result = await accounts_service.login(
        db, "alice", PASSWORD, ip=IP, user_agent="test"
    )
    assert isinstance(result, accounts_service.LoginResult)
    return result.token


@pytest_asyncio.fixture
async def app(db: Conn) -> OAuthClient:
    return await seed_client(db, redirect_uri=REDIRECT)


def challenge() -> str:
    verifier = secrets.token_urlsafe(48)
    digest = hashlib.sha256(verifier.encode()).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode()


def params(client: OAuthClient, **overrides: str) -> dict[str, str]:
    values = {
        "response_type": "code",
        "client_id": client.client_id,
        "redirect_uri": REDIRECT,
        "scope": "openid profile",
        "state": "xyz",
        "nonce": secrets.token_urlsafe(16),
        "code_challenge": challenge(),
        "code_challenge_method": "S256",
        **overrides,
    }
    return {k: v for k, v in values.items() if v != "-"}  # "-": leave it out


def oauth_request(query: dict[str, str], method: str = "GET") -> OAuthRequest:
    return OAuthRequest(
        method=method,
        uri=f"{ORIGIN}/authorize?{urlencode(query)}",
        headers={},
        query=list(query.items()),
        form=[],
        from_query=True,
    )


async def authorize(
    conn: Conn,
    user: User,
    session: str,
    query: dict[str, str],
    decision: bool | None = None,
) -> oidc_service.ConsentNeeded | OAuthReply:
    return await oidc_service.authorize(
        conn,
        oauth_request(query, "GET" if decision is None else "POST"),
        user_id=user.id,
        session_token=session,
        decision=decision,
    )


def redirected_params(reply: object) -> dict[str, list[str]]:
    assert isinstance(reply, OAuthReply) and reply.location is not None
    parts = urlsplit(reply.location)
    assert f"{parts.scheme}://{parts.netloc}{parts.path}" == REDIRECT
    return parse_qs(parts.query)


async def codes(conn: Conn) -> int:
    cursor = await conn.execute("SELECT count(*) FROM authorization_codes")
    row = await cursor.fetchone()
    assert row is not None
    return int(row[0])


async def audit_count(conn: Conn, action: str) -> int:
    cursor = await conn.execute(
        "SELECT count(*) FROM audit_events WHERE created_at = now() AND action = %s",
        [action],
    )
    row = await cursor.fetchone()
    assert row is not None
    return int(row[0])


# --- consent --------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_third_party_app_asks_for_consent(
    db: Conn, alice: User, session: str, app: OAuthClient
) -> None:
    reply = await authorize(db, alice, session, params(app))

    assert isinstance(reply, oidc_service.ConsentNeeded)
    assert reply.client_name == "Testapp"
    assert reply.scope == ("openid", "profile")
    assert await codes(db) == 0


@pytest.mark.asyncio
async def test_allowing_gives_a_code_bound_to_the_request(
    db: Conn, alice: User, session: str, app: OAuthClient
) -> None:
    query = params(app)

    reply = await authorize(db, alice, session, query, decision=True)

    found = redirected_params(reply)
    assert found["state"] == ["xyz"]
    code = found["code"][0]
    cursor = await db.execute(
        "SELECT client_id, user_id, redirect_uri, scope, nonce, code_challenge,"
        " expires_at - now() <= interval '60 seconds',"
        " auth_time = (SELECT created_at FROM sessions WHERE token_hash = %s)"
        " FROM authorization_codes WHERE code_hash = %s",
        [
            hashlib.sha256(session.encode()).digest(),
            hashlib.sha256(code.encode()).digest(),
        ],
    )
    assert await cursor.fetchone() == (
        app.id,
        alice.id,
        REDIRECT,
        "openid profile",
        query["nonce"],
        query["code_challenge"],
        True,
        True,
    )
    assert await audit_count(db, "identity.oauth_authorized") == 1


@pytest.mark.asyncio
async def test_the_code_itself_is_never_stored(
    db: Conn, alice: User, session: str, app: OAuthClient
) -> None:
    reply = await authorize(db, alice, session, params(app), decision=True)
    code = redirected_params(reply)["code"][0]

    cursor = await db.execute("SELECT * FROM authorization_codes")
    assert code not in repr(await cursor.fetchall())


@pytest.mark.asyncio
async def test_denying_sends_access_denied_and_no_code(
    db: Conn, alice: User, session: str, app: OAuthClient
) -> None:
    reply = await authorize(db, alice, session, params(app), decision=False)

    found = redirected_params(reply)
    assert found["error"] == ["access_denied"]
    assert "code" not in found
    assert await codes(db) == 0
    assert await audit_count(db, "identity.oauth_denied") == 1


@pytest.mark.asyncio
async def test_a_first_party_app_needs_no_consent(
    db: Conn, alice: User, session: str
) -> None:
    own = await seed_client(db, redirect_uri=REDIRECT, first_party=True)

    reply = await authorize(db, alice, session, params(own))

    assert "code" in redirected_params(reply)


@pytest.mark.asyncio
async def test_prompt_none_without_consent_is_refused(
    db: Conn, alice: User, session: str, app: OAuthClient
) -> None:
    reply = await authorize(db, alice, session, params(app, prompt="none"))

    assert redirected_params(reply)["error"] == ["consent_required"]


@pytest.mark.asyncio
async def test_only_the_scopes_of_the_client_are_given(
    db: Conn, alice: User, session: str
) -> None:
    narrow = await seed_client(db, redirect_uri=REDIRECT, scopes=frozenset({"openid"}))

    reply = await authorize(db, alice, session, params(narrow, scope="openid email"))

    assert isinstance(reply, oidc_service.ConsentNeeded)
    assert reply.scope == ("openid",)


@pytest.mark.asyncio
@pytest.mark.parametrize("scope", ["profile email", "", "-"])
async def test_a_request_without_openid_is_refused(
    db: Conn, alice: User, session: str, app: OAuthClient, scope: str
) -> None:
    # Only OpenID Connect: a code without "openid" could never give an ID token.
    query = params(app, scope=scope)

    reply = await authorize(db, alice, session, query, decision=True)

    found = redirected_params(reply)
    assert found["error"] == ["invalid_scope"]
    assert found["state"] == ["xyz"]
    assert await codes(db) == 0


@pytest.mark.asyncio
async def test_a_client_without_openid_gets_no_code(
    db: Conn, alice: User, session: str
) -> None:
    plain = await seed_client(db, redirect_uri=REDIRECT, scopes=frozenset({"profile"}))

    reply = await authorize(db, alice, session, params(plain), decision=True)

    assert redirected_params(reply)["error"] == ["invalid_scope"]
    assert await codes(db) == 0


# --- refused without a redirect (no open redirector) --------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "override",
    [
        {"redirect_uri": "https://evil.example/callback"},
        {"redirect_uri": REDIRECT + "/extra"},  # exact match, no prefixes
        {"redirect_uri": "-"},
        {"client_id": "unknown-client-id-123"},
        {"client_id": "x" * 1000},
        {"client_id": "-"},
    ],
)
async def test_a_bad_client_or_redirect_is_never_redirected_to(
    db: Conn, alice: User, session: str, app: OAuthClient, override: dict[str, str]
) -> None:
    reply = await authorize(db, alice, session, params(app, **override), decision=True)

    assert isinstance(reply, OAuthReply)
    assert reply.status == 400
    assert reply.location is None
    assert await codes(db) == 0


# --- refused with an error to the client ---------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "override",
    [
        {"code_challenge": "-", "code_challenge_method": "-"},  # PKCE missing
        {"code_challenge_method": "plain"},
        {"code_challenge_method": "-"},  # Authlib would assume plain
        {"code_challenge": "a" * 44},  # not what S256 gives
        {"nonce": "-"},
        {"nonce": "n" * 256},
        {"response_type": "token"},  # implicit flow: not offered
        {"scope": "openid admin"},  # unknown scope
    ],
)
async def test_an_unsafe_request_gets_an_error_and_no_code(
    db: Conn, alice: User, session: str, app: OAuthClient, override: dict[str, str]
) -> None:
    reply = await authorize(db, alice, session, params(app, **override), decision=True)

    assert "error" in redirected_params(reply)
    assert await codes(db) == 0


@pytest.mark.asyncio
async def test_a_repeated_parameter_is_refused(
    db: Conn, alice: User, session: str, app: OAuthClient
) -> None:
    query = params(app)
    items = [*query.items(), ("scope", "openid email")]
    request = OAuthRequest(
        method="POST",
        uri=f"{ORIGIN}/authorize?{urlencode(items)}",
        headers={},
        query=items,
        form=[],
        from_query=True,
    )

    reply = await oidc_service.authorize(
        db, request, user_id=alice.id, session_token=session, decision=True
    )

    assert isinstance(reply, OAuthReply) and reply.status in (302, 400)
    assert await codes(db) == 0


@pytest.mark.asyncio
async def test_a_replayed_nonce_is_refused(
    db: Conn, alice: User, session: str, app: OAuthClient
) -> None:
    query = params(app)
    await authorize(db, alice, session, query, decision=True)

    again = await authorize(
        db, alice, session, {**query, "code_challenge": challenge()}, decision=True
    )

    assert "error" in redirected_params(again)
    assert await codes(db) == 1


@pytest.mark.asyncio
async def test_a_session_that_is_gone_gives_no_code(
    db: Conn, alice: User, session: str, app: OAuthClient
) -> None:
    with pytest.raises(errors.NotAllowedError):
        await authorize(db, alice, "not-a-session", params(app), decision=True)
