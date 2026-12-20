"""Application configuration, read once from environment variables at startup.

Every value is validated here, so the rest of the code can trust `Config`.
Invalid configuration stops the app instead of falling back to a default.
"""

from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum


class ConfigError(Exception):
    """The environment holds a missing, malformed or unsafe setting."""


class Environment(StrEnum):
    DEVELOPMENT = "development"
    PRODUCTION = "production"


@dataclass(frozen=True, slots=True)
class Config:
    environment: Environment
    debug: bool


def load_config(environ: Mapping[str, str]) -> Config:
    """Build the config from `environ` (pass `os.environ` in production code).

    Defaults are the safe choice: production, debug off.
    """
    environment = _parse_environment(environ.get("CLOUD_ENV", "production"))
    debug = _parse_bool("CLOUD_DEBUG", environ.get("CLOUD_DEBUG", "false"))
    if debug and environment is Environment.PRODUCTION:
        raise ConfigError("CLOUD_DEBUG must not be true when CLOUD_ENV is production")
    return Config(environment=environment, debug=debug)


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
