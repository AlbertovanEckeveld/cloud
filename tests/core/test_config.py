import pytest

from cloud.core.config import Config, ConfigError, Environment, load_config


def test_defaults_are_production_without_debug() -> None:
    assert load_config({}) == Config(environment=Environment.PRODUCTION, debug=False)


def test_reads_development_with_debug() -> None:
    config = load_config({"CLOUD_ENV": "development", "CLOUD_DEBUG": "true"})

    assert config == Config(environment=Environment.DEVELOPMENT, debug=True)


def test_ignores_unrelated_variables() -> None:
    assert load_config({"HOME": "/home/x"}) == load_config({})


@pytest.mark.parametrize("value", ["prod", "Production", "", " development"])
def test_rejects_unknown_environment(value: str) -> None:
    with pytest.raises(ConfigError, match="CLOUD_ENV"):
        load_config({"CLOUD_ENV": value})


@pytest.mark.parametrize("value", ["yes", "1", "True", "", "false "])
def test_rejects_anything_but_true_or_false(value: str) -> None:
    with pytest.raises(ConfigError, match="CLOUD_DEBUG"):
        load_config({"CLOUD_ENV": "development", "CLOUD_DEBUG": value})


def test_refuses_debug_in_production() -> None:
    # Debug mode shows tracebacks to visitors; never allow it in production.
    with pytest.raises(ConfigError, match="CLOUD_DEBUG"):
        load_config({"CLOUD_DEBUG": "true"})


def test_error_message_does_not_echo_the_value() -> None:
    # A misplaced secret could end up in a variable; errors must not leak it.
    leaked = "s3cr3t-value-should-not-appear"

    with pytest.raises(ConfigError) as error:
        load_config({"CLOUD_ENV": leaked})

    assert leaked not in str(error.value)


def test_config_is_immutable() -> None:
    config = load_config({})

    with pytest.raises(AttributeError):
        config.debug = True  # type: ignore[misc]  # mutation is exactly what we test
