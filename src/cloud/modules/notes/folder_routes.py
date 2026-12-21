"""/notes/folders: one's own folders of notes (ADR-0006).

HTTP only, like routes.py: the service checks the owner on every action.
Someone else's folder does not exist here (404), the same as a missing one.
"""

import uuid
from collections.abc import Awaitable, Callable

from starlette.datastructures import FormData
from starlette.exceptions import HTTPException
from starlette.requests import Request
from starlette.responses import RedirectResponse, Response
from starlette.routing import Route

from cloud.core import web
from cloud.core.auth import current_user
from cloud.modules.notes import screen, service
from cloud.modules.notes.errors import (
    FolderConflictError,
    FolderNotEmptyError,
    FolderNotFoundError,
    InvalidMoveError,
    InvalidNoteError,
    LimitReachedError,
    NameTakenError,
)
from cloud.modules.notes.models import Tree

NAME_INVALID = (
    "Een mapnaam is verplicht: één regel, hooguit "
    f"{service.MAX_FOLDER_NAME_LENGTH} tekens, zonder [ ] # ^ | \\ /."
)
NAME_TAKEN = "Er staat al een map met deze naam op die plek."
NOT_EMPTY = "Deze map is niet leeg. Verplaats of verwijder eerst wat erin staat."
INVALID_MOVE = (
    "Een map kan niet in zichzelf of in een map daaronder, "
    f"en mappen gaan hooguit {service.MAX_FOLDER_DEPTH} diep."
)
PARENT_GONE = "Die map bestaat niet (meer). Kies een andere."
TOO_MANY = f"Je hebt het maximum van {service.MAX_FOLDERS} mappen bereikt."

type Refusal = (
    InvalidNoteError
    | NameTakenError
    | InvalidMoveError
    | FolderNotEmptyError
    | LimitReachedError
    | FolderNotFoundError
)
type Change = Callable[[service.Conn, uuid.UUID, uuid.UUID, FormData], Awaitable[None]]


async def new_page(request: Request) -> Response:
    user = current_user(request)
    if user is None:
        return screen.to_login()
    parent_id = screen.folder_id(request.query_params.get("parent", ""))
    async with screen.pool(request).connection() as conn:
        tree = await service.tree(conn, user.id)
    return _new_form(request, tree, name="", parent_id=parent_id)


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
        tree = await screen.tree_of(request, user)
        return _new_form(
            request,
            tree,
            name=name,
            parent_id=parent_id,
            error=_message(refused),
            status=400,
        )
    return RedirectResponse(f"/notes/folders/{folder.id}", status_code=303)


async def folder_page(request: Request) -> Response:
    user = current_user(request)
    if user is None:
        return screen.to_login()
    folder_id: uuid.UUID = request.path_params["folder_id"]
    async with screen.pool(request).connection() as conn:
        tree = await service.tree(conn, user.id)
    return _folder(request, tree, folder_id)


async def rename(request: Request) -> Response:
    async def change(
        conn: service.Conn, owner: uuid.UUID, folder_id: uuid.UUID, form: FormData
    ) -> None:
        await service.rename_folder(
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
    ) -> None:
        await service.move_folder(
            conn,
            owner,
            folder_id,
            base_revision=screen.revision(form),
            parent_id=screen.folder_id(screen.text(form, "parent_id")),
        )

    return await _change(request, change, max_fields=3)


async def delete(request: Request) -> Response:
    async def change(
        conn: service.Conn, owner: uuid.UUID, folder_id: uuid.UUID, form: FormData
    ) -> None:
        await service.delete_folder(
            conn, owner, folder_id, base_revision=screen.revision(form)
        )

    return await _change(request, change, max_fields=2, done="/notes")


# --- helpers -------------------------------------------------------------------


async def _change(
    request: Request, change: Change, *, max_fields: int, done: str | None = None
) -> Response:
    """One change to a folder, then to `done` (or the folder's page).

    On a refusal the folder's page again, with the reason.
    """
    user = current_user(request)
    if user is None:
        return screen.to_login()
    folder_id: uuid.UUID = request.path_params["folder_id"]
    form = await web.checked_form(request, max_fields=max_fields)
    try:
        async with screen.pool(request).connection() as conn:
            await change(conn, user.id, folder_id, form)
    except FolderNotFoundError as missing:
        # Its own folder: not there. Otherwise the folder it was to go into.
        tree = await screen.tree_of(request, user)
        if folder_id not in screen.chains(tree):
            raise HTTPException(status_code=404) from None
        return _folder(request, tree, folder_id, error=_message(missing), status=400)
    except FolderConflictError:
        tree = await screen.tree_of(request, user)
        return _folder(request, tree, folder_id, conflict=True, status=409)
    except (
        InvalidNoteError,
        NameTakenError,
        InvalidMoveError,
        FolderNotEmptyError,
    ) as refused:
        tree = await screen.tree_of(request, user)
        return _folder(request, tree, folder_id, error=_message(refused), status=400)
    return RedirectResponse(done or f"/notes/folders/{folder_id}", status_code=303)


def _message(refused: Refusal) -> str:
    match refused:
        case NameTakenError():
            return NAME_TAKEN
        case InvalidMoveError():
            return INVALID_MOVE
        case FolderNotEmptyError():
            return NOT_EMPTY
        case LimitReachedError():
            return TOO_MANY
        case FolderNotFoundError():
            return PARENT_GONE
        case InvalidNoteError():
            return NAME_INVALID


def _folder(
    request: Request,
    tree: Tree,
    folder_id: uuid.UUID,
    *,
    error: str | None = None,
    conflict: bool = False,
    status: int = 200,
) -> Response:
    all_chains = screen.chains(tree)
    chain = all_chains.get(folder_id)
    if chain is None:
        raise HTTPException(status_code=404)
    context = {
        "node": chain[-1],
        "chain": chain,
        # Never into itself or below it: the service refuses that too.
        "choices": screen.choices(all_chains, without=folder_id),
        "error": error,
        "conflict": conflict,
        "max_name": service.MAX_FOLDER_NAME_LENGTH,
    }
    return screen.render(
        request,
        "folder_page.html",
        context,
        tree,
        open_folder=folder_id,
        current=folder_id,
        status=status,
    )


def _new_form(
    request: Request,
    tree: Tree,
    *,
    name: str,
    parent_id: uuid.UUID | None,
    error: str | None = None,
    status: int = 200,
) -> Response:
    context = {
        "name": name,
        "parent_id": parent_id,
        "choices": screen.choices(screen.chains(tree)),
        "error": error,
        "max_name": service.MAX_FOLDER_NAME_LENGTH,
    }
    return screen.render(
        request,
        "folder_new.html",
        context,
        tree,
        open_folder=parent_id,
        status=status,
    )


routes = [
    Route("/notes/folders", create, methods=["POST"]),
    Route("/notes/folders/new", new_page, methods=["GET"]),
    Route("/notes/folders/{folder_id:uuid}", folder_page, methods=["GET"]),
    Route("/notes/folders/{folder_id:uuid}/rename", rename, methods=["POST"]),
    Route("/notes/folders/{folder_id:uuid}/move", move, methods=["POST"]),
    Route("/notes/folders/{folder_id:uuid}/delete", delete, methods=["POST"]),
]
