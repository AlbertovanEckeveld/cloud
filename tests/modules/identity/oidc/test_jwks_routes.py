"""/jwks.json: the public half of the signing keys, for anyone who checks tokens."""

import json

import pytest

from config_support import signing_keys_for_tests
from web_support import Client


@pytest.mark.asyncio
async def test_the_jwks_lists_the_public_signing_keys(client: Client) -> None:
    response = await client.get("/jwks.json")

    assert response.status == 200
    assert response.headers["content-type"] == "application/jwk-set+json"
    keys = json.loads(response.body)["keys"]
    kids = [path.stem for path in signing_keys_for_tests().glob("*.pem")]
    assert [k["kid"] for k in keys] == kids
    assert all(set(k) == {"kty", "kid", "use", "alg", "n", "e"} for k in keys)


@pytest.mark.asyncio
async def test_the_jwks_may_be_cached_briefly(client: Client) -> None:
    # Clients refetch it when they meet an unknown kid; a short cache keeps
    # key rotation quick.
    response = await client.get("/jwks.json")

    assert response.headers["cache-control"] == "public, max-age=300"


@pytest.mark.asyncio
async def test_the_jwks_needs_no_login(client: Client) -> None:
    assert "__Host-session" not in client.cookies

    assert (await client.get("/jwks.json")).status == 200


@pytest.mark.asyncio
async def test_the_jwks_is_read_only(client: Client) -> None:
    response = await client.post("/jwks.json", {})

    assert response.status == 405
