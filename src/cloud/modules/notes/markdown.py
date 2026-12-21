"""Markdown to HTML for the reading view (ADR-0006).

One place makes the HTML, on the server: raw HTML in a note is shown as
text, and a link only becomes a link for http(s), mailto or a path inside
the app. With the CSP as a second line, a note can never run a script.
"""

import re
from collections.abc import MutableMapping, Sequence

from markdown_it import MarkdownIt
from markdown_it.renderer import RendererHTML
from markdown_it.token import Token
from markdown_it.utils import OptionsDict
from markupsafe import Markup
from mdit_py_plugins.footnote import footnote_plugin
from mdit_py_plugins.tasklists import tasklists_plugin

_SCHEME = re.compile(r"[a-z][a-z0-9+.\-]*:", re.IGNORECASE)
_ALLOWED_SCHEMES = frozenset({"http:", "https:", "mailto:"})
_EXTERNAL = re.compile(r"https?:", re.IGNORECASE)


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


_markdown = (
    _NoteMarkdown("commonmark", {"html": False, "linkify": False})
    .enable(["table", "strikethrough"])
    .use(tasklists_plugin, enabled=False)  # checkboxes show, but do nothing
    .use(footnote_plugin)
)
_markdown.add_render_rule("link_open", _link_open)


def render(text: str) -> Markup:
    """The note as HTML; safe to insert as is, so marked as such."""
    html = _markdown.render(text)
    # Deliberately marked safe: raw HTML is off and every link is checked
    # above, so this is HTML made here, never HTML from the note itself.
    return Markup(html)  # noqa: S704  # nosec B704
