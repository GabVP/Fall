"""Guarda de aplicação que protege novas leituras de conexões suspensas."""

from dataclasses import replace
from datetime import datetime, timezone
from uuid import UUID

import pytest

from fall.application.connection_reads import (
    ConnectionSuspended,
    read_from_active_connection,
)
from fall.application.connections import (
    ConnectionEnvironment,
    ConnectionNotFound,
    ConnectionStatus,
    PluggyConnection,
)
from fall.application.ownership import OwnerScope


_USER_ID = UUID("92a9fef1-e43f-44b9-b1ce-25eb270e8027")
_OTHER_USER_ID = UUID("cf56ba84-f311-4624-aecf-86a0dd6a84e1")
_CONNECTION_ID = UUID("fdfe09e9-47ef-4b44-9b0a-e7a2d7f225a9")
_NOW = datetime(2026, 12, 7, 12, tzinfo=timezone.utc)


def _connection(
    *, user_id: UUID = _USER_ID, status: ConnectionStatus = ConnectionStatus.ACTIVE
) -> PluggyConnection:
    return PluggyConnection(
        id=_CONNECTION_ID,
        user_id=user_id,
        external_item_id=UUID("77cb95a6-172d-440b-bfe4-21af598d7ea7"),
        environment=ConnectionEnvironment.SANDBOX,
        status=status,
        created_at=_NOW,
        updated_at=_NOW,
    )


class _ConnectionRepository:
    def __init__(self, connection: PluggyConnection | None) -> None:
        self.connection = connection
        self.owners: list[OwnerScope] = []

    def get_for_owner(
        self, connection_id: UUID, owner: OwnerScope
    ) -> PluggyConnection | None:
        self.owners.append(owner)
        if (
            self.connection is None
            or self.connection.id != connection_id
            or self.connection.user_id != owner.user_id
        ):
            return None
        return self.connection


def test_active_connection_invokes_the_read_with_verified_connection() -> None:
    connection = _connection()
    repository = _ConnectionRepository(connection)
    reads: list[PluggyConnection] = []

    result = read_from_active_connection(
        _CONNECTION_ID,
        OwnerScope(_USER_ID),
        connections=repository,
        read=lambda selected: reads.append(selected) or "synthetic-result",
    )

    assert result == "synthetic-result"
    assert reads == [connection]
    assert repository.owners == [OwnerScope(_USER_ID)]


def test_suspended_connection_does_not_invoke_the_read() -> None:
    repository = _ConnectionRepository(_connection(status=ConnectionStatus.SUSPENDED))
    reads: list[PluggyConnection] = []

    with pytest.raises(ConnectionSuspended):
        read_from_active_connection(
            _CONNECTION_ID,
            OwnerScope(_USER_ID),
            connections=repository,
            read=lambda connection: reads.append(connection),
        )

    assert reads == []


@pytest.mark.parametrize(
    "connection",
    [None, _connection(user_id=_OTHER_USER_ID)],
    ids=["missing", "foreign-owner"],
)
def test_missing_or_foreign_connection_does_not_invoke_the_read(
    connection: PluggyConnection | None,
) -> None:
    repository = _ConnectionRepository(connection)
    reads: list[PluggyConnection] = []

    with pytest.raises(ConnectionNotFound):
        read_from_active_connection(
            _CONNECTION_ID,
            OwnerScope(_USER_ID),
            connections=repository,
            read=lambda selected: reads.append(selected),
        )

    assert reads == []


def test_read_already_started_can_finish_but_the_next_read_is_blocked() -> None:
    repository = _ConnectionRepository(_connection())

    def finish_read(connection: PluggyConnection) -> str:
        repository.connection = replace(
            connection,
            status=ConnectionStatus.SUSPENDED,
            updated_at=_NOW.replace(hour=13),
        )
        return "completed-before-next-read"

    result = read_from_active_connection(
        _CONNECTION_ID,
        OwnerScope(_USER_ID),
        connections=repository,
        read=finish_read,
    )
    assert result == "completed-before-next-read"

    with pytest.raises(ConnectionSuspended):
        read_from_active_connection(
            _CONNECTION_ID,
            OwnerScope(_USER_ID),
            connections=repository,
            read=lambda _connection: pytest.fail("leitura suspensa foi iniciada"),
        )
