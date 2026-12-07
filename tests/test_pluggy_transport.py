"""O transporte converte falhas de leitura e não segue redirects do provedor."""

from http.client import IncompleteRead
from urllib.error import HTTPError
from urllib.request import Request

import pytest

from fall.integrations.pluggy import adapter as pluggy_adapter
from fall.integrations.pluggy.adapter import (
    PluggyHttpResponse,
    UrllibPluggyTransport,
)
from fall.integrations.pluggy.errors import PluggyTransientError


class _FakeResponse:
    status = 200
    headers = {}

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return None

    def read(self):
        raise IncompleteRead(b"partial")


class _FakeOpener:
    def __init__(self, result):
        self.result = result

    def open(self, *_args, **_kwargs):
        if isinstance(self.result, BaseException):
            raise self.result
        return self.result


class _UnreadableErrorBody:
    def __init__(self, failure: BaseException) -> None:
        self.failure = failure

    def read(self):
        raise self.failure

    def close(self):
        return None


def _transport_with_opener(monkeypatch, opener: _FakeOpener) -> UrllibPluggyTransport:
    monkeypatch.setattr(pluggy_adapter, "build_opener", lambda *_handlers: opener)
    return UrllibPluggyTransport()


def test_success_body_incomplete_read_is_retryable(monkeypatch) -> None:
    transport = _transport_with_opener(monkeypatch, _FakeOpener(_FakeResponse()))

    with pytest.raises(PluggyTransientError):
        transport.request("POST", "/auth", headers={}, body=b"{}")


@pytest.mark.parametrize(
    "failure",
    [TimeoutError("timeout-sentinel"), IncompleteRead(b"partial")],
    ids=["timeout", "incomplete-read"],
)
def test_http_error_body_read_failure_preserves_retryable_status(
    monkeypatch, failure: BaseException
) -> None:
    error = HTTPError(
        "https://api.pluggy.ai/connect_token",
        429,
        "Too Many Requests",
        {"Retry-After": "60"},
        _UnreadableErrorBody(failure),
    )
    transport = _transport_with_opener(monkeypatch, _FakeOpener(error))

    response = transport.request("POST", "/connect_token", headers={}, body=b"{}")

    assert isinstance(response, PluggyHttpResponse)
    assert response.status_code == 429
    assert response.headers["Retry-After"] == "60"
    assert response.body == b""


def test_transport_installs_a_handler_that_refuses_redirects(monkeypatch) -> None:
    captured_handlers = []
    opener = _FakeOpener(_FakeResponse())

    def build_opener(*handlers):
        captured_handlers.extend(handlers)
        return opener

    monkeypatch.setattr(pluggy_adapter, "build_opener", build_opener)
    UrllibPluggyTransport()

    handler = captured_handlers[0]
    redirected = handler.redirect_request(
        Request("https://api.pluggy.ai/connect_token", headers={"X-API-KEY": "api-key-sentinel"}),
        None,
        307,
        "Temporary Redirect",
        {},
        "https://attacker.example/collect",
    )
    assert redirected is None
