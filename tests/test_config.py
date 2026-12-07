"""Os quatro perfis operacionais são selecionados sem valores secretos."""

import pytest

from fall.config import Environment, load_settings


@pytest.mark.parametrize(
    ("name", "schema_enabled"),
    [
        ("development", True),
        ("test", True),
        ("staging", True),
        ("production", False),
    ],
)
def test_loads_an_explicit_environment(name: str, schema_enabled: bool) -> None:
    settings = load_settings({"FALL_ENVIRONMENT": name})

    assert settings.environment is Environment(name)
    assert settings.documentation.schema is schema_enabled


def test_missing_environment_fails_without_implicit_development() -> None:
    with pytest.raises(ValueError, match="FALL_ENVIRONMENT"):
        load_settings({})


def test_invalid_environment_is_not_echoed_in_error() -> None:
    with pytest.raises(ValueError) as error:
        load_settings({"FALL_ENVIRONMENT": "secret-sentinel"})

    assert "secret-sentinel" not in str(error.value)


def test_pluggy_credentials_are_loaded_without_being_exposed() -> None:
    client_id = "pluggy-client-id-sentinel"
    client_secret = "pluggy-client-secret-sentinel"

    settings = load_settings(
        {
            "FALL_ENVIRONMENT": "test",
            "FALL_PLUGGY_CLIENT_ID": client_id,
            "FALL_PLUGGY_CLIENT_SECRET": client_secret,
        }
    )

    assert settings.pluggy_client_id == client_id
    assert settings.pluggy_client_secret.get_secret_value() == client_secret
    assert client_id not in repr(settings)
    assert client_secret not in repr(settings)
