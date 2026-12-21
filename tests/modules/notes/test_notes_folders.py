"""Folders for notes: one tree per user, no loops, nothing lost."""

import uuid

import psycopg
import pytest
import pytest_asyncio
from psycopg import AsyncConnection
from psycopg.rows import TupleRow

from cloud.modules.identity.models import User
from cloud.modules.notes import service
from cloud.modules.notes.errors import (
    FolderConflictError,
    FolderNotEmptyError,
    FolderNotFoundError,
    InvalidMoveError,
    InvalidNoteError,
    LimitReachedError,
    NameTakenError,
    NoteConflictError,
)
from cloud.modules.notes.models import FolderNode, Tree
from identity_support import seed_user

type Conn = AsyncConnection[TupleRow]

pytestmark = pytest.mark.asyncio


@pytest_asyncio.fixture
async def alice(db: Conn) -> User:
    return await seed_user(db, "alice")


@pytest_asyncio.fixture
async def bob(db: Conn) -> User:
    return await seed_user(db, "bob")


def outline(tree: Tree) -> list[str]:
    """The tree as indented lines: folders end in /, notes do not."""
    lines: list[str] = []

    def walk(folders: tuple[FolderNode, ...], depth: int) -> None:
        for node in folders:
            lines.append("  " * depth + node.folder.name + "/")
            walk(node.folders, depth + 1)
            lines.extend("  " * (depth + 1) + n.title for n in node.notes)

    walk(tree.folders, 0)
    lines.extend(n.title for n in tree.notes)
    return lines


# --- the tree ------------------------------------------------------------------


async def test_folders_and_notes_make_a_sorted_tree(db: Conn, alice: User) -> None:
    work = await service.create_folder(db, alice.id, name="Werk")
    projects = await service.create_folder(
        db, alice.id, name="projecten", parent_id=work.id
    )
    await service.create_folder(db, alice.id, name="Thuis")
    await service.create_note(db, alice.id, title="Overleg", body="", folder_id=work.id)
    await service.create_note(
        db, alice.id, title="Plan", body="", folder_id=projects.id
    )
    await service.create_note(db, alice.id, title="boodschappen", body="")
    await service.create_note(db, alice.id, title="Agenda", body="")

    tree = await service.tree(db, alice.id)

    assert outline(tree) == [
        "Thuis/",
        "Werk/",
        "  projecten/",
        "    Plan",
        "  Overleg",
        "Agenda",
        "boodschappen",
    ]


async def test_the_tree_holds_only_ones_own(db: Conn, alice: User, bob: User) -> None:
    await service.create_folder(db, bob.id, name="Van Bob")
    await service.create_note(db, bob.id, title="Geheim", body="")

    assert outline(await service.tree(db, alice.id)) == []


# --- names -----------------------------------------------------------------------


async def test_a_name_is_unique_per_folder_whatever_the_case(
    db: Conn, alice: User
) -> None:
    work = await service.create_folder(db, alice.id, name="Werk")
    await service.create_folder(db, alice.id, name="Archief", parent_id=work.id)
    await service.create_note(db, alice.id, title="Plan", body="")

    with pytest.raises(NameTakenError):
        await service.create_folder(db, alice.id, name="werk")
    with pytest.raises(NameTakenError):
        await service.create_folder(db, alice.id, name="ARCHIEF", parent_id=work.id)
    with pytest.raises(NameTakenError):
        await service.create_note(db, alice.id, title="plan", body="")
    # The same name elsewhere is fine.
    await service.create_folder(db, alice.id, name="Archief")
    await service.create_note(db, alice.id, title="Plan", body="", folder_id=work.id)


async def test_the_transaction_goes_on_after_a_taken_name(
    db: Conn, alice: User
) -> None:
    # A savepoint keeps the failed insert from aborting everything else.
    await service.create_note(db, alice.id, title="Plan", body="")
    with pytest.raises(NameTakenError):
        await service.create_note(db, alice.id, title="Plan", body="")

    await service.create_note(db, alice.id, title="Daarna", body="")


async def test_renaming_a_note_to_a_taken_title_fails(db: Conn, alice: User) -> None:
    await service.create_note(db, alice.id, title="Eerste", body="")
    second = await service.create_note(db, alice.id, title="Tweede", body="")

    with pytest.raises(NameTakenError):
        await service.update_note(
            db,
            alice.id,
            second.id,
            base_revision=second.revision,
            title="eerste",
            body="",
        )


async def test_a_deleted_name_can_be_used_again(db: Conn, alice: User) -> None:
    note = await service.create_note(db, alice.id, title="Plan", body="")
    folder = await service.create_folder(db, alice.id, name="Oud")
    await service.delete_note(db, alice.id, note.id, base_revision=note.revision)
    await service.delete_folder(db, alice.id, folder.id, base_revision=folder.revision)

    await service.create_note(db, alice.id, title="Plan", body="")
    await service.create_folder(db, alice.id, name="Oud")


@pytest.mark.parametrize(
    "name", ["", "  ", "x" * (service.MAX_FOLDER_NAME_LENGTH + 1), "a/b", "a\nb", "a[b"]
)
async def test_an_invalid_folder_name_is_refused(
    db: Conn, alice: User, name: str
) -> None:
    with pytest.raises(InvalidNoteError):
        await service.create_folder(db, alice.id, name=name)


# --- notes in folders ------------------------------------------------------------


async def test_a_note_moves_between_folders(db: Conn, alice: User) -> None:
    work = await service.create_folder(db, alice.id, name="Werk")
    note = await service.create_note(db, alice.id, title="Plan", body="")

    moved = (
        await service.move_note(
            db, alice.id, note.id, base_revision=note.revision, folder_id=work.id
        )
    ).item
    back = (
        await service.move_note(
            db, alice.id, note.id, base_revision=moved.revision, folder_id=None
        )
    ).item

    assert moved.folder_id == work.id
    assert back.folder_id is None
    assert back.revision > moved.revision


async def test_a_move_on_an_old_revision_is_a_conflict(db: Conn, alice: User) -> None:
    work = await service.create_folder(db, alice.id, name="Werk")
    note = await service.create_note(db, alice.id, title="Plan", body="")
    await service.update_note(
        db, alice.id, note.id, base_revision=note.revision, title="Plan", body="x"
    )

    with pytest.raises(NoteConflictError):
        await service.move_note(
            db, alice.id, note.id, base_revision=note.revision, folder_id=work.id
        )


async def test_a_note_cannot_move_onto_a_taken_title(db: Conn, alice: User) -> None:
    work = await service.create_folder(db, alice.id, name="Werk")
    await service.create_note(db, alice.id, title="Plan", body="", folder_id=work.id)
    note = await service.create_note(db, alice.id, title="plan", body="")

    with pytest.raises(NameTakenError):
        await service.move_note(
            db, alice.id, note.id, base_revision=note.revision, folder_id=work.id
        )

    assert (await service.get_note(db, alice.id, note.id)).folder_id is None


async def test_someone_elses_folder_does_not_exist(
    db: Conn, alice: User, bob: User
) -> None:
    folder = await service.create_folder(db, bob.id, name="Van Bob")
    note = await service.create_note(db, alice.id, title="Plan", body="")

    with pytest.raises(FolderNotFoundError):
        await service.get_folder(db, alice.id, folder.id)
    with pytest.raises(FolderNotFoundError):
        await service.create_note(db, alice.id, title="x", body="", folder_id=folder.id)
    with pytest.raises(FolderNotFoundError):
        await service.move_note(
            db, alice.id, note.id, base_revision=note.revision, folder_id=folder.id
        )
    with pytest.raises(FolderNotFoundError):
        await service.create_folder(db, alice.id, name="x", parent_id=folder.id)
    with pytest.raises(FolderNotFoundError):
        await service.rename_folder(
            db, alice.id, folder.id, base_revision=folder.revision, name="x"
        )
    with pytest.raises(FolderNotFoundError):
        await service.move_folder(
            db, alice.id, folder.id, base_revision=folder.revision, parent_id=None
        )
    with pytest.raises(FolderNotFoundError):
        await service.delete_folder(
            db, alice.id, folder.id, base_revision=folder.revision
        )

    assert (await service.get_folder(db, bob.id, folder.id)).name == "Van Bob"


async def test_the_database_keeps_folders_to_their_owner(
    db: Conn, alice: User, bob: User
) -> None:
    # Defense in depth: even SQL that skips the service cannot mix owners.
    folder = await service.create_folder(db, bob.id, name="Van Bob")

    with pytest.raises(psycopg.errors.ForeignKeyViolation):
        await db.execute(
            "INSERT INTO notes (id, owner_id, folder_id, title, body, created_at,"
            " updated_at) VALUES (%s, %s, %s, 'x', '', now(), now())",
            [uuid.uuid7(), alice.id, folder.id],
        )


# --- renaming and moving folders ---------------------------------------------------


async def test_a_folder_is_renamed(db: Conn, alice: User) -> None:
    folder = await service.create_folder(db, alice.id, name="Werk")

    renamed = (
        await service.rename_folder(
            db, alice.id, folder.id, base_revision=folder.revision, name="Kantoor"
        )
    ).item

    assert renamed.name == "Kantoor"
    with pytest.raises(FolderConflictError) as conflict:
        await service.rename_folder(
            db, alice.id, folder.id, base_revision=folder.revision, name="Ander"
        )
    assert conflict.value.current == renamed


async def test_a_folder_moves_with_everything_in_it(db: Conn, alice: User) -> None:
    work = await service.create_folder(db, alice.id, name="Werk")
    old = await service.create_folder(db, alice.id, name="Oud", parent_id=work.id)
    archive = await service.create_folder(db, alice.id, name="Archief")
    await service.create_note(db, alice.id, title="Plan", body="", folder_id=old.id)

    await service.move_folder(
        db, alice.id, old.id, base_revision=old.revision, parent_id=archive.id
    )

    assert outline(await service.tree(db, alice.id)) == [
        "Archief/",
        "  Oud/",
        "    Plan",
        "Werk/",
    ]


async def test_a_folder_cannot_go_into_itself_or_below(db: Conn, alice: User) -> None:
    top = await service.create_folder(db, alice.id, name="A")
    middle = await service.create_folder(db, alice.id, name="B", parent_id=top.id)
    bottom = await service.create_folder(db, alice.id, name="C", parent_id=middle.id)

    for target in (top, middle, bottom):
        with pytest.raises(InvalidMoveError):
            await service.move_folder(
                db, alice.id, top.id, base_revision=top.revision, parent_id=target.id
            )


async def test_the_tree_has_a_maximum_depth(db: Conn, alice: User) -> None:
    parent = None
    for level in range(service.MAX_FOLDER_DEPTH):
        folder = await service.create_folder(
            db, alice.id, name=f"niveau {level}", parent_id=parent
        )
        parent = folder.id
    assert parent is not None

    with pytest.raises(InvalidMoveError):
        await service.create_folder(db, alice.id, name="te diep", parent_id=parent)

    # Moving a folder with a subfolder under level 9 would also be too deep.
    other = await service.create_folder(db, alice.id, name="ander")
    await service.create_folder(db, alice.id, name="kind", parent_id=other.id)
    tree = await service.tree(db, alice.id)
    level_nine = next(n for n in tree.folders if n.folder.name == "niveau 0")
    for _ in range(service.MAX_FOLDER_DEPTH - 2):
        level_nine = level_nine.folders[0]
    with pytest.raises(InvalidMoveError):
        await service.move_folder(
            db,
            alice.id,
            other.id,
            base_revision=other.revision,
            parent_id=level_nine.folder.id,
        )


# --- deleting folders --------------------------------------------------------------


async def test_only_an_empty_folder_is_deleted(db: Conn, alice: User) -> None:
    with_note = await service.create_folder(db, alice.id, name="Met notitie")
    await service.create_note(
        db, alice.id, title="Plan", body="", folder_id=with_note.id
    )
    with_folder = await service.create_folder(db, alice.id, name="Met map")
    await service.create_folder(db, alice.id, name="Kind", parent_id=with_folder.id)
    empty = await service.create_folder(db, alice.id, name="Leeg")

    for folder in (with_note, with_folder):
        with pytest.raises(FolderNotEmptyError):
            await service.delete_folder(
                db, alice.id, folder.id, base_revision=folder.revision
            )
    await service.delete_folder(db, alice.id, empty.id, base_revision=empty.revision)

    with pytest.raises(FolderNotFoundError):
        await service.get_folder(db, alice.id, empty.id)
    cursor = await db.execute(
        "SELECT name, deleted_at IS NOT NULL FROM note_folders WHERE id = %s",
        [empty.id],
    )
    assert await cursor.fetchone() == ("", True)  # a tombstone, without its name


async def test_a_delete_on_an_old_revision_is_a_conflict(db: Conn, alice: User) -> None:
    folder = await service.create_folder(db, alice.id, name="Werk")
    await service.rename_folder(
        db, alice.id, folder.id, base_revision=folder.revision, name="Kantoor"
    )

    with pytest.raises(FolderConflictError):
        await service.delete_folder(
            db, alice.id, folder.id, base_revision=folder.revision
        )


# --- limits and audit ---------------------------------------------------------------


async def test_there_are_limits(
    db: Conn, alice: User, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(service, "MAX_FOLDERS", 2)
    monkeypatch.setattr(service, "MAX_NOTES", 2)
    for i in range(2):
        await service.create_folder(db, alice.id, name=f"map {i}")
        await service.create_note(db, alice.id, title=f"notitie {i}", body="")

    with pytest.raises(LimitReachedError):
        await service.create_folder(db, alice.id, name="een te veel")
    with pytest.raises(LimitReachedError):
        await service.create_note(db, alice.id, title="een te veel", body="")


async def test_folder_changes_are_audited_without_names(db: Conn, alice: User) -> None:
    folder = await service.create_folder(db, alice.id, name="Dagboek")
    other = await service.create_folder(db, alice.id, name="Ander")
    folder = (
        await service.rename_folder(
            db, alice.id, folder.id, base_revision=folder.revision, name="Privé"
        )
    ).item
    folder = (
        await service.move_folder(
            db, alice.id, folder.id, base_revision=folder.revision, parent_id=other.id
        )
    ).item
    await service.delete_folder(db, alice.id, folder.id, base_revision=folder.revision)

    cursor = await db.execute(
        "SELECT action, details::text FROM audit_events WHERE created_at = now()"
        " AND target_id = %s ORDER BY id",
        [str(folder.id)],
    )
    rows = await cursor.fetchall()

    assert [r[0] for r in rows] == [
        "notes.folder_created",
        "notes.folder_renamed",
        "notes.folder_moved",
        "notes.folder_deleted",
    ]
    assert not any("Dagboek" in (r[1] or "") or "Privé" in (r[1] or "") for r in rows)
