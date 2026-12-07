"""Contrato HTTP da associação autenticada de itens Pluggy."""

from collections.abc import AsyncIterator
from uuid import UUID

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from fall.api.main import create_app
from fall.application.connections import (
    ConnectionAlreadyAssociated,
)
from fall.application.ports import ProviderItem
from fall.config import Environment, Settings
from fall.integrations.pluggy.errors import PluggyTransientError


pytestmark = pytest.mark.anyio
_USER_ID = UUID("92a9fef1-e43f-44b9-b1ce-25eb270e8027")
_ITEM_ID = UUID("fdfe09e9-47ef-4b44-9b0a-e7a2d7f225a9")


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


class _ItemReader:
    def __init__(self, item=None, failure=None) -> None:
        self.item = item or ProviderItem(
            item_id=_ITEM_ID,
            connector_id=200,
            client_user_id=str(_USER_ID),
            is_sandbox=True,
            status="UPDATED",
            execution_status="SUCCESS",
        )
        self.failure = failure
        self.requested_ids = []

    def get_item(self, item_id: UUID) -> ProviderItem:
        self.requested_ids.append(item_id)
        if self.failure:
            raise self.failure
        return self.item


class _ConnectionRepository:
    def __init__(self, failure=None) -> None:
        self.failure = failure
        self.saved = []

    def associate(self, connection) -> None:
        if self.failure:
            raise self.failure
        self.saved.append(connection)


def _authenticated(app: FastAPI, monkeypatch) -> dict[str, str]:
    monkeypatch.setattr("fall.api.authentication._authenticate", lambda token, settings: _USER_ID)
    return {"Authorization": "Bearer session-sentinel"}


async def test_association_uses_verified_item_and_authenticated_owner(
    app: FastAPI, client: AsyncClient, monkeypatch
) -> None:
    headers = _authenticated(app, monkeypatch)
    item_reader = _ItemReader()
    repository = _ConnectionRepository()
    app.state.pluggy_item_reader = item_reader
    app.state.connection_repository = repository

    response = await client.post(
        "/v1/connections",
        headers=headers,
        json={"item_id": str(_ITEM_ID)},
    )

    assert response.status_code == 201
    payload = response.json()
    assert set(payload) == {"connection_id", "item_id", "environment", "status", "created_at"}
    assert payload["item_id"] == str(_ITEM_ID)
    assert payload["environment"] == "sandbox"
    assert payload["status"] == "active"
    assert response.headers["cache-control"] == "no-store"
    assert item_reader.requested_ids == [_ITEM_ID]
    saved = repository.saved[0]
    assert saved.user_id == _USER_ID
    assert saved.external_item_id == _ITEM_ID


async def test_association_rejects_body_identity_fields_without_provider_call(
    app: FastAPI, client: AsyncClient, monkeypatch
) -> None:
    headers = _authenticated(app, monkeypatch)
    item_reader = _ItemReader()
    repository = _ConnectionRepository()
    app.state.pluggy_item_reader = item_reader
    app.state.connection_repository = repository

    response = await client.post(
        "/v1/connections",
        headers=headers,
        json={"item_id": str(_ITEM_ID), "clientUserId": "another-user-sentinel"},
    )

    assert response.status_code == 422
    assert response.json()["error"]["code"] == "VALIDATION_ERROR"
    assert response.headers["cache-control"] == "no-store"
    assert "another-user-sentinel" not in response.text
    assert item_reader.requested_ids == []
    assert repository.saved == []


async def test_association_requires_a_session(app: FastAPI, client: AsyncClient) -> None:
    item_reader = _ItemReader()
    app.state.pluggy_item_reader = item_reader
    app.state.connection_repository = _ConnectionRepository()

    response = await client.post("/v1/connections", json={"item_id": str(_ITEM_ID)})

    assert response.status_code == 401
    assert response.headers["cache-control"] == "no-store"
    assert item_reader.requested_ids == []


async def test_association_hides_provider_identity_mismatch(
    app: FastAPI, client: AsyncClient, monkeypatch
) -> None:
    headers = _authenticated(app, monkeypatch)
    app.state.pluggy_item_reader = _ItemReader(
        item=ProviderItem(
            item_id=_ITEM_ID,
            connector_id=201,
            client_user_id=str(_USER_ID),
            is_sandbox=False,
            status="UPDATED",
            execution_status="SUCCESS",
        )
    )
    repository = _ConnectionRepository()
    app.state.connection_repository = repository

    response = await client.post(
        "/v1/connections", headers=headers, json={"item_id": str(_ITEM_ID)}
    )

    assert response.status_code == 404
    assert response.json()["error"]["code"] == "NOT_FOUND"
    assert response.headers["cache-control"] == "no-store"
    assert repository.saved == []


async def test_association_conflict_and_retryable_provider_failure_are_sanitized(
    app: FastAPI, client: AsyncClient, monkeypatch
) -> None:
    headers = _authenticated(app, monkeypatch)
    app.state.pluggy_item_reader = _ItemReader()
    app.state.connection_repository = _ConnectionRepository(ConnectionAlreadyAssociated())

    conflict = await client.post(
        "/v1/connections", headers=headers, json={"item_id": str(_ITEM_ID)}
    )
    assert conflict.status_code == 409
    assert conflict.headers["cache-control"] == "no-store"
    assert conflict.json()["error"]["code"] == "CONFLICT"

    app.state.pluggy_item_reader = _ItemReader(failure=PluggyTransientError(60))
    app.state.connection_repository = _ConnectionRepository()
    unavailable = await client.post(
        "/v1/connections", headers=headers, json={"item_id": str(_ITEM_ID)}
    )
    assert unavailable.status_code == 503
    assert unavailable.headers["cache-control"] == "no-store"
    assert unavailable.headers["retry-after"] == "60"
    assert unavailable.json()["error"]["retryable"] is True


async def test_non_uuid_item_id_is_rejected_before_provider_call(
    app: FastAPI, client: AsyncClient, monkeypatch
) -> None:
    headers = _authenticated(app, monkeypatch)
    item_reader = _ItemReader()
    app.state.pluggy_item_reader = item_reader
    app.state.connection_repository = _ConnectionRepository()

    response = await client.post(
        "/v1/connections", headers=headers, json={"item_id": "not-a-uuid"}
    )

    assert response.status_code == 422
    assert response.headers["cache-control"] == "no-store"
    assert item_reader.requested_ids == []
