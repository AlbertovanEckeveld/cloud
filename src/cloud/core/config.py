"""Application configuration, read once from environment variables at startup.

Every value is validated here, so the rest of the code can trust `Config`.
Invalid configuration stops the app instead of falling back to a default.
"""

import base64
import binascii
import ipaddress
import re
from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

KEY_BYTES = 32
DEFAULT_TIMEZONE = "Europe/Amsterdam"
# "Area/Location" or "Area/Location/Sub", or a single name such as "UTC".
_TIMEZONE_NAME = re.compile(r"[A-Za-z][A-Za-z0-9_+-]*(?:/[A-Za-z][A-Za-z0-9_+-]*){0,2}")


class ConfigError(Exception):
    """The environment holds a missing, malformed or unsafe setting."""


class Environment(StrEnum):
    DEVELOPMENT = "development"
    PRODUCTION = "production"


@dataclass(frozen=True, slots=True, repr=False)
class Secret:
    """A value that must not leak via print, repr, f-strings or logs.

    Only `reveal()` returns it, so every use of the real value is explicit
    and easy to find in a review.
    """

    _value: str

    def reveal(self) -> str:
        return self._value

    def __repr__(self) -> str:
        return "Secret('***')"

    def __str__(self) -> str:
        return "***"


@dataclass(frozen=True, slots=True)
class Config:
    environment: Environment
    debug: bool
    database_url: Secret
    # Encrypts MFA secrets at rest (AES-256-GCM): base64url of 32 bytes.
    mfa_key: Secret
    # Where users reach the app, e.g. https://cloud.example.org. Passkeys
    # are bound to its host name for good: decide it before anyone adds one.
    public_origin: str
    # The PEM files that sign ID tokens (one per kid); see
    # cloud.modules.identity.oidc.signing_keys for the checks on its contents.
    signing_keys_dir: Path
    # What "today" and "now" are for everyone (a daily note, {{datum}} in a
    # template): one zone for the installation, never a client's clock.
    timezone: ZoneInfo


@dataclass(frozen=True, slots=True)
class StorageConfig:
    # The S3 API of RustFS. Without a path: buckets go in the path
    # (path-style addressing), so a path here would shift every key.
    endpoint: str
    access_key: Secret
    secret_key: Secret


def load_config(environ: Mapping[str, str]) -> Config:
    """Build the config from `environ` (pass `os.environ` in production code).

    Defaults are the safe choice: production, debug off. DATABASE_URL has
    no safe default and is required.
    """
    environment = _parse_environment(environ.get("CLOUD_ENV", "production"))
    debug = _parse_bool("CLOUD_DEBUG", environ.get("CLOUD_DEBUG", "false"))
    if debug and environment is Environment.PRODUCTION:
        raise ConfigError("CLOUD_DEBUG must not be true when CLOUD_ENV is production")
    database_url = load_database_url(environ)
    mfa_key = _parse_key("CLOUD_MFA_KEY", environ.get("CLOUD_MFA_KEY", ""))
    public_origin = _parse_origin(environ.get("CLOUD_PUBLIC_ORIGIN", ""))
    signing_keys_dir = load_signing_keys_dir(environ)
    timezone = _parse_timezone(environ.get("CLOUD_TIMEZONE", DEFAULT_TIMEZONE))
    return Config(
        environment=environment,
        debug=debug,
        database_url=database_url,
        mfa_key=mfa_key,
        public_origin=public_origin,
        signing_keys_dir=signing_keys_dir,
        timezone=timezone,
    )


def load_database_url(environ: Mapping[str, str]) -> Secret:
    """Only DATABASE_URL, for commands that need nothing else (least privilege).

    Migrations and create-admin must not require, or see, the MFA key.
    """
    return _parse_database_url(environ.get("DATABASE_URL", ""))


def load_signing_keys_dir(environ: Mapping[str, str]) -> Path:
    """Only the key directory, for `make signing-key` (least privilege)."""
    # Absolute: a relative path would depend on where the server is started.
    path = Path(environ.get("CLOUD_SIGNING_KEYS_DIR", ""))
    if not path.is_absolute():
        raise ConfigError("CLOUD_SIGNING_KEYS_DIR must be an absolute path")
    return path


def load_storage_config(environ: Mapping[str, str]) -> StorageConfig:
    """Only the object storage settings (least privilege): kept apart from
    Config until a module stores files, so nothing else needs these keys."""
    environment = _parse_environment(environ.get("CLOUD_ENV", "production"))
    return StorageConfig(
        endpoint=_parse_storage_endpoint(
            environ.get("CLOUD_S3_ENDPOINT", ""), environment
        ),
        access_key=_required_secret("CLOUD_S3_ACCESS_KEY", environ),
        secret_key=_required_secret("CLOUD_S3_SECRET_KEY", environ),
    )


# Error messages name the variable but never echo its value: a secret pasted
# into the wrong variable must not end up in logs.


def _parse_environment(value: str) -> Environment:
    try:
        return Environment(value)
    except ValueError:
        allowed = ", ".join(e.value for e in Environment)
        raise ConfigError(f"CLOUD_ENV must be one of: {allowed}") from None


def _parse_bool(name: str, value: str) -> bool:
    if value == "true":
        return True
    if value == "false":
        return False
    raise ConfigError(f"{name} must be 'true' or 'false'")


def _parse_database_url(value: str) -> Secret:
    # Only the shape is checked here; whether the server accepts it shows at
    # the first connection.
    parts = urlsplit(value)
    if parts.scheme not in ("postgresql", "postgres") or not parts.hostname:
        raise ConfigError("DATABASE_URL must be a postgresql:// URL with a host")
    return Secret(value)


def _parse_key(name: str, value: str) -> Secret:
    # No default and no fallback: without the key, stored MFA secrets cannot
    # be read, and a made-up key would silently lock everyone out.
    try:
        decoded = base64.b64decode(value.encode("ascii"), altchars=b"-_", validate=True)
    except binascii.Error, UnicodeEncodeError:
        decoded = b""
    if len(decoded) != KEY_BYTES:
        raise ConfigError(
            f"{name} must be base64url of {KEY_BYTES} random bytes"
            " (generate: python -c 'import secrets, base64;"
            " print(base64.urlsafe_b64encode(secrets.token_bytes(32)).decode())')"
        )
    return Secret(value)


def _parse_timezone(value: str) -> ZoneInfo:
    # Only an IANA name ("Europe/Amsterdam"): zoneinfo reads a file by it, so
    # no path of any kind gets that far.
    message = "CLOUD_TIMEZONE must be a time zone name such as Europe/Amsterdam"
    if not _TIMEZONE_NAME.fullmatch(value):
        raise ConfigError(message)
    try:
        return ZoneInfo(value)
    except ZoneInfoNotFoundError, ValueError:
        raise ConfigError(message) from None


def _parse_origin(value: str) -> str:
    # https only, except plain http for localhost (browsers treat that as
    # secure too). An IP address is refused: passkeys need a host name.
    message = (
        "CLOUD_PUBLIC_ORIGIN must be https://<host>[:port] (http only for"
        " localhost), without path, query or user name"
    )
    parts = urlsplit(value)
    if (
        not parts.hostname
        or parts.path not in ("", "/")
        or parts.query
        or parts.fragment
        or parts.username is not None
    ):
        raise ConfigError(message)
    is_local = parts.scheme == "http" and parts.hostname == "localhost"
    if parts.scheme != "https" and not is_local:
        raise ConfigError(message)
    if _is_ip_address(parts.hostname):
        raise ConfigError(message)
    return f"{parts.scheme}://{parts.netloc}"


def _parse_storage_endpoint(value: str, environment: Environment) -> str:
    # https, except in development: there plain http may go to a private IP
    # address (the dev server, over NetBird). Never to a host name, which
    # could resolve to anywhere.
    message = (
        "CLOUD_S3_ENDPOINT must be https://<host>[:port] (http only in"
        " development, to a private IP address), without path, query or"
        " user name"
    )
    parts = urlsplit(value)
    if (
        not parts.hostname
        or parts.path not in ("", "/")
        or parts.query
        or parts.fragment
        or parts.username is not None
    ):
        raise ConfigError(message)
    plain_but_private = (
        parts.scheme == "http"
        and environment is Environment.DEVELOPMENT
        and _is_private_ip_address(parts.hostname)
    )
    if parts.scheme != "https" and not plain_but_private:
        raise ConfigError(message)
    return f"{parts.scheme}://{parts.netloc}"


def _required_secret(name: str, environ: Mapping[str, str]) -> Secret:
    value = environ.get(name, "")
    if not value:
        raise ConfigError(f"{name} is required")
    return Secret(value)


def _is_private_ip_address(host: str) -> bool:
    # Not global: private ranges, loopback and NetBird's 100.64.0.0/10.
    try:
        return not ipaddress.ip_address(host).is_global
    except ValueError:
        return False


def _is_ip_address(host: str) -> bool:
    try:
        ipaddress.ip_address(host)
    except ValueError:
        return False
    return True
