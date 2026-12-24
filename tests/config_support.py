"""Configs for tests: fresh random keys, never one written in code."""

import base64
import secrets
import tempfile
from datetime import UTC, datetime
from functools import cache
from pathlib import Path
from zoneinfo import ZoneInfo

from cloud.core.config import Config, Environment, Secret
from cloud.modules.identity.oidc import signing_keys


def random_mfa_key() -> Secret:
    return Secret(base64.urlsafe_b64encode(secrets.token_bytes(32)).decode())


@cache
def signing_keys_for_tests() -> Path:
    """One directory with one fresh key per test run (generating takes a while)."""
    directory = Path(tempfile.mkdtemp(prefix="cloud-test-keys-"))  # mode 0700
    signing_keys.generate(directory, datetime.now(UTC))
    return directory


def make_config(
    database_url: Secret,
    *,
    environment: Environment = Environment.PRODUCTION,
    debug: bool = False,
    signing_keys_dir: Path | None = None,
) -> Config:
    return Config(
        environment=environment,
        debug=debug,
        database_url=database_url,
        mfa_key=random_mfa_key(),
        public_origin="http://localhost:8000",
        signing_keys_dir=signing_keys_dir or signing_keys_for_tests(),
        timezone=ZoneInfo("Europe/Amsterdam"),
    )
