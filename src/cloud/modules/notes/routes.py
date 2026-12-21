"""/notes: one's own notes (ADR-0006).

HTTP only: parse and check the input, call the service, render the answer.
The service checks the owner on every action.
"""

import uuid

from starlette.datastructures import FormData
from starlette.exceptions import HTTPException
from starlette.requests import Request
from starlette.responses import RedirectResponse, Response
from starlette.routing import Route

from cloud.core import ui, web
from cloud.core.auth import CurrentUser, current_user
from cloud.modules.notes import markdown, screen, service
from cloud.modules.notes.errors import (
    FolderNotFoundError,
    InvalidNoteError,
    LimitReachedError,
    NameTakenError,
    NoteConflictError,
    NoteNotFoundError,
)
from cloud.modules.notes.models import Note, Tree

NAVIGATION = (ui.NavGroup(None, (ui.NavItem("/notes", "Notities", "notebook-pen"),)),)

PAGE_SIZE = service.DEFAULT_PAGE_SIZE
MAX_PAGE = 1000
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

type Refusal = (
    InvalidNoteError | NameTakenError | FolderNotFoundError | LimitReachedError
)


async def list_page(request: Request) -> Response:
    user = current_user(request)
    if user is None:
        return screen.to_login()
    number = _page_number(request)
    query = _search_query(request)
    # One extra: tells whether there is a next page.
    limit, offset = PAGE_SIZE + 1, (number - 1) * PAGE_SIZE
    async with screen.pool(request).connection() as conn:
        if query:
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
    return screen.render(request, "notes_list.html", context, tree, query=query)


async def view_page(request: Request) -> Response:
    user = current_user(request)
    if user is None:
        return screen.to_login()
    note_id: uuid.UUID = request.path_params["note_id"]
    async with screen.pool(request).connection() as conn:
        note = await _get(conn, user, note_id)
        tree = await service.tree(conn, user.id)
    folder = note.folder_id
    context = {
        "note": note,
        "html": markdown.render(note.body),
        "chain": screen.chains(tree).get(folder, ()) if folder else (),
        "saved": request.query_params.get("saved") == "1",
    }
    return screen.render(
        request, "note_view.html", context, tree, open_folder=folder, current=note.id
    )


async def new_page(request: Request) -> Response:
    user = current_user(request)
    if user is None:
        return screen.to_login()
    folder_id = screen.folder_id(request.query_params.get("folder", ""))
    async with screen.pool(request).connection() as conn:
        tree = await service.tree(conn, user.id)
    return _form(request, tree, None, title="", body="", folder_id=folder_id)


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
            return RedirectResponse(f"/notes/{note.id}", status_code=303)
        except (
            InvalidNoteError,
            NameTakenError,
            FolderNotFoundError,
            LimitReachedError,
        ) as refused:
            error = _message(refused)
    tree = await screen.tree_of(request, user)
    return _form(
        request,
        tree,
        None,
        title=title,
        body=body,
        folder_id=folder_id,
        error=error,
        status=400,
    )


async def edit_page(request: Request) -> Response:
    user = current_user(request)
    if user is None:
        return screen.to_login()
    note_id: uuid.UUID = request.path_params["note_id"]
    async with screen.pool(request).connection() as conn:
        note = await _get(conn, user, note_id)
        tree = await service.tree(conn, user.id)
    return _form(
        request,
        tree,
        note.id,
        title=note.title,
        body=note.body,
        folder_id=note.folder_id,
        revision=note.revision,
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
                note = await service.update_note(
                    conn,
                    user.id,
                    note_id,
                    base_revision=revision,
                    title=title,
                    body=body,
                )
                if moves and note.folder_id != folder_id:
                    await service.move_note(
                        conn,
                        user.id,
                        note_id,
                        base_revision=note.revision,
                        folder_id=folder_id,
                    )
            return RedirectResponse(f"/notes/{note_id}?saved=1", status_code=303)
        except NoteNotFoundError:
            raise HTTPException(status_code=404) from None
        except NoteConflictError as conflict:
            return _conflict(request, conflict, title=title, body=body)
        except (InvalidNoteError, NameTakenError, FolderNotFoundError) as refused:
            error = _message(refused)
    tree = await screen.tree_of(request, user)
    return _form(
        request,
        tree,
        note_id,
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
            await service.delete_note(conn, user.id, note_id, base_revision=revision)
    except NoteNotFoundError:
        raise HTTPException(status_code=404) from None
    except NoteConflictError as conflict:
        return _conflict(request, conflict, title=None, body=None)
    return RedirectResponse("/notes", status_code=303)


# --- helpers -------------------------------------------------------------------


async def _get(conn: service.Conn, user: CurrentUser, note_id: uuid.UUID) -> Note:
    try:
        return await service.get_note(conn, user.id, note_id)
    except NoteNotFoundError:
        raise HTTPException(status_code=404) from None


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


def _form(
    request: Request,
    tree: Tree,
    note_id: uuid.UUID | None,
    *,
    title: str,
    body: str,
    folder_id: uuid.UUID | None,
    revision: int | None = None,
    error: str | None = None,
    status: int = 200,
) -> Response:
    context = {
        "note_id": note_id,
        "title": title,
        "body": body,
        "folder_id": folder_id,
        "choices": screen.choices(screen.chains(tree)),
        "revision": revision,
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
        current=note_id,
        status=status,
    )


def _conflict(
    request: Request,
    conflict: NoteConflictError,
    *,
    title: str | None,
    body: str | None,
) -> Response:
    # The user's version is shown, never thrown away; it can be kept as a copy.
    keep = service.MAX_TITLE_LENGTH - len(COPY_SUFFIX)
    copy_title = None if title is None else (title.strip()[:keep] + COPY_SUFFIX)
    context = {
        "current": conflict.current,
        "title": title,
        "body": body,
        "copy_title": copy_title,
    }
    return web.page(screen.templates, request, "note_conflict.html", context, 409)


routes = [
    Route("/notes", list_page, methods=["GET"]),
    Route("/notes", create, methods=["POST"]),
    Route("/notes/new", new_page, methods=["GET"]),
    Route("/notes/{note_id:uuid}", view_page, methods=["GET"]),
    Route("/notes/{note_id:uuid}", update, methods=["POST"]),
    Route("/notes/{note_id:uuid}/edit", edit_page, methods=["GET"]),
    Route("/notes/{note_id:uuid}/delete", delete, methods=["POST"]),
]
