"""Configuração consumida apenas pelo adaptador Pluggy."""

from dataclasses import dataclass, field

from pydantic import SecretStr

from fall.config import Settings
from fall.integrations.pluggy.errors import PluggyConfigurationError


@dataclass(frozen=True, repr=False)
class PluggyCredentials:
    client_id: str = field(repr=False)
    client_secret: SecretStr = field(repr=False)

    @classmethod
    def from_settings(cls, settings: Settings) -> "PluggyCredentials":
        client_id = settings.pluggy_client_id
        client_secret = settings.pluggy_client_secret
        if (
            client_id is None
            or not client_id.strip()
            or client_secret is None
            or not client_secret.get_secret_value().strip()
        ):
            raise PluggyConfigurationError("Credenciais de servidor da Pluggy não configuradas.")

        return cls(client_id=client_id, client_secret=client_secret)
