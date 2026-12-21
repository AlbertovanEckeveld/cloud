import pytest
from argon2 import PasswordHasher

from cloud.modules.identity.accounts import passwords

GOOD = "correct horse battery staple"


# --- policy -----------------------------------------------------------------


def test_a_long_uncommon_password_is_fine() -> None:
    assert passwords.policy_problem(GOOD, username="alice") is None


@pytest.mark.parametrize("password", ["short", "elevenchars", ""])
def test_rejects_passwords_under_12_characters(password: str) -> None:
    assert "at least 12" in str(passwords.policy_problem(password, username="alice"))


def test_rejects_passwords_over_256_characters() -> None:
    # Hashing cost does not depend much on length, but there is no reason to
    # accept megabytes of input.
    assert "at most 256" in str(passwords.policy_problem("x" * 257, username="alice"))


@pytest.mark.parametrize(
    "password", ["password1234", "PASSWORD1234", "iloveyou4ever", "123456789012"]
)
def test_rejects_common_passwords(password: str) -> None:
    assert "too common" in str(passwords.policy_problem(password, username="alice"))


def test_rejects_the_username_as_password() -> None:
    username = "alexander.the.great"

    problem = passwords.policy_problem("Alexander.The.Great", username=username)

    assert "username" in str(problem)


def test_length_counts_characters_after_normalization() -> None:
    # Twelve full-width letters normalize (NFKC) to twelve ASCII letters.
    assert (
        passwords.policy_problem("ｚｑｘｊｋｖｂｐｍｗｙｆ", username="alice") is None
    )


def test_no_composition_rules() -> None:
    # NIST 800-63B: length beats forced digits and symbols.
    assert (
        passwords.policy_problem("only lowercase words here", username="alice") is None
    )


# --- hashing ----------------------------------------------------------------


@pytest.mark.asyncio
async def test_hash_is_argon2id_and_verifies() -> None:
    stored = await passwords.hash_password(GOOD)

    assert stored.startswith("$argon2id$")
    assert GOOD not in stored
    assert await passwords.verify_password(stored, GOOD)
    assert not await passwords.verify_password(stored, GOOD + "!")


@pytest.mark.asyncio
async def test_equivalent_unicode_forms_verify() -> None:
    # "é" as one code point and as "e" + combining accent are the same text.
    stored = await passwords.hash_password("café au lait please")

    assert await passwords.verify_password(stored, "café au lait please")


@pytest.mark.asyncio
async def test_a_corrupt_stored_hash_fails_closed() -> None:
    assert not await passwords.verify_password("not-a-hash", GOOD)


@pytest.mark.asyncio
async def test_dummy_verification_never_succeeds() -> None:
    assert not await passwords.verify_against_dummy(GOOD)


@pytest.mark.asyncio
async def test_detects_hashes_made_with_old_parameters() -> None:
    weak = PasswordHasher(time_cost=1, memory_cost=8192, parallelism=1).hash(GOOD)

    assert passwords.needs_rehash(weak)
    assert not passwords.needs_rehash(await passwords.hash_password(GOOD))
