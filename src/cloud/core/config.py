"""Application configuration, read once from environment variables at startup.

Every value is validated here, so the rest of the code can trust `Config`.
Invalid configuration stops the app instead of falling back to a default.
"""

from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from urllib.parse import urlsplit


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


def load_config(environ: Mapping[str, str]) -> Config:
    """Build the config from `environ` (pass `os.environ` in production code).

    Defaults are the safe choice: production, debug off. DATABASE_URL has
    no safe default and is required.
    """
    environment = _parse_environment(environ.get("CLOUD_ENV", "production"))
    debug = _parse_bool("CLOUD_DEBUG", environ.get("CLOUD_DEBUG", "false"))
    if debug and environment is Environment.PRODUCTION:
        raise ConfigError("CLOUD_DEBUG must not be true when CLOUD_ENV is production")
    database_url = _parse_database_url(environ.get("DATABASE_URL", ""))
    return Config(environment=environment, debug=debug, database_url=database_url)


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
