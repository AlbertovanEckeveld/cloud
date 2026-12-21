"""Markdown to HTML: everything a note needs, and no way to run a script."""

import time

import pytest
from markupsafe import Markup

from cloud.modules.notes.markdown import render

# --- what a note can hold ----------------------------------------------------------


def test_headings_lists_and_emphasis() -> None:
    html = render("# Titel\n\n- **vet** en *schuin*\n- `code`\n\n1. een\n2. twee")

    assert '<h1 id="kop-titel">Titel</h1>' in html  # with its anchor (N4a)
    assert "<strong>vet</strong>" in html
    assert "<em>schuin</em>" in html
    assert "<code>code</code>" in html
    assert "<ol>" in html


def test_tables_and_strikethrough() -> None:
    html = render("| a | b |\n|---|---|\n| 1 | 2 |\n\n~~weg~~")

    assert "<table>" in html
    assert "<td>1</td>" in html
    assert "<s>weg</s>" in html


def test_task_lists_show_disabled_checkboxes() -> None:
    html = render("- [ ] melk\n- [x] brood")

    assert html.count('type="checkbox"') == 2
    assert html.count('disabled="disabled"') == 2
    assert 'checked="checked"' in html


def test_footnotes() -> None:
    html = render("Tekst[^1]\n\n[^1]: Uitleg")

    assert 'class="footnotes"' in html
    assert "Uitleg" in html


def test_code_blocks_keep_their_text() -> None:
    html = render("```python\nif a < b:\n    pass\n```")

    assert '<code class="language-python">' in html
    assert "if a &lt; b:" in html


def test_the_result_is_safe_markup() -> None:
    # Markup: Jinja inserts it as is, because it was made safe here.
    assert isinstance(render("tekst"), Markup)


# --- links ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "url",
    ["https://example.org/a?b=c", "http://example.org", "mailto:a@example.org"],
)
def test_web_and_mail_links_work(url: str) -> None:
    html = render(f"[link]({url})")

    assert f'href="{url}"' in html


def test_external_links_open_apart_and_leak_nothing() -> None:
    html = render("[link](https://example.org)")

    assert 'rel="noopener noreferrer nofollow"' in html
    assert 'target="_blank"' in html


@pytest.mark.parametrize("url", ["/notes/x", "#kop", "andere-notitie", "../x"])
def test_links_inside_the_app_work(url: str) -> None:
    html = render(f"[link]({url})")

    assert "href=" in html
    assert 'target="_blank"' not in html


# --- no scripts, ever --------------------------------------------------------------


@pytest.mark.parametrize(
    "text",
    [
        "<script>alert(1)</script>",
        '<img src=x onerror="alert(1)">',
        "<iframe src=//example.org></iframe>",
        '<a href="javascript:alert(1)">x</a>',
        "<svg onload=alert(1)>",
    ],
)
def test_raw_html_is_shown_as_text(text: str) -> None:
    html = render(text)

    assert "<script" not in html
    assert "<img" not in html
    assert "<iframe" not in html
    assert "<svg" not in html
    assert "<a " not in html
    assert "&lt;" in html


@pytest.mark.parametrize(
    "url",
    [
        "javascript:alert(1)",
        "JavaScript:alert(1)",
        " javascript:alert(1)",
        "&#106;avascript:alert(1)",  # an entity, decoded before the check
        "java%09script:alert(1)",
        "vbscript:msgbox(1)",
        "data:text/html,<script>alert(1)</script>",
        "data:image/png;base64,AAAA",
        "file:///etc/passwd",
        "ftp://example.org",
    ],
)
def test_dangerous_links_are_not_links(url: str) -> None:
    for text in (f"[x]({url})", f"![x]({url})", f"<{url}>"):
        html = render(text)

        assert "href=" not in html, text
        assert "src=" not in html, text


def test_a_reference_link_is_checked_too() -> None:
    html = render("[x][a]\n\n[a]: javascript:alert(1)")

    assert "href=" not in html


def test_quotes_cannot_break_out_of_an_attribute() -> None:
    html = render('[x](https://example.org/"onmouseover="alert(1))')

    assert 'onmouseover="' not in html


# --- no denial of service ---------------------------------------------------------


@pytest.mark.parametrize(
    "text",
    [
        "[" * 15_000,
        "*a" * 7_500,
        ">" * 15_000,
        "- " * 7_500,
        "`" * 15_000,
        "[x](" * 3_000,
        "|" * 15_000,
        "a\n" * 7_500,
    ],
)
def test_awkward_input_is_quick(text: str) -> None:
    start = time.perf_counter()

    render(text)

    assert time.perf_counter() - start < 1.0
