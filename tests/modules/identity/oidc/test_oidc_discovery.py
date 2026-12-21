"""/.well-known/openid-configuration: only what really works, from our origin."""

import json
from urllib.parse import urlsplit

import pytest
from authlib.oidc.discovery import OpenIDProviderMetadata

from cloud.modules.identity.oidc.oauth_server import discovery_document
from web_support import Client

ISSUER = "https://cloud.example"


def test_the_document_is_valid_openid_provider_metadata() -> None:
    document = discovery_document(ISSUER)

    OpenIDProviderMetadata(document).validate()  # raises on anything invalid


def test_every_endpoint_lives_under_the_issuer() -> None:
    document = discovery_document(ISSUER)

    assert document["issuer"] == ISSUER
    assert document["authorization_endpoint"] == f"{ISSUER}/authorize"
    assert document["token_endpoint"] == f"{ISSUER}/token"
    assert document["userinfo_endpoint"] == f"{ISSUER}/userinfo"
    assert document["jwks_uri"] == f"{ISSUER}/jwks.json"
    assert document["revocation_endpoint"] == f"{ISSUER}/revoke"


def test_only_what_is_implemented_is_published() -> None:
    document = discovery_document(ISSUER)

    assert document["response_types_supported"] == ["code"]
    assert document["response_modes_supported"] == ["query"]
    assert document["grant_types_supported"] == [
        "authorization_code",
        "refresh_token",
    ]
    assert document["code_challenge_methods_supported"] == ["S256"]
    # A secret by HTTP Basic for confidential clients, PKCE only for public ones.
    assert document["token_endpoint_auth_methods_supported"] == [
        "client_secret_basic",
        "none",
    ]
    assert document["id_token_signing_alg_values_supported"] == ["RS256"]
    assert document["subject_types_supported"] == ["public"]
    assert document["scopes_supported"] == [
        "openid",
        "profile",
        "email",
        "offline_access",
        "groups",
    ]
    # Not implemented, and the spec's default for request_uri is true.
    assert document["request_parameter_supported"] is False
    assert document["request_uri_parameter_supported"] is False
    assert document["claims_parameter_supported"] is False
    for absent in (
        "registration_endpoint",
        "introspection_endpoint",
        "end_session_endpoint",
    ):
        assert absent not in document


@pytest.mark.asyncio
async def test_the_route_serves_it_for_the_configured_origin(client: Client) -> None:
    response = await client.get("/.well-known/openid-configuration")

    assert response.status == 200
    assert response.headers["content-type"].startswith("application/json")
    assert response.headers["cache-control"] == "public, max-age=300"
    document = json.loads(response.body)
    origin = str(client.state["public_origin"])
    assert document == discovery_document(origin)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "key",
    [
        "authorization_endpoint",
        "jwks_uri",
        "revocation_endpoint",
        "token_endpoint",
        "userinfo_endpoint",
    ],
)
async def test_every_published_endpoint_exists(client: Client, key: str) -> None:
    document = discovery_document("http://testserver")
    path = urlsplit(str(document[key])).path

    response = await client.get(path)

    # 405 for POST-only /token, 401 for /userinfo without a token, 200 or
    # a page otherwise: never 404.
    assert response.status != 404
