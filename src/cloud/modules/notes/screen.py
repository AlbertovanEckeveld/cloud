"""The notes screen, shared by the note and folder routes: HTTP only.

Every page shows the tree of one's own folders and notes on the left.
Helpers here parse form fields and render a page with that tree.
"""

import uuid
from collections.abc import Mapping
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from starlette.datastructures import FormData
from starlette.exceptions import HTTPException
from starlette.requests import Request
from starlette.responses import JSONResponse, RedirectResponse, Response

from cloud.core import ui, web
from cloud.core.auth import CurrentUser
from cloud.core.db import Pool
from cloud.core.storage import Storage
from cloud.modules.notes import service
from cloud.modules.notes.models import FolderNode, Tree

templates = ui.templates_for(Path(__file__).parent / "templates")

MAX_REVISION_DIGITS = 18  # below 2**63: a bigint in PostgreSQL
UUID_LENGTH = 36

# Each folder, by id, with the folders above it: the top first, itself last.
type Chains = dict[uuid.UUID, tuple[FolderNode, ...]]


def to_login() -> Response:
    return RedirectResponse("/login", status_code=303)


def pool(request: Request) -> Pool:
    db_pool: Pool = request.state.db_pool
    return db_pool


def storage(request: Request) -> Storage:
    store: Storage = request.state.storage
    return store


def now(request: Request) -> datetime:
    """Now, in the installation's time zone: never the client's clock."""
    zone: ZoneInfo = request.state.timezone
    return datetime.now(zone)


def size_text(size: int) -> str:
    """For people: "512 B", "3,4 kB", "12,0 MB" (Dutch decimal comma)."""
    if size < 1000:
        return f"{size} B"
    if size < 1_000_000:
        return f"{size / 1000:.1f} kB".replace(".", ",")
    return f"{size / 1_000_000:.1f} MB".replace(".", ",")


async def tree_of(request: Request, user: CurrentUser) -> Tree:
    """For a page after a failed change: that transaction is rolled back."""
    async with pool(request).connection() as conn:
        return await service.tree(conn, user.id)


def wants_json(request: Request) -> bool:
    # The page's own scripts; a form without a script gets pages as before.
    return "application/json" in request.headers.get("accept", "")


def json(content: dict[str, object], status: int = 200) -> Response:
    return JSONResponse(content, status, headers={"Cache-Control": "no-store"})


def text(form: FormData, name: str) -> str:
    value = form.get(name, "")
    if not isinstance(value, str):
        raise HTTPException(status_code=400)
    return value


def revision(form: FormData) -> int:
    value = text(form, "revision")
    if not value.isascii() or not value.isdigit() or len(value) > MAX_REVISION_DIGITS:
        raise HTTPException(status_code=400)
    return int(value)


def folder_id(value: str) -> uuid.UUID | None:
    """A folder field or parameter: empty is the top; anything else a uuid."""
    if not value:
        return None
    if len(value) != UUID_LENGTH:
        raise HTTPException(status_code=400)
    try:
        return uuid.UUID(value)
    except ValueError:
        raise HTTPException(status_code=400) from None


def chains(tree: Tree) -> Chains:
    found: Chains = {}

    def walk(nodes: tuple[FolderNode, ...], above: tuple[FolderNode, ...]) -> None:
        for node in nodes:  # in tree order, so the dict is too
            found[node.folder.id] = (*above, node)
            walk(node.folders, (*above, node))

    walk(tree.folders, ())
    return found


def choices(
    all_chains: Chains, *, without: uuid.UUID | None = None
) -> list[tuple[uuid.UUID, str]]:
    """Folders to pick, labelled with their path; never `without` or below it.

    `/` cannot be in a name, so the label is never ambiguous.
    """
    return [
        (id_, " / ".join(node.folder.name for node in chain))
        for id_, chain in all_chains.items()
        if without is None or all(node.folder.id != without for node in chain)
    ]


def render(
    request: Request,
    template: str,
    context: Mapping[str, object],
    tree: Tree,
    *,
    open_folder: uuid.UUID | None = None,
    current: uuid.UUID | None = None,
    query: str = "",
    tag: str = "",
    status: int = 200,
) -> Response:
    """A page of the notes screen, with the tree opened up to `open_folder`."""
    all_chains = chains(tree)
    template_node = service.templates_folder(tree)
    chain = () if open_folder is None else all_chains.get(open_folder, ())
    opened = {node.folder.id for node in chain}
    screen = {
        "tree": tree,
        "chains": all_chains,
        "opened": opened,
        "current": current,
        # Where something new goes: next to what is open, as in a file manager.
        "here": open_folder,
        "query": query,
        "tag": tag,  # the tag whose notes the page lists
        "max_query": service.MAX_QUERY_LENGTH,
        # Its notes are marked in the tree: the menus offer them (N6b).
        "templates_folder": None if template_node is None else template_node.folder.id,
    }
    return web.page(templates, request, template, {**screen, **context}, status)
