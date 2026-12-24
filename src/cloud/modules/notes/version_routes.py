"""/notes/<id>/versions: a note's text as it was, to compare and put back
(ADR-0006, N6a).

HTTP only, like routes.py: the service checks the owner on every action.
Someone else's note or version does not exist here (404).

No script needed: a page with the list and the difference, and a plain
form to put a version back. The page is under the note, as reading is.
"""

import uuid

from starlette.exceptions import HTTPException
from starlette.requests import Request
from starlette.responses import RedirectResponse, Response
from starlette.routing import BaseRoute, Route

from cloud.core import web
from cloud.core.auth import CurrentUser, current_user
from cloud.modules.notes import screen, service, versions
from cloud.modules.notes.errors import (
    InvalidNoteError,
    NoteConflictError,
    NoteNotFoundError,
)
from cloud.modules.notes.models import Note, NoteVersion, VersionSummary

CHANGED = (
    "Deze notitie is intussen gewijzigd, bijvoorbeeld in een ander tabblad. "
    "Bekijk het verschil opnieuw voor je een versie terugzet."
)
TOO_LONG = "Deze versie is langer dan een notitie nu mag zijn."


async def versions_page(request: Request) -> Response:
    """The versions, newest first; one of them (?version=, else the newest)
    compared with the text as it is now."""
    user = current_user(request)
    if user is None:
        return screen.to_login()
    note_id: uuid.UUID = request.path_params["note_id"]
    chosen = _version_id(request.query_params.get("version"))
    return await _page(request, user, note_id, chosen)


async def restore(request: Request) -> Response:
    user = current_user(request)
    if user is None:
        return screen.to_login()
    note_id: uuid.UUID = request.path_params["note_id"]
    version_id: uuid.UUID = request.path_params["version_id"]
    form = await web.checked_form(request, max_fields=2)
    revision = screen.revision(form)
    try:
        async with screen.pool(request).connection() as conn:
            await service.restore_version(
                conn, user.id, note_id, version_id, base_revision=revision
            )
    except NoteNotFoundError:
        raise HTTPException(status_code=404) from None
    except NoteConflictError:
        return await _page(request, user, note_id, version_id, CHANGED, 409)
    except InvalidNoteError:
        return await _page(request, user, note_id, version_id, TOO_LONG, 400)
    return RedirectResponse(f"/notes/{note_id}", status_code=303)


async def _page(
    request: Request,
    user: CurrentUser,
    note_id: uuid.UUID,
    chosen: uuid.UUID | None,
    error: str | None = None,
    status: int = 200,
) -> Response:
    try:
        async with screen.pool(request).connection() as conn:
            note = await service.get_note(conn, user.id, note_id)
            found = await service.versions(conn, user.id, note_id)
            version = await _chosen(conn, user, note, found, chosen)
            tree = await service.tree(conn, user.id)
    except NoteNotFoundError:
        raise HTTPException(status_code=404) from None
    context = {
        "note": note,
        "versions": found,
        "version": version,
        # From the text now to this version: what putting it back changes.
        "lines": None if version is None else versions.diff(note.body, version.body),
        "error": error,
    }
    return screen.render(
        request,
        "note_versions.html",
        context,
        tree,
        open_folder=note.folder_id,
        current=note.id,
        status=status,
    )


async def _chosen(
    conn: service.Conn,
    user: CurrentUser,
    note: Note,
    found: list[VersionSummary],
    chosen: uuid.UUID | None,
) -> NoteVersion | None:
    if chosen is None:
        chosen = found[0].id if found else None
    if chosen is None:
        return None
    return await service.get_version(conn, user.id, note.id, chosen)


def _version_id(value: str | None) -> uuid.UUID | None:
    if value is None:
        return None
    try:
        return uuid.UUID(value)
    except ValueError:
        # Not a version of anything: the same answer as a missing one.
        raise HTTPException(status_code=404) from None


routes: list[BaseRoute] = [
    Route("/notes/{note_id:uuid}/versions", versions_page, methods=["GET"]),
    Route(
        "/notes/{note_id:uuid}/versions/{version_id:uuid}/restore",
        restore,
        methods=["POST"],
    ),
]
