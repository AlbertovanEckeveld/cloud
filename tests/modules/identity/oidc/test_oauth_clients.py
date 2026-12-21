"""Registering an OAuth client: only redirect URIs that cannot be abused."""

import re
import uuid
from collections.abc import Iterator

import psycopg
import pytest
from psycopg import AsyncConnection
from psycopg.rows import TupleRow

from cloud.core.config import Secret
from cloud.modules.identity.commands import create_client
from cloud.modules.identity.errors import InvalidInputError
from cloud.modules.identity.models import ClientType
from cloud.modules.identity.oidc import repo as oidc_repo
from cloud.modules.identity.oidc import service as oidc_service

type Conn = AsyncConnection[TupleRow]

GOOD = "https://app.example/callback"
SCOPES = ["openid", "profile", "email"]


async def register(
    conn: Conn,
    *,
    name: str = "Notes desktop",
    redirect_uris: list[str] | None = None,
    scopes: list[str] | None = None,
    first_party: bool = False,
) -> object:
    return await oidc_service.create_client(
        conn,
        name=name,
        redirect_uris=[GOOD] if redirect_uris is None else redirect_uris,
        scopes=SCOPES if scopes is None else scopes,
        first_party=first_party,
        organization_id=None,
        minimum_role=None,
    )


# --- the good path --------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_client_is_stored_as_given_with_a_random_id(db: Conn) -> None:
    client = await oidc_service.create_client(
        db,
        name="Notes desktop",
        redirect_uris=[GOOD, "http://127.0.0.1:8765/callback"],
        scopes=["openid", "profile"],
        first_party=True,
        organization_id=None,
        minimum_role=None,
    )

    assert re.fullmatch(r"[A-Za-z0-9_-]{32}", client.client_id)
    assert await oidc_repo.get_oauth_client(db, client.client_id) == client
    assert client.client_type is ClientType.PUBLIC
    assert client.redirect_uris == (GOOD, "http://127.0.0.1:8765/callback")
    assert client.scopes == frozenset({"openid", "profile"})
    assert client.first_party


@pytest.mark.asyncio
async def test_two_clients_never_share_an_id(db: Conn) -> None:
    first = await oidc_service.create_client(
        db,
        name="A",
        redirect_uris=[GOOD],
        scopes=SCOPES,
        first_party=False,
        organization_id=None,
        minimum_role=None,
    )
    second = await oidc_service.create_client(
        db,
        name="A",
        redirect_uris=[GOOD],
        scopes=SCOPES,
        first_party=False,
        organization_id=None,
        minimum_role=None,
    )

    assert first.client_id != second.client_id


@pytest.mark.asyncio
async def test_creating_a_client_is_audited(db: Conn) -> None:
    client = await oidc_service.create_client(
        db,
        name="A",
        redirect_uris=[GOOD],
        scopes=SCOPES,
        first_party=True,
        organization_id=None,
        minimum_role=None,
    )

    cursor = await db.execute(
        "SELECT actor_id, target_type, target_id, details FROM audit_events"
        " WHERE created_at = now() AND action = 'identity.oauth_client_created'"
    )
    row = await cursor.fetchone()
    assert row is not None
    assert row[:3] == (None, "oauth_client", client.client_id)
    assert row[3]["first_party"] is True


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "uri",
    [
        "https://app.example/callback?mode=login",
        "https://app.example",
        "https://192.0.2.10/callback",
        "http://127.0.0.1:8765/callback",
        "http://127.0.0.1/callback",
        "http://[::1]:8765/callback",
    ],
)
async def test_these_redirect_uris_are_accepted(db: Conn, uri: str) -> None:
    await register(db, redirect_uris=[uri])


# --- abuse ----------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "uri",
    [
        "http://app.example/callback",  # plain http, not loopback
        "http://localhost:8765/callback",  # RFC 8252 8.3: loopback IP only
        "http://127.0.0.2/callback",
        "https://app.example/callback#fragment",
        "https://app.example/callback#",
        "javascript:alert(1)",
        "data:text/html,<script>alert(1)</script>",
        "file:///etc/passwd",
        "ftp://app.example/",
        "com.example.app:/callback",  # private-use schemes: not yet
        "HTTPS://app.example/callback",
        "https://APP.example/callback",
        "https:///callback",
        "https://user:pass@app.example/callback",
        "https://app.example@evil.example/callback",
        "https://app.example\\@evil.example/callback",
        "https://app.example/call\\..\\back",  # browsers read a backslash as /
        "https://app.example/call back",
        "https://app.example/call\nback",
        "https://*.example/callback",
        "https://app.exämple/callback",
        "https://app.example:99999/callback",
        "https://app.example:abc/callback",
        "/callback",
        "//evil.example/callback",
        "",
        "https://app.example/" + "a" * 2000,
    ],
)
async def test_these_redirect_uris_are_refused(db: Conn, uri: str) -> None:
    with pytest.raises(InvalidInputError):
        await register(db, redirect_uris=[uri])


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "uris",
    [[], [GOOD, GOOD], [f"https://app.example/{i}" for i in range(11)]],
)
async def test_the_list_of_redirect_uris_is_checked(db: Conn, uris: list[str]) -> None:
    with pytest.raises(InvalidInputError):
        await register(db, redirect_uris=uris)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "scopes", [[], ["profile"], ["openid", "admin"], ["openid", "openid"]]
)
async def test_scopes_must_be_known_and_include_openid(
    db: Conn, scopes: list[str]
) -> None:
    with pytest.raises(InvalidInputError):
        await register(db, scopes=scopes)


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["", " ", "x" * 101, "bad\nname", "tab\there"])
async def test_the_name_is_checked(db: Conn, name: str) -> None:
    # It is shown on the consent page.
    with pytest.raises(InvalidInputError):
        await register(db, name=name)


@pytest.mark.asyncio
async def test_a_refused_client_leaves_nothing_behind(db: Conn) -> None:
    with pytest.raises(InvalidInputError):
        await register(db, name="Leftover", redirect_uris=[GOOD, "javascript:x"])

    cursor = await db.execute(
        "SELECT count(*) FROM oauth_clients WHERE name = 'Leftover'"
    )
    assert await cursor.fetchone() == (0,)


# --- make create-client ---------------------------------------------------------


@pytest.fixture
def answers(monkeypatch: pytest.MonkeyPatch) -> Iterator[list[str]]:
    given: list[str] = []
    monkeypatch.setattr("builtins.input", lambda prompt: given.pop(0))
    yield given


def stored_names(url: str) -> list[str]:
    with psycopg.connect(url) as conn:
        rows = conn.execute("SELECT name FROM oauth_clients").fetchall()
    return [row[0] for row in rows]


def remove_clients(url: str, name: str) -> None:
    with psycopg.connect(url) as conn:
        conn.execute("DELETE FROM oauth_clients WHERE name = %s", [name])


def test_the_command_creates_a_client_and_prints_its_id(
    migrated_database: Secret,
    answers: list[str],
    capsys: pytest.CaptureFixture[str],
) -> None:
    url = migrated_database.reveal()
    answers += ["CLI test app", f"{GOOD} http://127.0.0.1:8765/cb", "", "y", "everyone"]
    try:
        assert create_client.main({"DATABASE_URL": url}) == 0

        out = capsys.readouterr().out
        assert re.search(r"client_id: [A-Za-z0-9_-]{32}\n", out)
        assert "CLI test app" in stored_names(url)
    finally:
        remove_clients(url, "CLI test app")


def test_the_command_refuses_bad_input_and_stores_nothing(
    migrated_database: Secret,
    answers: list[str],
    capsys: pytest.CaptureFixture[str],
) -> None:
    url = migrated_database.reveal()
    answers += ["CLI bad app", "javascript:alert(1)", "", "n", "everyone"]

    assert create_client.main({"DATABASE_URL": url}) == 1

    assert "create-client:" in capsys.readouterr().err
    assert "CLI bad app" not in stored_names(url)


def test_the_command_binds_a_client_to_an_organization(
    migrated_database: Secret, answers: list[str]
) -> None:
    url = migrated_database.reveal()
    slug = f"cli-{uuid.uuid4().hex[:8]}"
    with psycopg.connect(url) as conn:
        conn.execute(
            "INSERT INTO organizations (id, slug, name, created_at, updated_at)"
            " VALUES (%s, %s, 'CLI org', now(), now())",
            [uuid.uuid7(), slug],
        )
    answers += ["CLI org app", GOOD, "", "n", slug, "admin"]
    try:
        assert create_client.main({"DATABASE_URL": url}) == 0

        with psycopg.connect(url) as conn:
            row = conn.execute(
                "SELECT o.slug, c.minimum_role FROM oauth_clients c"
                " JOIN organizations o ON o.id = c.organization_id"
                " WHERE c.name = 'CLI org app'"
            ).fetchone()
        assert row == (slug, "admin")
    finally:
        remove_clients(url, "CLI org app")
        with psycopg.connect(url) as conn:
            conn.execute("DELETE FROM organizations WHERE slug = %s", [slug])


@pytest.mark.parametrize(
    "access", [["", "member"], ["no-such-org", "member"], ["everyone!", "boss"]]
)
def test_the_command_has_no_default_for_who_may_log_in(
    migrated_database: Secret,
    answers: list[str],
    capsys: pytest.CaptureFixture[str],
    access: list[str],
) -> None:
    url = migrated_database.reveal()
    answers += ["CLI open app", GOOD, "", "n", *access]

    assert create_client.main({"DATABASE_URL": url}) == 1

    assert "create-client:" in capsys.readouterr().err
    assert "CLI open app" not in stored_names(url)


def test_the_command_needs_a_database_url(
    answers: list[str], capsys: pytest.CaptureFixture[str]
) -> None:
    assert create_client.main({}) == 1
    assert "create-client:" in capsys.readouterr().err
