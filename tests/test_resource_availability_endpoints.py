"""Contrato HTTP da disponibilidade com PostgreSQL e transporte Pluggy controlado."""

from collections.abc import AsyncIterator
from datetime import UTC, datetime
import json
from pathlib import Path
from uuid import UUID, uuid4

import pytest
from alembic import command
from alembic.config import Config
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from pydantic import SecretStr
from sqlalchemy import text

from fall.api.main import create_app
from fall.application.connections import (
    ConnectionEnvironment,
    ConnectionStatus,
    PluggyConnection,
)
from fall.application.ownership import OwnerScope
from fall.application.resource_availability import AvailabilityState
from fall.config import Environment, Settings
from fall.integrations.pluggy.adapter import PluggyAdapter, PluggyHttpResponse
from fall.integrations.pluggy.configuration import PluggyCredentials
from fall.persistence.access import PostgresUserRepository
from fall.persistence.connections import PostgresConnectionRepository
from fall.persistence.database import create_database_engine
from fall.persistence.resource_availability import PostgresResourceAvailabilityRepository


pytestmark = pytest.mark.anyio
_USER_ID = UUID("92a9fef1-e43f-44b9-b1ce-25eb270e8027")
_OTHER_USER_ID = UUID("cf56ba84-f311-4624-aecf-86a0dd6a84e1")
_CONNECTION_ID = UUID("fdfe09e9-47ef-4b44-9b0a-e7a2d7f225a9")
_EXTERNAL_ITEM_ID = UUID("77cb95a6-172d-440b-bfe4-21af598d7ea7")
_NOW = datetime(2026, 12, 8, 12, tzinfo=UTC)
_PASSWORD_HASH = "$argon2id$v=19$m=65536,t=3,p=4$synthetic-salt$synthetic-hash"


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture
def endpoint_context(disposable_database, monkeypatch):
    # Ticket 03: requests HTTP exercitam as migrações e repositórios PostgreSQL reais.
    monkeypatch.setenv("FALL_ENVIRONMENT", "test")
    config = Config(str(Path(__file__).resolve().parents[1] / "alembic.ini"))
    command.upgrade(config, "head")
    engine = create_database_engine(disposable_database)
    assert PostgresUserRepository(engine).create_active(
        _USER_ID,
        login="availability-endpoint-synthetic",
        password_hash=_PASSWORD_HASH,
        created_at=_NOW,
    )
    connection = PluggyConnection(
        id=_CONNECTION_ID,
        user_id=_USER_ID,
        external_item_id=_EXTERNAL_ITEM_ID,
        environment=ConnectionEnvironment.SANDBOX,
        status=ConnectionStatus.ACTIVE,
        created_at=_NOW,
        updated_at=_NOW,
    )
    connections = PostgresConnectionRepository(engine)
    connections.associate(connection)
    availability = PostgresResourceAvailabilityRepository(engine)
    app = create_app(Settings(Environment.TEST))
    app.state.connection_repository = connections
    app.state.resource_availability_repository = availability
    monkeypatch.setattr(
        "fall.api.authentication._authenticate",
        lambda _token, _settings: _USER_ID,
    )
    try:
        yield app, engine, connection, connections, availability
    finally:
        engine.dispose()


@pytest.fixture
async def client(endpoint_context) -> AsyncIterator[AsyncClient]:
    app, *_ = endpoint_context
    async with AsyncClient(transport=ASGITransport(app), base_url="http://test") as http:
        yield http


class _Clock:
    def now(self) -> datetime:
        return _NOW


class _Transport:
    def __init__(self, responses: list[PluggyHttpResponse]) -> None:
        self.responses = list(responses)
        self.calls: list[tuple[str, str, dict[str, str], bytes | None]] = []

    def request(self, method, path, *, headers, body) -> PluggyHttpResponse:
        self.calls.append((method, path, dict(headers), body))
        return self.responses.pop(0)


def _response(payload: object, *, status: int = 200, headers=None) -> PluggyHttpResponse:
    return PluggyHttpResponse(
        status_code=status,
        headers=headers or {},
        body=json.dumps(payload).encode("utf-8"),
    )


def _item(*, open_finance: bool) -> dict[str, object]:
    return {
        "id": str(_EXTERNAL_ITEM_ID),
        "connector": {"id": 200, "isOpenFinance": open_finance},
        "status": "UPDATED",
        "executionStatus": "PARTIAL_SUCCESS",
        "products": ["ACCOUNTS"],
        "resourcesCollectedAt": "2026-12-08T11:00:00Z" if open_finance else None,
        "statusDetail": {
            "accounts": {"isUpdated": True, "warnings": []},
        },
        "credentials": {"password": "provider-secret-sentinel"},
    }


def _install_provider(app: FastAPI, responses: list[PluggyHttpResponse]) -> _Transport:
    transport = _Transport(responses)
    app.state.pluggy_adapter = PluggyAdapter(
        PluggyCredentials("client-id-sentinel", SecretStr("client-secret-sentinel")),
        clock=_Clock(),
        transport=transport,
        sleep=lambda _duration: None,
        jitter=lambda _lower, _upper: 0,
    )
    return transport


def _open_finance_page() -> PluggyHttpResponse:
    return _response(
        {
            "page": 1,
            "total": 1,
            "totalPages": 1,
            "results": [
                {
                    "resourceId": "resource-id-sentinel",
                    "type": "ACCOUNT",
                    "status": "AVAILABLE",
                }
            ],
        }
    )


def _headers() -> dict[str, str]:
    return {"Authorization": "Bearer synthetic-session-sentinel"}


async def test_owner_reads_and_appends_latest_snapshot_without_sync(
    endpoint_context, client: AsyncClient
) -> None:
    # Ticket 03: GET persiste cada consulta, responde somente a observação atual e não sincroniza.
    app, _engine, connection, _connections, availability = endpoint_context
    item = _response(_item(open_finance=True))
    transport = _install_provider(
        app,
        [
            _response({"apiKey": "api-key-sentinel"}),
            item,
            _open_finance_page(),
            item,
            _open_finance_page(),
        ],
    )

    first = await client.get(
        f"/v1/connections/{connection.id}/availability", headers=_headers()
    )
    second = await client.get(
        f"/v1/connections/{connection.id}/availability", headers=_headers()
    )

    assert first.status_code == second.status_code == 200
    assert first.headers["cache-control"] == second.headers["cache-control"] == "no-store"
    assert first.json()["connection_id"] == str(connection.id)
    assert len(first.json()["observations"]) == len(second.json()["observations"]) == 7
    account = next(
        observation
        for observation in second.json()["observations"]
        if observation["product"] == "accounts" and observation["resource_type"] is None
    )
    declared_account = next(
        observation
        for observation in second.json()["observations"]
        if observation["product"] == "accounts" and observation["resource_type"] == "ACCOUNT"
    )
    assert account["state"] == AvailabilityState.AVAILABLE.value
    assert account["source"] == "product_collection"
    assert declared_account["state"] == AvailabilityState.NOT_COLLECTED.value
    assert declared_account["source"] == "open_finance_resources"
    assert account["observed_at"].endswith("Z")

    history = availability.list_for_owner(connection.id, OwnerScope(_USER_ID))
    assert len(history) == 14
    assert {observation.connection_id for observation in history} == {connection.id}
    assert [(method, path) for method, path, _, _ in transport.calls] == [
        ("POST", "/auth"),
        ("GET", f"/items/{_EXTERNAL_ITEM_ID}"),
        ("GET", f"/items/{_EXTERNAL_ITEM_ID}/resources?page=1&pageSize=500"),
        ("GET", f"/items/{_EXTERNAL_ITEM_ID}"),
        ("GET", f"/items/{_EXTERNAL_ITEM_ID}/resources?page=1&pageSize=500"),
    ]
    for sentinel in (
        str(_EXTERNAL_ITEM_ID),
        "resource-id-sentinel",
        "provider-secret-sentinel",
        "api-key-sentinel",
    ):
        assert sentinel not in first.text + second.text


async def test_missing_session_does_not_read_provider_or_store_observations(
    endpoint_context, client: AsyncClient
) -> None:
    # Ticket 03: autenticação ocorre antes de qualquer leitura Pluggy.
    app, _engine, connection, _connections, availability = endpoint_context
    transport = _install_provider(app, [])

    response = await client.get(f"/v1/connections/{connection.id}/availability")

    assert response.status_code == 401
    assert response.headers["cache-control"] == "no-store"
    assert transport.calls == []
    assert availability.list_for_owner(connection.id, OwnerScope(_USER_ID)) == []


async def test_foreign_owner_receives_not_found_without_provider_read(
    endpoint_context, client: AsyncClient, monkeypatch
) -> None:
    # Ticket 03: conexão de terceiro é indistinguível de inexistente.
    app, _engine, connection, _connections, availability = endpoint_context
    monkeypatch.setattr(
        "fall.api.authentication._authenticate",
        lambda _token, _settings: _OTHER_USER_ID,
    )
    transport = _install_provider(app, [])

    response = await client.get(
        f"/v1/connections/{connection.id}/availability", headers=_headers()
    )

    assert response.status_code == 404
    assert response.headers["cache-control"] == "no-store"
    assert transport.calls == []
    assert availability.list_for_owner(connection.id, OwnerScope(_USER_ID)) == []


async def test_suspended_connection_does_not_call_provider(
    endpoint_context, client: AsyncClient, monkeypatch
) -> None:
    # Ticket 03: suspensão local bloqueia a consulta sob demanda antes do adaptador.
    app, _engine, connection, connections, availability = endpoint_context
    connections.set_status_for_owner(
        connection.id,
        OwnerScope(_USER_ID),
        ConnectionStatus.SUSPENDED,
        _NOW,
    )
    transport = _install_provider(app, [])
    monkeypatch.setattr(
        "fall.api.connection_availability.get_pluggy_adapter",
        lambda _request: pytest.fail("a conexão suspensa não deve iniciar a integração"),
    )

    response = await client.get(
        f"/v1/connections/{connection.id}/availability", headers=_headers()
    )

    assert response.status_code == 409
    assert response.headers["cache-control"] == "no-store"
    assert response.json()["error"]["code"] == "CONFLICT"
    assert transport.calls == []
    assert availability.list_for_owner(connection.id, OwnerScope(_USER_ID)) == []


async def test_transient_provider_failure_is_safe_and_keeps_previous_history(
    endpoint_context, client: AsyncClient
) -> None:
    # Ticket 03: falha Pluggy retorna 503 sem apagar observações já gravadas.
    app, _engine, connection, _connections, availability = endpoint_context
    item = _response(_item(open_finance=False))
    transport = _install_provider(
        app,
        [
            _response({"apiKey": "api-key-sentinel"}),
            item,
            *[
                PluggyHttpResponse(
                    status_code=503,
                    headers={"Retry-After": "60"},
                    body=b'{"providerMessage":"provider-message-sentinel"}',
                )
                for _ in range(3)
            ],
        ],
    )

    successful = await client.get(
        f"/v1/connections/{connection.id}/availability", headers=_headers()
    )
    failed = await client.get(
        f"/v1/connections/{connection.id}/availability", headers=_headers()
    )

    assert successful.status_code == 200
    assert failed.status_code == 503
    assert failed.headers["cache-control"] == "no-store"
    assert failed.headers["retry-after"] == "60"
    assert failed.json()["error"]["code"] == "SERVICE_UNAVAILABLE"
    assert "provider-message-sentinel" not in failed.text
    assert "api-key-sentinel" not in failed.text
    assert len(availability.list_for_owner(connection.id, OwnerScope(_USER_ID))) == 6
    assert [call[0] for call in transport.calls] == ["POST", "GET", "GET", "GET", "GET"]


async def test_provider_authorization_failure_is_safe_and_does_not_store_observations(
    endpoint_context, client: AsyncClient
) -> None:
    # Ticket 03: uma recusa do provedor não revela detalhes nem vira indisponibilidade observada.
    app, _engine, connection, _connections, availability = endpoint_context
    transport = _install_provider(
        app,
        [
            _response({"apiKey": "api-key-sentinel"}),
            PluggyHttpResponse(
                status_code=401,
                headers={},
                body=b'{"message":"authorization-message-sentinel"}',
            ),
        ],
    )

    response = await client.get(
        f"/v1/connections/{connection.id}/availability", headers=_headers()
    )

    assert response.status_code == 500
    assert response.headers["cache-control"] == "no-store"
    assert response.json()["error"]["code"] == "INTERNAL_ERROR"
    assert "authorization-message-sentinel" not in response.text
    assert "api-key-sentinel" not in response.text
    assert availability.list_for_owner(connection.id, OwnerScope(_USER_ID)) == []
    assert [call[0] for call in transport.calls] == ["POST", "GET"]


async def test_persistence_failure_is_sanitized_and_does_not_erase_history(
    endpoint_context, client: AsyncClient
) -> None:
    # Ticket 03: erro PostgreSQL não vaza SQL e a transação preserva histórico anterior.
    app, engine, connection, _connections, availability = endpoint_context
    transport = _install_provider(
        app,
        [
            _response({"apiKey": "api-key-sentinel"}),
            _response(_item(open_finance=False)),
            _response(_item(open_finance=False)),
        ],
    )

    successful = await client.get(
        f"/v1/connections/{connection.id}/availability", headers=_headers()
    )
    with engine.begin() as database:
        database.execute(
            text("""
                CREATE FUNCTION fail_resource_availability_insert()
                RETURNS trigger LANGUAGE plpgsql AS $$
                BEGIN
                    RAISE EXCEPTION 'database-sentinel';
                END;
                $$
            """)
        )
        database.execute(
            text("""
                CREATE TRIGGER fail_resource_availability_insert
                BEFORE INSERT ON resource_availability
                FOR EACH ROW EXECUTE FUNCTION fail_resource_availability_insert()
            """)
        )

    failed = await client.get(
        f"/v1/connections/{connection.id}/availability", headers=_headers()
    )

    assert successful.status_code == 200
    assert failed.status_code == 500
    assert failed.headers["cache-control"] == "no-store"
    assert failed.json()["error"]["code"] == "INTERNAL_ERROR"
    assert "database-sentinel" not in failed.text
    assert len(availability.list_for_owner(connection.id, OwnerScope(_USER_ID))) == 6
    assert len(transport.calls) == 3
