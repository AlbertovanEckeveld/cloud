"""The app shell around the pages: a menu of what exists, and only for whom.

Login and the OAuth pages have a plain layout without a menu: there the
user is (still) outside the app, or on the way to another one.
"""

import re

import pytest

from web_support import Client


def links_in(pattern: bytes, body: bytes) -> set[str]:
    found = re.search(pattern, body, re.DOTALL)
    assert found is not None
    return {m.decode() for m in re.findall(rb'href="(/[^"#]*)"', found.group(0))}


def menu_links(body: bytes) -> set[str]:
    return links_in(rb'<nav class="sidebar".*?</nav>', body)


def account_links(body: bytes) -> set[str]:
    return links_in(rb'<div class="account-menu".*?</div>', body)


@pytest.mark.asyncio
async def test_a_member_sees_the_menu_without_admin_pages(
    client: Client, username: str
) -> None:
    await client.login(username)

    page = await client.get("/")

    links = menu_links(page.body)
    assert {"/", "/organizations"} <= links
    assert not any(link.startswith(("/admin", "/account")) for link in links)


@pytest.mark.asyncio
async def test_the_account_pages_are_under_the_profile_button(
    client: Client, username: str
) -> None:
    await client.login(username)

    page = await client.get("/")

    assert b'popovertarget="account-menu"' in page.body
    assert account_links(page.body) == {
        "/account/mfa",
        "/account/apps",
        "/account/appearance",
    }
    menu = re.search(rb'<div class="account-menu".*?</div>', page.body, re.DOTALL)
    assert menu is not None
    assert b'action="/logout"' in menu.group(0)


@pytest.mark.asyncio
async def test_an_admin_also_sees_the_admin_pages(
    client: Client, admin_with_mfa: str
) -> None:
    await client.login(admin_with_mfa)

    links = menu_links((await client.get("/")).body)

    assert {"/admin/users", "/admin/organizations", "/admin/clients"} <= links


@pytest.mark.asyncio
async def test_the_current_page_is_marked(client: Client, username: str) -> None:
    await client.login(username)

    page = await client.get("/account/apps")

    marked = re.findall(rb'<a href="([^"]+)" aria-current="page"', page.body)
    assert marked == [b"/account/apps"]


@pytest.mark.asyncio
async def test_the_shell_has_a_skip_link_the_user_and_logout(
    client: Client, username: str
) -> None:
    await client.login(username)

    page = await client.get("/account/appearance")

    assert b'<a class="skip-link" href="#main">' in page.body
    assert b'<main id="main"' in page.body
    assert b'action="/logout"' in page.body
    assert b'popovertarget="sidebar"' in page.body  # the menu on small screens
    assert b"<title>Weergave</title>" in page.body
    assert b'<p class="topbar-title">Weergave</p>' in page.body


@pytest.mark.asyncio
async def test_the_login_page_has_no_menu(client: Client) -> None:
    page = await client.get("/login")

    assert page.status == 200
    assert b'class="sidebar"' not in page.body
    assert b'class="plain"' in page.body


@pytest.mark.asyncio
async def test_the_icons_are_served(client: Client) -> None:
    response = await client.get("/static/core/icons/icons.svg")

    assert response.status == 200
    assert response.headers["content-type"].startswith("image/svg+xml")
