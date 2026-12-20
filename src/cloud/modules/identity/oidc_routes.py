"""OpenID Connect endpoints: HTTP only, the rules are in oidc_service.py."""

from starlette.exceptions import HTTPException
from starlette.requests import Request
from starlette.responses import JSONResponse, RedirectResponse, Response
from starlette.routing import Route

from cloud.core.auth import SESSION_COOKIE, CurrentUser, current_user
from cloud.core.db import Pool
from cloud.modules.identity import oidc_service
from cloud.modules.identity.oauth_server import OAuthReply, OAuthRequest
from cloud.modules.identity.signing_keys import SigningKeys
from cloud.modules.identity.web import checked_form, page, remember_return_path

# Short: clients refetch on an unknown kid, and a rotation should show soon.
JWKS_MAX_AGE = 300
# The query of /authorize; longer is not a real request.
MAX_QUERY_LENGTH = 4096
SCOPE_TEXT = {
    "openid": "Wie je bent (een vaste, anonieme code voor je account)",
    "profile": "Je naam en gebruikersnaam",
    "email": "Je e-mailadres",
}
DECISIONS = {"allow": True, "deny": False}
FORM_URLENCODED = "application/x-www-form-urlencoded"
# RFC 6749 5.1: a response with tokens must never be cached.
NO_STORE = {"Cache-Control": "no-store", "Pragma": "no-cache"}


async def jwks(request: Request) -> Response:
    keys: SigningKeys = request.state.signing_keys
    response = JSONResponse(keys.jwks(), media_type="application/jwk-set+json")
    response.headers["Cache-Control"] = f"public, max-age={JWKS_MAX_AGE}"
    return response


async def authorize(request: Request) -> Response:
    if len(request.url.query) > MAX_QUERY_LENGTH:
        return _error_page(request, 400)
    user = current_user(request)
    if user is None:
        response = RedirectResponse("/login", status_code=303)
        remember_return_path(response, f"/authorize?{request.url.query}")
        return response
    return await _authorize(request, user, decision=None)


async def authorize_decision(request: Request) -> Response:
    if len(request.url.query) > MAX_QUERY_LENGTH:
        return _error_page(request, 400)
    user = current_user(request)
    if user is None:
        return RedirectResponse("/login", status_code=303)
    form = await checked_form(request)
    decision = form.get("decision")
    if not isinstance(decision, str) or decision not in DECISIONS:
        return _error_page(request, 400)
    return await _authorize(request, user, decision=DECISIONS[decision])


async def _authorize(
    request: Request, user: CurrentUser, *, decision: bool | None
) -> Response:
    origin: str = request.state.public_origin
    oauth_request = OAuthRequest(
        method=request.method,
        # Our own origin, never the Host header (see oauth_server.py).
        uri=f"{origin}/authorize?{request.url.query}",
        headers=dict(request.headers),
        query=list(request.query_params.multi_items()),
        form=[],
        from_query=True,
    )
    pool: Pool = request.state.db_pool
    async with pool.connection() as conn:
        result = await oidc_service.authorize(
            conn,
            oauth_request,
            user_id=user.id,
            session_token=request.cookies.get(SESSION_COOKIE, ""),
            decision=decision,
        )
    if isinstance(result, oidc_service.ConsentNeeded):
        context = {
            "client_name": result.client_name,
            "scopes": [SCOPE_TEXT[s] for s in result.scope if s in SCOPE_TEXT],
            "query": request.url.query,
        }
        return page(request, "consent.html", context)
    return _reply(request, result)


async def token(request: Request) -> Response:
    """Called by the app itself, not a browser: no cookies, no CSRF token.

    The client proves itself with the PKCE verifier. Cross-site browser
    requests are refused by the origin check, on purpose: no CORS.
    """
    content_type = request.headers.get("content-type", "").partition(";")[0]
    if content_type.strip().lower() != FORM_URLENCODED:
        return _token_reply(OAuthReply(400, {"error": "invalid_request"}, None))
    form = await request.form(max_files=0, max_fields=10, max_part_size=4096)
    fields = [(k, v) for k, v in form.multi_items() if isinstance(v, str)]
    origin: str = request.state.public_origin
    oauth_request = OAuthRequest(
        method="POST",
        uri=f"{origin}/token",  # our own origin, never the Host header
        headers=dict(request.headers),
        query=[],
        form=fields,
        from_query=False,
    )
    pool: Pool = request.state.db_pool
    async with pool.connection() as conn:
        reply = await oidc_service.token(
            conn, oauth_request, keys=request.state.signing_keys, issuer=origin
        )
    return _token_reply(reply)


def _token_reply(reply: OAuthReply) -> Response:
    return JSONResponse(reply.body, status_code=reply.status, headers=NO_STORE)


def _reply(request: Request, reply: OAuthReply) -> Response:
    if reply.location is None:
        # Never redirected: the client or its redirect URI is not valid.
        return _error_page(request, reply.status)
    # A page instead of a 302: form-action 'self' also covers redirects
    # after a form post (the login and consent forms), so a browser may
    # block a redirect to the app. A meta refresh is a new navigation.
    return page(request, "oauth_redirect.html", {"location": reply.location})


def _error_page(request: Request, status_code: int) -> Response:
    if not 400 <= status_code < 500:
        raise HTTPException(status_code=500)
    return page(request, "oauth_error.html", {}, status_code=status_code)


routes = [
    Route("/jwks.json", jwks, methods=["GET"]),
    Route("/authorize", authorize, methods=["GET"]),
    Route("/authorize", authorize_decision, methods=["POST"]),
    Route("/token", token, methods=["POST"]),
]
