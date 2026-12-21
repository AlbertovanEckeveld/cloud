"""The shared look: design tokens, the theme choice and the shared templates."""

import re
from pathlib import Path

import pytest
from starlette.requests import Request
from starlette.responses import Response

from cloud.core import ui

TOKENS = (ui.STATIC_DIR / "tokens.css").read_text()
PAIR = re.compile(
    r"--([a-z-]+):\s*light-dark\((#[0-9A-Fa-f]{6}),\s*(#[0-9A-Fa-f]{6})\)"
)


def request_with(cookie: str | None) -> Request:
    headers = [] if cookie is None else [(b"cookie", cookie.encode())]
    return Request({"type": "http", "method": "GET", "path": "/", "headers": headers})


# --- the theme cookie ---------------------------------------------------------------


@pytest.mark.parametrize("theme", ["light", "dark", "system"])
def test_a_chosen_theme_is_read_back(theme: str) -> None:
    assert ui.theme_of(request_with(f"{ui.THEME_COOKIE}={theme}")) == theme


@pytest.mark.parametrize(
    "cookie",
    [
        None,
        f"{ui.THEME_COOKIE}=",
        f"{ui.THEME_COOKIE}=sepia",
        f"{ui.THEME_COOKIE}=DARK",
        f'{ui.THEME_COOKIE}="dark"><script>',
        "theme=dark",  # not our cookie: only the __Host- one counts
    ],
)
def test_anything_else_follows_the_system(cookie: str | None) -> None:
    # The value lands in an HTML attribute: only the three known words do.
    assert ui.theme_of(request_with(cookie)) == "system"


def test_the_theme_cookie_is_locked_down() -> None:
    response = Response()

    ui.set_theme(response, "dark")

    cookie = response.headers["set-cookie"].lower()
    assert cookie.startswith(f"{ui.THEME_COOKIE.lower()}=dark;")
    for attribute in ("secure", "httponly", "samesite=lax", "path=/", "max-age="):
        assert attribute in cookie
    assert "domain=" not in cookie


def test_an_unknown_theme_is_never_set() -> None:
    with pytest.raises(ValueError):
        ui.set_theme(Response(), "sepia")


# --- templates -------------------------------------------------------------------


def test_a_module_gets_the_shared_base_with_the_theme(tmp_path: Path) -> None:
    (tmp_path / "page.html").write_text(
        '{% extends "base.html" %}{% block content %}hello{% endblock %}'
    )
    templates = ui.templates_for(tmp_path)

    html = templates.get_template("page.html").render(theme="dark")

    assert '<html lang="nl" data-theme="dark">' in html
    assert 'href="/static/core/tokens.css"' in html
    assert "hello" in html


def test_assets_are_listed_for_pages_open_during_mfa_setup() -> None:
    assert f"{ui.STATIC_PREFIX}/tokens.css" in ui.ASSET_PATHS
    assert f"{ui.STATIC_PREFIX}/base.css" in ui.ASSET_PATHS
    assert f"{ui.STATIC_PREFIX}/fonts/InterVariable.woff2" in ui.ASSET_PATHS
    assert all(p.startswith(f"{ui.STATIC_PREFIX}/") for p in ui.ASSET_PATHS)


# --- contrast (WCAG 2.2 AA) -----------------------------------------------------


def tokens() -> dict[str, tuple[str, str]]:
    found = {name: (light, dark) for name, light, dark in PAIR.findall(TOKENS)}
    assert len(found) >= 20  # the pattern still matches the file
    return found


def luminance(colour: str) -> float:
    channels = [int(colour[i : i + 2], 16) / 255 for i in (1, 3, 5)]
    linear = [
        c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4 for c in channels
    ]
    return 0.2126 * linear[0] + 0.7152 * linear[1] + 0.0722 * linear[2]


def contrast(a: str, b: str) -> float:
    high, low = sorted([luminance(a), luminance(b)], reverse=True)
    return (high + 0.05) / (low + 0.05)


TEXT = 4.5  # normal text (1.4.3)
NON_TEXT = 3.0  # control borders and focus indicators (1.4.11)
PAIRS = [
    ("foreground", "background", TEXT),
    ("foreground", "surface", TEXT),
    ("foreground-secondary", "surface", TEXT),
    ("foreground-secondary", "background", TEXT),
    ("muted", "surface", TEXT),
    ("muted", "background", TEXT),
    ("muted", "surface-secondary", TEXT),
    ("primary", "surface", TEXT),
    ("primary", "background", TEXT),
    ("primary", "primary-subtle", TEXT),
    ("primary-foreground", "primary", TEXT),
    ("primary-foreground", "primary-hover", TEXT),
    ("primary-foreground", "primary-active", TEXT),
    ("success", "surface", TEXT),
    ("warning", "surface", TEXT),
    ("danger", "surface", TEXT),
    ("danger-foreground", "danger", TEXT),
    ("input-border", "surface", NON_TEXT),
    ("focus-ring", "background", NON_TEXT),
    ("focus-ring", "surface", NON_TEXT),
]


@pytest.mark.parametrize("theme", [0, 1], ids=["light", "dark"])
@pytest.mark.parametrize(("front", "back", "needed"), PAIRS)
def test_colours_meet_wcag_aa(theme: int, front: str, back: str, needed: float) -> None:
    values = tokens()

    ratio = contrast(values[front][theme], values[back][theme])

    assert ratio >= needed, f"{front} on {back}: {ratio:.2f}"
