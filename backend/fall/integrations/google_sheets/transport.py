import math
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime

from requests import ConnectionError, RequestException, Session, Timeout
from requests.adapters import HTTPAdapter
from requests.exceptions import SSLError


TRANSIENT_STATUSES = {429, 500, 502, 503, 504}


class SheetsApiError(RuntimeError):
    pass


class AuthenticationTransientError(SheetsApiError):
    def __init__(self, retry_after_seconds: float = 0) -> None:
        super().__init__("Falha temporária ao autenticar na Google Sheets API.")
        self.retry_after_seconds = retry_after_seconds


@dataclass(frozen=True, repr=False)
class _TokenResponse:
    status: int
    headers: Mapping[str, str]
    data: bytes


class ControlledAuthRequest:
    def __init__(self) -> None:
        self._session = Session()
        self._session.mount("https://", HTTPAdapter(max_retries=0))
        self._session.mount("http://", HTTPAdapter(max_retries=0))

    def __call__(
        self,
        url: str,
        method: str = "GET",
        body: bytes | None = None,
        headers: Mapping[str, str] | None = None,
        **kwargs: object,
    ) -> _TokenResponse:
        if not isinstance(url, str) or not url.startswith("https://"):
            raise SheetsApiError("A autenticação Google exige um endpoint HTTPS.")
        options = {**kwargs, "timeout": 20, "allow_redirects": False}
        try:
            response = self._session.request(
                method, url, data=body, headers=headers, **options
            )
        except SSLError:
            raise SheetsApiError(
                "A conexão TLS da autenticação Google foi recusada."
            ) from None
        except (ConnectionError, Timeout):
            raise AuthenticationTransientError() from None
        except RequestException:
            raise SheetsApiError(
                "Falha de comunicação na autenticação Google."
            ) from None
        # Falhas não voltam ao SDK OAuth, que possui seu próprio loop de retries.
        if response.status_code in TRANSIENT_STATUSES:
            raise AuthenticationTransientError(
                retry_after_seconds(response.headers.get("Retry-After"))
            )
        if response.status_code != 200:
            raise SheetsApiError(
                f"A autenticação Google recusou a operação (HTTP {response.status_code})."
            )
        return _TokenResponse(response.status_code, response.headers, response.content)

    def close(self) -> None:
        self._session.close()


def retry_after_seconds(value: str | None) -> float:
    if value is None:
        return 0.0
    try:
        seconds = float(value)
        if math.isfinite(seconds):
            return max(0.0, seconds)
    except ValueError:
        pass
    try:
        instant = parsedate_to_datetime(value)
        if instant.tzinfo is None:
            instant = instant.replace(tzinfo=UTC)
        return max(0.0, (instant - datetime.now(UTC)).total_seconds())
    except (TypeError, ValueError, OverflowError):
        raise SheetsApiError(
            "A Google Sheets API retornou Retry-After inválido."
        ) from None
