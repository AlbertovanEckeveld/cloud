"""Passkeys (WebAuthn): how this app uses the webauthn library; no SQL, no HTTP.

The protocol and every signature check are py_webauthn's. This module only
fixes the choices: discoverable passkeys with user verification (so a
passkey alone is two factors), no attestation, and our own origin only.
"""

import secrets
import uuid
from dataclasses import dataclass
from urllib.parse import urlsplit

from webauthn import (
    generate_authentication_options,
    generate_registration_options,
    options_to_json,
    verify_authentication_response,
    verify_registration_response,
)
from webauthn.helpers import parse_authentication_credential_json
from webauthn.helpers.exceptions import WebAuthnException
from webauthn.helpers.structs import (
    AttestationConveyancePreference,
    AuthenticatorSelectionCriteria,
    PublicKeyCredentialDescriptor,
    ResidentKeyRequirement,
    UserVerificationRequirement,
)

RP_NAME = "Cloud"
CHALLENGE_BYTES = 32
# A real response is a few KB at most; refuse anything far larger before
# parsing it.
MAX_RESPONSE_LENGTH = 16_384


class InvalidPasskeyError(Exception):
    """The device's response did not verify: wrong site, request or data."""


@dataclass(frozen=True, slots=True)
class RelyingParty:
    id: str  # the host name passkeys are bound to
    origin: str
    name: str = RP_NAME


@dataclass(frozen=True, slots=True)
class VerifiedPasskey:
    credential_id: bytes
    public_key: bytes
    sign_count: int


def relying_party(public_origin: str) -> RelyingParty:
    # config.py has already checked the origin's shape.
    host = urlsplit(public_origin).hostname or ""
    return RelyingParty(id=host, origin=public_origin)


def new_challenge() -> bytes:
    return secrets.token_bytes(CHALLENGE_BYTES)


def registration_options(
    rp: RelyingParty,
    *,
    user_id: uuid.UUID,
    username: str,
    display_name: str,
    challenge: bytes,
    exclude: list[bytes],
) -> str:
    """The options for navigator.credentials.create(), as JSON."""
    options = generate_registration_options(
        rp_id=rp.id,
        rp_name=rp.name,
        user_name=username,
        # A random id without personal data, as the spec asks.
        user_id=user_id.bytes,
        user_display_name=display_name,
        challenge=challenge,
        attestation=AttestationConveyancePreference.NONE,
        authenticator_selection=AuthenticatorSelectionCriteria(
            resident_key=ResidentKeyRequirement.REQUIRED,
            user_verification=UserVerificationRequirement.REQUIRED,
        ),
        # The device refuses to make a second passkey for the same account.
        exclude_credentials=[PublicKeyCredentialDescriptor(id=c) for c in exclude],
    )
    return str(options_to_json(options))


def verify_registration(
    rp: RelyingParty, response: str, challenge: bytes
) -> VerifiedPasskey:
    if len(response) > MAX_RESPONSE_LENGTH:
        raise InvalidPasskeyError
    try:
        verified = verify_registration_response(
            credential=response,
            expected_challenge=challenge,
            expected_rp_id=rp.id,
            expected_origin=rp.origin,
            require_user_verification=True,
        )
    except WebAuthnException:
        raise InvalidPasskeyError from None
    return VerifiedPasskey(
        credential_id=verified.credential_id,
        public_key=verified.credential_public_key,
        sign_count=verified.sign_count,
    )


def authentication_options(rp: RelyingParty, challenge: bytes) -> str:
    """Options for navigator.credentials.get(), as JSON.

    No list of allowed credentials: the device offers its own passkeys for
    this site, so the user types nothing and we reveal no accounts.
    """
    options = generate_authentication_options(
        rp_id=rp.id,
        challenge=challenge,
        user_verification=UserVerificationRequirement.REQUIRED,
    )
    return str(options_to_json(options))


def claimed_identity(response: str) -> tuple[bytes, bytes]:
    """(credential id, user handle) as the response claims them, unchecked.

    Only for looking up the stored passkey; verify_authentication proves
    the claim.
    """
    if len(response) > MAX_RESPONSE_LENGTH:
        raise InvalidPasskeyError
    try:
        credential = parse_authentication_credential_json(response)
    except WebAuthnException:
        raise InvalidPasskeyError from None
    user_handle = credential.response.user_handle
    if not user_handle:
        # A discoverable passkey always names its user; without it we
        # cannot check that the key belongs to that user.
        raise InvalidPasskeyError
    return credential.raw_id, user_handle


def verify_authentication(
    rp: RelyingParty, response: str, challenge: bytes, public_key: bytes
) -> int:
    """Check the signature, origin, challenge and verification; the new
    sign count.

    The sign count is compared by the caller, not here: the library would
    reject a clone with the same error as any bad response, and a clone
    deserves its own audit event.
    """
    try:
        verified = verify_authentication_response(
            credential=response,
            expected_challenge=challenge,
            expected_rp_id=rp.id,
            expected_origin=rp.origin,
            credential_public_key=public_key,
            credential_current_sign_count=0,
            require_user_verification=True,
        )
    except WebAuthnException:
        raise InvalidPasskeyError from None
    return int(verified.new_sign_count)
