"""The daily note (N6c): today's note in the top folder "Dagboek", made the
first time it is asked for, from the template "Dagnotitie" if there is one."""

import json
import re
from datetime import datetime
from zoneinfo import ZoneInfo

import pytest
import pytest_asyncio
from psycopg import AsyncConnection
from psycopg.rows import TupleRow

from cloud.modules.identity.models import User
from cloud.modules.notes import service
from cloud.modules.notes.errors import LimitReachedError
from cloud.modules.notes.models import Folder, Note
from identity_support import seed_user
from web_support import ORIGIN, Client, csrf_from

type Conn = AsyncConnection[TupleRow]

pytestmark = pytest.mark.asyncio

JSON = [(b"accept", b"application/json"), (b"origin", ORIGIN)]
ZONE = ZoneInfo("Europe/Amsterdam")
NOW = datetime(2026, 3, 7, 9, 5, tzinfo=ZONE)


@pytest_asyncio.fixture
async def alice(db: Conn) -> User:
    return await seed_user(db, "alice")


@pytest_asyncio.fixture
async def bob(db: Conn) -> User:
    return await seed_user(db, "bob")


async def folder(
    conn: Conn, owner: User, name: str, parent: Folder | None = None
) -> Folder:
    return await service.create_folder(
        conn, owner.id, name=name, parent_id=None if parent is None else parent.id
    )


async def note(conn: Conn, owner: User, title: str, body: str, where: Folder) -> Note:
    return await service.create_note(
        conn, owner.id, title=title, body=body, folder_id=where.id
    )


async def top_folders(conn: Conn, owner: User) -> list[str]:
    return [n.folder.name for n in (await service.tree(conn, owner.id)).folders]


async def test_the_first_time_it_is_made(db: Conn, alice: User) -> None:
    today = await service.daily_note(db, alice.id, now=NOW)

    assert (today.title, today.body) == ("2026-03-07", "")
    assert await top_folders(db, alice) == ["Dagboek"]
    dagboek = (await service.tree(db, alice.id)).folders[0]
    assert today.folder_id == dagboek.folder.id


async def test_after_that_the_same_note(db: Conn, alice: User) -> None:
    first = await service.daily_note(db, alice.id, now=NOW)

    again = await service.daily_note(db, alice.id, now=NOW.replace(hour=22))

    assert again.id == first.id
    assert await top_folders(db, alice) == ["Dagboek"]


async def test_the_next_day_a_new_one(db: Conn, alice: User) -> None:
    first = await service.daily_note(db, alice.id, now=NOW)

    next_day = await service.daily_note(db, alice.id, now=NOW.replace(day=8))

    assert next_day.title == "2026-03-08"
    assert next_day.folder_id == first.folder_id


async def test_from_the_template_dagnotitie(db: Conn, alice: User) -> None:
    sjablonen = await folder(db, alice, "Sjablonen")
    await note(db, alice, "dagnotitie", "# {{titel}}\nBegonnen om {{tijd}}", sjablonen)
    await note(db, alice, "Vergadering", "niet deze", sjablonen)

    today = await service.daily_note(db, alice.id, now=NOW)

    assert today.body == "# 2026-03-07\nBegonnen om 09:05"


async def test_an_existing_folder_whatever_the_case(db: Conn, alice: User) -> None:
    dagboek = await folder(db, alice, "dagboek")

    today = await service.daily_note(db, alice.id, now=NOW)

    assert today.folder_id == dagboek.id
    assert await top_folders(db, alice) == ["dagboek"]


async def test_only_the_folder_at_the_top(db: Conn, alice: User) -> None:
    werk = await folder(db, alice, "Werk")
    elders = await folder(db, alice, "Dagboek", werk)

    today = await service.daily_note(db, alice.id, now=NOW)

    assert today.folder_id != elders.id
    assert await top_folders(db, alice) == ["Dagboek", "Werk"]


async def test_an_existing_note_of_today_is_opened(db: Conn, alice: User) -> None:
    dagboek = await folder(db, alice, "Dagboek")
    written = await note(db, alice, "2026-03-07", "al geschreven", dagboek)

    today = await service.daily_note(db, alice.id, now=NOW)

    assert today.id == written.id


async def test_one_in_the_trash_stays_there(db: Conn, alice: User) -> None:
    first = await service.daily_note(db, alice.id, now=NOW)
    await service.delete_note(db, alice.id, first.id, base_revision=first.revision)

    again = await service.daily_note(db, alice.id, now=NOW)

    assert again.id != first.id
    assert len(await service.trash(db, alice.id)) == 1


async def test_ones_own_dagboek(db: Conn, alice: User, bob: User) -> None:
    hers = await service.daily_note(db, alice.id, now=NOW)

    his = await service.daily_note(db, bob.id, now=NOW)

    assert his.id != hers.id and his.folder_id != hers.folder_id


async def test_at_the_limit_none_is_made(
    db: Conn, alice: User, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(service, "MAX_NOTES", 0)

    with pytest.raises(LimitReachedError):
        await service.daily_note(db, alice.id, now=NOW)


async def test_daily_notes_are_audited_as_any(db: Conn, alice: User) -> None:
    today = await service.daily_note(db, alice.id, now=NOW)

    cursor = await db.execute(
        "SELECT action FROM audit_events WHERE target_id = %s", [str(today.id)]
    )
    assert await cursor.fetchall() == [("notes.created",)]


# --- the route --------------------------------------------------------------------


async def test_the_button_opens_today(client: Client, username: str) -> None:
    await client.login(username)
    page = (await client.get("/notes")).body.decode()
    assert 'action="/notes/today"' in page
    token = await csrf_from(await client.get("/notes"))
    before = datetime.now(ZONE).strftime("%Y-%m-%d")

    response = await client.post("/notes/today", {"csrf_token": token})

    after = datetime.now(ZONE).strftime("%Y-%m-%d")
    assert response.status == 303
    opened = (await client.get(response.headers["location"])).body.decode()
    found = re.search(r'name="title" value="([0-9-]+)"', opened)
    assert found is not None and found.group(1) in (before, after)


async def test_twice_the_same_note(client: Client, username: str) -> None:
    await client.login(username)
    token = await csrf_from(await client.get("/notes"))

    first = await client.post("/notes/today", {"csrf_token": token}, JSON)
    second = await client.post("/notes/today", {"csrf_token": token}, JSON)

    assert first.status == second.status == 200
    assert json.loads(first.body)["url"] == json.loads(second.body)["url"]


async def test_today_needs_the_csrf_token(client: Client, username: str) -> None:
    await client.login(username)

    response = await client.post("/notes/today", {"csrf_token": "wrong"})

    assert response.status == 403


async def test_today_needs_a_login(client: Client) -> None:
    response = await client.post("/notes/today", {"csrf_token": "x"})

    assert response.status in (302, 303, 403)


async def test_at_the_limit_it_is_said(
    client: Client, username: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    await client.login(username)
    token = await csrf_from(await client.get("/notes"))
    monkeypatch.setattr(service, "MAX_NOTES", 0)

    response = await client.post("/notes/today", {"csrf_token": token}, JSON)

    assert response.status == 400
    assert "maximum" in json.loads(response.body)["error"]
