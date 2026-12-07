"""Credenciais só são exigidas quando o componente Pluggy é consumido."""

import pytest
from pydantic import SecretStr

from fall.config import load_settings
from fall.integrations.pluggy.configuration import PluggyCredentials
from fall.integrations.pluggy.errors import PluggyConfigurationError


@pytest.mark.parametrize(
    ("client_id", "client_secret"),
    [
        (None, None),
        ("pluggy-client-id-sentinel", None),
        (None, "pluggy-client-secret-sentinel"),
        ("", "pluggy-client-secret-sentinel"),
        ("   ", "pluggy-client-secret-sentinel"),
        ("pluggy-client-id-sentinel", ""),
        ("pluggy-client-id-sentinel", "   "),
    ],
    ids=[
        "both-missing",
        "secret-missing",
        "id-missing",
        "id-empty",
        "id-whitespace",
        "secret-empty",
        "secret-whitespace",
    ],
)
def test_incomplete_pluggy_credentials_fail_without_echoing_values(
    client_id: str | None, client_secret: str | None
) -> None:
    values = {"FALL_ENVIRONMENT": "test"}
    if client_id is not None:
        values["FALL_PLUGGY_CLIENT_ID"] = client_id
    if client_secret is not None:
        values["FALL_PLUGGY_CLIENT_SECRET"] = client_secret
    settings = load_settings(values)

    with pytest.raises(PluggyConfigurationError) as error:
        PluggyCredentials.from_settings(settings)

    assert "pluggy-client-id-sentinel" not in str(error.value)
    assert "pluggy-client-secret-sentinel" not in str(error.value)


def test_pluggy_credentials_are_redacted_from_the_consumer_configuration() -> None:
    client_id = "pluggy-client-id-sentinel"
    client_secret = "pluggy-client-secret-sentinel"
    settings = load_settings(
        {
            "FALL_ENVIRONMENT": "test",
            "FALL_PLUGGY_CLIENT_ID": client_id,
            "FALL_PLUGGY_CLIENT_SECRET": client_secret,
        }
    )

    credentials = PluggyCredentials.from_settings(settings)

    assert credentials.client_id == client_id
    assert credentials.client_secret.get_secret_value() == client_secret
    assert client_id not in repr(credentials)
    assert client_secret not in repr(credentials)
