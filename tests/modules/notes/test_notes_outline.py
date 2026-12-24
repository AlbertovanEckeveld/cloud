"""Headings: an anchor each, an outline, and [[links]] to them (N4a)."""

import re
import uuid
from datetime import UTC, datetime

import pytest

from cloud.modules.notes.links import Resolver
from cloud.modules.notes.markdown import Heading, outline, render
from cloud.modules.notes.models import NoteSummary
from cloud.modules.notes.service import build_tree
from web_support import Client, csrf_from


def note(title: str) -> NoteSummary:
    now = datetime(2026, 1, 1, tzinfo=UTC)
    return NoteSummary(
        id=uuid.uuid7(), folder_id=None, title=title, revision=1, updated_at=now
    )


# --- anchors ---------------------------------------------------------------------


def test_a_heading_gets_an_anchor_of_its_words() -> None:
    html = render("# Plan van aanpak\n\n## **Vet** en `code`!\n\n### Één")

    assert '<h1 id="kop-plan-van-aanpak">' in html
    assert '<h2 id="kop-vet-en-code">' in html
    assert '<h3 id="kop-één">' in html


def test_the_same_heading_twice_gets_two_anchors() -> None:
    html = render("# Notities\n\n# Notities\n\n#")

    assert html.count('id="kop-notities"') == 1
    assert 'id="kop-notities-2"' in html
    assert '<h1 id="kop">' in html  # an empty heading


def test_an_anchor_is_only_words_and_dashes() -> None:
    # Always with "kop-" in front: a heading can never take the id of an
    # element of the page itself, such as "editor" or "title".
    html = render('# "><script>alert(1)</script> editor')

    assert re.search(r'<h1 id="kop-[\w-]+">', html)
    assert "<script>" not in html


# --- the outline -----------------------------------------------------------------


def test_the_outline_is_the_headings_in_order() -> None:
    text = "# Een\n\ntekst\n\n## Twee *schuin*\n\n```\n# geen kop\n```\n\nDrie\n---"

    assert outline(text) == [
        Heading(level=1, text="Een", anchor="kop-een"),
        Heading(level=2, text="Twee schuin", anchor="kop-twee-schuin"),
        Heading(level=2, text="Drie", anchor="kop-drie"),
    ]


# --- links to a heading ----------------------------------------------------------


def test_a_link_to_a_heading_goes_to_its_anchor() -> None:
    plan = note("Plan")
    resolver = Resolver(build_tree([], [plan]))

    html = render("[[Plan#Plan van aanpak]]", lambda key: resolver.resolve(key, None))

    assert f'href="/notes/{plan.id}#kop-plan-van-aanpak"' in html


def test_a_link_to_a_heading_in_the_note_itself() -> None:
    html = render("[[#Plan van aanpak]] en [[#Kop|daar]]")

    assert '<a class="wikilink" href="#kop-plan-van-aanpak">Plan van aanpak</a>' in html
    assert '<a class="wikilink" href="#kop-kop">daar</a>' in html


# --- the page --------------------------------------------------------------------


async def new_note(client: Client, title: str, body: str) -> uuid.UUID:
    token = await csrf_from(await client.get("/notes"))
    fields = {"csrf_token": token, "title": title, "body": body, "folder_id": ""}
    response = await client.post_multipart("/notes", fields)
    assert response.status == 303, response.body
    return uuid.UUID(response.headers["location"].removeprefix("/notes/"))


@pytest.mark.asyncio
async def test_the_reading_view_shows_the_outline(
    client: Client, username: str
) -> None:
    await client.login(username)
    long = await new_note(client, "Lang", "# Een\n\n## Twee\n\ntekst")
    short = await new_note(client, "Kort", "# Alleen\n\ntekst")

    page = await client.get(f"/notes/{long}?view=read")

    assert b'<nav class="outline"' in page.body
    assert b'<a href="#kop-twee">Twee</a>' in page.body
    # One heading is no outline.
    single = await client.get(f"/notes/{short}?view=read")
    assert b'class="outline"' not in single.body


@pytest.mark.asyncio
async def test_the_editor_has_a_place_for_the_outline(
    client: Client, username: str
) -> None:
    await client.login(username)
    source = await new_note(client, "Bron", "# Een\n\n## Twee")

    page = await client.get(f"/notes/{source}")
    script = await client.get("/static/notes/editor-outline.js")

    assert b'<nav class="outline" id="outline"' in page.body
    assert script.status == 200


@pytest.mark.asyncio
async def test_following_a_link_to_a_heading_keeps_the_heading(
    client: Client, username: str
) -> None:
    await client.login(username)
    plan = await new_note(client, "Plan", "# Een\n\n## Twee")
    source = await new_note(client, "Bron", "")

    response = await client.get(f"/notes/{source}/link?to=Plan%23Twee")

    assert response.status == 200
    assert response.body == f'{{"url":"/notes/{plan}#kop-twee"}}'.encode()
