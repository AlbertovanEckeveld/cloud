"""Remembered consent: once allowed, an app does not ask again for a year.

Only for what was allowed: a request for more shows the page again. Saying
no, withdrawing on /account/apps or a client that loses scopes forgets it.
"""

import base64
import hashlib
import ipaddress
import secrets
from urllib.parse import parse_qs, urlencode, urlsplit

import pytest
import pytest_asyncio
from psycopg import AsyncConnection
from psycopg.rows import TupleRow

from cloud.modules.identity import cleanup
from cloud.modules.identity.accounts import passwords
from cloud.modules.identity.accounts import repo as accounts_repo
from cloud.modules.identity.accounts import service as accounts_service
from cloud.modules.identity.models import OAuthClient, Role, User
from cloud.modules.identity.oidc import repo as oidc_repo
from cloud.modules.identity.oidc import service as oidc_service
from cloud.modules.identity.oidc.oauth_server import OAuthReply, OAuthRequest
from identity_support import seed_client, seed_organization, seed_user
from oidc_support import offline_tokens

type Conn = AsyncConnection[TupleRow]

IP = ipaddress.ip_address("192.0.2.93")
REDIRECT = "https://app.example/callback"
PASSWORD = "correct horse battery staple"
SCOPES = frozenset({"openid", "profile", "email", "offline_access"})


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
    return await seed_client(db, redirect_uri=REDIRECT, scopes=SCOPES)


def params(client: OAuthClient, **overrides: str) -> dict[str, str]:
    verifier = secrets.token_urlsafe(48)
    digest = hashlib.sha256(verifier.encode()).digest()
    return {
        "response_type": "code",
        "client_id": client.client_id,
        "redirect_uri": REDIRECT,
        "scope": "openid profile",
        "nonce": secrets.token_urlsafe(16),
        "code_challenge": base64.urlsafe_b64encode(digest).rstrip(b"=").decode(),
        "code_challenge_method": "S256",
        **overrides,
    }


async def authorize(
    conn: Conn,
    user: User,
    session: str,
    query: dict[str, str],
    decision: bool | None = None,
) -> oidc_service.ConsentNeeded | OAuthReply:
    request = OAuthRequest(
        method="GET" if decision is None else "POST",
        uri=f"https://cloud.example/authorize?{urlencode(query)}",
        headers={},
        query=list(query.items()),
        form=[],
        from_query=True,
    )
    return await oidc_service.authorize(
        conn, request, user_id=user.id, session_token=session, decision=decision
    )


def gives_a_code(reply: object) -> bool:
    assert isinstance(reply, OAuthReply) and reply.location is not None
    return "code" in parse_qs(urlsplit(reply.location).query)


def error_of(reply: object) -> str:
    assert isinstance(reply, OAuthReply) and reply.location is not None
    return parse_qs(urlsplit(reply.location).query)["error"][0]


async def allow(conn: Conn, user: User, session: str, client: OAuthClient) -> None:
    reply = await authorize(conn, user, session, params(client), decision=True)
    assert gives_a_code(reply)


async def consents(conn: Conn) -> list[tuple[object, ...]]:
    cursor = await conn.execute(
        "SELECT user_id, client_id, scope, expires_at - now() FROM oauth_consents"
    )
    return list(await cursor.fetchall())


async def audit_details(conn: Conn, action: str) -> list[object]:
    cursor = await conn.execute(
        "SELECT details FROM audit_events WHERE created_at = now() AND action = %s"
        " ORDER BY id",
        [action],
    )
    return [row[0] for row in await cursor.fetchall()]


# --- remembering ------------------------------------------------------------------


@pytest.mark.asyncio
async def test_allowing_remembers_the_scope_for_a_year(
    db: Conn, alice: User, session: str, app: OAuthClient
) -> None:
    await allow(db, alice, session, app)

    [(user_id, client_id, scope, left)] = await consents(db)
    assert (user_id, client_id, scope) == (alice.id, app.id, "openid profile")
    assert str(left) in {"365 days, 0:00:00", "366 days, 0:00:00"}


@pytest.mark.asyncio
async def test_a_remembered_app_gets_a_code_without_the_page(
    db: Conn, alice: User, session: str, app: OAuthClient
) -> None:
    await allow(db, alice, session, app)

    reply = await authorize(db, alice, session, params(app))

    assert gives_a_code(reply)
    [given, remembered] = await audit_details(db, "identity.oauth_authorized")
    assert given == {"scope": "openid profile", "remembered": False}
    assert remembered == {"scope": "openid profile", "remembered": True}


@pytest.mark.asyncio
async def test_less_than_was_allowed_needs_no_page(
    db: Conn, alice: User, session: str, app: OAuthClient
) -> None:
    await allow(db, alice, session, app)

    assert gives_a_code(
        await authorize(db, alice, session, params(app, scope="openid"))
    )


@pytest.mark.asyncio
async def test_prompt_none_works_once_remembered(
    db: Conn, alice: User, session: str, app: OAuthClient
) -> None:
    await allow(db, alice, session, app)

    assert gives_a_code(await authorize(db, alice, session, params(app, prompt="none")))


@pytest.mark.asyncio
async def test_more_than_was_allowed_asks_again(
    db: Conn, alice: User, session: str, app: OAuthClient
) -> None:
    await allow(db, alice, session, app)
    more = params(app, scope="openid profile email")

    reply = await authorize(db, alice, session, more)

    assert isinstance(reply, oidc_service.ConsentNeeded)
    assert reply.scope == ("openid", "profile", "email")
    assert error_of(
        await authorize(db, alice, session, {**more, "prompt": "none"})
    ) == ("consent_required")


@pytest.mark.asyncio
async def test_allowing_again_remembers_only_the_new_scope(
    db: Conn, alice: User, session: str, app: OAuthClient
) -> None:
    await allow(db, alice, session, app)
    query = params(app, scope="openid email")

    assert gives_a_code(await authorize(db, alice, session, query, decision=True))

    [(_, _, scope, _)] = await consents(db)
    assert scope == "openid email"  # not widened: only what was shown


@pytest.mark.asyncio
async def test_prompt_consent_always_shows_the_page(
    db: Conn, alice: User, session: str, app: OAuthClient
) -> None:
    await allow(db, alice, session, app)

    for prompt in ("consent", "login consent"):
        reply = await authorize(db, alice, session, params(app, prompt=prompt))
        assert isinstance(reply, oidc_service.ConsentNeeded)


@pytest.mark.asyncio
async def test_an_expired_consent_asks_again(
    db: Conn, alice: User, session: str, app: OAuthClient
) -> None:
    await allow(db, alice, session, app)
    await db.execute("UPDATE oauth_consents SET expires_at = now()")

    reply = await authorize(db, alice, session, params(app))

    assert isinstance(reply, oidc_service.ConsentNeeded)


@pytest.mark.asyncio
async def test_saying_no_forgets_the_consent(
    db: Conn, alice: User, session: str, app: OAuthClient
) -> None:
    await allow(db, alice, session, app)
    query = params(app, prompt="consent")

    assert error_of(await authorize(db, alice, session, query, decision=False)) == (
        "access_denied"
    )

    assert await consents(db) == []
    assert isinstance(
        await authorize(db, alice, session, params(app)), oidc_service.ConsentNeeded
    )


@pytest.mark.asyncio
async def test_a_first_party_app_stores_no_consent(
    db: Conn, alice: User, session: str
) -> None:
    own = await seed_client(db, redirect_uri=REDIRECT, first_party=True)

    assert gives_a_code(await authorize(db, alice, session, params(own)))

    assert await consents(db) == []


# --- never for someone else, never past the access rule -----------------------


@pytest.mark.asyncio
async def test_a_consent_is_only_for_the_user_who_gave_it(
    db: Conn, alice: User, session: str, app: OAuthClient
) -> None:
    await allow(db, alice, session, app)
    bob = await seed_user(db, "bob")
    await accounts_repo.set_password_hash(
        db, bob.id, await passwords.hash_password(PASSWORD)
    )
    result = await accounts_service.login(db, "bob", PASSWORD, ip=IP, user_agent="test")
    assert isinstance(result, accounts_service.LoginResult)

    reply = await authorize(db, bob, result.token, params(app))

    assert isinstance(reply, oidc_service.ConsentNeeded)


@pytest.mark.asyncio
async def test_a_consent_is_only_for_the_app_it_was_given_to(
    db: Conn, alice: User, session: str, app: OAuthClient
) -> None:
    await allow(db, alice, session, app)
    other = await seed_client(db, name="Other", redirect_uri=REDIRECT, scopes=SCOPES)

    reply = await authorize(db, alice, session, params(other))

    assert isinstance(reply, oidc_service.ConsentNeeded)


@pytest.mark.asyncio
async def test_a_consent_does_not_get_past_the_access_rule(
    db: Conn, alice: User, session: str
) -> None:
    org = await seed_organization(db, "family", {alice: Role.MEMBER})
    bound = await seed_client(
        db, redirect_uri=REDIRECT, scopes=SCOPES, organization=org
    )
    await allow(db, alice, session, bound)
    await db.execute("DELETE FROM organization_memberships")

    assert error_of(await authorize(db, alice, session, params(bound))) == (
        "access_denied"
    )


# --- forgetting ---------------------------------------------------------------------


@pytest.mark.asyncio
async def test_narrowing_the_clients_scopes_forgets_its_consents(
    db: Conn, alice: User, session: str, app: OAuthClient
) -> None:
    admin = await seed_user(db, "admin", platform_admin=True)
    await accounts_repo.set_password_hash(
        db, admin.id, await passwords.hash_password(PASSWORD)
    )
    await allow(db, alice, session, app)

    async def update(scopes: list[str]) -> None:
        assert await oidc_service.admin_update_client(
            db,
            admin.id,
            app.id,
            name=app.name,
            redirect_uris=[REDIRECT],
            scopes=scopes,
            first_party=False,
            organization_id=None,
            minimum_role=None,
            required_group_id=None,
            admin_password=PASSWORD,
            ip=IP,
        )

    await update(sorted(SCOPES))  # unchanged: kept
    assert len(await consents(db)) == 1
    await update(["openid", "profile"])
    assert await consents(db) == []


@pytest.mark.asyncio
async def test_deleting_the_client_forgets_its_consents(
    db: Conn, alice: User, session: str, app: OAuthClient
) -> None:
    await allow(db, alice, session, app)

    await oidc_repo.delete_oauth_client(db, app.id)

    assert await consents(db) == []


@pytest.mark.asyncio
async def test_withdrawing_forgets_the_consent_and_is_audited(
    db: Conn, alice: User, session: str, app: OAuthClient
) -> None:
    await allow(db, alice, session, app)

    await oidc_service.withdraw_app_access(db, alice.id, app.id, ip=IP)

    assert await consents(db) == []
    assert await audit_details(db, "identity.oauth_access_withdrawn") == [
        {"devices": 0, "consent": True}
    ]
    assert isinstance(
        await authorize(db, alice, session, params(app)), oidc_service.ConsentNeeded
    )


@pytest.mark.asyncio
async def test_withdrawing_leaves_other_users_consents(
    db: Conn, alice: User, session: str, app: OAuthClient
) -> None:
    await allow(db, alice, session, app)
    bob = await seed_user(db, "bob")

    await oidc_service.withdraw_app_access(db, bob.id, app.id, ip=IP)

    assert len(await consents(db)) == 1
    assert await audit_details(db, "identity.oauth_access_withdrawn") == []


@pytest.mark.asyncio
async def test_expired_consents_are_purged(
    db: Conn, alice: User, session: str, app: OAuthClient
) -> None:
    await allow(db, alice, session, app)
    await db.execute("UPDATE oauth_consents SET expires_at = now()")

    await cleanup.purge_expired(db)

    assert await consents(db) == []


# --- the list on /account/apps --------------------------------------------------


@pytest.mark.asyncio
async def test_a_remembered_app_is_listed(
    db: Conn, alice: User, session: str, app: OAuthClient
) -> None:
    await allow(db, alice, session, app)

    [access] = await oidc_service.list_app_access(db, alice.id)

    assert (access.client_id, access.devices, access.last_used) == (app.id, 0, None)
    assert access.scope == frozenset({"openid", "profile"})
    assert access.consent_until is not None and access.consent_until > access.since


@pytest.mark.asyncio
async def test_an_app_with_both_is_listed_once(
    db: Conn, alice: User, session: str, app: OAuthClient
) -> None:
    await allow(db, alice, session, app)
    await offline_tokens(db, alice, app)

    [access] = await oidc_service.list_app_access(db, alice.id)

    assert access.devices == 1 and access.last_used is not None
    assert access.consent_until is not None
    assert access.scope == frozenset({"openid", "profile", "offline_access"})


@pytest.mark.asyncio
async def test_an_expired_consent_is_not_listed(
    db: Conn, alice: User, session: str, app: OAuthClient
) -> None:
    await allow(db, alice, session, app)
    await db.execute("UPDATE oauth_consents SET expires_at = now()")

    assert await oidc_service.list_app_access(db, alice.id) == []
