"""Contrato HTTP das consultas de conexões no escopo do proprietário."""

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
    external_item_id: UUID = _EXTERNAL_ITEM_ID,
) -> PluggyConnection:
    return PluggyConnection(
        id=connection_id,
        user_id=user_id,
        external_item_id=external_item_id,
        environment=ConnectionEnvironment.SANDBOX,
        status=ConnectionStatus.ACTIVE,
        created_at=_NOW,
        updated_at=_NOW,
    )


class _ConnectionRepository:
    def __init__(self, connections: list[PluggyConnection], failure=None) -> None:
        self.connections = connections
        self.failure = failure
        self.listed_owners: list[OwnerScope] = []
        self.requested_connections: list[tuple[UUID, OwnerScope]] = []

    def list_for_owner(self, owner: OwnerScope) -> list[PluggyConnection]:
        self.listed_owners.append(owner)
        if self.failure:
            raise self.failure
        return [
            connection
            for connection in self.connections
            if connection.user_id == owner.user_id
        ]

    def get_for_owner(
        self, connection_id: UUID, owner: OwnerScope
    ) -> PluggyConnection | None:
        self.requested_connections.append((connection_id, owner))
        if self.failure:
            raise self.failure
        return next(
            (
                connection
                for connection in self.connections
                if connection.id == connection_id and connection.user_id == owner.user_id
            ),
            None,
        )


def _authenticated(monkeypatch) -> dict[str, str]:
    monkeypatch.setattr("fall.api.authentication._authenticate", lambda _token, _settings: _USER_ID)
    return {"Authorization": "Bearer session-sentinel"}


async def test_list_connections_is_owner_scoped_and_omits_external_item_id(
    app: FastAPI, client: AsyncClient, monkeypatch
) -> None:
    repository = _ConnectionRepository(
        [
            _connection(),
            _connection(
                connection_id=UUID("63b59c46-0f7b-4bde-9c53-d7880236261c"),
                user_id=_OTHER_USER_ID,
                external_item_id=UUID("e92d6af6-78ab-4570-a3c8-19db5fe4d7cb"),
            ),
        ]
    )
    app.state.connection_repository = repository

    response = await client.get("/v1/connections", headers=_authenticated(monkeypatch))

    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    assert response.json() == {
        "connections": [
            {
                "id": str(_CONNECTION_ID),
                "environment": "sandbox",
                "status": "active",
                "created_at": "2026-12-07T12:00:00Z",
                "updated_at": "2026-12-07T12:00:00Z",
            }
        ]
    }
    assert repository.listed_owners == [OwnerScope(_USER_ID)]
    assert str(_EXTERNAL_ITEM_ID) not in response.text
    assert str(UUID("e92d6af6-78ab-4570-a3c8-19db5fe4d7cb")) not in response.text


async def test_connection_detail_hides_other_owners_as_not_found(
    app: FastAPI, client: AsyncClient, monkeypatch
) -> None:
    repository = _ConnectionRepository([_connection(user_id=_OTHER_USER_ID)])
    app.state.connection_repository = repository

    response = await client.get(
        f"/v1/connections/{_CONNECTION_ID}",
        headers=_authenticated(monkeypatch),
    )

    assert response.status_code == 404
    assert response.headers["cache-control"] == "no-store"
    assert response.json()["error"]["code"] == "NOT_FOUND"
    assert repository.requested_connections == [(_CONNECTION_ID, OwnerScope(_USER_ID))]


async def test_connection_detail_returns_only_local_fields(
    app: FastAPI, client: AsyncClient, monkeypatch
) -> None:
    app.state.connection_repository = _ConnectionRepository([_connection()])

    response = await client.get(
        f"/v1/connections/{_CONNECTION_ID}",
        headers=_authenticated(monkeypatch),
    )

    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    assert set(response.json()) == {
        "id",
        "environment",
        "status",
        "created_at",
        "updated_at",
    }
    assert str(_EXTERNAL_ITEM_ID) not in response.text


async def test_connection_queries_require_a_session(app: FastAPI, client: AsyncClient) -> None:
    repository = _ConnectionRepository([_connection()])
    app.state.connection_repository = repository

    response = await client.get("/v1/connections")

    assert response.status_code == 401
    assert repository.listed_owners == []


async def test_connection_persistence_failure_is_sanitized(
    app: FastAPI, client: AsyncClient, monkeypatch
) -> None:
    repository = _ConnectionRepository([], failure=ConnectionPersistenceError("database-sentinel"))
    app.state.connection_repository = repository

    response = await client.get("/v1/connections", headers=_authenticated(monkeypatch))

    assert response.status_code == 500
    assert response.headers["cache-control"] == "no-store"
    assert response.json()["error"]["code"] == "INTERNAL_ERROR"
    assert "database-sentinel" not in response.text
