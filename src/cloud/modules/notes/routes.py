"""/notes: one's own notes (ADR-0006).

HTTP only: parse and check the input, call the service, render the answer.
The service checks the owner on every action.
"""

import uuid
from pathlib import Path

from starlette.datastructures import FormData
from starlette.exceptions import HTTPException
from starlette.requests import Request
from starlette.responses import RedirectResponse, Response
from starlette.routing import Route

from cloud.core import ui, web
from cloud.core.auth import CurrentUser, current_user
from cloud.core.db import Pool
from cloud.modules.notes import service
from cloud.modules.notes.models import Note
from cloud.modules.notes.service import (
    InvalidNoteError,
    NoteConflictError,
    NoteNotFoundError,
)

templates = ui.templates_for(Path(__file__).parent / "templates")

NAVIGATION = (ui.NavGroup(None, (ui.NavItem("/notes", "Notities", "notebook-pen"),)),)

PAGE_SIZE = service.DEFAULT_PAGE_SIZE
MAX_PAGE = 1000
# A part holds its text as UTF-8: at most four bytes a character.
MAX_TEXT_PART = service.MAX_BODY_LENGTH * 4
MAX_REVISION_DIGITS = 18  # below 2**63: a bigint in PostgreSQL
COPY_SUFFIX = " (conflictkopie)"

TITLE_TOO_LONG = f"Een titel is hooguit {service.MAX_TITLE_LENGTH} tekens."
BODY_TOO_LONG = f"De tekst is langer dan {service.MAX_BODY_LENGTH} tekens."
NOT_PLAIN_TEXT = (
    "Een titel is één regel, en titel en tekst mogen geen stuurtekens bevatten."
)


async def list_page(request: Request) -> Response:
    user = current_user(request)
    if user is None:
        return _to_login()
    number = _page_number(request)
    query = _search_query(request)
    # One extra: tells whether there is a next page.
    limit, offset = PAGE_SIZE + 1, (number - 1) * PAGE_SIZE
    async with _pool(request).connection() as conn:
        if query:
            notes = await service.search_notes(
                conn, user.id, query, limit=limit, offset=offset
            )
        else:
            notes = await service.list_notes(conn, user.id, limit=limit, offset=offset)
    context = {
        "notes": notes[:PAGE_SIZE],
        "page_number": number,
        "has_next": len(notes) > PAGE_SIZE,
        "query": query,
        "max_query": service.MAX_QUERY_LENGTH,
    }
    return web.page(templates, request, "notes_list.html", context)


async def new_page(request: Request) -> Response:
    if current_user(request) is None:
        return _to_login()
    return _form(request, None, title="", body="")


async def create(request: Request) -> Response:
    user = current_user(request)
    if user is None:
        return _to_login()
    form = await _note_form(request)
    title, body = _text(form, "title"), _text(form, "body")
    if error := _length_error(title, body):
        return _form(request, None, title=title, body=body, error=error, status=400)
    try:
        async with _pool(request).connection() as conn:
            note = await service.create_note(conn, user.id, title=title, body=body)
    except InvalidNoteError:
        return _form(
            request, None, title=title, body=body, error=NOT_PLAIN_TEXT, status=400
        )
    return RedirectResponse(f"/notes/{note.id}", status_code=303)


async def edit_page(request: Request) -> Response:
    user = current_user(request)
    if user is None:
        return _to_login()
    note_id: uuid.UUID = request.path_params["note_id"]
    async with _pool(request).connection() as conn:
        note = await _get(conn, user, note_id)
    return _form(
        request,
        note.id,
        title=note.title,
        body=note.body,
        revision=note.revision,
        saved=request.query_params.get("saved") == "1",
    )


async def update(request: Request) -> Response:
    user = current_user(request)
    if user is None:
        return _to_login()
    note_id: uuid.UUID = request.path_params["note_id"]
    form = await _note_form(request)
    title, body = _text(form, "title"), _text(form, "body")
    revision = _revision(form)
    if error := _length_error(title, body):
        return _form(
            request,
            note_id,
            title=title,
            body=body,
            revision=revision,
            error=error,
            status=400,
        )
    try:
        async with _pool(request).connection() as conn:
            await service.update_note(
                conn, user.id, note_id, base_revision=revision, title=title, body=body
            )
    except InvalidNoteError:
        return _form(
            request,
            note_id,
            title=title,
            body=body,
            revision=revision,
            error=NOT_PLAIN_TEXT,
            status=400,
        )
    except NoteNotFoundError:
        raise HTTPException(status_code=404) from None
    except NoteConflictError as conflict:
        return _conflict(request, conflict, title=title, body=body)
    return RedirectResponse(f"/notes/{note_id}?saved=1", status_code=303)


async def delete(request: Request) -> Response:
    user = current_user(request)
    if user is None:
        return _to_login()
    note_id: uuid.UUID = request.path_params["note_id"]
    form = await web.checked_form(request, max_fields=3)
    revision = _revision(form)
    try:
        async with _pool(request).connection() as conn:
            await service.delete_note(conn, user.id, note_id, base_revision=revision)
    except NoteNotFoundError:
        raise HTTPException(status_code=404) from None
    except NoteConflictError as conflict:
        return _conflict(request, conflict, title=None, body=None)
    return RedirectResponse("/notes", status_code=303)


# --- helpers -------------------------------------------------------------------


def _to_login() -> Response:
    return RedirectResponse("/login", status_code=303)


def _pool(request: Request) -> Pool:
    pool: Pool = request.state.db_pool
    return pool


async def _get(conn: service.Conn, user: CurrentUser, note_id: uuid.UUID) -> Note:
    try:
        return await service.get_note(conn, user.id, note_id)
    except NoteNotFoundError:
        raise HTTPException(status_code=404) from None


async def _note_form(request: Request) -> FormData:
    # csrf_token, title, body and (when editing) revision.
    return await web.checked_form(request, max_fields=4, max_part_size=MAX_TEXT_PART)


def _text(form: FormData, name: str) -> str:
    value = form.get(name, "")
    if not isinstance(value, str):
        raise HTTPException(status_code=400)
    return value


def _length_error(title: str, body: str) -> str | None:
    # Checked here too, at the boundary: the message is for people.
    if len(title.strip()) > service.MAX_TITLE_LENGTH:
        return TITLE_TOO_LONG
    if len(body.replace("\r\n", "\n")) > service.MAX_BODY_LENGTH:
        return BODY_TOO_LONG
    return None


def _revision(form: FormData) -> int:
    value = _text(form, "revision")
    if not value.isascii() or not value.isdigit() or len(value) > MAX_REVISION_DIGITS:
        raise HTTPException(status_code=400)
    return int(value)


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
    note_id: uuid.UUID | None,
    *,
    title: str,
    body: str,
    revision: int | None = None,
    error: str | None = None,
    saved: bool = False,
    status: int = 200,
) -> Response:
    context = {
        "note_id": note_id,
        "title": title,
        "body": body,
        "revision": revision,
        "error": error,
        "saved": saved,
        "max_title": service.MAX_TITLE_LENGTH,
        "max_body": service.MAX_BODY_LENGTH,
    }
    return web.page(templates, request, "note_form.html", context, status)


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
    return web.page(templates, request, "note_conflict.html", context, 409)


routes = [
    Route("/notes", list_page, methods=["GET"]),
    Route("/notes", create, methods=["POST"]),
    Route("/notes/new", new_page, methods=["GET"]),
    Route("/notes/{note_id:uuid}", edit_page, methods=["GET"]),
    Route("/notes/{note_id:uuid}", update, methods=["POST"]),
    Route("/notes/{note_id:uuid}/delete", delete, methods=["POST"]),
]
