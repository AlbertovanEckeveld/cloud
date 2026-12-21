"""Links follow a note that is renamed or moved, or whose folder is (N3c)."""

import uuid
from datetime import UTC, datetime

import pytest
import pytest_asyncio
from psycopg import AsyncConnection
from psycopg.rows import TupleRow

from cloud.modules.identity.models import User
from cloud.modules.notes import links, service
from cloud.modules.notes.links import Resolver
from cloud.modules.notes.markdown import code_lines
from cloud.modules.notes.models import Folder, Note, NoteSummary
from identity_support import seed_user

type Conn = AsyncConnection[TupleRow]

NOW = datetime(2026, 1, 1, tzinfo=UTC)


# --- the text, rewritten --------------------------------------------------------


def rename(old: str, new: str) -> links.NewName:
    return lambda key: new if key == old else None


def test_a_link_gets_the_new_name_and_keeps_the_rest() -> None:
    body = "Zie [[Plan]], [[plan#Kop|het plan]] en [[Plan^blok]]; [[Ander]]."

    result = links.rewrite(body, set(), rename("plan", "Werk/Planning"))

    assert result == (
        "Zie [[Werk/Planning]], [[Werk/Planning#Kop|het plan]] en"
        " [[Werk/Planning^blok]]; [[Ander]]."
    )


def test_links_in_code_blocks_stay_as_they_are() -> None:
    body = "[[Plan]]\n\n```\n[[Plan]]\n```\n\n    [[Plan]]\n\n[[Plan]]"

    result = links.rewrite(body, code_lines(body), rename("plan", "Nieuw"))

    assert result == "[[Nieuw]]\n\n```\n[[Plan]]\n```\n\n    [[Plan]]\n\n[[Nieuw]]"


def test_code_lines_are_the_lines_of_code_blocks() -> None:
    assert code_lines("a\n\n```\nb\n```\n\n    c\n\nd") == {2, 3, 4, 6}


# --- the shortest link that still names the note --------------------------------


def folder(name: str, parent: Folder | None = None) -> Folder:
    parent_id = None if parent is None else parent.id
    return Folder(id=uuid.uuid7(), parent_id=parent_id, name=name, revision=1)


def note(title: str, where: Folder | None = None) -> NoteSummary:
    folder_id = None if where is None else where.id
    return NoteSummary(
        id=uuid.uuid7(), folder_id=folder_id, title=title, revision=1, updated_at=NOW
    )


def test_a_link_is_the_title_where_that_is_enough() -> None:
    work, home = folder("Werk"), folder("Thuis")
    plan, other, idea = note("Plan", work), note("Plan", home), note("Idee", work)
    resolver = Resolver(service.build_tree([work, home], [plan, other, idea]))

    assert resolver.link_to(idea.id, None) == "Idee"  # the only one
    assert resolver.link_to(plan.id, work.id) == "Plan"  # its own folder
    assert resolver.link_to(plan.id, None) == "Werk/Plan"  # two of them
    assert resolver.link_to(uuid.uuid7(), None) is None


def test_the_notes_under_a_folder() -> None:
    work = folder("Werk")
    sub = folder("Sub", work)
    deep, top = note("Diep", sub), note("Boven", work)
    resolver = Resolver(service.build_tree([work, sub], [deep, top, note("Los")]))

    assert set(resolver.notes_under(work.id)) == {deep.id, top.id}
    assert resolver.notes_under(sub.id) == (deep.id,)


# --- on every change ------------------------------------------------------------


@pytest_asyncio.fixture
async def alice(db: Conn) -> User:
    return await seed_user(db, "alice")


@pytest_asyncio.fixture
async def bob(db: Conn) -> User:
    return await seed_user(db, "bob")


async def body_of(conn: Conn, owner: User, note: Note) -> str:
    return (await service.get_note(conn, owner.id, note.id)).body


@pytest.mark.asyncio
async def test_renaming_a_note_renames_the_links_to_it(db: Conn, alice: User) -> None:
    plan = await service.create_note(db, alice.id, title="Plan", body="[[Plan]]")
    source = await service.create_note(
        db, alice.id, title="Bron", body="[[Plan]] en [[plan#Kop|het plan]]"
    )

    await service.rename_note(
        db, alice.id, plan.id, base_revision=plan.revision, title="Planning"
    )

    after = await service.get_note(db, alice.id, source.id)
    assert after.body == "[[Planning]] en [[Planning#Kop|het plan]]"
    assert after.revision > source.revision
    assert await stored_links(db, source.id) == ["planning"]
    # Its own text may be open in the editor: that stays as it is.
    assert await body_of(db, alice, plan) == "[[Plan]]"


@pytest.mark.asyncio
async def test_a_new_title_from_the_editor_does_the_same(db: Conn, alice: User) -> None:
    plan = await service.create_note(db, alice.id, title="Plan", body="")
    source = await service.create_note(db, alice.id, title="Bron", body="[[Plan]]")

    await service.update_note(
        db, alice.id, plan.id, base_revision=plan.revision, title="Doel", body="x"
    )

    assert await body_of(db, alice, source) == "[[Doel]]"


@pytest.mark.asyncio
async def test_a_link_that_still_works_is_left_alone(db: Conn, alice: User) -> None:
    work = await service.create_folder(db, alice.id, name="Werk")
    home = await service.create_folder(db, alice.id, name="Thuis")
    plan = await service.create_note(
        db, alice.id, title="Plan", body="", folder_id=work.id
    )
    by_title = await service.create_note(db, alice.id, title="A", body="[[Plan]]")
    by_path = await service.create_note(db, alice.id, title="B", body="[[Werk/Plan]]")

    await service.move_note(
        db, alice.id, plan.id, base_revision=plan.revision, folder_id=home.id
    )

    untouched = await service.get_note(db, alice.id, by_title.id)
    assert (untouched.body, untouched.revision) == ("[[Plan]]", by_title.revision)
    assert await body_of(db, alice, by_path) == "[[Plan]]"  # the only Plan


@pytest.mark.asyncio
async def test_a_moved_note_gets_its_path_where_the_title_is_not_enough(
    db: Conn, alice: User
) -> None:
    work = await service.create_folder(db, alice.id, name="Werk")
    old = await service.create_folder(db, alice.id, name="Oud")
    home = await service.create_folder(db, alice.id, name="Thuis")
    plan = await service.create_note(
        db, alice.id, title="Plan", body="", folder_id=work.id
    )
    await service.create_note(db, alice.id, title="Plan", body="", folder_id=old.id)
    source = await service.create_note(db, alice.id, title="Bron", body="[[Werk/Plan]]")

    await service.move_note(
        db, alice.id, plan.id, base_revision=plan.revision, folder_id=home.id
    )

    assert await body_of(db, alice, source) == "[[Thuis/Plan]]"


@pytest.mark.asyncio
async def test_renaming_or_moving_a_folder_changes_the_paths_through_it(
    db: Conn, alice: User
) -> None:
    work = await service.create_folder(db, alice.id, name="Werk")
    sub = await service.create_folder(db, alice.id, name="Sub", parent_id=work.id)
    archive = await service.create_folder(db, alice.id, name="Archief")
    await service.create_note(db, alice.id, title="Plan", body="", folder_id=work.id)
    await service.create_note(db, alice.id, title="Plan", body="", folder_id=archive.id)
    await service.create_note(db, alice.id, title="Diep", body="", folder_id=sub.id)
    source = await service.create_note(
        db, alice.id, title="Bron", body="[[Werk/Plan]] [[Werk/Sub/Diep]]"
    )

    renamed = await service.rename_folder(
        db, alice.id, work.id, base_revision=work.revision, name="Project"
    )
    assert await body_of(db, alice, source) == "[[Project/Plan]] [[Diep]]"

    await service.move_folder(
        db, alice.id, work.id, base_revision=renamed.revision, parent_id=archive.id
    )
    assert await body_of(db, alice, source) == "[[Archief/Project/Plan]] [[Diep]]"


@pytest.mark.asyncio
async def test_a_text_that_would_grow_too_long_is_skipped(
    db: Conn, alice: User
) -> None:
    plan = await service.create_note(db, alice.id, title="P", body="")
    full = "x" * (service.MAX_BODY_LENGTH - len("[[P]]")) + "[[P]]"
    source = await service.create_note(db, alice.id, title="Vol", body=full)

    await service.rename_note(
        db, alice.id, plan.id, base_revision=plan.revision, title="Plan"
    )

    assert await body_of(db, alice, source) == full


@pytest.mark.asyncio
async def test_only_ones_own_notes_change(db: Conn, alice: User, bob: User) -> None:
    plan = await service.create_note(db, alice.id, title="Plan", body="")
    theirs = await service.create_note(db, bob.id, title="Van bob", body="[[Plan]]")

    await service.rename_note(
        db, alice.id, plan.id, base_revision=plan.revision, title="Doel"
    )

    assert await body_of(db, bob, theirs) == "[[Plan]]"


@pytest.mark.asyncio
async def test_each_rewritten_note_is_audited(db: Conn, alice: User) -> None:
    plan = await service.create_note(db, alice.id, title="Plan", body="")
    source = await service.create_note(db, alice.id, title="Bron", body="[[Plan]]")

    await service.rename_note(
        db, alice.id, plan.id, base_revision=plan.revision, title="Doel"
    )

    cursor = await db.execute(
        "SELECT target_id FROM audit_events WHERE created_at = now()"
        " AND action = 'notes.links_updated'"
    )
    assert [r[0] for r in await cursor.fetchall()] == [str(source.id)]


async def stored_links(conn: Conn, note_id: uuid.UUID) -> list[str]:
    cursor = await conn.execute(
        "SELECT target FROM note_links WHERE source_id = %s ORDER BY target",
        [note_id],
    )
    return [r[0] for r in await cursor.fetchall()]
