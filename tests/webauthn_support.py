"""A software authenticator, so tests can make real WebAuthn responses.

It plays the part of a phone or security key: it holds an EC P-256 key and
answers registration options the way a browser would pass them on. The
server side is checked by the webauthn library, never by this file.
"""

import base64
import hashlib
import json
import os
import struct
from dataclasses import dataclass, field

import cbor2
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec

FLAG_USER_PRESENT = 0x01
FLAG_USER_VERIFIED = 0x04
FLAG_ATTESTED_DATA = 0x40


def b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def from_b64url(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


@dataclass
class SoftAuthenticator:
    origin: str
    credential_id: bytes = field(default_factory=lambda: os.urandom(32))
    key: ec.EllipticCurvePrivateKey = field(
        default_factory=lambda: ec.generate_private_key(ec.SECP256R1())
    )
    sign_count: int = 0
    user_verified: bool = True

    def register(
        self,
        options_json: str,
        *,
        origin: str | None = None,
        challenge: bytes | None = None,
        rp_id: str | None = None,
    ) -> str:
        """The credential JSON a browser would send back (fmt "none").

        The keyword arguments let a test lie about one detail at a time.
        """
        options = json.loads(options_json)
        client_data = {
            "type": "webauthn.create",
            "challenge": b64url(challenge or from_b64url(options["challenge"])),
            "origin": origin or self.origin,
            "crossOrigin": False,
        }
        auth_data = self._auth_data(rp_id or options["rp"]["id"], attested=True)
        attestation = cbor2.dumps({"fmt": "none", "attStmt": {}, "authData": auth_data})
        return json.dumps(
            {
                "id": b64url(self.credential_id),
                "rawId": b64url(self.credential_id),
                "type": "public-key",
                "response": {
                    "clientDataJSON": b64url(json.dumps(client_data).encode()),
                    "attestationObject": b64url(attestation),
                    "transports": ["internal"],
                },
                "clientExtensionResults": {},
            }
        )

    def authenticate(
        self,
        options_json: str,
        user_handle: bytes,
        *,
        origin: str | None = None,
        challenge: bytes | None = None,
        rp_id: str | None = None,
        signing_key: ec.EllipticCurvePrivateKey | None = None,
        count_up: bool = True,
    ) -> str:
        """The assertion JSON a browser would send back for a login.

        `count_up=False` keeps the counter still (a synced passkey reports
        0, a cloned key repeats an old value).
        """
        options = json.loads(options_json)
        if count_up:
            self.sign_count += 1
        client_data = json.dumps(
            {
                "type": "webauthn.get",
                "challenge": b64url(challenge or from_b64url(options["challenge"])),
                "origin": origin or self.origin,
                "crossOrigin": False,
            }
        ).encode()
        auth_data = self._auth_data(rp_id or options["rpId"], attested=False)
        signed = auth_data + hashlib.sha256(client_data).digest()
        signature = (signing_key or self.key).sign(signed, ec.ECDSA(hashes.SHA256()))
        return json.dumps(
            {
                "id": b64url(self.credential_id),
                "rawId": b64url(self.credential_id),
                "type": "public-key",
                "response": {
                    "clientDataJSON": b64url(client_data),
                    "authenticatorData": b64url(auth_data),
                    "signature": b64url(signature),
                    "userHandle": b64url(user_handle),
                },
                "clientExtensionResults": {},
            }
        )

    def _auth_data(self, rp_id: str, *, attested: bool) -> bytes:
        flags = FLAG_USER_PRESENT
        if self.user_verified:
            flags |= FLAG_USER_VERIFIED
        data = hashlib.sha256(rp_id.encode()).digest()
        if attested:
            flags |= FLAG_ATTESTED_DATA
        data += bytes([flags]) + struct.pack(">I", self.sign_count)
        if attested:
            data += bytes(16)  # AAGUID: all zero, we ask for no attestation
            data += struct.pack(">H", len(self.credential_id)) + self.credential_id
            data += self._cose_public_key()
        return data

    def _cose_public_key(self) -> bytes:
        numbers = self.key.public_key().public_numbers()
        return cbor2.dumps(
            {
                1: 2,  # kty: EC2
                3: -7,  # alg: ES256
                -1: 1,  # crv: P-256
                -2: numbers.x.to_bytes(32, "big"),
                -3: numbers.y.to_bytes(32, "big"),
            }
        )
