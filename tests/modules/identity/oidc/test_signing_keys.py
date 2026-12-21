"""Signing keys for ID tokens: PEM files per kid, loaded and checked at startup."""

import os
from datetime import UTC, datetime
from pathlib import Path

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec, rsa
from joserfc import jwt
from joserfc.jwk import KeySet

from cloud.modules.identity.oidc import signing_keys
from cloud.modules.identity.oidc.signing_keys import SigningKeyError

NOW = datetime(2026, 12, 20, 12, 0, 0, tzinfo=UTC)


@pytest.fixture
def key_dir(tmp_path: Path) -> Path:
    directory = tmp_path / "keys"
    directory.mkdir(mode=0o700)
    return directory


def write_pem(directory: Path, name: str, pem: bytes, mode: int = 0o600) -> Path:
    path = directory / name
    path.write_bytes(pem)
    path.chmod(mode)
    return path


def rsa_pem(bits: int) -> bytes:
    key = rsa.generate_private_key(public_exponent=65537, key_size=bits)
    return key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    )


# --- generating -----------------------------------------------------------------


def test_a_new_key_is_rsa_3072_owner_only_and_named_by_time(key_dir: Path) -> None:
    kid = signing_keys.generate(key_dir, NOW)

    assert kid == "20261220T120000Z"
    path = key_dir / f"{kid}.pem"
    assert path.stat().st_mode & 0o777 == 0o600
    loaded = signing_keys.load(key_dir)
    assert loaded.active.kid == kid
    assert loaded.active.raw_value.key_size == signing_keys.NEW_KEY_BITS == 3072


def test_generating_never_overwrites_a_key(key_dir: Path) -> None:
    signing_keys.generate(key_dir, NOW)
    before = (key_dir / "20261220T120000Z.pem").read_bytes()

    with pytest.raises(SigningKeyError):
        signing_keys.generate(key_dir, NOW)

    assert (key_dir / "20261220T120000Z.pem").read_bytes() == before


# --- loading --------------------------------------------------------------------


def test_the_newest_key_signs_and_every_key_is_published(key_dir: Path) -> None:
    signing_keys.generate(key_dir, NOW)
    newer = signing_keys.generate(key_dir, NOW.replace(year=2027))

    loaded = signing_keys.load(key_dir)

    assert loaded.active.kid == newer
    kids = [k["kid"] for k in loaded.jwks()["keys"]]
    assert kids == ["20261220T120000Z", newer]


def test_the_jwks_holds_no_private_part(key_dir: Path) -> None:
    signing_keys.generate(key_dir, NOW)

    for key in signing_keys.load(key_dir).jwks()["keys"]:
        assert set(key) == {"kty", "kid", "use", "alg", "n", "e"}
        assert key["use"] == "sig" and key["alg"] == "RS256"


def test_a_token_signed_with_the_active_key_verifies_with_the_jwks(
    key_dir: Path,
) -> None:
    signing_keys.generate(key_dir, NOW)
    loaded = signing_keys.load(key_dir)
    header = {"alg": "RS256", "kid": loaded.active.kid or ""}
    token = jwt.encode(header, {"sub": "x"}, loaded.active)

    public = KeySet.import_key_set(loaded.jwks())
    assert jwt.decode(token, public, algorithms=["RS256"]).claims == {"sub": "x"}


@pytest.mark.parametrize(
    "setup",
    ["missing", "empty", "only_other_files"],
)
def test_without_a_key_the_app_does_not_start(key_dir: Path, setup: str) -> None:
    directory = key_dir / "nope" if setup == "missing" else key_dir
    if setup == "only_other_files":
        write_pem(key_dir, "README.txt", b"not a key")

    with pytest.raises(SigningKeyError):
        signing_keys.load(directory)


@pytest.mark.parametrize("mode", [0o640, 0o604, 0o644])
def test_a_key_others_can_read_is_refused(key_dir: Path, mode: int) -> None:
    write_pem(key_dir, "20261220T120000Z.pem", rsa_pem(2048), mode=mode)

    with pytest.raises(SigningKeyError, match="20261220T120000Z.pem"):
        signing_keys.load(key_dir)


def test_a_directory_others_can_write_is_refused(key_dir: Path) -> None:
    # Whoever can write there can plant their own signing key.
    signing_keys.generate(key_dir, NOW)
    key_dir.chmod(0o770)

    with pytest.raises(SigningKeyError):
        signing_keys.load(key_dir)


def test_keys_of_another_user_are_refused(
    key_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # That user could swap the key, whatever the permission bits say.
    signing_keys.generate(key_dir, NOW)
    real_uid = os.getuid()
    monkeypatch.setattr(os, "getuid", lambda: real_uid + 1)

    with pytest.raises(SigningKeyError):
        signing_keys.load(key_dir)


def test_a_symlinked_key_is_refused(key_dir: Path, tmp_path: Path) -> None:
    target = write_pem(tmp_path, "elsewhere.pem", rsa_pem(2048))
    (key_dir / "20261220T120000Z.pem").symlink_to(target)

    with pytest.raises(SigningKeyError):
        signing_keys.load(key_dir)


@pytest.mark.parametrize("name", ["key.pem", "2026-12-20.pem", "x" * 70 + ".pem"])
def test_a_badly_named_key_is_refused(key_dir: Path, name: str) -> None:
    # Refused, not skipped: the kid comes from the name, and a key file that
    # is silently ignored is a key nobody knows about.
    write_pem(key_dir, name, rsa_pem(2048))

    with pytest.raises(SigningKeyError):
        signing_keys.load(key_dir)


def test_a_small_rsa_key_is_refused(key_dir: Path) -> None:
    write_pem(key_dir, "20261220T120000Z.pem", rsa_pem(1024))

    with pytest.raises(SigningKeyError):
        signing_keys.load(key_dir)


def test_a_non_rsa_key_is_refused(key_dir: Path) -> None:
    pem = ec.generate_private_key(ec.SECP256R1()).private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    )
    write_pem(key_dir, "20261220T120000Z.pem", pem)

    with pytest.raises(SigningKeyError):
        signing_keys.load(key_dir)


def test_a_public_key_only_is_refused(key_dir: Path) -> None:
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = key.public_key().public_bytes(
        serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
    )
    write_pem(key_dir, "20261220T120000Z.pem", pem)

    with pytest.raises(SigningKeyError):
        signing_keys.load(key_dir)


def test_garbage_is_refused_without_echoing_it(key_dir: Path) -> None:
    write_pem(
        key_dir, "20261220T120000Z.pem", b"-----BEGIN PRIVATE KEY-----\nsecretjunk"
    )

    with pytest.raises(SigningKeyError) as caught:
        signing_keys.load(key_dir)

    assert "secretjunk" not in str(caught.value)


def test_generating_needs_a_safe_directory(key_dir: Path) -> None:
    key_dir.chmod(0o770)  # group-writable: someone else could plant a key

    with pytest.raises(SigningKeyError):
        signing_keys.generate(key_dir, NOW)


# --- make signing-key -----------------------------------------------------------


def test_the_command_creates_a_key_in_the_configured_directory(
    key_dir: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("CLOUD_SIGNING_KEYS_DIR", str(key_dir))

    assert signing_keys.main() == 0

    assert len(list(key_dir.glob("*.pem"))) == 1
    assert "BEGIN" not in capsys.readouterr().out  # the key is never printed


def test_the_command_fails_without_a_directory(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.delenv("CLOUD_SIGNING_KEYS_DIR", raising=False)

    assert signing_keys.main() == 1
    assert "CLOUD_SIGNING_KEYS_DIR" in capsys.readouterr().err
