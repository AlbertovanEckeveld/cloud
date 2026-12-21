"""TOTP helpers: secret encryption, code checks, enrollment URI and QR code."""

import uuid

import pyotp
import pytest

from cloud.modules.identity.mfa import totp
from config_support import random_mfa_key

USER = uuid.uuid7()
NOW = 1_800_000_000.0  # a fixed moment, so tests never straddle a step


def code_at(secret: str, moment: float) -> str:
    return pyotp.TOTP(secret).at(moment)


def test_new_secrets_are_long_and_unique() -> None:
    first, second = totp.new_secret(), totp.new_secret()

    assert len(first) == 32  # base32: 160 bits, as RFC 4226 recommends
    assert first != second


def test_encryption_round_trips() -> None:
    key, secret = random_mfa_key(), totp.new_secret()

    assert totp.decrypt(key, USER, totp.encrypt(key, USER, secret)) == secret


def test_ciphertext_hides_the_secret_and_differs_each_time() -> None:
    key, secret = random_mfa_key(), totp.new_secret()

    first, second = totp.encrypt(key, USER, secret), totp.encrypt(key, USER, secret)

    assert secret.encode() not in first
    assert first != second  # a fresh nonce every time


def test_ciphertext_of_one_user_is_useless_for_another() -> None:
    # A database writer copying alice's row to mallory must not get a working
    # secret: the user id is bound in as associated data.
    key = random_mfa_key()
    blob = totp.encrypt(key, USER, totp.new_secret())

    with pytest.raises(totp.UnreadableSecretError):
        totp.decrypt(key, uuid.uuid7(), blob)


def test_another_key_cannot_decrypt() -> None:
    blob = totp.encrypt(random_mfa_key(), USER, totp.new_secret())

    with pytest.raises(totp.UnreadableSecretError):
        totp.decrypt(random_mfa_key(), USER, blob)


@pytest.mark.parametrize("damage", ["flip", "truncate", "empty"])
def test_damaged_ciphertext_is_refused(damage: str) -> None:
    key = random_mfa_key()
    blob = totp.encrypt(key, USER, totp.new_secret())
    damaged = {
        "flip": blob[:-1] + bytes([blob[-1] ^ 1]),
        "truncate": blob[:10],
        "empty": b"",
    }[damage]

    with pytest.raises(totp.UnreadableSecretError):
        totp.decrypt(key, USER, damaged)


def test_the_current_code_matches_its_time_step() -> None:
    secret = totp.new_secret()

    assert totp.matching_step(secret, code_at(secret, NOW), NOW) == int(NOW) // 30


@pytest.mark.parametrize("offset", [-30, 30])
def test_one_step_of_clock_drift_is_accepted(offset: int) -> None:
    secret = totp.new_secret()

    step = totp.matching_step(secret, code_at(secret, NOW + offset), NOW)

    assert step == (int(NOW) + offset) // 30


@pytest.mark.parametrize("offset", [-90, -60, 60, 90])
def test_older_or_newer_codes_are_refused(offset: int) -> None:
    secret = totp.new_secret()

    assert totp.matching_step(secret, code_at(secret, NOW + offset), NOW) is None


def test_spaces_in_the_code_are_ignored() -> None:
    # Authenticator apps show "123 456"; people type it that way.
    secret = totp.new_secret()
    code = code_at(secret, NOW)

    assert totp.matching_step(secret, f" {code[:3]} {code[3:]} ", NOW) is not None


@pytest.mark.parametrize(
    "code", ["", "12345", "1234567", "abcdef", "１２３４５６", "12345\n", "-12345"]
)
def test_malformed_codes_are_refused(code: str) -> None:
    # Full-width digits pass str.isdigit(); only ASCII 0-9 is a code.
    assert totp.matching_step(totp.new_secret(), code, NOW) is None


def test_a_wrong_code_is_refused() -> None:
    secret = totp.new_secret()
    right = code_at(secret, NOW)
    wrong = f"{(int(right) + 1) % 1_000_000:06d}"

    assert totp.matching_step(secret, wrong, NOW) is None


def test_enrollment_uri_names_issuer_and_user() -> None:
    secret = totp.new_secret()

    uri = totp.enrollment_uri(secret, "alice")

    assert uri.startswith("otpauth://totp/")
    assert "alice" in uri
    assert f"secret={secret}" in uri
    assert "issuer=" in uri


def test_qr_code_is_plain_inline_svg() -> None:
    svg = totp.qr_svg(totp.enrollment_uri(totp.new_secret(), "alice"))

    assert svg.startswith("<svg")
    # Must fit the CSP: no scripts, no inline styles.
    assert "<script" not in svg
    assert "style=" not in svg


def test_qr_code_never_contains_the_data_as_markup() -> None:
    # routes.py inserts this SVG unescaped; that is only safe because the
    # data becomes shapes, never text.
    svg = totp.qr_svg('otpauth://totp/"><script>alert(1)</script>?secret=A')

    assert "script" not in svg
    assert "alert" not in svg
