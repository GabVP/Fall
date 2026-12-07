"""Adaptador HTTP de autenticação e token do Widget Pluggy."""

import json
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from email.utils import parsedate_to_datetime
from http.client import IncompleteRead
from random import uniform
from threading import Lock
from time import sleep as time_sleep
from typing import Protocol
from urllib.error import HTTPError, URLError
from urllib.request import HTTPRedirectHandler, Request, build_opener
from uuid import UUID

from pydantic import SecretStr

from fall.application.ports import (
    Clock,
    ProviderItem,
    ProviderItemReader,
    WidgetLaunchToken,
    WidgetTokenIssuer,
)
from fall.integrations.clock import SystemClock
from fall.integrations.pluggy.configuration import PluggyCredentials
from fall.integrations.pluggy.errors import (
    PluggyAuthenticationError,
    PluggyError,
    PluggyResourceNotProvidedError,
    PluggyTransientError,
    PluggyValidationError,
)
from fall.integrations.pluggy.retry import retry_pluggy_request


_API_BASE_URL = "https://api.pluggy.ai"
_API_KEY_TTL = timedelta(hours=2)
_CONNECT_TOKEN_TTL = timedelta(minutes=30)
_REQUEST_TIMEOUT_SECONDS = 10


class _RejectRedirects(HTTPRedirectHandler):
    def redirect_request(self, request, file_pointer, code, message, headers, new_url):
        return None


@dataclass(frozen=True, repr=False)
class PluggyHttpResponse:
    status_code: int
    headers: Mapping[str, str] = field(repr=False)
    body: bytes = field(repr=False)


class PluggyHttpTransport(Protocol):
    def request(
        self,
        method: str,
        path: str,
        *,
        headers: Mapping[str, str],
        body: bytes | None,
    ) -> PluggyHttpResponse: ...


class UrllibPluggyTransport:
    """Transporte de uma chamada HTTP sem retries próprios."""

    def __init__(self) -> None:
        self._opener = build_opener(_RejectRedirects())

    def request(
        self,
        method: str,
        path: str,
        *,
        headers: Mapping[str, str],
        body: bytes | None,
    ) -> PluggyHttpResponse:
        request = Request(
            f"{_API_BASE_URL}{path}",
            data=body,
            headers=dict(headers),
            method=method,
        )
        try:
            with self._opener.open(request, timeout=_REQUEST_TIMEOUT_SECONDS) as response:
                try:
                    body = response.read()
                except (URLError, TimeoutError, ConnectionError, IncompleteRead):
                    raise PluggyTransientError() from None
                return PluggyHttpResponse(
                    status_code=response.status,
                    headers=dict(response.headers.items()),
                    body=body,
                )
        except HTTPError as error:
            try:
                try:
                    body = error.read()
                except (URLError, TimeoutError, ConnectionError, IncompleteRead):
                    body = b""
                return PluggyHttpResponse(
                    status_code=error.code,
                    headers=dict(error.headers.items()) if error.headers is not None else {},
                    body=body,
                )
            finally:
                error.close()
        except (URLError, TimeoutError, ConnectionError, IncompleteRead):
            raise PluggyTransientError() from None


class PluggyAdapter(WidgetTokenIssuer, ProviderItemReader):
    """Implementa a porta do token sem expor tipos externos à aplicação."""

    def __init__(
        self,
        credentials: PluggyCredentials,
        *,
        clock: Clock | None = None,
        transport: PluggyHttpTransport | None = None,
        sleep: Callable[[float], None] | None = None,
        jitter: Callable[[float, float], float] | None = None,
    ) -> None:
        self._credentials = credentials
        self._clock = clock or SystemClock()
        self._transport = transport or UrllibPluggyTransport()
        self._sleep = time_sleep if sleep is None else sleep
        self._jitter = uniform if jitter is None else jitter
        self._api_key: SecretStr | None = None
        self._api_key_expires_at: datetime | None = None
        self._api_key_lock = Lock()

    def issue_for(self, user_id: UUID) -> WidgetLaunchToken:
        api_key = self._get_api_key()
        issued_at = self._clock.now()
        response = self._request_with_retries(
            "POST",
            "/connect_token",
            api_key=api_key,
            payload={"options": {"clientUserId": str(user_id)}},
        )
        token = response.get("accessToken")
        if not isinstance(token, str) or not token:
            raise PluggyError("A Pluggy retornou uma resposta inválida para Connect Token.")
        return WidgetLaunchToken(token, issued_at + _CONNECT_TOKEN_TTL)

    def get_item(self, item_id: UUID) -> ProviderItem:
        """Obtém somente os campos necessários para provar a associação."""
        api_key = self._get_api_key()
        response = self._request_with_retries(
            "GET",
            f"/items/{item_id}",
            api_key=api_key,
            payload=None,
        )
        connector = response.get("connector")
        if not isinstance(connector, dict):
            raise PluggyError("A Pluggy retornou uma resposta inválida para o item.")

        connector_id = connector.get("id")
        is_sandbox = connector.get("isSandbox")
        client_user_id = response.get("clientUserId")
        status = response.get("status")
        execution_status = response.get("executionStatus")
        returned_item_id = response.get("id")
        if (
            isinstance(connector_id, bool)
            or not isinstance(connector_id, int)
            or not isinstance(is_sandbox, bool)
            or (client_user_id is not None and not isinstance(client_user_id, str))
            or not isinstance(status, str)
            or not isinstance(execution_status, str)
            or returned_item_id != str(item_id)
        ):
            raise PluggyError("A Pluggy retornou uma resposta inválida para o item.")

        return ProviderItem(
            item_id=item_id,
            connector_id=connector_id,
            client_user_id=client_user_id,
            is_sandbox=is_sandbox,
            status=status,
            execution_status=execution_status,
        )

    def _get_api_key(self) -> str:
        with self._api_key_lock:
            now = self._clock.now()
            if (
                self._api_key is not None
                and self._api_key_expires_at is not None
                and now < self._api_key_expires_at
            ):
                return self._api_key.get_secret_value()

            issued_at = now
            response = self._request_with_retries(
                "POST",
                "/auth",
                payload={
                    "clientId": self._credentials.client_id,
                    "clientSecret": self._credentials.client_secret.get_secret_value(),
                },
            )
            api_key = response.get("apiKey")
            if not isinstance(api_key, str) or not api_key:
                raise PluggyError("A Pluggy retornou uma resposta inválida para API Key.")
            self._api_key = SecretStr(api_key)
            self._api_key_expires_at = issued_at + _API_KEY_TTL
            return api_key

    def _request_with_retries(
        self,
        method: str,
        path: str,
        *,
        payload: Mapping[str, object] | None,
        api_key: str | None = None,
    ) -> dict[str, object]:
        def operation() -> dict[str, object]:
            return self._request_json(method, path, payload=payload, api_key=api_key)

        return retry_pluggy_request(operation, sleep=self._sleep, jitter=self._jitter)

    def _request_json(
        self,
        method: str,
        path: str,
        *,
        payload: Mapping[str, object] | None,
        api_key: str | None,
    ) -> dict[str, object]:
        headers = {"Accept": "application/json"}
        body = None
        if payload is not None:
            headers["Content-Type"] = "application/json"
            body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
        if api_key is not None:
            headers["X-API-KEY"] = api_key
        response = self._transport.request(method, path, headers=headers, body=body)
        _raise_for_provider_status(response, self._clock.now())
        try:
            data = json.loads(response.body)
        except (UnicodeDecodeError, json.JSONDecodeError):
            raise PluggyError("A Pluggy retornou uma resposta inválida.") from None
        if not isinstance(data, dict):
            raise PluggyError("A Pluggy retornou uma resposta inválida.")
        return data


def _raise_for_provider_status(response: PluggyHttpResponse, now: datetime) -> None:
    status = response.status_code
    if status == 429 or status == 408 or 500 <= status <= 599:
        raise PluggyTransientError(_retry_after_seconds(response.headers, now))
    if status in (401, 403):
        raise PluggyAuthenticationError("A Pluggy recusou a autenticação do servidor.")
    if status == 404:
        raise PluggyResourceNotProvidedError("A Pluggy não forneceu o recurso solicitado.")
    if 400 <= status <= 499:
        raise PluggyValidationError("A Pluggy recusou os parâmetros enviados.")
    if not 200 <= status <= 299:
        raise PluggyError("A Pluggy retornou um estado HTTP inesperado.")


def _retry_after_seconds(headers: Mapping[str, str], now: datetime) -> float | None:
    value = next(
        (header_value for key, header_value in headers.items() if key.lower() == "retry-after"),
        None,
    )
    if value is None:
        return None
    try:
        return max(0.0, float(value.strip()))
    except ValueError:
        pass
    try:
        retry_at = parsedate_to_datetime(value)
    except (TypeError, ValueError, OverflowError):
        return None
    if retry_at.tzinfo is None:
        retry_at = retry_at.replace(tzinfo=UTC)
    return max(0.0, (retry_at - now).total_seconds())
