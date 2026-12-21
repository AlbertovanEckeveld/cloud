"""Markdown to HTML for the reading view (ADR-0006).

One place makes the HTML, on the server: raw HTML in a note is shown as
text, and a link only becomes a link for http(s), mailto or a path inside
the app. With the CSP as a second line, a note can never run a script.

[[Links]] to other notes are a rule of our own: [[Titel]], [[Map/Titel]],
each with an optional |alias. Which note a link names, `resolve` decides.
"""

import re
from collections.abc import Callable, Iterator, MutableMapping, Sequence

from markdown_it import MarkdownIt
from markdown_it.common.utils import escapeHtml
from markdown_it.renderer import RendererHTML
from markdown_it.rules_inline import StateInline
from markdown_it.token import Token
from markdown_it.utils import OptionsDict
from markupsafe import Markup
from mdit_py_plugins.footnote import footnote_plugin
from mdit_py_plugins.tasklists import tasklists_plugin

from cloud.modules.notes import links
from cloud.modules.notes.links import Kind, Resolution

type Resolve = Callable[[str], Resolution]

_SCHEME = re.compile(r"[a-z][a-z0-9+.\-]*:", re.IGNORECASE)
_ALLOWED_SCHEMES = frozenset({"http:", "https:", "mailto:"})
_EXTERNAL = re.compile(r"https?:", re.IGNORECASE)
AMBIGUOUS = "Meer notities heten zo: schrijf [[Map/Titel]]."
UNREACHABLE = "Die map bestaat niet."
NOT_YET = "Bestaat nog niet: klik om hem te maken."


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
    key = links.normalize(written)
    if key is None:
        return False
    if not silent:
        token = state.push("wikilink", "", 0)
        token.meta = {
            "key": key,
            "text": (alias or "").strip() or written.strip(),
            # The title a missing note gets: the last part, as written.
            "title": links.title_of(written),
        }
    state.pos = found.end()
    return True


def _render_wikilink(
    renderer: RendererHTML,
    tokens: Sequence[Token],
    idx: int,
    options: OptionsDict,
    env: MutableMapping[str, object],
) -> str:
    meta = tokens[idx].meta
    text = escapeHtml(meta["text"])
    resolve = env.get("resolve")
    if not callable(resolve):
        return f'<span class="wikilink">{text}</span>'
    found: Resolution = resolve(meta["key"])
    match found.kind:
        case Kind.FOUND:
            return f'<a class="wikilink" href="/notes/{found.note_id}">{text}</a>'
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


_markdown = (
    _NoteMarkdown("commonmark", {"html": False, "linkify": False})
    .enable(["table", "strikethrough"])
    .use(tasklists_plugin, enabled=False)  # checkboxes show, but do nothing
    .use(footnote_plugin)
)
_markdown.inline.ruler.before("link", "wikilink", _wikilink)
_markdown.add_render_rule("link_open", _link_open)
_markdown.add_render_rule("wikilink", _render_wikilink)


def render(text: str, resolve: Resolve | None = None) -> Markup:
    """The note as HTML; safe to insert as is, so marked as such.

    Without `resolve`, a [[link]] is only its text.
    """
    html = _markdown.render(text, {"resolve": resolve})
    # Deliberately marked safe: raw HTML is off and every link is checked
    # above, so this is HTML made here, never HTML from the note itself.
    return Markup(html)  # noqa: S704  # nosec B704


def link_targets(text: str) -> list[str]:
    """The keys of the [[links]] in a text: once each, in order; none in code."""
    keys = dict.fromkeys(_wikilink_keys(_markdown.parse(text)))
    return list(keys)[: links.MAX_LINKS]


def _wikilink_keys(tokens: Sequence[Token]) -> Iterator[str]:
    for token in tokens:
        if token.type == "wikilink":
            yield token.meta["key"]
        if token.children:
            yield from _wikilink_keys(token.children)


def code_lines(text: str) -> set[int]:
    """The lines (from 0) of fenced and indented code blocks."""
    lines: set[int] = set()
    for token in _markdown.parse(text):
        if token.type in ("fence", "code_block") and token.map is not None:
            lines.update(range(*token.map))
    return lines
