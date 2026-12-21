"""The object storage settings: refused when missing, malformed or unsafe."""

import pytest

from cloud.core.config import ConfigError, StorageConfig, load_storage_config

ACCESS = "test-access-key"
SECRET = "test-secret-key-that-must-not-leak"


def environ(endpoint: str, env: str = "production", **extra: str) -> dict[str, str]:
    return {
        "CLOUD_ENV": env,
        "CLOUD_S3_ENDPOINT": endpoint,
        "CLOUD_S3_ACCESS_KEY": ACCESS,
        "CLOUD_S3_SECRET_KEY": SECRET,
        **extra,
    }


def test_https_is_accepted() -> None:
    config = load_storage_config(environ("https://s3.example.org:9000"))

    assert config == StorageConfig(
        endpoint="https://s3.example.org:9000",
        access_key=config.access_key,
        secret_key=config.secret_key,
    )
    assert config.access_key.reveal() == ACCESS
    assert config.secret_key.reveal() == SECRET


@pytest.mark.parametrize("host", ["100.105.5.250", "10.0.0.5", "127.0.0.1", "[::1]"])
def test_development_may_use_http_to_a_private_address(host: str) -> None:
    config = load_storage_config(environ(f"http://{host}:9000", env="development"))

    assert config.endpoint == f"http://{host}:9000"


@pytest.mark.parametrize(
    "endpoint",
    [
        "http://100.105.5.250:9000",  # production: https only
        "http://s3.example.org",  # a host name could resolve anywhere
    ],
)
def test_http_is_refused_in_production(endpoint: str) -> None:
    with pytest.raises(ConfigError, match="CLOUD_S3_ENDPOINT"):
        load_storage_config(environ(endpoint))


@pytest.mark.parametrize(
    "endpoint",
    [
        "http://8.8.8.8:9000",  # public, even in development
        "http://s3.example.org:9000",
        "",
        "ftp://10.0.0.5",
        "https://",
        "https://s3.example.org/bucket",  # a path would change every key
        "https://s3.example.org?x=1",
        "https://user:pw@s3.example.org",
    ],
)
def test_unsafe_or_malformed_endpoints_are_refused(endpoint: str) -> None:
    with pytest.raises(ConfigError, match="CLOUD_S3_ENDPOINT"):
        load_storage_config(environ(endpoint, env="development"))


@pytest.mark.parametrize("name", ["CLOUD_S3_ACCESS_KEY", "CLOUD_S3_SECRET_KEY"])
def test_the_keys_are_required(name: str) -> None:
    settings = environ("https://s3.example.org")
    del settings[name]

    with pytest.raises(ConfigError, match=name):
        load_storage_config(settings)


def test_the_secret_never_shows() -> None:
    config = load_storage_config(environ("https://s3.example.org"))

    assert SECRET not in repr(config)
    assert SECRET not in str(config)


def test_an_error_does_not_echo_the_value() -> None:
    # A secret pasted into the endpoint variable must not reach the log.
    with pytest.raises(ConfigError) as error:
        load_storage_config(environ(SECRET))

    assert SECRET not in str(error.value)
