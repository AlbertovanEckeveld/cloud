"""/notes/folders: one's own folders of notes (ADR-0006).

HTTP only, like routes.py: the service checks the owner on every action.
Someone else's folder does not exist here (404), the same as a missing one.

The changes come from the tree (static/notes/tree.js): in place, from a
context menu or by dragging, so they answer in JSON instead of a page.
"""

import uuid
from collections.abc import Awaitable, Callable

from starlette.datastructures import FormData
from starlette.exceptions import HTTPException
from starlette.requests import Request
from starlette.responses import Response
from starlette.routing import Route

from cloud.core import web
from cloud.core.auth import current_user
from cloud.modules.notes import screen, service
from cloud.modules.notes.errors import (
    FolderConflictError,
    FolderNotFoundError,
    InvalidMoveError,
    InvalidNoteError,
    LimitReachedError,
    NameTakenError,
)
from cloud.modules.notes.models import Changed, Folder

NAME_INVALID = (
    "Een mapnaam is verplicht: één regel, hooguit "
    f"{service.MAX_FOLDER_NAME_LENGTH} tekens, zonder [ ] # ^ | \\ /."
)
NAME_TAKEN = "Er staat al een map met deze naam op die plek."
INVALID_MOVE = (
    "Een map kan niet in zichzelf of in een map daaronder, "
    f"en mappen gaan hooguit {service.MAX_FOLDER_DEPTH} diep."
)
PARENT_GONE = "Die map bestaat niet (meer)."
TOO_MANY = f"Je hebt het maximum van {service.MAX_FOLDERS} mappen bereikt."
CHANGED = "Deze map is intussen gewijzigd, bijvoorbeeld in een ander tabblad."

type Refusal = (
    InvalidNoteError
    | NameTakenError
    | InvalidMoveError
    | LimitReachedError
    | FolderNotFoundError
)
type Change = Callable[
    [service.Conn, uuid.UUID, uuid.UUID, FormData], Awaitable[Changed[Folder] | None]
]


async def folder_page(request: Request) -> Response:
    """What is in a folder; changing it happens in the tree."""
    user = current_user(request)
    if user is None:
        return screen.to_login()
    folder_id: uuid.UUID = request.path_params["folder_id"]
    async with screen.pool(request).connection() as conn:
        tree = await service.tree(conn, user.id)
    chain = screen.chains(tree).get(folder_id)
    if chain is None:
        raise HTTPException(status_code=404)
    context = {"node": chain[-1], "chain": chain}
    return screen.render(
        request,
        "folder_page.html",
        context,
        tree,
        open_folder=folder_id,
        current=folder_id,
    )


async def create(request: Request) -> Response:
    user = current_user(request)
    if user is None:
        return screen.to_login()
    form = await web.checked_form(request, max_fields=3)
    name = screen.text(form, "name")
    parent_id = screen.folder_id(screen.text(form, "parent_id"))
    try:
        async with screen.pool(request).connection() as conn:
            folder = await service.create_folder(
                conn, user.id, name=name, parent_id=parent_id
            )
    except (
        InvalidNoteError,
        NameTakenError,
        InvalidMoveError,
        LimitReachedError,
        FolderNotFoundError,
    ) as refused:
        return screen.json({"error": _message(refused)}, 400)
    return screen.json(_answer(folder), 201)


async def rename(request: Request) -> Response:
    async def change(
        conn: service.Conn, owner: uuid.UUID, folder_id: uuid.UUID, form: FormData
    ) -> Changed[Folder]:
        return await service.rename_folder(
            conn,
            owner,
            folder_id,
            base_revision=screen.revision(form),
            name=screen.text(form, "name"),
        )

    return await _change(request, change, max_fields=3)


async def move(request: Request) -> Response:
    async def change(
        conn: service.Conn, owner: uuid.UUID, folder_id: uuid.UUID, form: FormData
    ) -> Changed[Folder]:
        return await service.move_folder(
            conn,
            owner,
            folder_id,
            base_revision=screen.revision(form),
            parent_id=screen.folder_id(screen.text(form, "parent_id")),
        )

    return await _change(request, change, max_fields=3)


async def delete(request: Request) -> Response:
    """Into the trash with everything in it; the answer names the batch, for
    "Ongedaan maken"."""
    user = current_user(request)
    if user is None:
        return screen.to_login()
    folder_id: uuid.UUID = request.path_params["folder_id"]
    form = await web.checked_form(request, max_fields=2)
    revision = screen.revision(form)
    try:
        async with screen.pool(request).connection() as conn:
            batch = await service.delete_folder(
                conn, user.id, folder_id, base_revision=revision
            )
    except FolderNotFoundError:
        raise HTTPException(status_code=404) from None
    except FolderConflictError:
        return screen.json({"error": CHANGED}, 409)
    return screen.json({"trash": str(batch)})


# --- helpers -------------------------------------------------------------------


async def _change(request: Request, change: Change, *, max_fields: int) -> Response:
    """One change to a folder; the answer says what it is now, or why not."""
    user = current_user(request)
    if user is None:
        return screen.to_login()
    folder_id: uuid.UUID = request.path_params["folder_id"]
    form = await web.checked_form(request, max_fields=max_fields)
    try:
        async with screen.pool(request).connection() as conn:
            changed = await change(conn, user.id, folder_id, form)
    except FolderNotFoundError as missing:
        # Its own folder: not there. Otherwise the folder it was to go into.
        async with screen.pool(request).connection() as conn:
            try:
                await service.get_folder(conn, user.id, folder_id)
            except FolderNotFoundError:
                raise HTTPException(status_code=404) from None
        return screen.json({"error": _message(missing)}, 400)
    except FolderConflictError:
        return screen.json({"error": CHANGED}, 409)
    except (
        InvalidNoteError,
        NameTakenError,
        InvalidMoveError,
    ) as refused:
        return screen.json({"error": _message(refused)}, 400)
    if changed is None:
        return screen.json({})
    # Other notes, rewritten: the page reloads one that is open.
    relinked = [str(id_) for id_ in changed.relinked]
    return screen.json({**_answer(changed.item), "relinked": relinked})


def _answer(folder: Folder) -> dict[str, object]:
    return {
        "id": str(folder.id),
        "name": folder.name,
        "revision": folder.revision,
        "url": f"/notes/folders/{folder.id}",
    }


def _message(refused: Refusal) -> str:
    match refused:
        case NameTakenError():
            return NAME_TAKEN
        case InvalidMoveError():
            return INVALID_MOVE
        case LimitReachedError():
            return TOO_MANY
        case FolderNotFoundError():
            return PARENT_GONE
        case InvalidNoteError():
            return NAME_INVALID


routes = [
    Route("/notes/folders", create, methods=["POST"]),
    Route("/notes/folders/{folder_id:uuid}", folder_page, methods=["GET"]),
    Route("/notes/folders/{folder_id:uuid}/rename", rename, methods=["POST"]),
    Route("/notes/folders/{folder_id:uuid}/move", move, methods=["POST"]),
    Route("/notes/folders/{folder_id:uuid}/delete", delete, methods=["POST"]),
]
