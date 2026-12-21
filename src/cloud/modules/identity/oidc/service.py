"""OpenID Connect: the rules around Authlib, with the database.

Loads what oauth_server.py will ask for, lets it decide, writes what it
produced, and audits the outcome, all in the caller's transaction. Codes
and tokens are stored only as hashes.
"""

import hashlib
import ipaddress
import re
import secrets
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import timedelta
from ipaddress import IPv4Address, IPv6Address
from urllib.parse import urlsplit

from psycopg import AsyncConnection
from psycopg.rows import TupleRow

from cloud.core.audit import AuditEvent, DetailValue, Outcome, record
from cloud.modules.identity.accounts import repo as accounts_repo
from cloud.modules.identity.admin.service import confirm_platform_admin
from cloud.modules.identity.common import authorize_platform
from cloud.modules.identity.errors import (
    IdentityError,
    InvalidInputError,
    NotAllowedError,
)
from cloud.modules.identity.models import (
    AppAccess,
    AuthorizationCode,
    ClientType,
    Group,
    OAuthClient,
    Organization,
    RefreshToken,
    Role,
    Status,
)
from cloud.modules.identity.oidc import repo
from cloud.modules.identity.oidc.oauth_server import (
    ACCESS_TOKEN_LIFETIME,
    MAX_NONCE_LENGTH,
    REFRESH_FAMILY_LIFETIME,
    REFRESH_IDLE_LIFETIME,
    SCOPES_SUPPORTED,
    Context,
    IdTokenSigner,
    OAuthReply,
    OAuthRequest,
    Revocable,
    check_authorization,
    client_id_of,
    issue_token,
    revoke_token,
    user_claims,
)
from cloud.modules.identity.oidc.signing_keys import SigningKeys
from cloud.modules.identity.organizations import repo as organizations_repo
from cloud.modules.identity.permissions import PlatformPermission, role_at_least

type Conn = AsyncConnection[TupleRow]

# Short-lived on purpose: the client exchanges it within seconds (RFC 9700).
CODE_LIFETIME = timedelta(seconds=60)
# A year: long enough not to nag, short enough to be asked again now and then.
CONSENT_LIFETIME = timedelta(days=365)
CLIENT_ID = re.compile(r"[A-Za-z0-9_-]{16,64}")
MAX_SESSION_TOKEN = 100
MAX_CODE_LENGTH = 100  # ours are 48 characters
MAX_ACCESS_TOKEN_LENGTH = 100  # ours are 43 characters
MAX_REFRESH_TOKEN_LENGTH = 100  # ours are 43 characters
MAX_REVOKE_TOKEN_LENGTH = 100  # an access or a refresh token
MAX_CLIENT_NAME = 100
MAX_REDIRECT_URIS = 10
MAX_REDIRECT_URI_LENGTH = 2000  # as the database allows
# Lowercase DNS labels only: the redirect URI is compared exactly, and
# look-alike or percent-encoded hosts have no place in a registration.
HOSTNAME = re.compile(
    r"[a-z0-9]([a-z0-9-]*[a-z0-9])?(\.[a-z0-9]([a-z0-9-]*[a-z0-9])?)*"
)
# RFC 8252 7.3 and 8.3: native apps on the loopback IP, never "localhost".
LOOPBACK = frozenset({"127.0.0.1", "::1"})


@dataclass(frozen=True, slots=True)
class ConsentNeeded:
    """Show the consent page: which app, and what it would get."""

    client_name: str
    scope: tuple[str, ...]


async def authorize(
    conn: Conn,
    request: OAuthRequest,
    *,
    user_id: uuid.UUID,
    session_token: str,
    decision: bool | None,
) -> ConsentNeeded | OAuthReply:
    """One /authorize request of a logged-in user.

    `decision` is None when the page is first opened, then True or False
    from the consent form. The whole request is validated again each time,
    so a decision can never apply to a request that was not checked.
    """
    if not session_token or len(session_token) > MAX_SESSION_TOKEN:
        raise NotAllowedError("not allowed")
    auth_time = await accounts_repo.session_started_at(conn, _digest(session_token))
    if auth_time is None:
        raise NotAllowedError("not allowed")
    data = request.payload.data
    client = await _client(conn, data.get("client_id", ""))
    nonce = data.get("nonce", "")
    nonce_in_use = (
        client is not None
        and 0 < len(nonce) <= MAX_NONCE_LENGTH
        and await repo.nonce_in_use(conn, client.id, nonce)
    )
    context = Context(
        client=client, user_id=user_id, auth_time=auth_time, nonce_in_use=nonce_in_use
    )
    pending = check_authorization(context, request)
    if isinstance(pending, OAuthReply):
        return pending
    if client is None:  # refused by check_authorization already; never trust that
        raise NotAllowedError("not allowed")
    if not await _may_use(conn, client, user_id):
        # Before consent and before any code: there is nothing to agree to.
        await _audit_access_denied(conn, client, user_id)
        return pending.decide(False)
    remembered = False
    if decision is None and not client.first_party:
        remembered = not pending.consent_forced and await _consent_covers(
            conn, user_id, client, pending.scope
        )
        if not remembered and pending.silent:
            return pending.consent_required()
        if not remembered:
            return ConsentNeeded(client_name=client.name, scope=pending.scope)
    # Past this point: a first-party app, a remembered consent, or a decision.
    approved = decision is not False
    reply = pending.decide(approved)
    if decision is True:
        await repo.save_consent(
            conn, user_id, client.id, " ".join(pending.scope), CONSENT_LIFETIME
        )
    elif decision is False:
        # Saying no to this request withdraws what was allowed before, too.
        await repo.delete_consent(conn, user_id, client.id)
    await repo.purge_authorization_codes(conn)
    for code in context.new_codes:
        await repo.insert_authorization_code(
            conn, code, _digest(code.code), CODE_LIFETIME
        )
    await record(
        conn,
        AuditEvent(
            action="identity.oauth_authorized" if approved else "identity.oauth_denied",
            outcome=Outcome.SUCCESS,
            actor_id=user_id,
            target_type="oauth_client",
            target_id=client.client_id,
            details={"scope": " ".join(pending.scope), "remembered": remembered},
        ),
    )
    return reply


async def _consent_covers(
    conn: Conn, user_id: uuid.UUID, client: OAuthClient, scope: tuple[str, ...]
) -> bool:
    allowed = await repo.get_consent_scope(conn, user_id, client.id)
    return allowed is not None and allowed >= set(scope)


async def token(
    conn: Conn, request: OAuthRequest, *, keys: SigningKeys, issuer: str
) -> OAuthReply:
    """One /token request: a code or a refresh token exchanged for tokens.

    A code is taken out of the database before any check, so a wrong
    verifier or redirect URI burns it: whoever tried it has it. A refresh
    token is locked and only marked used if new tokens are handed out; a
    second use ends its family. Both are only looked up for a known client,
    so a guess at the client cannot burn someone else's code.
    """
    client = code = refresh = user = refresh_hash = None
    owner: AuthorizationCode | RefreshToken | None = None
    shut_out = False
    groups: tuple[str, ...] = ()
    secret_hash = None
    if not request.repeats_a_parameter:  # refused by issue_token
        data = request.payload.data
        client = await _client(conn, client_id_of(request))
        secret_hash = await _secret_hash(conn, client)
        grant_type = data.get("grant_type")
        if client is not None and grant_type == "authorization_code":
            value = data.get("code", "")
            if 0 < len(value) <= MAX_CODE_LENGTH:
                code = await repo.take_authorization_code(conn, _digest(value))
        elif client is not None and grant_type == "refresh_token":
            value = data.get("refresh_token", "")
            if 0 < len(value) <= MAX_REFRESH_TOKEN_LENGTH:
                refresh_hash = _digest(value)
                refresh = await _usable_refresh_token(conn, client, refresh_hash)
        owner = code or refresh
        if owner is not None:
            user = await accounts_repo.get_user(conn, owner.user_id)
        if client is not None and user is not None:
            # Again at every exchange: someone may have left the organization.
            shut_out = not await _may_use(conn, client, user.id)
            if shut_out:
                user = None  # issue_token refuses: invalid_grant
            else:
                groups = await _groups_for(conn, client, user.id)
    context = Context(
        client=client,
        client_secret_hash=secret_hash,
        code=code,
        refresh=refresh,
        user=user,
        user_groups=groups,
        signer=IdTokenSigner(keys.active, issuer),
    )
    reply = issue_token(context, request)
    if reply.status == 200:  # stored only if handed out
        if refresh_hash is not None:
            await repo.mark_refresh_token_used(conn, refresh_hash)
        await _store_new_tokens(conn, context)
    if client is not None and owner is not None:
        if shut_out:
            if refresh is not None:  # joining again must not bring it back
                await repo.revoke_refresh_family(conn, refresh.family_id)
            await _audit_access_denied(conn, client, owner.user_id)
        await _audit_exchange(conn, client, owner, reply, refreshed=refresh is not None)
    return reply


async def _usable_refresh_token(
    conn: Conn, client: OAuthClient, token_hash: bytes
) -> RefreshToken | None:
    use = await repo.find_refresh_token(conn, token_hash)
    if use is None:
        return None
    if use.reused or use.token.client_id != client.id:
        # It leaked: the app or a thief holds a copy. End the family for both
        # (RFC 9700 4.14.2); the one who is right logs in again.
        await repo.revoke_refresh_family(conn, use.token.family_id)
        await record(
            conn,
            AuditEvent(
                action="identity.oauth_refresh_reused",
                outcome=Outcome.FAILURE,
                actor_id=use.token.user_id,
                target_type="oauth_client",
                target_id=client.client_id,
            ),
        )
        return None
    return use.token if use.live else None


async def _store_new_tokens(conn: Conn, context: Context) -> None:
    await repo.purge_access_tokens(conn)
    await repo.purge_refresh_families(conn)
    for new_refresh in context.new_refresh_tokens:
        if new_refresh.new_family:
            await repo.insert_refresh_family(conn, new_refresh, REFRESH_FAMILY_LIFETIME)
        await repo.insert_refresh_token(
            conn,
            new_refresh.family_id,
            _digest(new_refresh.token),
            REFRESH_IDLE_LIFETIME,
        )
    for new in context.new_access_tokens:  # after the family they belong to
        await repo.insert_access_token(
            conn, new, _digest(new.token), ACCESS_TOKEN_LIFETIME
        )


async def revoke(conn: Conn, request: OAuthRequest) -> OAuthReply:
    """One /revoke request (RFC 7009): end a token of the asking client.

    A refresh token ends its whole family, an access token only itself. An
    unknown token gets the same 200: the answer says nothing about it.
    """
    client = token_hash = secret_hash = None
    target: Revocable | None = None
    if not request.repeats_a_parameter:  # refused by revoke_token
        data = request.payload.data
        client = await _client(conn, client_id_of(request))
        secret_hash = await _secret_hash(conn, client)
        value = data.get("token", "")
        if client is not None and 0 < len(value) <= MAX_REVOKE_TOKEN_LENGTH:
            token_hash = _digest(value)
            target = await _revocable(conn, token_hash)
    context = Context(client=client, client_secret_hash=secret_hash, revocable=target)
    reply = revoke_token(context, request)
    revoked = context.revoked
    if revoked is not None and client is not None and token_hash is not None:
        if revoked.family_id is not None:
            await repo.revoke_refresh_family(conn, revoked.family_id)
        else:
            await repo.delete_access_token(conn, token_hash)
        await record(
            conn,
            AuditEvent(
                action="identity.oauth_token_revoked",
                outcome=Outcome.SUCCESS,
                actor_id=revoked.user_id,
                target_type="oauth_client",
                target_id=client.client_id,
                details={"kind": "access" if revoked.family_id is None else "refresh"},
            ),
        )
    return reply


async def _revocable(conn: Conn, token_hash: bytes) -> Revocable | None:
    access = await repo.get_access_token(conn, token_hash)
    if access is not None:
        return Revocable(access.client_id, access.user_id, family_id=None)
    found = await repo.find_refresh_token(conn, token_hash)
    if found is None:
        return None
    family = found.token
    return Revocable(family.client_id, family.user_id, family.family_id)


async def userinfo(conn: Conn, access_token: str) -> dict[str, object] | None:
    """The claims for a live access token of an active user; None otherwise.

    One answer for every refusal, so a caller learns nothing about why.
    """
    if not 0 < len(access_token) <= MAX_ACCESS_TOKEN_LENGTH:
        return None
    found = await repo.get_access_token(conn, _digest(access_token))
    # Only OpenID Connect tokens are issued; checked anyway.
    if found is None or "openid" not in found.scope.split():
        return None
    user = await accounts_repo.get_user(conn, found.user_id)
    if user is None or user.status is not Status.ACTIVE:
        return None
    client = await repo.get_oauth_client_by_id(conn, found.client_id)
    if client is None or not await _may_use(conn, client, user.id):
        return None
    return user_claims(user, found.scope, await _groups_for(conn, client, user.id))


async def _may_use(conn: Conn, client: OAuthClient, user_id: uuid.UUID) -> bool:
    """The client's rule: every account, or members from a minimum role."""
    if client.organization_id is None or client.minimum_role is None:
        # Both None is open; one of them alone (the database forbids it) is not.
        return client.organization_id is None and client.minimum_role is None
    role = await organizations_repo.get_role(conn, client.organization_id, user_id)
    if not role_at_least(role, client.minimum_role):
        return False
    return client.required_group_id is None or await organizations_repo.in_group(
        conn, client.organization_id, client.required_group_id, user_id
    )


async def _groups_for(
    conn: Conn, client: OAuthClient, user_id: uuid.UUID
) -> tuple[str, ...]:
    """The groups claim: only an app of an organization, only its groups."""
    if client.organization_id is None:
        return ()
    return tuple(
        await organizations_repo.group_names(conn, client.organization_id, user_id)
    )


async def _audit_access_denied(
    conn: Conn, client: OAuthClient, user_id: uuid.UUID
) -> None:
    await record(
        conn,
        AuditEvent(
            action="identity.oauth_access_denied",
            outcome=Outcome.DENIED,
            actor_id=user_id,
            target_type="oauth_client",
            target_id=client.client_id,
        ),
    )


async def list_app_access(conn: Conn, user_id: uuid.UUID) -> list[AppAccess]:
    """The apps with access to this user's account, for the user.

    One entry per app: its live refresh families and its remembered consent
    together, so that one "withdraw" ends both.
    """
    apps = {a.client_id: a for a in await repo.list_app_access(conn, user_id)}
    for consent in await repo.list_consents(conn, user_id):
        held = apps.get(consent.client_id)
        apps[consent.client_id] = (
            consent
            if held is None
            else replace(
                held,
                scope=held.scope | consent.scope,
                since=min(held.since, consent.since),
                consent_until=consent.consent_until,
            )
        )
    return sorted(apps.values(), key=lambda a: (a.client_name.lower(), a.client_id))


async def withdraw_app_access(
    conn: Conn,
    user_id: uuid.UUID,
    client_id: uuid.UUID,
    *,
    ip: IPv4Address | IPv6Address | None,
) -> None:
    """End one app's access to this user's own account.

    No password asked: it only takes access away. Nothing to end (an app
    without access, or no such app) is the same quiet answer.
    """
    ended = await repo.revoke_user_client_grants(conn, user_id, client_id)
    forgotten = await repo.delete_consent(conn, user_id, client_id)
    client = await repo.get_oauth_client_by_id(conn, client_id)
    if (ended == 0 and not forgotten) or client is None:
        return
    await record(
        conn,
        AuditEvent(
            action="identity.oauth_access_withdrawn",
            outcome=Outcome.SUCCESS,
            actor_id=user_id,
            target_type="oauth_client",
            target_id=client.client_id,
            ip=ip,
            details={"devices": ended, "consent": forgotten},
        ),
    )


class UnknownClientError(IdentityError):
    """No OAuth client with this id (for the admin pages)."""


@dataclass(frozen=True, slots=True)
class ClientCreated:
    client: OAuthClient
    # Shown once to the admin; never logged, so left out of repr.
    secret: str | None = field(repr=False)


async def create_client(
    conn: Conn,
    *,
    name: str,
    redirect_uris: Sequence[str],
    scopes: Sequence[str],
    first_party: bool,
    organization_id: uuid.UUID | None,
    minimum_role: Role | None,
    required_group_id: uuid.UUID | None = None,
    secret_hash: str | None = None,
    actor_id: uuid.UUID | None = None,
    ip: IPv4Address | IPv6Address | None = None,
) -> OAuthClient:
    """Register a client: public (PKCE only), or confidential with the hash
    of its secret (PKCE and the secret).

    Unchecked who asks: for the server's CLI. The admin page goes through
    admin_create_client.
    """
    client = OAuthClient(
        id=uuid.uuid7(),
        client_id=secrets.token_urlsafe(24),
        name=_check_client_name(name),
        client_type=ClientType.PUBLIC
        if secret_hash is None
        else ClientType.CONFIDENTIAL,
        redirect_uris=_check_redirect_uris(redirect_uris),
        scopes=_check_scopes(scopes),
        first_party=first_party,
        organization_id=organization_id,
        minimum_role=minimum_role,
        required_group_id=required_group_id,
    )
    await _check_access(
        conn, organization_id, minimum_role, required_group_id, client.scopes
    )
    await repo.insert_oauth_client(conn, client, secret_hash)
    await _audit_client(
        conn,
        "identity.oauth_client_created",
        client,
        actor_id,
        ip,
        {
            "first_party": first_party,
            "redirect_uris": len(redirect_uris),
            "client_type": client.client_type.value,
        },
    )
    return client


async def list_clients(conn: Conn, actor_id: uuid.UUID) -> list[OAuthClient]:
    await authorize_platform(conn, actor_id, PlatformPermission.CLIENTS_MANAGE)
    return await repo.list_oauth_clients(conn)


async def organizations_for_clients(
    conn: Conn, actor_id: uuid.UUID
) -> list[Organization]:
    """The organizations an app can be bound to, for the client pages."""
    await authorize_platform(conn, actor_id, PlatformPermission.CLIENTS_MANAGE)
    return await organizations_repo.list_organizations(conn)


async def groups_for_clients(conn: Conn, actor_id: uuid.UUID) -> list[Group]:
    """The groups an app can require, for the client pages."""
    await authorize_platform(conn, actor_id, PlatformPermission.CLIENTS_MANAGE)
    return await organizations_repo.list_all_groups(conn)


async def client_for_admin(
    conn: Conn, actor_id: uuid.UUID, id: uuid.UUID
) -> OAuthClient:
    # Authorized before the lookup: the answer must not tell which ids exist.
    await authorize_platform(conn, actor_id, PlatformPermission.CLIENTS_MANAGE)
    client = await repo.get_oauth_client_by_id(conn, id)
    if client is None:
        raise UnknownClientError
    return client


async def admin_create_client(
    conn: Conn,
    actor_id: uuid.UUID,
    *,
    name: str,
    redirect_uris: Sequence[str],
    scopes: Sequence[str],
    first_party: bool,
    organization_id: uuid.UUID | None,
    minimum_role: Role | None,
    required_group_id: uuid.UUID | None,
    confidential: bool,
    admin_password: str,
    ip: IPv4Address | IPv6Address | None,
) -> ClientCreated | None:
    """None if the password was wrong; a confidential client's secret is
    in the answer, and nowhere else ever again.

    The password again because a client decides where codes go: a stolen
    session must not be enough to send everyone's logins elsewhere.
    """
    await authorize_platform(conn, actor_id, PlatformPermission.CLIENTS_MANAGE)
    # Checked before the password, so a typo costs no attempt.
    _check_client_name(name)
    _check_redirect_uris(redirect_uris)
    await _check_access(
        conn, organization_id, minimum_role, required_group_id, _check_scopes(scopes)
    )
    if not await _confirmed(conn, actor_id, admin_password, ip):
        return None
    secret = _new_secret() if confidential else None
    client = await create_client(
        conn,
        name=name,
        redirect_uris=redirect_uris,
        scopes=scopes,
        first_party=first_party,
        organization_id=organization_id,
        minimum_role=minimum_role,
        required_group_id=required_group_id,
        secret_hash=None if secret is None else _secret_digest(secret),
        actor_id=actor_id,
        ip=ip,
    )
    return ClientCreated(client=client, secret=secret)


async def admin_rotate_secret(
    conn: Conn,
    actor_id: uuid.UUID,
    id: uuid.UUID,
    *,
    admin_password: str,
    ip: IPv4Address | IPv6Address | None,
) -> str | None:
    """A new secret for a confidential client; the old one stops at once.

    None if the password was wrong. Grants stay: a secret alone gets no
    tokens (PKCE and a code, or a refresh token, are needed as well).
    """
    client = await client_for_admin(conn, actor_id, id)
    if client.client_type is not ClientType.CONFIDENTIAL:
        raise InvalidInputError("only a confidential client has a secret")
    if not await _confirmed(conn, actor_id, admin_password, ip):
        return None
    secret = _new_secret()
    await repo.set_oauth_client_secret_hash(conn, id, _secret_digest(secret))
    await _audit_client(
        conn, "identity.oauth_client_secret_rotated", client, actor_id, ip
    )
    return secret


def _new_secret() -> str:
    return secrets.token_urlsafe(32)  # 256 random bits


def _secret_digest(secret: str) -> str:
    # 256 random bits need no slow hash (that is for passwords people pick);
    # Argon2 here would only make every /token call slow.
    return hashlib.sha256(secret.encode()).hexdigest()


async def admin_update_client(
    conn: Conn,
    actor_id: uuid.UUID,
    id: uuid.UUID,
    *,
    name: str,
    redirect_uris: Sequence[str],
    scopes: Sequence[str],
    first_party: bool,
    organization_id: uuid.UUID | None,
    minimum_role: Role | None,
    required_group_id: uuid.UUID | None,
    admin_password: str,
    ip: IPv4Address | IPv6Address | None,
) -> bool:
    """Everything but the client_id; False if the password was wrong.

    A stricter access rule needs no revoking here: it is checked again at
    every refresh and userinfo call.
    """
    current = await client_for_admin(conn, actor_id, id)
    changed = replace(
        current,
        name=_check_client_name(name),
        redirect_uris=_check_redirect_uris(redirect_uris),
        scopes=_check_scopes(scopes),
        first_party=first_party,
        organization_id=organization_id,
        minimum_role=minimum_role,
        required_group_id=required_group_id,
    )
    await _check_access(
        conn, organization_id, minimum_role, required_group_id, changed.scopes
    )
    if not await _confirmed(conn, actor_id, admin_password, ip):
        return False
    await repo.update_oauth_client(conn, changed)
    # A pending code may be for a redirect URI that was just removed.
    await repo.delete_client_authorization_codes(conn, id)
    narrowed = not current.scopes <= changed.scopes
    if narrowed:
        # Otherwise a refresh family keeps a scope the client no longer has.
        await repo.revoke_client_oauth_grants(conn, id)
        await repo.delete_client_consents(conn, id)
    await _audit_client(
        conn,
        "identity.oauth_client_updated",
        changed,
        actor_id,
        ip,
        {"scopes_narrowed": narrowed},
    )
    return True


async def admin_delete_client(
    conn: Conn,
    actor_id: uuid.UUID,
    id: uuid.UUID,
    *,
    admin_password: str,
    ip: IPv4Address | IPv6Address | None,
) -> bool:
    """Its codes and tokens go with it; False if the password was wrong."""
    client = await client_for_admin(conn, actor_id, id)
    if not await _confirmed(conn, actor_id, admin_password, ip):
        return False
    await repo.delete_oauth_client(conn, id)
    await _audit_client(conn, "identity.oauth_client_deleted", client, actor_id, ip)
    return True


async def _confirmed(
    conn: Conn,
    actor_id: uuid.UUID,
    admin_password: str,
    ip: IPv4Address | IPv6Address | None,
) -> bool:
    return await confirm_platform_admin(
        conn, actor_id, PlatformPermission.CLIENTS_MANAGE, admin_password, ip
    )


async def _audit_client(
    conn: Conn,
    action: str,
    client: OAuthClient,
    actor_id: uuid.UUID | None,
    ip: IPv4Address | IPv6Address | None,
    details: Mapping[str, DetailValue] | None = None,
) -> None:
    rule: dict[str, DetailValue] = {
        "organization": None
        if client.organization_id is None
        else str(client.organization_id),
        "minimum_role": None if client.minimum_role is None else client.minimum_role,
        "required_group": None
        if client.required_group_id is None
        else str(client.required_group_id),
    }
    await record(
        conn,
        AuditEvent(
            action=action,
            outcome=Outcome.SUCCESS,
            actor_id=actor_id,
            target_type="oauth_client",
            target_id=client.client_id,
            ip=ip,
            details={**(details or {}), **rule},
        ),
    )


async def _check_access(
    conn: Conn,
    organization_id: uuid.UUID | None,
    minimum_role: Role | None,
    required_group_id: uuid.UUID | None,
    scopes: frozenset[str],
) -> None:
    """Who may log in, and what the client may learn about groups."""
    if (organization_id is None) != (minimum_role is None):
        raise InvalidInputError("an organization needs a minimum role, and back")
    if organization_id is None:
        if required_group_id is not None or "groups" in scopes:
            # Groups belong to an organization: an app for everyone gets none.
            raise InvalidInputError("groups only for an app of an organization")
        return
    if not await organizations_repo.organization_exists(conn, organization_id):
        raise InvalidInputError("no such organization")
    if required_group_id is not None and (
        await organizations_repo.get_group(conn, organization_id, required_group_id)
        is None
    ):
        raise InvalidInputError("the group is not of this organization")


def _check_client_name(name: str) -> str:
    # Shown on the consent page: one plain line.
    if not name.strip() or len(name) > MAX_CLIENT_NAME or not name.isprintable():
        raise InvalidInputError("the name must be 1 to 100 printable characters")
    return name


def _check_scopes(scopes: Sequence[str]) -> frozenset[str]:
    if len(set(scopes)) != len(scopes) or not set(scopes) <= set(SCOPES_SUPPORTED):
        raise InvalidInputError(f"scopes must be distinct, out of {SCOPES_SUPPORTED}")
    if "openid" not in scopes:
        raise InvalidInputError("scopes must include openid")
    return frozenset(scopes)


def _check_redirect_uris(uris: Sequence[str]) -> tuple[str, ...]:
    if not 1 <= len(uris) <= MAX_REDIRECT_URIS or len(set(uris)) != len(uris):
        raise InvalidInputError("give 1 to 10 distinct redirect URIs")
    for uri in uris:
        if not _redirect_uri_allowed(uri):
            raise InvalidInputError(
                f"redirect URI not allowed: {uri!r} (https, or http on"
                " 127.0.0.1 or [::1]; no fragment, no user info)"
            )
    return tuple(uris)


def _redirect_uri_allowed(uri: str) -> bool:
    """https anywhere, or http on the loopback IP (RFC 6749 3.1.2, RFC 8252).

    Strict on purpose: the URI is where codes go, so anything a browser
    might read differently than we do (backslashes, odd hosts, user info,
    uppercase) is refused rather than interpreted.
    """
    if (
        not 0 < len(uri) <= MAX_REDIRECT_URI_LENGTH
        or not uri.isascii()
        or any(c.isspace() or not c.isprintable() for c in uri)
        or "\\" in uri
        or "#" in uri
    ):
        return False
    parts = urlsplit(uri)
    try:
        _ = parts.port  # raises on a port that is not a number in range
    except ValueError:
        return False
    host = parts.hostname or ""
    if (
        not uri.startswith(f"{parts.scheme}://")
        or parts.username is not None
        or parts.netloc != parts.netloc.lower()
    ):
        return False
    if parts.scheme == "http":
        return host in LOOPBACK
    return parts.scheme == "https" and (_is_ip(host) or bool(HOSTNAME.fullmatch(host)))


def _is_ip(host: str) -> bool:
    try:
        ipaddress.ip_address(host)
    except ValueError:
        return False
    return True


async def _secret_hash(conn: Conn, client: OAuthClient | None) -> str | None:
    if client is None or client.client_type is not ClientType.CONFIDENTIAL:
        return None
    return await repo.get_oauth_client_secret_hash(conn, client.id)


async def _client(conn: Conn, client_id: str) -> OAuthClient | None:
    if not CLIENT_ID.fullmatch(client_id):
        return None
    return await repo.get_oauth_client(conn, client_id)


async def _audit_exchange(
    conn: Conn,
    client: OAuthClient,
    grant: AuthorizationCode | RefreshToken,
    reply: OAuthReply,
    *,
    refreshed: bool,
) -> None:
    """Every use of a real code or refresh token: a refused one may be stolen."""
    issued = reply.status == 200
    body = reply.body if isinstance(reply.body, Mapping) else {}
    if not issued:
        action = "identity.oauth_token_refused"
    elif refreshed:
        action = "identity.oauth_token_refreshed"
    else:
        action = "identity.oauth_token_issued"
    details: dict[str, DetailValue] = (
        {"scope": grant.scope, "offline": "refresh_token" in body}
        if issued
        else {"error": str(body.get("error"))}
    )
    await record(
        conn,
        AuditEvent(
            action=action,
            outcome=Outcome.SUCCESS if issued else Outcome.FAILURE,
            actor_id=grant.user_id,
            target_type="oauth_client",
            target_id=client.client_id,
            details=details,
        ),
    )


def _digest(value: str) -> bytes:
    return hashlib.sha256(value.encode()).digest()
