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

import hashlib
import hmac
import secrets
import time
import uuid
from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any  # Authlib is untyped; see the module docstring.

from authlib.oauth2 import AuthorizationServer, OAuth2Error, OAuth2Request
from authlib.oauth2.rfc6749 import (
    ClientMixin,
    InvalidClientError,
    InvalidGrantError,
    InvalidRequestError,
    OAuth2Payload,
    grants,
)
from authlib.oauth2.rfc6749.util import extract_basic_authorization
from authlib.oauth2.rfc7009 import RevocationEndpoint
from authlib.oauth2.rfc7636 import CodeChallenge
from authlib.oidc.core import AuthorizationCodeMixin, OpenIDCode
from authlib.oidc.core.errors import ConsentRequiredError
from joserfc.jwk import RSAKey

from cloud.modules.identity.models import (
    AuthorizationCode,
    ClientType,
    NewAccessToken,
    NewAuthorizationCode,
    NewRefreshToken,
    OAuthClient,
    RefreshToken,
    Status,
    User,
)
from cloud.modules.identity.oidc.signing_keys import ALGORITHM

# groups: only for an app of an organization, and only that organization's.
SCOPES_SUPPORTED = ("openid", "profile", "email", "offline_access", "groups")
# Confidential clients: HTTP Basic only. client_secret_post is left out: a
# secret in the body is more easily logged, and the apps we know send Basic.
CLIENT_AUTH_METHODS = ("client_secret_basic", "none")
MAX_CLIENT_SECRET_LENGTH = 100  # ours are 43 characters
S256_LENGTH = 43
MAX_NONCE_LENGTH = 255  # as the database allows
CLAIMS_SUPPORTED = (
    "sub",
    "iss",
    "aud",
    "exp",
    "iat",
    "auth_time",
    "nonce",
    "at_hash",
    "name",
    "preferred_username",
    "email",
    "email_verified",
    "groups",
)
# Short: without refresh tokens (G3) the client asks again with prompt=none.
ACCESS_TOKEN_LIFETIME = timedelta(minutes=10)
# The client checks the ID token right away; it is not a session.
ID_TOKEN_LIFETIME = timedelta(minutes=5)
# A refresh token unused this long expires; a family ends after its lifetime
# whatever happens, and then the user logs in again.
REFRESH_IDLE_LIFETIME = timedelta(days=14)
REFRESH_FAMILY_LIFETIME = timedelta(days=30)


@dataclass(frozen=True, slots=True)
class OAuthReply:
    """Authlib's answer, without HTTP types: the route turns it into one."""

    status: int
    body: Mapping[str, object] | str
    location: str | None  # where to send the browser, if anywhere
    # WWW-Authenticate, after a failed client_secret_basic (RFC 6749 5.2).
    challenge: str | None = None


@dataclass(frozen=True, slots=True)
class IdTokenSigner:
    key: RSAKey  # the private key: never log or show it
    issuer: str


@dataclass(frozen=True, slots=True)
class Revocable:
    """A token found for /revoke: whose, and if a refresh token, its family."""

    client_id: uuid.UUID
    user_id: uuid.UUID
    family_id: uuid.UUID | None  # None: an access token, only it ends


@dataclass(slots=True)
class Context:
    """Everything one request may read, loaded beforehand, plus its writes."""

    client: OAuthClient | None
    # /authorize
    user_id: uuid.UUID | None = None
    auth_time: datetime | None = None
    nonce_in_use: bool = False
    new_codes: list[NewAuthorizationCode] = field(default_factory=list)
    # /token: the code is already taken out of the database; a refresh
    # token is locked, and only set if it may be used
    code: AuthorizationCode | None = None
    refresh: RefreshToken | None = None
    user: User | None = None
    signer: IdTokenSigner | None = None
    new_access_tokens: list[NewAccessToken] = field(default_factory=list)
    new_refresh_tokens: list[NewRefreshToken] = field(default_factory=list)
    # The user's groups in the client's organization, for the groups claim.
    user_groups: tuple[str, ...] = ()
    # A confidential client's secret, as stored: its SHA-256, in hex.
    client_secret_hash: str | None = None
    # /revoke: found by its hash beforehand; set to revoked if Authlib agrees
    revocable: Revocable | None = None
    revoked: Revocable | None = None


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
        super().__init__(method, uri, headers=_Headers(headers))
        self._args = dict(query)
        self._form = dict(form)
        self.payload = _Payload(query if from_query else form)

    @property
    def args(self) -> dict[str, str]:
        return self._args

    @property
    def form(self) -> dict[str, str]:
        return self._form

    @property
    def repeats_a_parameter(self) -> bool:
        return any(len(values) > 1 for values in self.payload.datalist.values())


class _Headers(dict[str, str]):
    """Header names ignore case (RFC 9110 5.1); Authlib asks for
    "Authorization", Starlette gives "authorization"."""

    def __init__(self, headers: Mapping[str, str]) -> None:
        super().__init__((name.lower(), value) for name, value in headers.items())

    def __getitem__(self, name: str) -> str:
        return super().__getitem__(name.lower())

    def __contains__(self, name: object) -> bool:
        return isinstance(name, str) and super().__contains__(name.lower())

    def get(self, name: str, default: Any = None) -> Any:  # dict's own signature
        return super().get(name.lower(), default)


def client_id_of(request: OAuthRequest) -> str:
    """Which client a /token or /revoke request is from: "" if unclear.

    In the Basic header (client_secret_basic) or the form (none). Both, for
    two different clients, is refused: the one checked must be the one used.
    """
    from_header, _ = extract_basic_authorization(request.headers)
    from_form = request.payload.data.get("client_id", "")
    if from_header is None:
        return from_form
    if from_form and from_form != from_header:
        return ""
    return str(from_header)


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
    def __init__(self, client: OAuthClient, secret_hash: str | None) -> None:
        self.client = client
        self.secret_hash = secret_hash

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
        if (
            self.client.client_type is not ClientType.CONFIDENTIAL
            or self.secret_hash is None
            or len(client_secret) > MAX_CLIENT_SECRET_LENGTH
        ):
            return False
        typed = hashlib.sha256(client_secret.encode()).hexdigest()
        return hmac.compare_digest(typed, self.secret_hash)

    def check_endpoint_auth_method(self, method: str, endpoint: str) -> bool:
        # One method per type: a confidential client can never fall back to
        # "none", so leaving the secret out is no way around it.
        if self.client.client_type is ClientType.CONFIDENTIAL:
            return method == "client_secret_basic"
        return method == "none"

    def check_response_type(self, response_type: str) -> bool:
        return response_type == "code"

    def check_grant_type(self, grant_type: str) -> bool:
        if grant_type == "refresh_token":
            return "offline_access" in self.client.scopes
        return grant_type == "authorization_code"


class _Code(AuthorizationCodeMixin):  # type: ignore[misc]  # Authlib is untyped
    def __init__(self, code: AuthorizationCode) -> None:
        self.code = code
        # Read by Authlib's PKCE check; only S256 is ever stored.
        self.code_challenge = code.code_challenge
        self.code_challenge_method = "S256"

    def get_redirect_uri(self) -> str:
        return self.code.redirect_uri

    def get_scope(self) -> str:
        return self.code.scope

    def get_nonce(self) -> str:
        return self.code.nonce

    def get_auth_time(self) -> int:
        return int(self.code.auth_time.timestamp())


class _AuthorizationCodeGrant(grants.AuthorizationCodeGrant):  # type: ignore[misc]  # untyped
    TOKEN_ENDPOINT_AUTH_METHODS = list(CLIENT_AUTH_METHODS)

    def query_authorization_code(self, code: str, client: _Client) -> _Code | None:
        # The service took it out of the database by the hash of this code.
        stored = self.server.context.code
        if stored is None or stored.client_id != client.client.id:
            return None
        return _Code(stored)

    def delete_authorization_code(self, authorization_code: _Code) -> None:
        pass  # already deleted, before Authlib was called

    def authenticate_user(self, authorization_code: _Code) -> User | None:
        user: User | None = self.server.context.user
        if (
            user is None
            or user.id != authorization_code.code.user_id
            or user.status is not Status.ACTIVE
        ):
            return None
        return user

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


class _Refresh:
    """What Authlib asks of a refresh token (duck-typed, no Authlib base)."""

    def __init__(self, token: RefreshToken) -> None:
        self.token = token

    def get_scope(self) -> str:
        return self.token.scope

    def check_client(self, client: _Client) -> bool:
        return client.client.id == self.token.client_id


class _RefreshTokenGrant(grants.RefreshTokenGrant):  # type: ignore[misc]  # untyped
    TOKEN_ENDPOINT_AUTH_METHODS = list(CLIENT_AUTH_METHODS)
    INCLUDE_NEW_REFRESH_TOKEN = True  # rotation: every use gives a new one

    def authenticate_refresh_token(self, refresh_token: str) -> _Refresh | None:
        # Found by the hash of this very token, and locked (see service.py).
        stored = self.server.context.refresh
        return None if stored is None else _Refresh(stored)

    def authenticate_user(self, refresh_token: _Refresh) -> User:
        user: User | None = self.server.context.user
        if (
            user is None
            or user.id != refresh_token.token.user_id
            or user.status is not Status.ACTIVE
        ):
            # Authlib would answer invalid_request; RFC 6749 5.2 says this.
            raise InvalidGrantError("the user cannot get tokens")
        return user

    def revoke_old_credential(self, refresh_token: _Refresh) -> None:
        pass  # marked used by the service, in the same transaction


class _RevocableToken:
    """What Authlib asks of a token to revoke (duck-typed, no Authlib base)."""

    def __init__(self, target: Revocable) -> None:
        self.target = target

    def check_client(self, client: _Client) -> bool:
        return client.client.id == self.target.client_id


class _Revocation(RevocationEndpoint):  # type: ignore[misc]  # Authlib is untyped
    CLIENT_AUTH_METHODS = list(CLIENT_AUTH_METHODS)

    def query_token(
        self, token_string: str, token_type_hint: str | None
    ) -> _RevocableToken | None:
        # Looked up by its hash beforehand, as access and as refresh token:
        # the hint is only a hint (RFC 7009 2.1).
        target = self.server.context.revocable
        return None if target is None else _RevocableToken(target)

    def revoke_token(self, token: _RevocableToken, request: OAuthRequest) -> None:
        self.server.context.revoked = token.target  # the service writes it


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

    # The ID token: Authlib builds the claims and signs with joserfc.

    def resolve_client_private_key(self, client: _Client) -> RSAKey:
        return self._signer().key

    def get_client_algorithm(self, client: _Client) -> str:
        return ALGORITHM

    def get_encode_header(self, client: _Client) -> dict[str, str]:
        return {"alg": ALGORITHM, "typ": "JWT", "kid": str(self._signer().key.kid)}

    def get_client_claims(self, client: _Client) -> dict[str, object]:
        now = int(time.time())
        return {
            "iss": self._signer().issuer,
            "aud": client.get_client_id(),
            "iat": now,
            "exp": now + int(ID_TOKEN_LIFETIME.total_seconds()),
        }

    def generate_user_info(self, user: User, scope: str) -> dict[str, object]:
        return user_claims(user, scope, self.context.user_groups)

    def _signer(self) -> IdTokenSigner:
        if self.context.signer is None:
            raise InvalidRequestError("no signing key")  # never: checked anyway
        return self.context.signer


def user_claims(
    user: User, scope: str, groups: Sequence[str] = ()
) -> dict[str, object]:
    """Only what the scope names: minimal claims (docs/identity-provider.md).

    `groups`: the user's groups in the client's organization, loaded by the
    caller; a list of names, as apps such as Proxmox expect.
    """
    scopes = scope.split()
    claims: dict[str, object] = {"sub": str(user.id)}
    if "profile" in scopes:
        claims["name"] = user.display_name
        claims["preferred_username"] = user.username
    if "email" in scopes and user.email is not None:
        claims["email"] = user.email
        claims["email_verified"] = False  # no mail server has ever checked it
    if "groups" in scopes:
        claims["groups"] = list(groups)
    return claims


def discovery_document(issuer: str) -> dict[str, object]:
    """OpenID Provider Metadata: only what is implemented (identity-provider.md)."""
    return {
        "issuer": issuer,
        "authorization_endpoint": f"{issuer}/authorize",
        "token_endpoint": f"{issuer}/token",
        "userinfo_endpoint": f"{issuer}/userinfo",
        "jwks_uri": f"{issuer}/jwks.json",
        "scopes_supported": list(SCOPES_SUPPORTED),
        "response_types_supported": ["code"],
        "response_modes_supported": ["query"],
        "grant_types_supported": ["authorization_code", "refresh_token"],
        "revocation_endpoint": f"{issuer}/revoke",
        "revocation_endpoint_auth_methods_supported": list(CLIENT_AUTH_METHODS),
        "subject_types_supported": ["public"],
        "id_token_signing_alg_values_supported": [ALGORITHM],
        "token_endpoint_auth_methods_supported": list(CLIENT_AUTH_METHODS),
        "code_challenge_methods_supported": ["S256"],
        "claims_supported": list(CLAIMS_SUPPORTED),
        # Not implemented; the spec's default for request_uri is true.
        "request_parameter_supported": False,
        "request_uri_parameter_supported": False,
        "claims_parameter_supported": False,
    }


def _bearer_token(
    grant_type: str,
    client: _Client,
    user: User | None = None,
    scope: str | None = None,
    expires_in: int | None = None,
    include_refresh_token: bool = True,
) -> dict[str, object]:
    # Opaque (docs/adr/0003): 256 random bits; only the hash is stored.
    token: dict[str, object] = {
        # The token type of RFC 6750, not a secret.
        "token_type": "Bearer",  # nosec B105
        "access_token": secrets.token_urlsafe(32),
        "expires_in": int(ACCESS_TOKEN_LIFETIME.total_seconds()),
        "scope": scope or "",
    }
    # A refresh token only for offline_access (OIDC Core 11), and on every
    # refresh a new one: the old one is then used up (rotation).
    offline = "offline_access" in (scope or "").split()
    if include_refresh_token and (grant_type == "refresh_token" or offline):
        token["refresh_token"] = secrets.token_urlsafe(32)
    return token


class _Server(AuthorizationServer):  # type: ignore[misc]  # Authlib is untyped
    """One per request: the context it reads is never shared."""

    def __init__(self, context: Context) -> None:
        super().__init__(scopes_supported=list(SCOPES_SUPPORTED))
        self.context = context
        self.register_grant(
            _AuthorizationCodeGrant, [_S256Only(required=True), _OpenID(context)]
        )
        self.register_grant(_RefreshTokenGrant)
        self.register_endpoint(_Revocation)
        self.register_token_generator("default", _bearer_token)

    def query_client(self, client_id: str) -> _Client | None:
        client = self.context.client
        if client is None or client.client_id != client_id:
            return None
        return _Client(client, self.context.client_secret_hash)

    def create_oauth2_request(self, request: OAuthRequest) -> OAuthRequest:
        return request  # already built by the caller

    def handle_response(
        self, status_code: int, payload: Any, headers: list[tuple[str, str]]
    ) -> OAuthReply:
        location = next((v for k, v in headers if k.lower() == "location"), None)
        challenge = next(
            (v for k, v in headers if k.lower() == "www-authenticate"), None
        )
        return OAuthReply(
            status=status_code, body=payload, location=location, challenge=challenge
        )

    def save_token(self, token: dict[str, Any], request: OAuthRequest) -> None:
        user: User = request.user
        client: OAuthClient = request.client.client
        family_id = None
        if "refresh_token" in token:
            new = self._new_refresh_token(token["refresh_token"], client, user)
            self.context.new_refresh_tokens.append(new)
            family_id = new.family_id
        self.context.new_access_tokens.append(
            NewAccessToken(
                token=token["access_token"],
                client_id=client.id,
                user_id=user.id,
                scope=token["scope"],
                family_id=family_id,
            )
        )

    def _new_refresh_token(
        self, value: str, client: OAuthClient, user: User
    ) -> NewRefreshToken:
        context = self.context
        if context.refresh is not None:  # rotation: same family, same scope
            family = context.refresh
            return NewRefreshToken(
                token=value,
                family_id=family.family_id,
                new_family=False,
                client_id=client.id,
                user_id=user.id,
                scope=family.scope,
                auth_time=family.auth_time,
            )
        if context.code is None:  # checked, never assumed
            raise InvalidRequestError("incomplete token context")
        return NewRefreshToken(
            token=value,
            family_id=uuid.uuid7(),
            new_family=True,
            client_id=client.id,
            user_id=user.id,
            scope=context.code.scope,
            auth_time=context.code.auth_time,
        )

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

    @property
    def consent_forced(self) -> bool:
        """prompt=consent: ask the user, even if they allowed it before."""
        return "consent" in str(self._request.payload.data.get("prompt", "")).split()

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


def issue_token(context: Context, request: OAuthRequest) -> OAuthReply:
    """Answer a /token request: the tokens, or the error (never redirected)."""
    server = _Server(context)
    if request.repeats_a_parameter:
        return _repeated(server, request)
    if _public_with_a_secret(context, request):
        return _two_methods(server, request)
    reply: OAuthReply = server.create_token_response(request)
    return reply


def revoke_token(context: Context, request: OAuthRequest) -> OAuthReply:
    """Answer a /revoke request; `context.revoked` says what to end."""
    server = _Server(context)
    if request.repeats_a_parameter:
        return _repeated(server, request)
    if _public_with_a_secret(context, request):
        return _two_methods(server, request)
    reply: OAuthReply = server.create_endpoint_response("revocation", request)
    return reply


def _repeated(server: _Server, request: OAuthRequest) -> OAuthReply:
    # RFC 6749 3.2. Authlib reads some values first-wins and others
    # last-wins, so a repeated one could stand in for the checked one.
    error = InvalidRequestError("a parameter is repeated")
    refused: OAuthReply = server.handle_error_response(request, error)
    return refused


def _public_with_a_secret(context: Context, request: OAuthRequest) -> bool:
    """A public client that sends a Basic header all the same.

    Authlib would ignore the header and accept the client as "none"; one
    request uses one method (RFC 6749 2.3), so it is refused instead.
    """
    client_id, _ = extract_basic_authorization(request.headers)
    client = context.client
    return client_id is not None and (
        client is None or client.client_type is ClientType.PUBLIC
    )


def _two_methods(server: _Server, request: OAuthRequest) -> OAuthReply:
    error = InvalidClientError("this client has no secret", status_code=401)
    refused: OAuthReply = server.handle_error_response(request, error)
    return refused
