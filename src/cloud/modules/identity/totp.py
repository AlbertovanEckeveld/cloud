"""TOTP (RFC 6238) for MFA: no SQL, no HTTP.

The protocol is PyOTP's and the encryption is `cryptography`'s AES-GCM; this
module only decides how they are used. Codes are 6 digits for 30-second
steps with SHA-1: the defaults every authenticator app supports.
"""

import base64
import hmac
import os
import re
import uuid

import pyotp
import segno
from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from cloud.core.config import Secret

ISSUER = "Cloud"
STEP_SECONDS = 30
# One step either way: a phone clock a little off still works, but a code
# stays usable for at most about 90 seconds.
ALLOWED_DRIFT = 1
NONCE_BYTES = 12
CODE = re.compile(r"[0-9]{6}", re.ASCII)


class UnreadableSecretError(Exception):
    """The stored secret cannot be decrypted: wrong key, user or damaged data."""


def new_secret() -> str:
    return pyotp.random_base32()


def encrypt(key: Secret, user_id: uuid.UUID, secret: str) -> bytes:
    """nonce + ciphertext. The user id is bound in as associated data, so a
    row copied to another account does not decrypt there."""
    nonce = os.urandom(NONCE_BYTES)
    return nonce + _cipher(key).encrypt(nonce, secret.encode(), user_id.bytes)


def decrypt(key: Secret, user_id: uuid.UUID, blob: bytes) -> str:
    nonce, ciphertext = blob[:NONCE_BYTES], blob[NONCE_BYTES:]
    if len(nonce) != NONCE_BYTES:
        raise UnreadableSecretError
    try:
        return _cipher(key).decrypt(nonce, ciphertext, user_id.bytes).decode()
    except InvalidTag:
        raise UnreadableSecretError from None


def matching_step(secret: str, code: str, now: float) -> int | None:
    """The time step `code` belongs to (within the allowed drift), or None.

    The caller stores the step, so the same code cannot be used twice.
    """
    typed = code.replace(" ", "")
    if not CODE.fullmatch(typed):
        return None
    generator = pyotp.TOTP(secret)
    current = int(now) // STEP_SECONDS
    matched = None
    for step in range(current - ALLOWED_DRIFT, current + ALLOWED_DRIFT + 1):
        # Constant-time compare, and no early return: the time taken does
        # not tell whether, or which step, matched.
        if hmac.compare_digest(generator.at(step * STEP_SECONDS), typed):
            matched = step
    return matched


def enrollment_uri(secret: str, username: str) -> str:
    return pyotp.TOTP(secret).provisioning_uri(name=username, issuer_name=ISSUER)


def qr_svg(uri: str) -> str:
    """Inline SVG without scripts or style attributes, so the CSP allows it."""
    return str(segno.make(uri, error="m").svg_inline(scale=4))


def _cipher(key: Secret) -> AESGCM:
    return AESGCM(base64.urlsafe_b64decode(key.reveal()))
