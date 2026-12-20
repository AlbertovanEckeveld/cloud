"""Password policy and Argon2id hashing; no SQL, no HTTP.

Hashing uses argon2-cffi's defaults, the RFC 9106 low-memory profile:
Argon2id, 3 passes, 64 MiB, 4 lanes (about 50 ms per hash).
"""

import asyncio
import threading
import unicodedata
from functools import cache
from pathlib import Path

from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError

MIN_LENGTH = 12
MAX_LENGTH = 256
# Each hash takes 64 MiB: at most this many at once, so a burst of logins
# cannot exhaust memory. A threading semaphore, because the hashing itself
# runs in worker threads.
MAX_CONCURRENT_HASHES = 4

# Lowercased entries of MIN_LENGTH+ characters from SecLists (data/NOTICE).
# Regenerate the file if MIN_LENGTH is ever lowered.
COMMON_PASSWORDS_FILE = Path(__file__).parent / "data" / "common_passwords.txt"

_hasher = PasswordHasher()
_hash_slots = threading.BoundedSemaphore(MAX_CONCURRENT_HASHES)


def normalize(password: str) -> str:
    # NIST 800-63B: the same text typed differently (composed or decomposed
    # accents, full-width letters) must give the same password.
    return unicodedata.normalize("NFKC", password)


def policy_problem(password: str, *, username: str) -> str | None:
    """Why `password` is unacceptable, or None. No composition rules (NIST)."""
    normalized = normalize(password)
    if len(normalized) < MIN_LENGTH:
        return f"password must be at least {MIN_LENGTH} characters"
    if len(normalized) > MAX_LENGTH:
        return f"password must be at most {MAX_LENGTH} characters"
    if normalized.lower() == username.lower():
        return "password must not be the username"
    if normalized.lower() in _common_passwords():
        return "password is too common"
    return None


async def hash_password(password: str) -> str:
    return await asyncio.to_thread(_hash_limited, normalize(password))


async def verify_password(stored_hash: str, password: str) -> bool:
    try:
        return await asyncio.to_thread(
            _verify_limited, stored_hash, normalize(password)
        )
    except VerificationError, InvalidHashError:
        # A corrupt stored hash fails closed, like a wrong password.
        return False


async def verify_against_dummy(password: str) -> bool:
    """Spend the same time as a real check, for users that do not exist.

    Without it, "unknown user" answers faster than "wrong password", which
    tells an attacker which usernames exist.
    """
    await verify_password(_dummy_hash(), password)
    return False


async def prewarm() -> None:
    """Compute the dummy hash at startup, not during the first unknown login.

    Otherwise that first login would take twice as long and stand out.
    """
    await asyncio.to_thread(_dummy_hash)


def needs_rehash(stored_hash: str) -> bool:
    return _hasher.check_needs_rehash(stored_hash)


def _hash_limited(password: str) -> str:
    with _hash_slots:
        return _hasher.hash(password)


def _verify_limited(stored_hash: str, password: str) -> bool:
    with _hash_slots:
        return _hasher.verify(stored_hash, password)


@cache
def _dummy_hash() -> str:
    return _hasher.hash("dummy password, never assigned to anyone")


@cache
def _common_passwords() -> frozenset[str]:
    return frozenset(COMMON_PASSWORDS_FILE.read_text(encoding="utf-8").splitlines())
