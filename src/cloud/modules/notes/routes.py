"""/notes: one's own notes (ADR-0006).

HTTP only: parse and check the input, call the service, render the answer.
The service checks the owner on every action.
"""

import uuid
from collections.abc import Awaitable, Callable
from pathlib import Path

from starlette.datastructures import FormData
from starlette.exceptions import HTTPException
from starlette.requests import Request
from starlette.responses import RedirectResponse, Response
from starlette.routing import BaseRoute, Mount, Route
from starlette.staticfiles import StaticFiles

from cloud.core import ui, web
from cloud.core.auth import CurrentUser, current_user
from cloud.modules.notes import links, markdown, screen, service, tags
from cloud.modules.notes.errors import (
    FavouritesChangedError,
    FolderNotFoundError,
    InvalidNoteError,
    LimitReachedError,
    NameTakenError,
    NoteConflictError,
    NoteNotFoundError,
)
from cloud.modules.notes.models import Changed, Note, NoteSummary, Tree

STATIC_DIR = Path(__file__).parent / "static"

NAVIGATION = (ui.NavGroup(None, (ui.NavItem("/notes", "Notities", "notebook-pen"),)),)

PAGE_SIZE = service.DEFAULT_PAGE_SIZE
MAX_PAGE = 1000
# The newest; more fits no page anyone reads, and the clean-up empties it.
MAX_TRASH_SHOWN = 500
# A part holds its text as UTF-8: at most four bytes a character.
MAX_TEXT_PART = service.MAX_BODY_LENGTH * 4
COPY_SUFFIX = " (conflictkopie)"

TITLE_TOO_LONG = f"Een titel is hooguit {service.MAX_TITLE_LENGTH} tekens."
BODY_TOO_LONG = f"De tekst is langer dan {service.MAX_BODY_LENGTH} tekens."
NOTE_INVALID = (
    "Een titel is verplicht: één regel, zonder [ ] # ^ | \\ /. "
    "De tekst mag geen stuurtekens bevatten."
)
TITLE_TAKEN = "Er staat al een notitie met deze titel in die map."
FOLDER_GONE = "Die map bestaat niet (meer). Kies een andere."
TOO_MANY = f"Je hebt het maximum van {service.MAX_NOTES} notities bereikt."
CHANGED = "Deze notitie is intussen gewijzigd, bijvoorbeeld in een ander tabblad."
NO_LINK = "Dit is geen link naar een notitie."
TOO_MANY_FAVOURITES = (
    f"Je hebt het maximum van {service.MAX_FAVOURITES} favorieten bereikt."
)
NOT_RESTORED = "Terugzetten lukte niet: die naam is al te vaak gebruikt."
FAVOURITES_CHANGED = (
    "Je favorieten zijn intussen gewijzigd, bijvoorbeeld in een ander tabblad."
)
CONFLICT = (
    "Deze notitie is gewijzigd sinds je hem opende, bijvoorbeeld in een ander"
    " tabblad. Jouw versie is niet opgeslagen."
)

type Refusal = (
    InvalidNoteError | NameTakenError | FolderNotFoundError | LimitReachedError
)


async def list_page(request: Request) -> Response:
    user = current_user(request)
    if user is None:
        return screen.to_login()
    number = _page_number(request)
    query = _search_query(request)
    tag = _tag_query(request)
    # One extra: tells whether there is a next page.
    limit, offset = PAGE_SIZE + 1, (number - 1) * PAGE_SIZE
    async with screen.pool(request).connection() as conn:
        if tag:
            notes = await service.tagged_notes(
                conn, user.id, tag, limit=limit, offset=offset
            )
        elif query:
            notes = await service.search_notes(
                conn, user.id, query, limit=limit, offset=offset
            )
        else:
            notes = await service.list_notes(conn, user.id, limit=limit, offset=offset)
        tree = await service.tree(conn, user.id)
    context = {
        "notes": notes[:PAGE_SIZE],
        "page_number": number,
        "has_next": len(notes) > PAGE_SIZE,
    }
    return screen.render(
        request, "notes_list.html", context, tree, query=query, tag=tag
    )


async def note_page(request: Request) -> Response:
    """The note itself: an editor, or as it reads (?view=read)."""
    user = current_user(request)
    if user is None:
        return screen.to_login()
    note_id: uuid.UUID = request.path_params["note_id"]
    async with screen.pool(request).connection() as conn:
        note = await _get(conn, user, note_id)
        tree = await service.tree(conn, user.id)
        linked_from = await _backlinks(conn, user, note, tree)
    return _note(
        request,
        tree,
        note,
        linked_from,
        title=note.title,
        body=note.body,
        folder_id=note.folder_id,
        revision=note.revision,
        reading=request.query_params.get("view") == "read",
        saved=request.query_params.get("saved") == "1",
    )


async def new_untitled(request: Request) -> Response:
    """A new, empty note, opened at once: no form for its name first.

    With a title (a [[link]] to a note that is not there yet) it gets that.
    """
    user = current_user(request)
    if user is None:
        return screen.to_login()
    form = await web.checked_form(request, max_fields=3)
    folder_id = screen.folder_id(screen.text(form, "folder_id"))
    title = screen.text(form, "title")
    try:
        if len(title) > service.MAX_TITLE_LENGTH:
            raise InvalidNoteError("title too long")
        async with screen.pool(request).connection() as conn:
            if title:
                note = await service.create_note(
                    conn, user.id, title=title, body="", folder_id=folder_id
                )
            else:
                note = await service.create_untitled_note(
                    conn, user.id, folder_id=folder_id
                )
    except (
        InvalidNoteError,
        FolderNotFoundError,
        NameTakenError,
        LimitReachedError,
    ) as refused:
        if screen.wants_json(request):
            return screen.json({"error": _message(refused)}, 400)
        raise HTTPException(status_code=400) from None
    if screen.wants_json(request):
        return screen.json({"url": f"/notes/{note.id}"}, 201)
    return RedirectResponse(f"/notes/{note.id}", status_code=303)


async def create(request: Request) -> Response:
    user = current_user(request)
    if user is None:
        return screen.to_login()
    form = await _note_form(request)
    title, body = screen.text(form, "title"), screen.text(form, "body")
    folder_id = screen.folder_id(screen.text(form, "folder_id"))
    error = _length_error(title, body)
    if error is None:
        try:
            async with screen.pool(request).connection() as conn:
                note = await service.create_note(
                    conn, user.id, title=title, body=body, folder_id=folder_id
                )
            if screen.wants_json(request):
                return screen.json({"url": f"/notes/{note.id}"}, 201)
            return RedirectResponse(f"/notes/{note.id}", status_code=303)
        except (
            InvalidNoteError,
            NameTakenError,
            FolderNotFoundError,
            LimitReachedError,
        ) as refused:
            error = _message(refused)
    if screen.wants_json(request):
        return screen.json({"error": error}, 400)
    tree = await screen.tree_of(request, user)
    return _form(
        request,
        tree,
        title=title,
        body=body,
        folder_id=folder_id,
        error=error,
        status=400,
    )


async def update(request: Request) -> Response:
    user = current_user(request)
    if user is None:
        return screen.to_login()
    note_id: uuid.UUID = request.path_params["note_id"]
    form = await _note_form(request)
    title, body = screen.text(form, "title"), screen.text(form, "body")
    revision = screen.revision(form)
    # Without the field (an older form, a client) the note stays where it is.
    moves = "folder_id" in form
    folder_id = screen.folder_id(screen.text(form, "folder_id"))
    error = _length_error(title, body)
    if error is None:
        try:
            # One transaction: if the move fails, the edit is undone too.
            async with screen.pool(request).connection() as conn, conn.transaction():
                saved = await service.update_note(
                    conn,
                    user.id,
                    note_id,
                    base_revision=revision,
                    title=title,
                    body=body,
                )
                note, relinked = saved.item, saved.relinked
                if moves and note.folder_id != folder_id:
                    moved = await service.move_note(
                        conn,
                        user.id,
                        note_id,
                        base_revision=note.revision,
                        folder_id=folder_id,
                    )
                    note, relinked = moved.item, relinked + moved.relinked
            if screen.wants_json(request):
                return screen.json(
                    {
                        "revision": note.revision,
                        "title": note.title,
                        "relinked": [str(id_) for id_ in relinked],
                    }
                )
            return RedirectResponse(f"/notes/{note_id}?saved=1", status_code=303)
        except NoteNotFoundError:
            raise HTTPException(status_code=404) from None
        except NoteConflictError as conflict:
            if screen.wants_json(request):
                return screen.json(
                    {"error": CONFLICT, "copy_title": _copy_title(title)}, 409
                )
            return _conflict(request, conflict, title=title, body=body)
        except (InvalidNoteError, NameTakenError, FolderNotFoundError) as refused:
            error = _message(refused)
    if screen.wants_json(request):
        return screen.json({"error": error}, 400)
    async with screen.pool(request).connection() as conn:
        current = await _get(conn, user, note_id)
        tree = await service.tree(conn, user.id)
        linked_from = await _backlinks(conn, user, current, tree)
    # The page again, with the user's text: nothing typed is lost.
    return _note(
        request,
        tree,
        current,
        linked_from,
        title=title,
        body=body,
        folder_id=folder_id,
        revision=revision,
        error=error,
        status=400,
    )


async def delete(request: Request) -> Response:
    user = current_user(request)
    if user is None:
        return screen.to_login()
    note_id: uuid.UUID = request.path_params["note_id"]
    form = await web.checked_form(request, max_fields=3)
    revision = screen.revision(form)
    try:
        async with screen.pool(request).connection() as conn:
            batch = await service.delete_note(
                conn, user.id, note_id, base_revision=revision
            )
    except NoteNotFoundError:
        raise HTTPException(status_code=404) from None
    except NoteConflictError as conflict:
        if screen.wants_json(request):
            return screen.json({"error": CHANGED}, 409)
        return _conflict(request, conflict, title=None, body=None)
    if screen.wants_json(request):
        return screen.json({"trash": str(batch)})  # for "Ongedaan maken"
    return RedirectResponse("/notes", status_code=303)


async def restore(request: Request) -> Response:
    """Out of the trash: a batch, as a delete named it."""
    user = current_user(request)
    if user is None:
        return screen.to_login()
    batch: uuid.UUID = request.path_params["batch"]
    form = await web.checked_form(request, max_fields=2)
    # From the trash page: back there. Only this one word: never a URL from
    # the form, which would make this an open redirect.
    back = screen.text(form, "back")
    if back not in ("", "trash"):
        raise HTTPException(status_code=400)
    try:
        async with screen.pool(request).connection() as conn:
            restored = await service.restore(conn, user.id, batch)
    except NoteNotFoundError, FolderNotFoundError:
        raise HTTPException(status_code=404) from None
    except NameTakenError:
        return screen.json({"error": NOT_RESTORED}, 400)
    kind = "" if isinstance(restored, Note) else "folders/"
    url = "/notes/trash" if back else f"/notes/{kind}{restored.id}"
    if screen.wants_json(request):
        return screen.json({"url": url})
    return RedirectResponse(url, status_code=303)


async def trash_page(request: Request) -> Response:
    """What is in the trash, to put back; and to empty it."""
    user = current_user(request)
    if user is None:
        return screen.to_login()
    async with screen.pool(request).connection() as conn:
        batches = await service.trash(conn, user.id)
        tree = await service.tree(conn, user.id)
    context = {
        "batches": batches[:MAX_TRASH_SHOWN],
        "more": len(batches) > MAX_TRASH_SHOWN,
        "trash_days": service.TRASH_DAYS,
        "in_trash": True,
    }
    return screen.render(request, "notes_trash.html", context, tree)


async def empty_trash(request: Request) -> Response:
    """All of it, gone for good; the page asks first (a popover)."""
    user = current_user(request)
    if user is None:
        return screen.to_login()
    await web.checked_form(request, max_fields=1)
    async with screen.pool(request).connection() as conn:
        await service.empty_trash(conn, user.id)
    if screen.wants_json(request):
        return screen.json({})
    return RedirectResponse("/notes/trash", status_code=303)


async def rename(request: Request) -> Response:
    """Only the title, in place in the tree; the text stays as it is."""

    async def change(
        conn: service.Conn, owner: uuid.UUID, form: FormData
    ) -> Changed[Note]:
        return await service.rename_note(
            conn,
            owner,
            request.path_params["note_id"],
            base_revision=screen.revision(form),
            title=screen.text(form, "title"),
        )

    return await _tree_change(request, change)


async def move(request: Request) -> Response:
    """Into another folder: dragged in the tree, or from its menu."""

    async def change(
        conn: service.Conn, owner: uuid.UUID, form: FormData
    ) -> Changed[Note]:
        return await service.move_note(
            conn,
            owner,
            request.path_params["note_id"],
            base_revision=screen.revision(form),
            folder_id=screen.folder_id(screen.text(form, "folder_id")),
        )

    return await _tree_change(request, change)


async def favourite(request: Request) -> Response:
    """A favourite or not (on=1 or on=0): from the tree's menu."""
    user = current_user(request)
    if user is None:
        return screen.to_login()
    note_id: uuid.UUID = request.path_params["note_id"]
    form = await web.checked_form(request, max_fields=2)
    on = screen.text(form, "on")
    if on not in ("0", "1"):
        raise HTTPException(status_code=400)
    try:
        async with screen.pool(request).connection() as conn:
            await service.set_favourite(conn, user.id, note_id, on=on == "1")
    except NoteNotFoundError:
        raise HTTPException(status_code=404) from None
    except LimitReachedError:
        return screen.json({"error": TOO_MANY_FAVOURITES}, 400)
    if screen.wants_json(request):
        return screen.json({"favourite": on == "1"})
    return RedirectResponse(f"/notes/{note_id}", status_code=303)


async def order_favourites(request: Request) -> Response:
    """The favourites in a new order (note_id, repeated), dragged above the
    tree. Not a revision: the order names them all, so the server sees when
    one was added or taken off elsewhere."""
    user = current_user(request)
    if user is None:
        return screen.to_login()
    # The token and at most one field per favourite; more is refused (400).
    form = await web.checked_form(request, max_fields=service.MAX_FAVOURITES + 1)
    note_ids = [_note_id(value) for value in form.getlist("note_id")]
    if len(set(note_ids)) != len(note_ids):
        raise HTTPException(status_code=400)
    try:
        async with screen.pool(request).connection() as conn:
            await service.order_favourites(conn, user.id, note_ids)
    except FavouritesChangedError:
        return screen.json({"error": FAVOURITES_CHANGED}, 409)
    if screen.wants_json(request):
        return screen.json({"ordered": True})
    return RedirectResponse("/notes", status_code=303)


def _note_id(value: object) -> uuid.UUID:
    if not isinstance(value, str) or len(value) != screen.UUID_LENGTH:
        raise HTTPException(status_code=400)
    try:
        return uuid.UUID(value)
    except ValueError:
        raise HTTPException(status_code=400) from None


async def follow_link(request: Request) -> Response:
    """Where a [[link]] in the editor goes (?to=what is between the [[ ]]).

    Only an answer: a missing note is made by POST /notes/new, never by a GET.
    """
    user = current_user(request)
    if user is None:
        return screen.to_login()
    written = request.query_params.get("to", "")
    if len(written) > links.MAX_WRITTEN_LENGTH:
        return screen.json({"error": NO_LINK}, 400)
    try:
        async with screen.pool(request).connection() as conn:
            found = await service.resolve_link(
                conn, user.id, request.path_params["note_id"], written
            )
    except NoteNotFoundError:
        raise HTTPException(status_code=404) from None
    except InvalidNoteError:
        return screen.json({"error": NO_LINK}, 400)
    match found.kind:
        case links.Kind.FOUND:
            # [[Plan#Kop]]: the editor opens at that heading.
            heading = written.partition("|")[0].partition("#")[2].partition("^")[0]
            anchor = f"#{markdown.anchor_of(heading)}" if heading.strip() else ""
            return screen.json({"url": f"/notes/{found.note_id}{anchor}"})
        case links.Kind.MISSING:
            folder = "" if found.folder_id is None else str(found.folder_id)
            title = links.title_of(written.partition("|")[0])
            return screen.json({"title": title, "folder_id": folder})
        case links.Kind.UNREACHABLE:
            return screen.json({"error": markdown.UNREACHABLE}, 400)
        case links.Kind.AMBIGUOUS:
            return screen.json({"error": markdown.AMBIGUOUS}, 400)


# --- helpers -------------------------------------------------------------------


async def _tree_change(
    request: Request,
    change: Callable[[service.Conn, uuid.UUID, FormData], Awaitable[Changed[Note]]],
) -> Response:
    """A change from the tree: the answer, in JSON, is the note as it is now."""
    user = current_user(request)
    if user is None:
        return screen.to_login()
    form = await web.checked_form(request, max_fields=3)
    try:
        async with screen.pool(request).connection() as conn:
            changed = await change(conn, user.id, form)
    except NoteNotFoundError:
        raise HTTPException(status_code=404) from None
    except NoteConflictError:
        return screen.json({"error": CHANGED}, 409)
    except (InvalidNoteError, NameTakenError, FolderNotFoundError) as refused:
        return screen.json({"error": _message(refused)}, 400)
    note = changed.item
    return screen.json(
        {
            "revision": note.revision,
            "title": note.title,
            "url": f"/notes/{note.id}",
            # Other notes, rewritten: the page reloads one that is open.
            "relinked": [str(id_) for id_ in changed.relinked],
        }
    )


async def _get(conn: service.Conn, user: CurrentUser, note_id: uuid.UUID) -> Note:
    try:
        return await service.get_note(conn, user.id, note_id)
    except NoteNotFoundError:
        raise HTTPException(status_code=404) from None


async def _backlinks(
    conn: service.Conn, user: CurrentUser, note: Note, tree: Tree
) -> list[NoteSummary]:
    return await service.backlinks(conn, user.id, note, links.Resolver(tree))


async def _note_form(request: Request) -> FormData:
    # csrf_token, title, body, folder_id and (when editing) revision.
    return await web.checked_form(request, max_fields=5, max_part_size=MAX_TEXT_PART)


def _length_error(title: str, body: str) -> str | None:
    # Checked here too, at the boundary: the message is for people.
    if len(title.strip()) > service.MAX_TITLE_LENGTH:
        return TITLE_TOO_LONG
    if len(body.replace("\r\n", "\n")) > service.MAX_BODY_LENGTH:
        return BODY_TOO_LONG
    return None


def _message(refused: Refusal) -> str:
    match refused:
        case NameTakenError():
            return TITLE_TAKEN
        case FolderNotFoundError():
            return FOLDER_GONE
        case LimitReachedError():
            return TOO_MANY
        case InvalidNoteError():
            return NOTE_INVALID


def _page_number(request: Request) -> int:
    value = request.query_params.get("page", "1")
    if not value.isascii() or not value.isdigit() or not 1 <= int(value) <= MAX_PAGE:
        raise HTTPException(status_code=400)
    return int(value)


def _search_query(request: Request) -> str:
    query = request.query_params.get("q", "").strip()
    if len(query) > service.MAX_QUERY_LENGTH or not query.isprintable():
        raise HTTPException(status_code=400)
    return query


def _tag_query(request: Request) -> str:
    """The tag of ?tag=, as stored; "" without one."""
    written = request.query_params.get("tag")
    if written is None:
        return ""
    tag = tags.normalize(written)
    if tag is None:
        raise HTTPException(status_code=400)
    return tag


def _form(
    request: Request,
    tree: Tree,
    *,
    title: str,
    body: str,
    folder_id: uuid.UUID | None,
    error: str | None = None,
    status: int = 200,
) -> Response:
    """A new note that could not be made, with what the user sent."""
    context = {
        "title": title,
        "body": body,
        "folder_id": folder_id,
        "choices": screen.choices(screen.chains(tree)),
        "error": error,
        "max_title": service.MAX_TITLE_LENGTH,
        "max_body": service.MAX_BODY_LENGTH,
    }
    return screen.render(
        request,
        "note_form.html",
        context,
        tree,
        open_folder=folder_id,
        status=status,
    )


def _note(
    request: Request,
    tree: Tree,
    note: Note,
    linked_from: list[NoteSummary],
    *,
    title: str,
    body: str,
    folder_id: uuid.UUID | None,
    revision: int,
    reading: bool = False,
    saved: bool = False,
    error: str | None = None,
    status: int = 200,
) -> Response:
    all_chains = screen.chains(tree)
    html = None
    if reading:
        resolver = links.Resolver(tree)
        html = markdown.render(
            note.body, lambda key: resolver.resolve(key, note.folder_id)
        )
    context = {
        "note": note,
        "title": title,
        "body": body,
        "folder_id": folder_id,
        "revision": revision,
        "reading": reading,
        "html": html,
        "headings": markdown.outline(note.body) if reading else [],
        # Each with the folders it is in, as the path above a note shows.
        "linked_from": [
            (source, all_chains.get(source.folder_id, ()) if source.folder_id else ())
            for source in linked_from
        ],
        "chain": all_chains.get(note.folder_id, ()) if note.folder_id else (),
        "choices": screen.choices(all_chains),
        "saved": saved,
        "error": error,
        "max_title": service.MAX_TITLE_LENGTH,
        "max_body": service.MAX_BODY_LENGTH,
    }
    return screen.render(
        request,
        "note_page.html",
        context,
        tree,
        open_folder=note.folder_id,
        current=note.id,
        status=status,
    )


def _copy_title(title: str) -> str:
    keep = service.MAX_TITLE_LENGTH - len(COPY_SUFFIX)
    return title.strip()[:keep] + COPY_SUFFIX


def _conflict(
    request: Request,
    conflict: NoteConflictError,
    *,
    title: str | None,
    body: str | None,
) -> Response:
    # The user's version is shown, never thrown away; it can be kept as a copy.
    copy_title = None if title is None else _copy_title(title)
    context = {
        "current": conflict.current,
        "title": title,
        "body": body,
        "copy_title": copy_title,
    }
    return web.page(screen.templates, request, "note_conflict.html", context, 409)


routes: list[BaseRoute] = [
    Route("/notes", list_page, methods=["GET"]),
    Route("/notes", create, methods=["POST"]),
    Route("/notes/new", new_untitled, methods=["POST"]),
    Route("/notes/{note_id:uuid}", note_page, methods=["GET"]),
    Route("/notes/{note_id:uuid}", update, methods=["POST"]),
    Route("/notes/{note_id:uuid}/delete", delete, methods=["POST"]),
    Route("/notes/{note_id:uuid}/rename", rename, methods=["POST"]),
    Route("/notes/{note_id:uuid}/move", move, methods=["POST"]),
    Route("/notes/{note_id:uuid}/link", follow_link, methods=["GET"]),
    Route("/notes/{note_id:uuid}/favourite", favourite, methods=["POST"]),
    Route("/notes/favourites/order", order_favourites, methods=["POST"]),
    Route("/notes/trash", trash_page, methods=["GET"]),
    Route("/notes/trash/empty", empty_trash, methods=["POST"]),
    Route("/notes/trash/{batch:uuid}/restore", restore, methods=["POST"]),
    # The editor and the CodeMirror it uses; StaticFiles refuses paths
    # outside the folder.
    Mount("/static/notes", app=StaticFiles(directory=STATIC_DIR)),
]
