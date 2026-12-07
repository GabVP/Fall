"""Verifica o adaptador usando respostas sintéticas do provedor externo."""

import json
from datetime import UTC, datetime, timedelta
from uuid import UUID

import pytest
from pydantic import SecretStr

from fall.integrations.pluggy.adapter import PluggyAdapter, PluggyHttpResponse
from fall.integrations.pluggy.configuration import PluggyCredentials
from fall.integrations.pluggy.errors import (
    PluggyAuthenticationError,
    PluggyError,
    PluggyResourceNotProvidedError,
    PluggyTransientError,
    PluggyValidationError,
)


class _MutableClock:
    def __init__(self) -> None:
        self.instant = datetime(2026, 1, 15, 12, tzinfo=UTC)

    def now(self) -> datetime:
        return self.instant

    def advance(self, duration: timedelta) -> None:
        self.instant += duration


class _StubTransport:
    def __init__(self, responses: list[PluggyHttpResponse]) -> None:
        self.responses = list(responses)
        self.calls: list[tuple[str, str, dict[str, str], bytes]] = []

    def request(self, method, path, *, headers, body) -> PluggyHttpResponse:
        self.calls.append((method, path, dict(headers), body))
        response = self.responses.pop(0)
        return response


def _response(payload: dict[str, object], *, status: int = 200, headers=None):
    return PluggyHttpResponse(
        status_code=status,
        headers=headers or {},
        body=json.dumps(payload).encode("utf-8"),
    )


def _credentials() -> PluggyCredentials:
    return PluggyCredentials("client-id-sentinel", SecretStr("client-secret-sentinel"))


def test_issue_for_sends_only_the_server_owner_in_provider_options() -> None:
    user_id = UUID("92a9fef1-e43f-44b9-b1ce-25eb270e8027")
    transport = _StubTransport(
        [
            _response({"apiKey": "api-key-sentinel"}),
            _response({"accessToken": "connect-token-sentinel"}),
        ]
    )
    clock = _MutableClock()
    adapter = PluggyAdapter(_credentials(), clock=clock, transport=transport)

    grant = adapter.issue_for(user_id)

    assert grant.value == "connect-token-sentinel"
    assert grant.expires_at == clock.now() + timedelta(minutes=30)
    assert "connect-token-sentinel" not in repr(grant)
    auth_method, auth_path, auth_headers, auth_body = transport.calls[0]
    token_method, token_path, token_headers, token_body = transport.calls[1]
    assert (auth_method, auth_path) == ("POST", "/auth")
    assert auth_headers["Content-Type"] == "application/json"
    assert json.loads(auth_body) == {
        "clientId": "client-id-sentinel",
        "clientSecret": "client-secret-sentinel",
    }
    assert (token_method, token_path) == ("POST", "/connect_token")
    assert token_headers["X-API-KEY"] == "api-key-sentinel"
    assert json.loads(token_body) == {"options": {"clientUserId": str(user_id)}}
    assert "clientUserId" not in json.loads(token_body)


def test_api_key_is_reused_until_expiration_then_renewed() -> None:
    transport = _StubTransport(
        [
            _response({"apiKey": "first-api-key"}),
            _response({"accessToken": "first-token"}),
            _response({"accessToken": "second-token"}),
            _response({"apiKey": "second-api-key"}),
            _response({"accessToken": "third-token"}),
        ]
    )
    clock = _MutableClock()
    adapter = PluggyAdapter(_credentials(), clock=clock, transport=transport)
    user_id = UUID("92a9fef1-e43f-44b9-b1ce-25eb270e8027")

    adapter.issue_for(user_id)
    clock.advance(timedelta(hours=1))
    adapter.issue_for(user_id)
    clock.advance(timedelta(hours=1))
    adapter.issue_for(user_id)

    auth_calls = [call for call in transport.calls if call[1] == "/auth"]
    token_calls = [call for call in transport.calls if call[1] == "/connect_token"]
    assert len(auth_calls) == 2
    assert len(token_calls) == 3
    assert [call[2].get("X-API-KEY") for call in token_calls] == [
        "first-api-key",
        "first-api-key",
        "second-api-key",
    ]


def test_get_item_uses_server_api_key_and_returns_only_verification_fields() -> None:
    item_id = UUID("fdfe09e9-47ef-4b44-9b0a-e7a2d7f225a9")
    transport = _StubTransport(
        [
            _response({"apiKey": "api-key-sentinel"}),
            _response(
                {
                    "id": str(item_id),
                    "connector": {"id": 200, "isSandbox": True},
                    "clientUserId": "user-id-sentinel",
                    "status": "UPDATED",
                    "executionStatus": "SUCCESS",
                    "credentials": [{"password": "never-retain-this"}],
                }
            ),
        ]
    )
    adapter = PluggyAdapter(_credentials(), clock=_MutableClock(), transport=transport)

    item = adapter.get_item(item_id)

    assert item.item_id == item_id
    assert item.connector_id == 200
    assert item.client_user_id == "user-id-sentinel"
    assert item.is_sandbox is True
    assert item.status == "UPDATED"
    assert item.execution_status == "SUCCESS"
    assert [call[1] for call in transport.calls] == ["/auth", f"/items/{item_id}"]
    assert transport.calls[1][0] == "GET"
    assert transport.calls[1][2]["X-API-KEY"] == "api-key-sentinel"
    assert transport.calls[1][3] is None
    assert "never-retain-this" not in repr(item)


def test_get_item_rejects_a_different_id_returned_by_provider() -> None:
    transport = _StubTransport(
        [
            _response({"apiKey": "api-key-sentinel"}),
            _response(
                {
                    "id": "d4da4c18-dbd2-41c7-ad34-36f4740d9f32",
                    "connector": {"id": 200, "isSandbox": False},
                    "clientUserId": "user-id-sentinel",
                    "status": "UPDATED",
                    "executionStatus": "SUCCESS",
                }
            ),
        ]
    )
    adapter = PluggyAdapter(_credentials(), clock=_MutableClock(), transport=transport)

    with pytest.raises(PluggyError):
        adapter.get_item(UUID("fdfe09e9-47ef-4b44-9b0a-e7a2d7f225a9"))


def test_provider_retry_after_is_honored_without_repeating_authentication() -> None:
    transport = _StubTransport(
        [
            _response({"apiKey": "api-key-sentinel"}),
            _response({}, status=429, headers={"Retry-After": "60"}),
            _response({}, status=429, headers={"Retry-After": "60"}),
            _response({"accessToken": "connect-token-sentinel"}),
        ]
    )
    delays: list[float] = []
    adapter = PluggyAdapter(
        _credentials(),
        clock=_MutableClock(),
        transport=transport,
        sleep=delays.append,
        jitter=lambda _lower, upper: upper / 2,
    )

    adapter.issue_for(UUID("92a9fef1-e43f-44b9-b1ce-25eb270e8027"))

    assert [call[1] for call in transport.calls] == [
        "/auth",
        "/connect_token",
        "/connect_token",
        "/connect_token",
    ]
    assert delays == [60, 60]


def test_invalid_server_credentials_are_not_retried() -> None:
    transport = _StubTransport([_response({}, status=401)])
    delays: list[float] = []
    adapter = PluggyAdapter(
        _credentials(),
        clock=_MutableClock(),
        transport=transport,
        sleep=delays.append,
        jitter=lambda _lower, upper: upper,
    )

    with pytest.raises(PluggyAuthenticationError):
        adapter.issue_for(UUID("92a9fef1-e43f-44b9-b1ce-25eb270e8027"))

    assert [call[1] for call in transport.calls] == ["/auth"]
    assert delays == []


@pytest.mark.parametrize("status", [408, 429, 500, 502, 503])
def test_transient_http_statuses_use_three_total_attempts(status: int) -> None:
    transport = _StubTransport(
        [_response({"apiKey": "api-key-sentinel"})]
        + [_response({}, status=status) for _ in range(3)]
    )
    delays: list[float] = []
    adapter = PluggyAdapter(
        _credentials(),
        clock=_MutableClock(),
        transport=transport,
        sleep=delays.append,
        jitter=lambda _lower, upper: upper,
    )

    with pytest.raises(PluggyTransientError):
        adapter.issue_for(UUID("92a9fef1-e43f-44b9-b1ce-25eb270e8027"))

    assert [call[1] for call in transport.calls] == [
        "/auth",
        "/connect_token",
        "/connect_token",
        "/connect_token",
    ]
    assert delays == [30, 60]


@pytest.mark.parametrize(
    ("status", "error_type"),
    [
        (400, PluggyValidationError),
        (401, PluggyAuthenticationError),
        (403, PluggyAuthenticationError),
        (404, PluggyResourceNotProvidedError),
    ],
    ids=["validation", "authentication", "forbidden", "resource-not-provided"],
)
def test_permanent_http_statuses_are_not_retried(status: int, error_type: type[Exception]) -> None:
    transport = _StubTransport(
        [_response({"apiKey": "api-key-sentinel"}), _response({}, status=status)]
    )
    delays: list[float] = []
    adapter = PluggyAdapter(
        _credentials(),
        clock=_MutableClock(),
        transport=transport,
        sleep=delays.append,
        jitter=lambda _lower, upper: upper,
    )

    with pytest.raises(error_type):
        adapter.issue_for(UUID("92a9fef1-e43f-44b9-b1ce-25eb270e8027"))

    assert [call[1] for call in transport.calls] == ["/auth", "/connect_token"]
    assert delays == []
