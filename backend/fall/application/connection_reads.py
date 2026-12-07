"""Guarda de aplicação para leituras por uma conexão ativa."""

from collections.abc import Callable
from typing import TypeVar
from uuid import UUID

from fall.application.connections import (
    ConnectionNotFound,
    ConnectionRepository,
    ConnectionStatus,
    PluggyConnection,
)
from fall.application.ownership import OwnerScope


Result = TypeVar("Result")


class ConnectionSuspended(RuntimeError):
    """A leitura foi recusada porque a conexão está suspensa localmente."""


def read_from_active_connection(
    connection_id: UUID,
    owner: OwnerScope,
    *,
    connections: ConnectionRepository,
    read: Callable[[PluggyConnection], Result],
) -> Result:
    """Verifica proprietário/estado antes de iniciar uma leitura da conexão.

    Uma leitura já iniciada pode terminar se outra operação suspender a conexão;
    chamadas posteriores consultam o estado atualizado antes de chamar ``read``.
    """
    connection = connections.get_for_owner(connection_id, owner)
    if connection is None:
        raise ConnectionNotFound()
    if connection.status != ConnectionStatus.ACTIVE:
        raise ConnectionSuspended()
    return read(connection)
