"""Associação local de conexões após prova server-to-server."""

from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
from typing import Protocol
from uuid import UUID, uuid4

from fall.application.ports import Clock, ProviderItemReader
from fall.domain.time import as_utc


class ConnectionEnvironment(StrEnum):
    LIVE = "live"
    SANDBOX = "sandbox"


class ConnectionStatus(StrEnum):
    ACTIVE = "active"
    SUSPENDED = "suspended"


@dataclass(frozen=True)
class PluggyConnection:
    id: UUID
    user_id: UUID = field(repr=False)
    external_item_id: UUID = field(repr=False)
    environment: ConnectionEnvironment
    status: ConnectionStatus
    created_at: datetime
    updated_at: datetime


class ConnectionRepository(Protocol):
    """Persiste uma associação já verificada, respeitando unicidade do item."""

    def associate(self, connection: PluggyConnection) -> None: ...


class ConnectionAlreadyAssociated(RuntimeError):
    """O item já está associado no ambiente Pluggy correspondente."""


class ConnectionPersistenceError(RuntimeError):
    """Falha de persistência sem detalhes internos do PostgreSQL."""


class ConnectionVerificationFailed(RuntimeError):
    """O item não prova propriedade do usuário ou não é o conector esperado."""


class ConnectionStateConflict(RuntimeError):
    """O item ainda não está em estado final elegível para associação."""


def register_connection(
    external_item_id: UUID,
    user_id: UUID,
    *,
    items: ProviderItemReader,
    connections: ConnectionRepository,
    clock: Clock,
) -> PluggyConnection:
    """Valida a resposta do provedor antes de inserir a associação."""
    item = items.get_item(external_item_id)
    if (
        item.item_id != external_item_id
        or item.connector_id != 200
        or item.client_user_id != str(user_id)
        or not isinstance(item.is_sandbox, bool)
    ):
        raise ConnectionVerificationFailed()

    if item.status != "UPDATED" or item.execution_status not in {
        "SUCCESS",
        "PARTIAL_SUCCESS",
    }:
        raise ConnectionStateConflict()

    now = as_utc(clock.now())
    connection = PluggyConnection(
        id=uuid4(),
        user_id=user_id,
        external_item_id=external_item_id,
        environment=(
            ConnectionEnvironment.SANDBOX
            if item.is_sandbox
            else ConnectionEnvironment.LIVE
        ),
        status=ConnectionStatus.ACTIVE,
        created_at=now,
        updated_at=now,
    )
    connections.associate(connection)
    return connection
