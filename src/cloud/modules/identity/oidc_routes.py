"""OpenID Connect endpoints. For now only the JWKS; the rest follows in G2."""

from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from cloud.modules.identity.signing_keys import SigningKeys

# Short: clients refetch on an unknown kid, and a rotation should show soon.
JWKS_MAX_AGE = 300


async def jwks(request: Request) -> Response:
    keys: SigningKeys = request.state.signing_keys
    response = JSONResponse(keys.jwks(), media_type="application/jwk-set+json")
    response.headers["Cache-Control"] = f"public, max-age={JWKS_MAX_AGE}"
    return response


routes = [Route("/jwks.json", jwks, methods=["GET"])]
