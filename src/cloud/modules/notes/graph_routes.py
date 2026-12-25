"""/notes/graph: one's notes and the [[links]] between them (ADR-0006, N6d).

HTTP only: the service decides what is in the graph, for this user only.
The page holds the graph as JSON (not run: type="application/json"), which
static/notes/graph.js draws; below it the same as a plain list, for a
screen reader and without a script.
"""

import uuid

from starlette.exceptions import HTTPException
from starlette.requests import Request
from starlette.responses import Response
from starlette.routing import BaseRoute, Route

from cloud.core.auth import current_user
from cloud.modules.notes import screen, service
from cloud.modules.notes.errors import NoteNotFoundError
from cloud.modules.notes.models import Graph, NoteSummary


async def graph_page(request: Request) -> Response:
    """The whole graph, or around one note (?note=)."""
    user = current_user(request)
    if user is None:
        return screen.to_login()
    around = _note_id(request.query_params.get("note"))
    try:
        async with screen.pool(request).connection() as conn:
            graph = await service.graph(conn, user.id, around=around)
            tree = await service.tree(conn, user.id)
    except NoteNotFoundError:
        raise HTTPException(status_code=404) from None
    centre = next((n for n in graph.notes if n.id == around), None)
    context = {
        "graph": graph,
        "centre": centre,
        "data": _data(graph, around),
        "outgoing": _outgoing(graph),
        "max_notes": service.MAX_GRAPH_NOTES,
        "in_graph": around is None,
    }
    return screen.render(
        request,
        "notes_graph.html",
        context,
        tree,
        open_folder=None if centre is None else centre.folder_id,
        current=around,
    )


def _data(graph: Graph, around: uuid.UUID | None) -> dict[str, object]:
    """For graph.js: links by place in the list of notes, so it stays small."""
    place = {note.id: index for index, note in enumerate(graph.notes)}
    return {
        "nodes": [{"id": str(n.id), "title": n.title} for n in graph.notes],
        "links": [[place[a], place[b]] for a, b in graph.links],
        "current": None if around is None else place.get(around),
    }


def _outgoing(graph: Graph) -> dict[uuid.UUID, list[NoteSummary]]:
    names = {note.id: note for note in graph.notes}
    found: dict[uuid.UUID, list[NoteSummary]] = {}
    for a, b in graph.links:
        found.setdefault(a, []).append(names[b])
    return found


def _note_id(value: str | None) -> uuid.UUID | None:
    if value is None:
        return None
    try:
        return uuid.UUID(value)
    except ValueError:
        # Not a note of anyone: the same answer as a missing one.
        raise HTTPException(status_code=404) from None


routes: list[BaseRoute] = [
    Route("/notes/graph", graph_page, methods=["GET"]),
]
