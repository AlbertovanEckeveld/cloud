import base64
import secrets
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from cloud.core.config import (
    Config,
    ConfigError,
    Environment,
    Secret,
    load_config,
    load_database_url,
)

DB_URL = "postgresql://user:pw-not-real@db.invalid:5432/app"
# Random per run: no key, not even a test one, is written in the code.
MFA_KEY = base64.urlsafe_b64encode(secrets.token_bytes(32)).decode()
# These have no safe default, so every valid config needs them.
ORIGIN = "https://cloud.example.org"
KEYS_DIR = "/srv/cloud/signing-keys"
REQUIRED = {
    "DATABASE_URL": DB_URL,
    "CLOUD_MFA_KEY": MFA_KEY,
    "CLOUD_PUBLIC_ORIGIN": ORIGIN,
    "CLOUD_SIGNING_KEYS_DIR": KEYS_DIR,
}


def test_defaults_are_production_without_debug() -> None:
    assert load_config(REQUIRED) == Config(
        environment=Environment.PRODUCTION,
        debug=False,
        database_url=Secret(DB_URL),
        mfa_key=Secret(MFA_KEY),
        public_origin=ORIGIN,
        signing_keys_dir=Path(KEYS_DIR),
        timezone=ZoneInfo("Europe/Amsterdam"),
    )


def test_reads_the_time_zone() -> None:
    config = load_config(REQUIRED | {"CLOUD_TIMEZONE": "America/New_York"})

    assert config.timezone == ZoneInfo("America/New_York")


@pytest.mark.parametrize(
    "value", ["", "Mars/Olympus", "../../etc/passwd", "/etc/localtime", "Europe/"]
)
def test_rejects_an_unknown_time_zone(value: str) -> None:
    with pytest.raises(ConfigError, match="CLOUD_TIMEZONE"):
        load_config(REQUIRED | {"CLOUD_TIMEZONE": value})


def test_reads_development_with_debug() -> None:
    config = load_config(REQUIRED | {"CLOUD_ENV": "development", "CLOUD_DEBUG": "true"})

    assert config.environment is Environment.DEVELOPMENT
    assert config.debug is True


def test_ignores_unrelated_variables() -> None:
    assert load_config(REQUIRED | {"HOME": "/home/x"}) == load_config(REQUIRED)


@pytest.mark.parametrize("value", ["prod", "Production", "", " development"])
def test_rejects_unknown_environment(value: str) -> None:
    with pytest.raises(ConfigError, match="CLOUD_ENV"):
        load_config(REQUIRED | {"CLOUD_ENV": value})


@pytest.mark.parametrize("value", ["yes", "1", "True", "", "false "])
def test_rejects_anything_but_true_or_false(value: str) -> None:
    with pytest.raises(ConfigError, match="CLOUD_DEBUG"):
        load_config(REQUIRED | {"CLOUD_ENV": "development", "CLOUD_DEBUG": value})


def test_refuses_debug_in_production() -> None:
    # Debug mode shows tracebacks to visitors; never allow it in production.
    with pytest.raises(ConfigError, match="CLOUD_DEBUG"):
        load_config(REQUIRED | {"CLOUD_DEBUG": "true"})


def test_requires_database_url() -> None:
    with pytest.raises(ConfigError, match="DATABASE_URL"):
        load_config({})


@pytest.mark.parametrize(
    "value",
    ["", "db.invalid:5432/app", "mysql://u:p@db.invalid/app", "postgresql:///app"],
)
def test_rejects_malformed_database_url(value: str) -> None:
    with pytest.raises(ConfigError, match="DATABASE_URL"):
        load_config({"DATABASE_URL": value})


def test_accepts_short_postgres_scheme() -> None:
    url = "postgres://u:p@db.invalid/app"

    assert load_config(REQUIRED | {"DATABASE_URL": url}).database_url.reveal() == url


def test_database_url_alone_needs_no_mfa_key() -> None:
    # Migrations and create-admin read only this: least privilege.
    assert load_database_url({"DATABASE_URL": DB_URL}).reveal() == DB_URL


def test_requires_mfa_key() -> None:
    with pytest.raises(ConfigError, match="CLOUD_MFA_KEY"):
        load_config({"DATABASE_URL": DB_URL})


@pytest.mark.parametrize(
    "value",
    [
        "",
        "not base64 at all!",
        base64.urlsafe_b64encode(secrets.token_bytes(16)).decode(),  # too short
        base64.urlsafe_b64encode(secrets.token_bytes(64)).decode(),  # too long
    ],
)
def test_rejects_an_mfa_key_that_is_not_32_bytes(value: str) -> None:
    with pytest.raises(ConfigError, match="CLOUD_MFA_KEY"):
        load_config(REQUIRED | {"CLOUD_MFA_KEY": value})


@pytest.mark.parametrize(
    "name",
    [
        "CLOUD_ENV",
        "DATABASE_URL",
        "CLOUD_MFA_KEY",
        "CLOUD_PUBLIC_ORIGIN",
        "CLOUD_TIMEZONE",
    ],
)
def test_error_message_does_not_echo_the_value(name: str) -> None:
    # A misplaced secret could end up in a variable; errors must not leak it.
    leaked = "s3cr3t-value-should-not-appear"

    with pytest.raises(ConfigError) as error:
        load_config(REQUIRED | {name: leaked})

    assert leaked not in str(error.value)


def test_config_repr_hides_the_database_password() -> None:
    # Config objects end up in logs and tracebacks; the URL holds a password.
    config = load_config(REQUIRED)

    assert "pw-not-real" not in repr(config)
    assert "pw-not-real" not in str(config)
    assert MFA_KEY not in repr(config)


def test_secret_hides_its_value_until_revealed() -> None:
    secret = Secret("hunter2")

    assert "hunter2" not in repr(secret)
    assert "hunter2" not in str(secret)
    assert f"{secret}" == "***"
    assert secret.reveal() == "hunter2"


def test_config_is_immutable() -> None:
    config = load_config(REQUIRED)

    with pytest.raises(AttributeError):
        config.debug = True  # type: ignore[misc]  # mutation is exactly what we test


def test_requires_public_origin() -> None:
    without = {k: v for k, v in REQUIRED.items() if k != "CLOUD_PUBLIC_ORIGIN"}

    with pytest.raises(ConfigError, match="CLOUD_PUBLIC_ORIGIN"):
        load_config(without)


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("https://cloud.example.org", "https://cloud.example.org"),
        ("https://cloud.example.org/", "https://cloud.example.org"),
        ("https://cloud.example.org:8443", "https://cloud.example.org:8443"),
        ("http://localhost:8000", "http://localhost:8000"),
    ],
)
def test_public_origin_is_normalized(value: str, expected: str) -> None:
    config = load_config(REQUIRED | {"CLOUD_PUBLIC_ORIGIN": value})

    assert config.public_origin == expected


@pytest.mark.parametrize(
    "value",
    [
        "",
        "cloud.example.org",
        "http://cloud.example.org",  # only localhost may be plain http
        "http://127.0.0.1:8000",  # passkeys need a name, not an IP address
        "https://cloud.example.org/app",
        "https://cloud.example.org?x=1",
        "https://user@cloud.example.org",
        "ftp://cloud.example.org",
    ],
)
def test_rejects_an_unsafe_public_origin(value: str) -> None:
    with pytest.raises(ConfigError, match="CLOUD_PUBLIC_ORIGIN"):
        load_config(REQUIRED | {"CLOUD_PUBLIC_ORIGIN": value})


def test_requires_the_signing_keys_directory() -> None:
    without = {k: v for k, v in REQUIRED.items() if k != "CLOUD_SIGNING_KEYS_DIR"}

    with pytest.raises(ConfigError, match="CLOUD_SIGNING_KEYS_DIR"):
        load_config(without)


@pytest.mark.parametrize("value", ["", "keys", "./keys", "../keys"])
def test_the_signing_keys_directory_must_be_absolute(value: str) -> None:
    # Relative would depend on where the server happens to be started.
    with pytest.raises(ConfigError, match="CLOUD_SIGNING_KEYS_DIR"):
        load_config(REQUIRED | {"CLOUD_SIGNING_KEYS_DIR": value})
