"""Authlib's (synchronous) authorization server, wired to preloaded data.

The pattern from the spike (docs/adr/0003): the service loads what Authlib
will ask for *before* calling it, Authlib only reads that `Context` and
leaves new rows in it, and the service writes them afterwards. Nothing here
touches the database or HTTP types, so it is easy to test on its own.

Authlib has no type hints: its objects are `Any` in this module only, and
each subclass of an Authlib class carries one `type: ignore[misc]` for that
reason. Nothing of Authlib's leaks out of this module.

Three things Authlib does not enforce by default and we do (spike findings):
PKCE with S256 only, for every client and already at /authorize; the
request URL from our own origin (Authlib demands https, and behind the
proxy the app sees http); and only hashes of codes and tokens are stored.
"""

import uuid
from collections import defaultdict
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any  # Authlib is untyped; see the module docstring.

from authlib.oauth2 import AuthorizationServer, OAuth2Error, OAuth2Request
from authlib.oauth2.rfc6749 import (
    ClientMixin,
    InvalidRequestError,
    OAuth2Payload,
    grants,
)
from authlib.oauth2.rfc7636 import CodeChallenge
from authlib.oidc.core import OpenIDCode
from authlib.oidc.core.errors import ConsentRequiredError

from cloud.modules.identity.models import (
    ClientType,
    NewAuthorizationCode,
    OAuthClient,
)

SCOPES_SUPPORTED = ("openid", "profile", "email")
S256_LENGTH = 43
MAX_NONCE_LENGTH = 255  # as the database allows


@dataclass(frozen=True, slots=True)
class OAuthReply:
    """Authlib's answer, without HTTP types: the route turns it into one."""

    status: int
    body: Mapping[str, object] | str
    location: str | None  # where to send the browser, if anywhere


@dataclass(slots=True)
class Context:
    """Everything one request may read, loaded beforehand, plus its writes."""

    client: OAuthClient | None
    user_id: uuid.UUID | None = None
    auth_time: datetime | None = None
    nonce_in_use: bool = False
    new_codes: list[NewAuthorizationCode] = field(default_factory=list)


class OAuthRequest(OAuth2Request):  # type: ignore[misc]  # Authlib is untyped
    def __init__(
        self,
        *,
        method: str,
        uri: str,
        headers: Mapping[str, str],
        query: list[tuple[str, str]],
        form: list[tuple[str, str]],
        from_query: bool,
    ) -> None:
        """`uri` must start with our configured origin, never the Host header.

        `from_query` names where the OAuth parameters are: the query for
        /authorize (also when the consent form posts back), the body for
        /token. Never both, so one cannot stand in for the other.
        """
        super().__init__(method, uri, headers=dict(headers))
        self._args = dict(query)
        self._form = dict(form)
        self.payload = _Payload(query if from_query else form)

    @property
    def args(self) -> dict[str, str]:
        return self._args

    @property
    def form(self) -> dict[str, str]:
        return self._form


class _Payload(OAuth2Payload):  # type: ignore[misc]  # Authlib is untyped
    def __init__(self, items: list[tuple[str, str]]) -> None:
        # Every value is kept: Authlib refuses a repeated parameter.
        self._datalist: defaultdict[str, list[str]] = defaultdict(list)
        for key, value in items:
            self._datalist[key].append(value)
        self._data = {key: values[0] for key, values in self._datalist.items()}

    @property
    def data(self) -> dict[str, str]:
        return self._data

    @property
    def datalist(self) -> defaultdict[str, list[str]]:
        return self._datalist


class _Client(ClientMixin):  # type: ignore[misc]  # Authlib is untyped
    def __init__(self, client: OAuthClient) -> None:
        self.client = client

    def get_client_id(self) -> str:
        return self.client.client_id

    def get_default_redirect_uri(self) -> None:
        return None  # OIDC: the client must always name it

    def get_allowed_scope(self, scope: str | None) -> str | None:
        allowed = [s for s in (scope or "").split() if s in self.client.scopes]
        # OpenID Connect only: without "openid" there is no ID token to give,
        # so the request is refused (None: invalid_scope, to the client).
        return " ".join(allowed) if "openid" in allowed else None

    def check_redirect_uri(self, redirect_uri: str) -> bool:
        return redirect_uri in self.client.redirect_uris  # exact (RFC 9700)

    def check_client_secret(self, client_secret: str) -> bool:
        return False  # confidential clients follow with client management (G4)

    def check_endpoint_auth_method(self, method: str, endpoint: str) -> bool:
        return self.client.client_type is ClientType.PUBLIC and method == "none"

    def check_response_type(self, response_type: str) -> bool:
        return response_type == "code"

    def check_grant_type(self, grant_type: str) -> bool:
        return grant_type == "authorization_code"


class _AuthorizationCodeGrant(grants.AuthorizationCodeGrant):  # type: ignore[misc]  # untyped
    TOKEN_ENDPOINT_AUTH_METHODS = ["none"]

    def save_authorization_code(self, code: str, request: Any) -> None:
        context: Context = self.server.context
        client = context.client
        payload = request.payload.data
        # Checked before Authlib gets here; checked again, never assumed.
        if client is None or context.user_id is None or context.auth_time is None:
            raise InvalidRequestError("incomplete authorization context")
        context.new_codes.append(
            NewAuthorizationCode(
                code=code,
                client_id=client.id,
                user_id=context.user_id,
                redirect_uri=payload["redirect_uri"],
                scope=request.scope,
                nonce=payload["nonce"],
                code_challenge=payload["code_challenge"],
                auth_time=context.auth_time,
            )
        )


class _S256Only(CodeChallenge):  # type: ignore[misc]  # Authlib is untyped
    """PKCE with S256, required for every client and already at /authorize.

    Authlib's default accepts "plain" (and assumes it when no method is
    sent), and with required=True only checks at the token endpoint, for
    public clients. RFC 9700 and our spec want S256 always.
    """

    DEFAULT_CODE_CHALLENGE_METHOD = "S256"
    SUPPORTED_CODE_CHALLENGE_METHOD = ["S256"]
    CODE_CHALLENGE_METHODS = {"S256": CodeChallenge.CODE_CHALLENGE_METHODS["S256"]}

    def validate_code_challenge(self, grant: Any, redirect_uri: str) -> None:
        data = grant.request.payload.data
        challenge = data.get("code_challenge") or ""
        # S256 is base64url of a SHA-256: always exactly 43 characters.
        if len(challenge) != S256_LENGTH or data.get("code_challenge_method") != "S256":
            raise InvalidRequestError("PKCE with S256 is required")
        super().validate_code_challenge(grant, redirect_uri)


class _OpenID(OpenIDCode):  # type: ignore[misc]  # Authlib is untyped
    def __init__(self, context: Context) -> None:
        super().__init__(require_nonce=True)
        self.context = context

    def validate_openid_authorization_request(
        self, grant: Any, redirect_uri: str
    ) -> None:
        nonce = grant.request.payload.data.get("nonce") or ""
        if len(nonce) > MAX_NONCE_LENGTH:
            raise InvalidRequestError("nonce is too long")
        super().validate_openid_authorization_request(grant, redirect_uri)

    def exists_nonce(self, nonce: str, request: Any) -> bool:
        # A nonce seen again in a live code is a replayed request.
        return self.context.nonce_in_use


class _Server(AuthorizationServer):  # type: ignore[misc]  # Authlib is untyped
    """One per request: the context it reads is never shared."""

    def __init__(self, context: Context) -> None:
        super().__init__(scopes_supported=list(SCOPES_SUPPORTED))
        self.context = context
        self.register_grant(
            _AuthorizationCodeGrant, [_S256Only(required=True), _OpenID(context)]
        )

    def query_client(self, client_id: str) -> _Client | None:
        client = self.context.client
        if client is None or client.client_id != client_id:
            return None
        return _Client(client)

    def create_oauth2_request(self, request: OAuthRequest) -> OAuthRequest:
        return request  # already built by the caller

    def handle_response(
        self, status_code: int, payload: Any, headers: list[tuple[str, str]]
    ) -> OAuthReply:
        location = next((v for k, v in headers if k.lower() == "location"), None)
        return OAuthReply(status=status_code, body=payload, location=location)

    def send_signal(self, name: str, *args: Any, **kwargs: Any) -> None:
        pass  # the service audits what happened, from the outcome


@dataclass(frozen=True, slots=True)
class PendingAuthorization:
    """A valid /authorize request, waiting for the user's decision."""

    _server: _Server
    _grant: Any
    _request: OAuthRequest

    @property
    def scope(self) -> tuple[str, ...]:
        """What the client will get: asked for, and allowed to this client."""
        return tuple(str(self._request.scope or "").split())

    @property
    def silent(self) -> bool:
        """prompt=none: the client wants no page shown at all."""
        return self._request.payload.data.get("prompt") == "none"

    def decide(self, approved: bool) -> OAuthReply:
        reply: OAuthReply = self._server.create_authorization_response(
            self._request,
            grant_user=self._server.context.user_id if approved else None,
            grant=self._grant,
        )
        return reply

    def consent_required(self) -> OAuthReply:
        error = ConsentRequiredError(
            redirect_uri=self._grant.redirect_uri,
            state=self._request.payload.state,
        )
        reply: OAuthReply = self._server.handle_error_response(self._request, error)
        return reply


def check_authorization(
    context: Context, request: OAuthRequest
) -> PendingAuthorization | OAuthReply:
    """Validate an /authorize request: pending, or the error to answer with.

    An error has a `location` only if the redirect URI was valid for the
    client; otherwise it must be shown here, never redirected (RFC 6749 4.1.2.1).
    """
    server = _Server(context)
    try:
        grant = server.get_consent_grant(request, end_user=context.user_id)
    except OAuth2Error as error:
        reply: OAuthReply = server.handle_error_response(request, error)
        return reply
    return PendingAuthorization(server, grant, request)
