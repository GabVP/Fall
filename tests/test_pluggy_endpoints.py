"""Contrato HTTP autenticado para iniciar uma conexão Pluggy."""

import logging
from collections.abc import AsyncIterator
from datetime import datetime, timezone
from uuid import UUID

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from pydantic import SecretStr

from fall.api.main import create_app
from fall.application.ports import WidgetLaunchToken
from fall.config import Environment, Settings
from fall.integrations.pluggy.adapter import PluggyAdapter, PluggyHttpResponse
from fall.integrations.pluggy.configuration import PluggyCredentials


pytestmark = pytest.mark.anyio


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


class _FixedTokenIssuer:
    def __init__(self) -> None:
        self.user_ids: list[UUID] = []

    def issue_for(self, user_id: UUID) -> WidgetLaunchToken:
        self.user_ids.append(user_id)
        return WidgetLaunchToken(
            "connect-token-sentinel",
            datetime(2026, 1, 15, 12, 30, tzinfo=timezone.utc),
        )


async def test_connect_token_uses_authenticated_owner_and_is_not_cached(
    app: FastAPI, client: AsyncClient, monkeypatch
) -> None:
    user_id = UUID("92a9fef1-e43f-44b9-b1ce-25eb270e8027")
    monkeypatch.setattr("fall.api.authentication._authenticate", lambda token, settings: user_id)
    issuer = _FixedTokenIssuer()
    app.state.widget_token_issuer = issuer

    response = await client.post(
        "/v1/connections/connect-token",
        headers={"Authorization": "Bearer session-sentinel"},
    )

    assert response.status_code == 200
    assert response.json() == {
        "connect_token": "connect-token-sentinel",
        "expires_at": "2026-01-15T12:30:00Z",
    }
    assert response.headers["cache-control"] == "no-store"
    assert issuer.user_ids == [user_id]
    assert "apiKey" not in response.text
    assert "clientSecret" not in response.text


async def test_connect_token_request_cannot_override_the_authenticated_owner(
    app: FastAPI, client: AsyncClient, authenticated_headers
) -> None:
    issuer = _FixedTokenIssuer()
    app.state.widget_token_issuer = issuer

    response = await client.post(
        "/v1/connections/connect-token",
        headers=authenticated_headers,
        json={"clientUserId": "another-user-sentinel"},
    )

    assert response.status_code == 422
    assert response.json()["error"]["code"] == "VALIDATION_ERROR"
    assert response.headers["cache-control"] == "no-store"
    assert "another-user-sentinel" not in response.text
    assert issuer.user_ids == []


async def test_connect_token_requires_a_valid_session(app: FastAPI, client: AsyncClient) -> None:
    issuer = _FixedTokenIssuer()
    app.state.widget_token_issuer = issuer

    response = await client.post("/v1/connections/connect-token", json={})

    assert response.status_code == 401
    assert response.json()["error"]["code"] == "AUTHENTICATION_REQUIRED"
    assert issuer.user_ids == []


async def test_missing_server_credentials_fail_safely(
    app: FastAPI, client: AsyncClient, authenticated_headers
) -> None:
    response = await client.post(
        "/v1/connections/connect-token",
        headers=authenticated_headers,
        json={},
    )

    assert response.status_code == 500
    assert response.json()["error"]["code"] == "INTERNAL_ERROR"
    assert response.headers["cache-control"] == "no-store"
    assert "FALL_PLUGGY_CLIENT" not in response.text


async def test_provider_authentication_failure_does_not_leak_credentials(monkeypatch, caplog) -> None:
    user_id = UUID("92a9fef1-e43f-44b9-b1ce-25eb270e8027")
    monkeypatch.setattr("fall.api.authentication._authenticate", lambda token, settings: user_id)
    app = create_app(
        Settings(
            Environment.TEST,
            pluggy_client_id="client-id-sentinel",
            pluggy_client_secret=SecretStr("client-secret-sentinel"),
        )
    )

    class _UnauthorizedTransport:
        def request(self, method, path, *, headers, body) -> PluggyHttpResponse:
            return PluggyHttpResponse(
                status_code=401,
                headers={},
                body=b'{"message":"client-secret-sentinel api-key-sentinel"}',
            )

    app.state.widget_token_issuer = PluggyAdapter(
        PluggyCredentials.from_settings(app.state.settings),
        transport=_UnauthorizedTransport(),
    )
    async with AsyncClient(transport=ASGITransport(app), base_url="http://test") as provider_client:
        with caplog.at_level(logging.INFO):
            response = await provider_client.post(
                "/v1/connections/connect-token",
                headers={"Authorization": "Bearer session-sentinel"},
                json={},
            )

    assert response.status_code == 500
    assert response.json()["error"]["code"] == "INTERNAL_ERROR"
    assert response.headers["cache-control"] == "no-store"
    for sentinel in (
        "client-id-sentinel",
        "client-secret-sentinel",
        "api-key-sentinel",
        "connect-token-sentinel",
    ):
        assert sentinel not in response.text
        assert sentinel not in caplog.text
