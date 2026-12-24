"""The graph (N6d): one's notes and the [[links]] between them."""

import json
import re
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
from cloud.modules.notes import service
from cloud.modules.notes.errors import NoteNotFoundError
from cloud.modules.notes.models import Folder, Graph, Note
from identity_support import seed_user
from web_support import PASSWORD, Client, csrf_from

type Conn = AsyncConnection[TupleRow]

pytestmark = pytest.mark.asyncio


@pytest_asyncio.fixture
async def alice(db: Conn) -> User:
    return await seed_user(db, "alice")


@pytest_asyncio.fixture
async def bob(db: Conn) -> User:
    return await seed_user(db, "bob")


async def note(
    conn: Conn, owner: User, title: str, body: str = "", where: Folder | None = None
) -> Note:
    return await service.create_note(
        conn,
        owner.id,
        title=title,
        body=body,
        folder_id=None if where is None else where.id,
    )


def titles(graph: Graph) -> list[str]:
    return sorted(n.title for n in graph.notes)


def links(graph: Graph) -> set[tuple[str, str]]:
    names = {n.id: n.title for n in graph.notes}
    return {(names[a], names[b]) for a, b in graph.links}


async def test_notes_and_the_links_between_them(db: Conn, alice: User) -> None:
    werk = await service.create_folder(db, alice.id, name="Werk")
    await note(db, alice, "Plan", "[[Idee]] en [[Werk/Taken]] en [[Weg]] en [[Plan]]")
    await note(db, alice, "Idee", "terug naar [[plan]], twee keer: [[Plan]]")
    await note(db, alice, "Taken", "", werk)
    await note(db, alice, "Los")

    graph = await service.graph(db, alice.id)

    assert titles(graph) == ["Idee", "Los", "Plan", "Taken"]
    # A missing note and a link to itself are no line; twice is one line.
    assert links(graph) == {("Plan", "Idee"), ("Plan", "Taken"), ("Idee", "Plan")}
    assert graph.more is False


async def test_not_what_is_in_the_trash(db: Conn, alice: User) -> None:
    await note(db, alice, "Plan", "[[Idee]]")
    idee = await note(db, alice, "Idee", "[[Plan]]")
    await service.delete_note(db, alice.id, idee.id, base_revision=idee.revision)

    graph = await service.graph(db, alice.id)

    assert titles(graph) == ["Plan"]
    assert graph.links == ()


async def test_ones_own_notes_only(db: Conn, alice: User, bob: User) -> None:
    await note(db, alice, "Plan", "[[Idee]]")
    await note(db, alice, "Idee")

    assert (await service.graph(db, bob.id)).notes == ()


async def test_around_a_note_its_neighbours(db: Conn, alice: User) -> None:
    plan = await note(db, alice, "Plan", "[[Idee]]")
    await note(db, alice, "Idee", "[[Verder]]")
    await note(db, alice, "Verder")
    await note(db, alice, "Bron", "[[Plan]]")

    graph = await service.graph(db, alice.id, around=plan.id)

    assert titles(graph) == ["Bron", "Idee", "Plan"]
    assert links(graph) == {("Plan", "Idee"), ("Bron", "Plan")}


async def test_around_someone_elses_note_nothing(
    db: Conn, alice: User, bob: User
) -> None:
    plan = await note(db, alice, "Plan")

    with pytest.raises(NoteNotFoundError):
        await service.graph(db, bob.id, around=plan.id)


async def test_so_many_at_most_the_most_linked(
    db: Conn, alice: User, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(service, "MAX_GRAPH_NOTES", 2)
    await note(db, alice, "Plan", "[[Idee]] [[Taken]]")
    await note(db, alice, "Idee", "[[Plan]]")
    await note(db, alice, "Taken")
    await note(db, alice, "Los")

    graph = await service.graph(db, alice.id)

    assert titles(graph) == ["Idee", "Plan"]
    assert links(graph) == {("Plan", "Idee"), ("Idee", "Plan")}
    assert graph.more is True


# --- the page ---------------------------------------------------------------------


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


async def new_note(client: Client, title: str, body: str = "") -> uuid.UUID:
    token = await csrf_from(await client.get("/notes"))
    fields = {"csrf_token": token, "title": title, "body": body, "folder_id": ""}
    response = await client.post_multipart("/notes", fields)
    assert response.status == 303, response.body
    return uuid.UUID(response.headers["location"].removeprefix("/notes/"))


def data(page: str) -> dict[str, object]:
    found = re.search(
        r'<script type="application/json" id="graph-data">(.*?)</script>', page, re.S
    )
    assert found is not None
    loaded: dict[str, object] = json.loads(found.group(1))
    return loaded


async def test_the_page_holds_the_graph(client: Client, username: str) -> None:
    await client.login(username)
    plan = await new_note(client, "Plan <b>&'\"", "[[Idee]]")
    idee = await new_note(client, "Idee")

    response = await client.get("/notes/graph")

    assert response.status == 200
    page = response.body.decode()
    assert '<canvas class="graph"' in page
    assert "<b>&" not in page  # in the data and in the list: never as HTML
    graph = data(page)
    nodes = graph["nodes"]
    assert isinstance(nodes, list)
    assert {n["id"]: n["title"] for n in nodes} == {
        str(plan): "Plan <b>&'\"",
        str(idee): "Idee",
    }
    ids = [n["id"] for n in nodes]
    assert graph["links"] == [[ids.index(str(plan)), ids.index(str(idee))]]
    assert graph["current"] is None


async def test_around_a_note(client: Client, username: str) -> None:
    await client.login(username)
    plan = await new_note(client, "Plan", "[[Idee]]")
    await new_note(client, "Idee")
    await new_note(client, "Los")

    page = (await client.get(f"/notes/graph?note={plan}")).body.decode()

    graph = data(page)
    nodes = graph["nodes"]
    assert isinstance(nodes, list)
    assert sorted(n["title"] for n in nodes) == ["Idee", "Plan"]
    current = graph["current"]
    assert isinstance(current, int)
    assert nodes[current]["id"] == str(plan)


async def test_the_way_there(client: Client, username: str) -> None:
    await client.login(username)
    plan = await new_note(client, "Plan")

    side = (await client.get("/notes")).body.decode()
    menu = (await client.get(f"/notes/{plan}")).body.decode()

    assert 'href="/notes/graph"' in side
    assert f'href="/notes/graph?note={plan}"' in menu


async def test_someone_elses_note_is_not_found(
    client: Client, username: str, other: Client, other_username: str
) -> None:
    await client.login(username)
    plan = await new_note(client, "Plan")
    await other.login(other_username)

    response = await other.get(f"/notes/graph?note={plan}")

    assert response.status == 404


async def test_a_note_that_is_no_uuid_is_not_found(
    client: Client, username: str
) -> None:
    await client.login(username)

    response = await client.get("/notes/graph?note=nee")

    assert response.status == 404


async def test_the_graph_needs_a_login(client: Client) -> None:
    response = await client.get("/notes/graph")

    assert response.status == 303
