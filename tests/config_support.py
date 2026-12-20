"""Configs for tests: a fresh random MFA key, never one written in code."""

import base64
import secrets

from cloud.core.config import Config, Environment, Secret


def random_mfa_key() -> Secret:
    return Secret(base64.urlsafe_b64encode(secrets.token_bytes(32)).decode())


def make_config(
    database_url: Secret,
    *,
    environment: Environment = Environment.PRODUCTION,
    debug: bool = False,
) -> Config:
    return Config(
        environment=environment,
        debug=debug,
        database_url=database_url,
        mfa_key=random_mfa_key(),
        public_origin="http://localhost:8000",
    )
