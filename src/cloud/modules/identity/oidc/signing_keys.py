"""Signing keys for ID tokens: one PEM file per kid, outside the database.

docs/adr/0003, decision 6. The newest key (kids are UTC timestamps, so the
name sorts by age) signs; every key in the directory is published in the
JWKS, so tokens signed before a rotation still verify until the old file is
removed.

Every check fails closed: the app does not start with a key that others
can read, a directory others can write (they could plant their own key), a
symlink, a misnamed file or a weak key. Errors name the file, never its
contents.

`make signing-key` creates a new key (run as the user the app runs as).
"""

import os
import re
import stat
import sys
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from cryptography.exceptions import UnsupportedAlgorithm
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from joserfc.jwk import KeySetSerialization, RSAKey

from cloud.core.config import ConfigError, load_signing_keys_dir

KID_FORMAT = "%Y%m%dT%H%M%SZ"
KID = re.compile(r"[0-9]{8}T[0-9]{6}Z")
NEW_KEY_BITS = 3072  # 2048 is the minimum; 3072 stays safe for longer
MIN_KEY_BITS = 2048
ALGORITHM = "RS256"


class SigningKeyError(Exception):
    """A missing, unsafe or unreadable signing key: the app must not start."""


@dataclass(frozen=True, slots=True)
class SigningKeys:
    active: RSAKey  # never log or show it: it holds the private key
    published: tuple[RSAKey, ...]

    def jwks(self) -> KeySetSerialization:
        """The public halves, as a JWK Set (RFC 7517)."""
        return {
            "keys": [
                key.as_dict(private=False, use="sig", alg=ALGORITHM)
                for key in self.published
            ]
        }


def load(directory: Path) -> SigningKeys:
    _check_directory(directory)
    keys = [_load_key(path) for path in sorted(directory.iterdir())]
    if not keys:
        raise SigningKeyError(
            f"no signing key in {directory}: create one with `make signing-key`"
        )
    return SigningKeys(active=keys[-1], published=tuple(keys))


def generate(directory: Path, now: datetime) -> str:
    """Write a new key to the directory; its kid. Never overwrites a file."""
    _check_directory(directory)
    kid = now.astimezone(UTC).strftime(KID_FORMAT)
    key = RSAKey.generate_key(NEW_KEY_BITS, private=True)
    pem = key.as_pem(private=True)
    try:
        # O_EXCL: refuse an existing file; 0600 from the first byte on.
        fd = os.open(
            directory / f"{kid}.pem", os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600
        )
    except FileExistsError:
        raise SigningKeyError(f"key {kid} exists already; try again") from None
    with os.fdopen(fd, "wb") as file:
        file.write(pem)
    return kid


def _check_directory(directory: Path) -> None:
    try:
        info = directory.lstat()
    except OSError:
        raise SigningKeyError(f"signing key directory {directory} is missing") from None
    if (
        not stat.S_ISDIR(info.st_mode)
        or info.st_uid != os.getuid()
        or info.st_mode & (stat.S_IWGRP | stat.S_IWOTH)
    ):
        raise SigningKeyError(
            f"{directory} must be a directory of the app's user that only it can write"
        )


def _load_key(path: Path) -> RSAKey:
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode):  # a symlink could point anywhere
        raise SigningKeyError(f"{path.name} is not a regular file")
    if path.suffix != ".pem" or not KID.fullmatch(path.stem):
        raise SigningKeyError(
            f"{path.name} does not belong here: only <kid>.pem, the kid a UTC"
            " time like 20261220T120000Z"
        )
    if info.st_uid != os.getuid() or info.st_mode & (stat.S_IRWXG | stat.S_IRWXO):
        raise SigningKeyError(
            f"{path.name} must belong to the app's user and be readable by it"
            " only (0600)"
        )
    try:
        private = serialization.load_pem_private_key(path.read_bytes(), password=None)
    except ValueError, TypeError, UnsupportedAlgorithm:
        private = None
    if not isinstance(private, rsa.RSAPrivateKey) or private.key_size < MIN_KEY_BITS:
        raise SigningKeyError(
            f"{path.name} must be an RSA private key of {MIN_KEY_BITS} bits or more"
        )
    return RSAKey.import_key(private, parameters={"kid": path.stem})


def main() -> int:
    try:
        kid = generate(load_signing_keys_dir(os.environ), datetime.now(UTC))
    except (ConfigError, SigningKeyError) as error:
        print(f"signing-key: {error}", file=sys.stderr)
        return 1
    print(f"created signing key {kid}; restart the app to sign with it")
    return 0


if __name__ == "__main__":
    sys.exit(main())
