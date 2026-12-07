"""Contrato HTTP para suspender e reativar conexões locais."""

from collections.abc import AsyncIterator
from datetime import datetime, timezone
from uuid import UUID

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from fall.api.main import create_app
from fall.application.connections import (
    ConnectionEnvironment,
    ConnectionPersistenceError,
    ConnectionStatus,
    PluggyConnection,
)
from fall.application.ownership import OwnerScope
from fall.config import Environment, Settings


pytestmark = pytest.mark.anyio
_USER_ID = UUID("92a9fef1-e43f-44b9-b1ce-25eb270e8027")
_OTHER_USER_ID = UUID("cf56ba84-f311-4624-aecf-86a0dd6a84e1")
_CONNECTION_ID = UUID("fdfe09e9-47ef-4b44-9b0a-e7a2d7f225a9")
_EXTERNAL_ITEM_ID = UUID("77cb95a6-172d-440b-bfe4-21af598d7ea7")
_NOW = datetime(2026, 12, 7, 12, tzinfo=timezone.utc)


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture
def app() -> FastAPI:
    return create_app(Settings(Environment.TEST))


@pytest.fixture
async def client(app: FastAPI) -> AsyncIterator[AsyncClient]:
    async with AsyncClient(transport=ASGITransport(app), base_url="http://test") as http:
        yield http


def _connection(
    *,
    connection_id: UUID = _CONNECTION_ID,
    user_id: UUID = _USER_ID,
    status: ConnectionStatus = ConnectionStatus.ACTIVE,
) -> PluggyConnection:
    return PluggyConnection(
        id=connection_id,
        user_id=user_id,
        external_item_id=_EXTERNAL_ITEM_ID,
        environment=ConnectionEnvironment.SANDBOX,
        status=status,
        created_at=_NOW,
        updated_at=_NOW,
    )


class _ConnectionRepository:
    def __init__(self, connections: list[PluggyConnection], failure=None) -> None:
        self.connections = connections
        self.failure = failure
        self.updated: list[tuple[UUID, OwnerScope, ConnectionStatus]] = []

    def associate(self, _connection: PluggyConnection) -> None:
        raise AssertionError("O endpoint de estado não pode associar conexões")

    def list_for_owner(self, owner: OwnerScope) -> list[PluggyConnection]:
        return [connection for connection in self.connections if connection.user_id == owner.user_id]

    def get_for_owner(
        self, connection_id: UUID, owner: OwnerScope
    ) -> PluggyConnection | None:
        return next(
            (
                connection
                for connection in self.connections
                if connection.id == connection_id and connection.user_id == owner.user_id
            ),
            None,
        )

    def set_status_for_owner(
        self,
        connection_id: UUID,
        owner: OwnerScope,
        status: ConnectionStatus,
        updated_at: datetime,
    ) -> PluggyConnection | None:
        self.updated.append((connection_id, owner, status))
        if self.failure:
            raise self.failure
        connection = self.get_for_owner(connection_id, owner)
        if connection is None:
            return None
        if connection.status == status:
            return connection
        updated = PluggyConnection(
            id=connection.id,
            user_id=connection.user_id,
            external_item_id=connection.external_item_id,
            environment=connection.environment,
            status=status,
            created_at=connection.created_at,
            updated_at=updated_at,
        )
        self.connections[self.connections.index(connection)] = updated
        return updated


def _authenticated(monkeypatch) -> dict[str, str]:
    monkeypatch.setattr("fall.api.authentication._authenticate", lambda _token, _settings: _USER_ID)
    return {"Authorization": "Bearer session-sentinel"}


async def test_owner_can_suspend_and_reactivate_connection(
    app: FastAPI, client: AsyncClient, monkeypatch
) -> None:
    repository = _ConnectionRepository([_connection()])
    app.state.connection_repository = repository
    app.state.pluggy_item_reader = object()
    headers = _authenticated(monkeypatch)

    suspended = await client.patch(
        f"/v1/connections/{_CONNECTION_ID}",
        json={"status": "suspended"},
        headers=headers,
    )
    reactivated = await client.patch(
        f"/v1/connections/{_CONNECTION_ID}",
        json={"status": "active"},
        headers=headers,
    )

    assert suspended.status_code == reactivated.status_code == 200
    assert suspended.headers["cache-control"] == "no-store"
    assert suspended.json()["status"] == "suspended"
    assert reactivated.json()["status"] == "active"
    assert set(suspended.json()) == {"id", "environment", "status", "created_at", "updated_at"}
    assert str(_EXTERNAL_ITEM_ID) not in suspended.text + reactivated.text
    assert repository.updated == [
        (_CONNECTION_ID, OwnerScope(_USER_ID), ConnectionStatus.SUSPENDED),
        (_CONNECTION_ID, OwnerScope(_USER_ID), ConnectionStatus.ACTIVE),
    ]


async def test_setting_current_status_is_idempotent(
    app: FastAPI, client: AsyncClient, monkeypatch
) -> None:
    app.state.connection_repository = _ConnectionRepository([_connection()])

    response = await client.patch(
        f"/v1/connections/{_CONNECTION_ID}",
        json={"status": "active"},
        headers=_authenticated(monkeypatch),
    )

    assert response.status_code == 200
    assert response.json()["updated_at"] == "2026-12-07T12:00:00Z"


async def test_foreign_connection_is_not_found(
    app: FastAPI, client: AsyncClient, monkeypatch
) -> None:
    repository = _ConnectionRepository([_connection(user_id=_OTHER_USER_ID)])
    app.state.connection_repository = repository

    response = await client.patch(
        f"/v1/connections/{_CONNECTION_ID}",
        json={"status": "suspended"},
        headers=_authenticated(monkeypatch),
    )

    assert response.status_code == 404
    assert repository.updated == [
        (_CONNECTION_ID, OwnerScope(_USER_ID), ConnectionStatus.SUSPENDED)
    ]


@pytest.mark.parametrize(
    "body",
    [
        {"status": "disabled"},
        {"status": "suspended", "external_item_id": str(_EXTERNAL_ITEM_ID)},
        {},
    ],
)
async def test_status_update_rejects_invalid_or_additional_fields(
    app: FastAPI, client: AsyncClient, monkeypatch, body: dict[str, str]
) -> None:
    repository = _ConnectionRepository([_connection()])
    app.state.connection_repository = repository

    response = await client.patch(
        f"/v1/connections/{_CONNECTION_ID}",
        json=body,
        headers=_authenticated(monkeypatch),
    )

    assert response.status_code == 422
    assert repository.updated == []


async def test_status_update_requires_a_session(app: FastAPI, client: AsyncClient) -> None:
    repository = _ConnectionRepository([_connection()])
    app.state.connection_repository = repository

    response = await client.patch(
        f"/v1/connections/{_CONNECTION_ID}", json={"status": "suspended"}
    )

    assert response.status_code == 401
    assert repository.updated == []


async def test_status_update_sanitizes_persistence_failure(
    app: FastAPI, client: AsyncClient, monkeypatch
) -> None:
    repository = _ConnectionRepository(
        [_connection()], failure=ConnectionPersistenceError("database-sentinel")
    )
    app.state.connection_repository = repository

    response = await client.patch(
        f"/v1/connections/{_CONNECTION_ID}",
        json={"status": "suspended"},
        headers=_authenticated(monkeypatch),
    )

    assert response.status_code == 500
    assert response.json()["error"]["code"] == "INTERNAL_ERROR"
    assert "database-sentinel" not in response.text
