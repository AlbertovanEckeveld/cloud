"""/account/appearance over HTTP: light, dark or the system's, per browser."""

import pytest

from cloud.core import ui
from web_support import Client, csrf_from


@pytest.mark.asyncio
async def test_anonymous_users_are_sent_to_login(client: Client) -> None:
    for response in (
        await client.get("/account/appearance"),
        await client.post(
            "/account/appearance",
            {"csrf_token": await client.csrf(), "theme": "dark"},
        ),
    ):
        assert response.status == 303
        assert response.headers["location"] == "/login"


@pytest.mark.asyncio
async def test_the_page_shows_the_current_choice(client: Client, username: str) -> None:
    await client.login(username)

    page = await client.get("/account/appearance")

    assert page.status == 200
    assert b'data-theme="system"' in page.body
    assert b'value="system" checked' in page.body


@pytest.mark.asyncio
@pytest.mark.parametrize("theme", ["light", "dark", "system"])
async def test_choosing_a_theme_sets_it_on_every_page(
    client: Client, username: str, theme: str
) -> None:
    await client.login(username)
    token = await csrf_from(await client.get("/account/appearance"))

    response = await client.post(
        "/account/appearance", {"csrf_token": token, "theme": theme}
    )

    assert response.status == 303
    assert response.headers["location"] == "/account/appearance"
    assert client.cookies[ui.THEME_COOKIE] == theme
    home = await client.get("/")
    assert f'data-theme="{theme}"'.encode() in home.body


@pytest.mark.asyncio
@pytest.mark.parametrize("theme", ["", "sepia", "x" * 5000])
async def test_an_unknown_theme_is_refused(
    client: Client, username: str, theme: str
) -> None:
    await client.login(username)
    token = await csrf_from(await client.get("/account/appearance"))

    response = await client.post(
        "/account/appearance", {"csrf_token": token, "theme": theme}
    )

    assert response.status == 400
    assert ui.THEME_COOKIE not in client.cookies


@pytest.mark.asyncio
async def test_choosing_needs_the_csrf_token(client: Client, username: str) -> None:
    await client.login(username)

    response = await client.post(
        "/account/appearance", {"csrf_token": "wrong", "theme": "dark"}
    )

    assert response.status == 403
    assert ui.THEME_COOKIE not in client.cookies


@pytest.mark.asyncio
async def test_the_login_page_follows_the_theme_too(client: Client) -> None:
    client.cookies[ui.THEME_COOKIE] = "dark"

    assert b'data-theme="dark"' in (await client.get("/login")).body


@pytest.mark.asyncio
async def test_a_forged_theme_cookie_is_not_echoed(client: Client) -> None:
    client.cookies[ui.THEME_COOKIE] = "dark><script>alert(1)</script>"

    page = await client.get("/login")

    assert b'data-theme="system"' in page.body
    assert b"<script>alert" not in page.body


@pytest.mark.asyncio
async def test_the_shared_assets_are_served(client: Client) -> None:
    for path, kind in [
        ("/static/core/tokens.css", "text/css"),
        ("/static/core/base.css", "text/css"),
        ("/static/core/fonts/InterVariable.woff2", "font/woff2"),
    ]:
        response = await client.get(path)
        assert response.status == 200, path
        assert response.headers["content-type"].startswith(kind), path


@pytest.mark.asyncio
async def test_nothing_outside_the_static_folder_is_served(client: Client) -> None:
    for path in ("/static/core/../ui.py", "/static/core/%2e%2e/ui.py"):
        assert (await client.get(path)).status == 404


@pytest.mark.asyncio
async def test_the_home_page_links_to_appearance(client: Client, username: str) -> None:
    await client.login(username)

    assert b'href="/account/appearance"' in (await client.get("/")).body
