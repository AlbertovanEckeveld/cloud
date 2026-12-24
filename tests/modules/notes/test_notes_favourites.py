"""Favourites: notes kept at the top of the tree (N4d)."""

import json
import uuid
from collections.abc import Mapping

import pytest
import pytest_asyncio
from psycopg import AsyncConnection
from psycopg.rows import TupleRow
from starlette.applications import Starlette

from cloud.core.config import Secret
from cloud.modules.identity.accounts import passwords
from cloud.modules.identity.accounts import repo as accounts_repo
from cloud.modules.identity.models import User
from cloud.modules.notes import routes, service
from cloud.modules.notes.errors import LimitReachedError, NoteNotFoundError
from identity_support import seed_user
from web_support import ORIGIN, PASSWORD, Client, csrf_from

type Conn = AsyncConnection[TupleRow]

pytestmark = pytest.mark.asyncio

JSON = [(b"accept", b"application/json"), (b"origin", ORIGIN)]


@pytest_asyncio.fixture
async def alice(db: Conn) -> User:
    return await seed_user(db, "alice")


@pytest_asyncio.fixture
async def bob(db: Conn) -> User:
    return await seed_user(db, "bob")


async def favourites(conn: Conn, owner: User) -> list[str]:
    return [note.title for note in (await service.tree(conn, owner.id)).favourites]


async def rows(conn: Conn, note_id: uuid.UUID) -> list[tuple[uuid.UUID, int, bool]]:
    cursor = await conn.execute(
        "SELECT id, revision, deleted_at IS NOT NULL FROM note_favourites"
        " WHERE note_id = %s",
        [note_id],
    )
    return [(r[0], r[1], r[2]) for r in await cursor.fetchall()]


# --- the service -----------------------------------------------------------------


async def test_a_favourite_goes_at_the_end_and_can_go_again(
    db: Conn, alice: User
) -> None:
    plan = await service.create_note(db, alice.id, title="Plan", body="")
    idee = await service.create_note(db, alice.id, title="Idee", body="")

    await service.set_favourite(db, alice.id, plan.id, on=True)
    await service.set_favourite(db, alice.id, idee.id, on=True)
    assert await favourites(db, alice) == ["Plan", "Idee"]  # in the order added

    await service.set_favourite(db, alice.id, plan.id, on=False)
    assert await favourites(db, alice) == ["Idee"]


async def test_off_leaves_a_tombstone_that_on_brings_back(
    db: Conn, alice: User
) -> None:
    """Synced (ADR-0002): a client that was offline also hears of the change."""
    plan = await service.create_note(db, alice.id, title="Plan", body="")
    await service.set_favourite(db, alice.id, plan.id, on=True)
    [(row, first, gone)] = await rows(db, plan.id)
    assert not gone

    await service.set_favourite(db, alice.id, plan.id, on=False)
    [(same, second, gone)] = await rows(db, plan.id)
    assert same == row and gone and second > first

    await service.set_favourite(db, alice.id, plan.id, on=True)
    [(again, third, gone)] = await rows(db, plan.id)
    assert again == row and not gone and third > second


async def test_twice_on_or_off_changes_nothing(db: Conn, alice: User) -> None:
    plan = await service.create_note(db, alice.id, title="Plan", body="")
    await service.set_favourite(db, alice.id, plan.id, on=False)
    assert await rows(db, plan.id) == []

    await service.set_favourite(db, alice.id, plan.id, on=True)
    before = await rows(db, plan.id)
    await service.set_favourite(db, alice.id, plan.id, on=True)

    assert await rows(db, plan.id) == before  # not even a new revision


@pytest.mark.parametrize("on", [True, False])
async def test_only_ones_own_live_note(
    db: Conn, alice: User, bob: User, on: bool
) -> None:
    theirs = await service.create_note(db, bob.id, title="Van Bob", body="")
    gone = await service.create_note(db, alice.id, title="Weg", body="")
    await service.delete_note(db, alice.id, gone.id, base_revision=gone.revision)

    for note_id in (theirs.id, gone.id, uuid.uuid7()):
        with pytest.raises(NoteNotFoundError):
            await service.set_favourite(db, alice.id, note_id, on=on)
    assert await rows(db, theirs.id) == []


async def test_at_most_so_many_favourites(
    db: Conn, alice: User, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(service, "MAX_FAVOURITES", 2)
    notes = [
        await service.create_note(db, alice.id, title=f"N{n}", body="")
        for n in range(3)
    ]
    for note in notes[:2]:
        await service.set_favourite(db, alice.id, note.id, on=True)

    with pytest.raises(LimitReachedError):
        await service.set_favourite(db, alice.id, notes[2].id, on=True)

    await service.set_favourite(db, alice.id, notes[0].id, on=True)  # already one
    await service.set_favourite(db, alice.id, notes[0].id, on=False)
    await service.set_favourite(db, alice.id, notes[2].id, on=True)  # room again


async def test_a_deleted_note_is_no_favourite(db: Conn, alice: User) -> None:
    plan = await service.create_note(db, alice.id, title="Plan", body="")
    await service.set_favourite(db, alice.id, plan.id, on=True)

    await service.delete_note(db, alice.id, plan.id, base_revision=plan.revision)

    assert await favourites(db, alice) == []
    [(_, _, gone)] = await rows(db, plan.id)
    assert gone  # a tombstone, for sync


async def test_favourites_are_ones_own(db: Conn, alice: User, bob: User) -> None:
    plan = await service.create_note(db, bob.id, title="Van Bob", body="")
    await service.set_favourite(db, bob.id, plan.id, on=True)

    assert await favourites(db, alice) == []
    assert await favourites(db, bob) == ["Van Bob"]


# --- the route ---------------------------------------------------------------------


@pytest_asyncio.fixture
async def other_username(migrated_database: Secret) -> str:
    name = f"o{uuid.uuid4().hex[:12]}"
    async with await AsyncConnection.connect(migrated_database.reveal()) as conn:
        user = await seed_user(conn, name)
        await accounts_repo.set_password_hash(
            conn, user.id, await passwords.hash_password(PASSWORD)
        )
        await conn.commit()
    return name


@pytest.fixture
def other(app_state: tuple[Starlette, Mapping[str, object]]) -> Client:
    return Client(*app_state)


async def new_note(client: Client, title: str) -> uuid.UUID:
    token = await csrf_from(await client.get("/notes"))
    fields = {"csrf_token": token, "title": title, "body": "", "folder_id": ""}
    response = await client.post_multipart("/notes", fields)
    assert response.status == 303, response.body
    return uuid.UUID(response.headers["location"].removeprefix("/notes/"))


async def favourite(
    client: Client, note: uuid.UUID, on: str, headers: list[tuple[bytes, bytes]]
) -> tuple[int, bytes, Mapping[str, str]]:
    token = await csrf_from(await client.get("/notes"))
    response = await client.post(
        f"/notes/{note}/favourite", {"csrf_token": token, "on": on}, headers
    )
    return response.status, response.body, response.headers


async def test_a_favourite_shows_at_the_top_of_the_side(
    client: Client, username: str
) -> None:
    await client.login(username)
    plan = await new_note(client, "Plan")

    status, body, _ = await favourite(client, plan, "1", JSON)

    assert status == 200
    assert json.loads(body) == {"favourite": True}
    page = (await client.get("/notes")).body
    assert b'<nav class="favourites" aria-label="Favorieten"' in page
    item = f'class="favourite-item" href="/notes/{plan}" data-kind="note"'
    assert item.encode() in page
    assert page.index(b'class="favourites"') < page.index(b'class="tree"')

    status, body, _ = await favourite(client, plan, "0", JSON)
    assert json.loads(body) == {"favourite": False}
    assert b'class="favourite-item"' not in (await client.get("/notes")).body


async def test_without_a_script_back_to_the_note(client: Client, username: str) -> None:
    await client.login(username)
    plan = await new_note(client, "Plan")

    status, _, headers = await favourite(client, plan, "1", [(b"origin", ORIGIN)])

    assert status == 303
    assert headers["location"] == f"/notes/{plan}"


@pytest.mark.parametrize("on", ["", "2", "ja", "1 "])
async def test_on_is_one_or_zero(client: Client, username: str, on: str) -> None:
    await client.login(username)
    plan = await new_note(client, "Plan")

    status, _, _ = await favourite(client, plan, on, JSON)

    assert status == 400


async def test_someone_elses_note_does_not_exist(
    client: Client, username: str, other: Client, other_username: str
) -> None:
    await other.login(other_username)
    theirs = await new_note(other, "Van een ander")
    await client.login(username)

    status, _, _ = await favourite(client, theirs, "1", JSON)

    assert status == 404
    assert b'class="favourite-item"' not in (await other.get("/notes")).body


async def test_a_favourite_needs_the_csrf_token(client: Client, username: str) -> None:
    await client.login(username)
    plan = await new_note(client, "Plan")

    response = await client.post(f"/notes/{plan}/favourite", {"on": "1"}, JSON)

    assert response.status == 403


async def test_a_favourite_needs_a_login(client: Client) -> None:
    response = await client.post(
        f"/notes/{uuid.uuid7()}/favourite", {"csrf_token": "x", "on": "1"}, JSON
    )

    assert response.status in (302, 303, 403)


async def test_the_limit_is_said(
    client: Client, username: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(service, "MAX_FAVOURITES", 1)
    await client.login(username)
    first, second = await new_note(client, "Een"), await new_note(client, "Twee")
    await favourite(client, first, "1", JSON)

    status, body, _ = await favourite(client, second, "1", JSON)

    assert status == 400
    assert json.loads(body)["error"] == routes.TOO_MANY_FAVOURITES
