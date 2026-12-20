"""Recovery codes: generation and normalization; no SQL, no HTTP.

Each code is 16 symbols from Crockford's base32 alphabet (no I, L, O, U, so
nothing to confuse), 80 random bits. That is far too many to guess or to
brute-force from a leaked hash, so a plain SHA-256 is enough, as for the
session tokens.
"""

import hashlib
import secrets

ALPHABET = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"
CODE_COUNT = 10
SYMBOLS = 16
GROUP = 4


def new_codes() -> list[str]:
    return [_new_code() for _ in range(CODE_COUNT)]


def digest(typed: str) -> bytes | None:
    """The hash to look up, or None if `typed` cannot be a code at all."""
    normalized = typed.upper().replace("-", "").replace(" ", "")
    if len(normalized) != SYMBOLS or not set(normalized) <= set(ALPHABET):
        return None
    return hashlib.sha256(normalized.encode()).digest()


def _new_code() -> str:
    symbols = "".join(secrets.choice(ALPHABET) for _ in range(SYMBOLS))
    return "-".join(symbols[i : i + GROUP] for i in range(0, SYMBOLS, GROUP))
