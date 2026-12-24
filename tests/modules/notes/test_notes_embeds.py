"""![[name]]: an attachment of the note in its text (N5b)."""

import json
import uuid

import pytest

from cloud.modules.notes import links, markdown
from cloud.modules.notes.markdown import Embedded
from web_support import ORIGIN, Client, csrf_from

IMAGE = Embedded(url="/notes/n/attachments/a", image=True)
FILE = Embedded(url="/notes/n/attachments/b", image=False)


def embed(name: str) -> Embedded | None:
    return {"schets.png": IMAGE, "plan.pdf": FILE}.get(name.lower())


def html(text: str) -> str:
    return str(markdown.render(text, embed=embed))


# --- the reading view ---------------------------------------------------------------


def test_an_image_is_shown() -> None:
    assert html("![[schets.png]]") == (
        '<p><img class="embed" src="/notes/n/attachments/a" alt="schets.png"></p>\n'
    )


def test_the_name_is_found_whatever_the_case() -> None:
    assert 'src="/notes/n/attachments/a"' in html("![[Schets.PNG]]")


def test_after_the_bar_is_the_alt_text() -> None:
    assert 'alt="Eerste schets"' in html("![[schets.png|Eerste schets]]")


def test_another_file_is_a_link_to_it() -> None:
    assert html("Zie ![[plan.pdf]].") == (
        '<p>Zie <a class="embed-file" href="/notes/n/attachments/b">plan.pdf</a>.</p>\n'
    )


def test_a_missing_one_says_so() -> None:
    assert html("![[weg.png]]") == (
        f'<p><span class="embed-missing" title="{markdown.NO_ATTACHMENT}">'
        "weg.png</span></p>\n"
    )


def test_a_name_is_always_text() -> None:
    out = html('![["><script>alert(1)</script>|"><b>x</b>]]')

    assert "<script>" not in out and "<b>" not in out
    assert "&lt;script&gt;" in out


def test_without_attachments_only_the_name() -> None:
    assert str(markdown.render("![[schets.png]]")) == "<p>schets.png</p>\n"


@pytest.mark.parametrize(
    "text", ["`![[schets.png]]`", "    ![[schets.png]]", "```\n![[schets.png]]\n```"]
)
def test_not_in_code(text: str) -> None:
    assert "<img" not in html(text)


def test_an_embed_is_no_link_to_a_note() -> None:
    assert markdown.link_targets("![[Plan]] en [[Idee]]") == ["idee"]


def test_a_renamed_note_leaves_an_embed_alone() -> None:
    renamed = links.rewrite(
        "![[Plan]] [[Plan]]", set(), lambda key: "Nieuw" if key == "plan" else None
    )

    assert renamed == "![[Plan]] [[Nieuw]]"


# --- in the page ------------------------------------------------------------------


JSON = [(b"accept", b"application/json"), (b"origin", ORIGIN)]
PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 100


async def new_note(client: Client, title: str, body: str) -> uuid.UUID:
    token = await csrf_from(await client.get("/notes"))
    fields = {"csrf_token": token, "title": title, "body": body, "folder_id": ""}
    response = await client.post_multipart("/notes", fields)
    assert response.status == 303, response.body
    return uuid.UUID(response.headers["location"].removeprefix("/notes/"))


@pytest.mark.asyncio
async def test_the_reading_view_shows_the_notes_own_image(
    client: Client, username: str
) -> None:
    await client.login(username)
    plan = await new_note(client, "Plan", "Kijk: ![[schets.png]]")
    other = await new_note(client, "Ander", "![[schets.png]]")
    token = await csrf_from(await client.get(f"/notes/{plan}"))
    response = await client.post_file(
        f"/notes/{plan}/attachments",
        {"csrf_token": token},
        ("file", "schets.png", PNG),
        JSON,
    )
    url = json.loads(response.body)["url"]

    page = (await client.get(f"/notes/{plan}?view=read")).body.decode()
    elsewhere = (await client.get(f"/notes/{other}?view=read")).body.decode()

    assert f'<img class="embed" src="{url}" alt="schets.png">' in page
    assert 'class="embed-missing"' in elsewhere  # only its own note's


@pytest.mark.asyncio
async def test_the_editor_can_find_the_attachments(
    client: Client, username: str
) -> None:
    await client.login(username)
    plan = await new_note(client, "Plan", "")
    token = await csrf_from(await client.get(f"/notes/{plan}"))
    await client.post_file(
        f"/notes/{plan}/attachments",
        {"csrf_token": token},
        ("file", "schets.png", PNG),
        JSON,
    )

    page = (await client.get(f"/notes/{plan}")).body.decode()

    assert 'data-name="schets.png" data-image="true"' in page
