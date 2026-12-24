"""Markdown to HTML for the reading view (ADR-0006).

One place makes the HTML, on the server: raw HTML in a note is shown as
text, and a link only becomes a link for http(s), mailto or a path inside
the app. With the CSP as a second line, a note can never run a script.

[[Links]] to other notes are a rule of our own: [[Titel]], [[Map/Titel]],
each with an optional |alias. Which note a link names, `resolve` decides.
So is #tag (tags.py): a link to the notes with that tag. And ![[name]]
(N5b): an attachment of the note, which `embed` finds by its name.
"""

import re
from collections.abc import Callable, Iterator, MutableMapping, Sequence
from dataclasses import dataclass
from urllib.parse import quote

from markdown_it import MarkdownIt
from markdown_it.common.utils import escapeHtml
from markdown_it.renderer import RendererHTML
from markdown_it.rules_core import StateCore
from markdown_it.rules_inline import StateInline
from markdown_it.token import Token
from markdown_it.utils import OptionsDict
from markupsafe import Markup
from mdit_py_plugins.footnote import footnote_plugin
from mdit_py_plugins.tasklists import tasklists_plugin

from cloud.modules.notes import links, tags
from cloud.modules.notes.links import Kind, Resolution

type Resolve = Callable[[str], Resolution]


@dataclass(frozen=True, slots=True)
class Embedded:
    url: str  # where the attachment is served (an app path)
    image: bool  # shown inline; anything else is a link to the file


type Embed = Callable[[str], Embedded | None]

_SCHEME = re.compile(r"[a-z][a-z0-9+.\-]*:", re.IGNORECASE)
_ALLOWED_SCHEMES = frozenset({"http:", "https:", "mailto:"})
_EXTERNAL = re.compile(r"https?:", re.IGNORECASE)
AMBIGUOUS = "Meer notities heten zo: schrijf [[Map/Titel]]."
UNREACHABLE = "Die map bestaat niet."
NOT_YET = "Bestaat nog niet: klik om hem te maken."
NO_ATTACHMENT = "Deze notitie heeft geen bijlage met die naam."
# As a [[link]], with a "!" in front: one line, no brackets, bounded.
EMBED = re.compile(r"!\[\[([^\[\]|\n]{1,1000})(?:\|([^\[\]\n]{0,1000}))?\]\]")


@dataclass(frozen=True, slots=True)
class Heading:
    level: int  # 1 to 6
    text: str  # without Markdown marks
    anchor: str  # the id of the heading in the reading view


def anchor_of(text: str) -> str:
    """A heading's id: its words, joined by dashes.

    Only letters, digits, _ and -, so always safe in an attribute; always
    with "kop-" in front, so a heading never takes the id of an element of
    the page itself ("editor", "title"), which a script would then find.
    """
    words = re.findall(r"\w+", text.lower())
    return "-".join(["kop", *words])


def link_allowed(url: str) -> bool:
    """Only http(s), mailto and paths inside the app.

    markdown-it has already decoded entities and normalized the URL.
    """
    url = url.strip()
    scheme = _SCHEME.match(url)
    if scheme:
        return scheme.group(0).lower() in _ALLOWED_SCHEMES
    # No scheme: a path. A colon before any / ? or # could still be read as
    # a scheme by some browser ("java%09script:"), so that is refused too.
    return ":" not in re.split(r"[/?#]", url, maxsplit=1)[0]


class _NoteMarkdown(MarkdownIt):
    def validateLink(self, url: str) -> bool:  # noqa: N802  # the library's own name
        return link_allowed(url)


def _link_open(
    renderer: RendererHTML,
    tokens: Sequence[Token],
    idx: int,
    options: OptionsDict,
    env: MutableMapping[str, object],
) -> str:
    # Outside the app: a new tab that cannot reach back into this page,
    # and no Referer that would tell the other site which note linked it.
    token = tokens[idx]
    if _EXTERNAL.match(str(token.attrGet("href") or "")):
        token.attrSet("target", "_blank")
        token.attrSet("rel", "noopener noreferrer nofollow")
    return renderer.renderToken(tokens, idx, options, env)


def _wikilink(state: StateInline, silent: bool) -> bool:
    # A link inside a link's text stays text: no link or button in a link.
    if state.linkLevel > 0 or not state.src.startswith("[[", state.pos):
        return False
    found = links.WIKILINK.match(state.src, state.pos)
    if found is None:
        return False
    written, alias = found.group(1), found.group(2)
    # [[Plan#Kop]]: a heading in that note; [[#Kop]]: one in this note.
    note_part, _, heading = written.partition("#")
    heading = heading.partition("^")[0].strip()
    own = not note_part.strip()
    key = None if own else links.normalize(written)
    if (key is None and not own) or (own and not heading):
        return False
    if not silent:
        token = state.push("wikilink", "", 0)
        token.meta = {
            "key": key,  # None: a heading in this note
            "anchor": anchor_of(heading) if heading else None,
            "text": (alias or "").strip() or (heading if own else written.strip()),
            # The title a missing note gets: the last part, as written.
            "title": links.title_of(written),
        }
    state.pos = found.end()
    return True


def _embed(state: StateInline, silent: bool) -> bool:
    if state.linkLevel > 0 or not state.src.startswith("![[", state.pos):
        return False
    found = EMBED.match(state.src, state.pos)
    if found is None or not found.group(1).strip():
        return False
    if not silent:
        token = state.push("embed", "", 0)
        name = found.group(1).strip()
        token.meta = {"name": name, "text": (found.group(2) or "").strip() or name}
    state.pos = found.end()
    return True


def _render_embed(
    renderer: RendererHTML,
    tokens: Sequence[Token],
    idx: int,
    options: OptionsDict,
    env: MutableMapping[str, object],
) -> str:
    meta = tokens[idx].meta
    text = escapeHtml(meta["text"])
    embed = env.get("embed")
    if not callable(embed):
        return escapeHtml(meta["name"])
    found: Embedded | None = embed(meta["name"])
    if found is None:
        name = escapeHtml(meta["name"])
        return f'<span class="embed-missing" title="{NO_ATTACHMENT}">{name}</span>'
    url = escapeHtml(found.url)
    if found.image:
        return f'<img class="embed" src="{url}" alt="{text}">'
    return f'<a class="embed-file" href="{url}">{text}</a>'


def _render_wikilink(
    renderer: RendererHTML,
    tokens: Sequence[Token],
    idx: int,
    options: OptionsDict,
    env: MutableMapping[str, object],
) -> str:
    meta = tokens[idx].meta
    text = escapeHtml(meta["text"])
    # Words and dashes only (anchor_of): safe in the attribute as it is.
    anchor = "" if meta["anchor"] is None else f"#{meta['anchor']}"
    if meta["key"] is None:
        return f'<a class="wikilink" href="{anchor}">{text}</a>'
    resolve = env.get("resolve")
    if not callable(resolve):
        return f'<span class="wikilink">{text}</span>'
    found: Resolution = resolve(meta["key"])
    match found.kind:
        case Kind.FOUND:
            href = f"/notes/{found.note_id}{anchor}"
            return f'<a class="wikilink" href="{href}">{text}</a>'
        case Kind.MISSING:
            folder = "" if found.folder_id is None else str(found.folder_id)
            return (
                '<button class="wikilink wikilink-missing" type="button"'
                f' data-title="{escapeHtml(meta["title"])}" data-folder="{folder}"'
                f' title="{NOT_YET}">{text}</button>'
            )
        case Kind.UNREACHABLE:
            return (
                f'<span class="wikilink wikilink-missing" title="{UNREACHABLE}">'
                f"{text}</span>"
            )
        case Kind.AMBIGUOUS:
            return (
                f'<span class="wikilink wikilink-ambiguous" title="{AMBIGUOUS}">'
                f"{text}</span>"
            )


# What may come right before a #tag: it starts a word.
_BEFORE_TAG = frozenset(" \t\n([*_~\"'")


def _tag(state: StateInline, silent: bool) -> bool:
    pos = state.pos
    if state.src[pos] != "#" or state.linkLevel > 0:
        return False
    if pos > 0 and state.src[pos - 1] not in _BEFORE_TAG:
        return False
    end = tags.ends_at(state.src, pos + 1)
    if end is None:
        return False
    if not silent:
        token = state.push("tag", "", 0)
        written = state.src[pos + 1 : end]
        token.meta = {"tag": tags.normalize(written), "text": written}
    state.pos = end
    return True


def _render_tag(
    renderer: RendererHTML,
    tokens: Sequence[Token],
    idx: int,
    options: OptionsDict,
    env: MutableMapping[str, object],
) -> str:
    meta = tokens[idx].meta
    href = f"/notes?tag={quote(meta['tag'], safe='')}"  # "/" too: %2F
    return f'<a class="tag" href="{href}">#{escapeHtml(meta["text"])}</a>'


def _no_tags_in_headings(state: StateCore) -> None:
    # A heading is about the text below it, not the note: its #tag is text.
    for index, token in enumerate(state.tokens):
        if token.type == "heading_open":
            for child in state.tokens[index + 1].children or []:
                if child.type == "tag":
                    child.type, child.content = "text", f"#{child.meta['text']}"


def _heading_ids(state: StateCore) -> None:
    used: set[str] = set()
    for index, token in enumerate(state.tokens):
        if token.type == "heading_open":
            base = anchor_of(_plain(state.tokens[index + 1]))
            anchor, number = base, 1
            while anchor in used:  # the same heading again: -2, -3, ...
                number += 1
                anchor = f"{base}-{number}"
            used.add(anchor)
            token.attrSet("id", anchor)


def _plain(inline: Token) -> str:
    """A heading's text as it reads: without *, ` and the like."""
    parts: list[str] = []
    for child in inline.children or []:
        if child.type in ("text", "code_inline"):
            parts.append(child.content)
        elif child.type in ("softbreak", "hardbreak"):
            parts.append(" ")
        elif child.type == "wikilink":
            parts.append(child.meta["text"])
    return "".join(parts).strip()


_markdown = (
    _NoteMarkdown("commonmark", {"html": False, "linkify": False})
    .enable(["table", "strikethrough"])
    .use(tasklists_plugin, enabled=False)  # checkboxes show, but do nothing
    .use(footnote_plugin)
)
_markdown.inline.ruler.before("image", "embed", _embed)
_markdown.inline.ruler.before("link", "wikilink", _wikilink)
_markdown.inline.ruler.before("link", "tag", _tag)
_markdown.core.ruler.push("no_tags_in_headings", _no_tags_in_headings)
_markdown.core.ruler.push("heading_ids", _heading_ids)
_markdown.add_render_rule("link_open", _link_open)
_markdown.add_render_rule("wikilink", _render_wikilink)
_markdown.add_render_rule("tag", _render_tag)
_markdown.add_render_rule("embed", _render_embed)


def render(
    text: str, resolve: Resolve | None = None, embed: Embed | None = None
) -> Markup:
    """The note as HTML; safe to insert as is, so marked as such.

    Without `resolve`, a [[link]] is only its text; without `embed`, so is
    an ![[attachment]].
    """
    html = _markdown.render(text, {"resolve": resolve, "embed": embed})
    # Deliberately marked safe: raw HTML is off and every link is checked
    # above, so this is HTML made here, never HTML from the note itself.
    return Markup(html)  # noqa: S704  # nosec B704


def link_targets(text: str) -> list[str]:
    """The keys of the [[links]] in a text: once each, in order; none in code."""
    keys = dict.fromkeys(_wikilink_keys(_markdown.parse(text)))
    return list(keys)[: links.MAX_LINKS]


def _wikilink_keys(tokens: Sequence[Token]) -> Iterator[str]:
    for token in tokens:
        if token.type == "wikilink" and token.meta["key"] is not None:
            yield token.meta["key"]
        if token.children:
            yield from _wikilink_keys(token.children)


def tags_of(text: str) -> list[str]:
    """The tags in a text, with those above them: once each, in order; none
    in code or in a heading."""
    found = dict.fromkeys(
        name for tag in _tags(_markdown.parse(text)) for name in tags.with_parents(tag)
    )
    return list(found)[: tags.MAX_TAGS]


def _tags(tokens: Sequence[Token]) -> Iterator[str]:
    for token in tokens:
        if token.type == "tag":
            yield token.meta["tag"]
        if token.children:
            yield from _tags(token.children)


def code_lines(text: str) -> set[int]:
    """The lines (from 0) of fenced and indented code blocks."""
    lines: set[int] = set()
    for token in _markdown.parse(text):
        if token.type in ("fence", "code_block") and token.map is not None:
            lines.update(range(*token.map))
    return lines


def outline(text: str) -> list[Heading]:
    """The headings of a text, in order, with the anchors render gives them."""
    tokens = _markdown.parse(text)
    return [
        Heading(
            level=int(token.tag[1:]),
            text=_plain(tokens[index + 1]),
            anchor=str(token.attrGet("id")),
        )
        for index, token in enumerate(tokens)
        if token.type == "heading_open"
    ]
