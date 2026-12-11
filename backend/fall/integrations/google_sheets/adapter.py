import math
import re
from collections.abc import Mapping, Sequence
from pathlib import Path
from random import uniform
from typing import Protocol
from urllib.parse import quote

from google.auth.exceptions import GoogleAuthError
from google.auth.transport.requests import AuthorizedSession
from google.oauth2 import service_account
from requests import ConnectionError, RequestException, Timeout
from requests.exceptions import SSLError

from fall.application.sheet_publication import SheetValueWrite
from fall.integrations.retry_wait import RetryDeferredError, wait_for_retry
from fall.integrations.google_sheets.transport import (
    TRANSIENT_STATUSES,
    AuthenticationTransientError,
    ControlledAuthRequest,
    SheetsApiError,
    retry_after_seconds,
)


_SHEETS_SCOPE = "https://www.googleapis.com/auth/spreadsheets"
_API_BASE_URL = "https://sheets.googleapis.com/v4/spreadsheets"
_A1_WRITE_RANGE = re.compile(
    r"^'(Lançamentos|Dívidas e investimentos)'!([A-Z]+)([1-9][0-9]*):([A-Z]+)([1-9][0-9]*)$"
)
_WRITE_AREAS = {
    "Lançamentos": ((4, 203, {(0, 2), (3, 6)}),),
    "Dívidas e investimentos": ((5, 16, {(0, 4), (6, 7)}), (24, 35, {(0, 4)})),
}


class GoogleSheetsAdapter:
    def __init__(
        self,
        service_account_file: Path,
        *,
        session: "SheetsSession | None" = None,
        retry_wait_limit_seconds: float = 60,
    ) -> None:
        self._session = session
        self._auth_request: ControlledAuthRequest | None = None
        self._retry_wait_limit_seconds = retry_wait_limit_seconds
        if self._session is None:
            try:
                credentials = service_account.Credentials.from_service_account_file(
                    str(service_account_file), scopes=(_SHEETS_SCOPE,)
                )
                self._auth_request = ControlledAuthRequest()
                self._session = AuthorizedSession(
                    credentials,
                    max_refresh_attempts=0,
                    refresh_timeout=20,
                    auth_request=self._auth_request,
                )
            except (GoogleAuthError, KeyError, OSError, TypeError, ValueError):
                if self._auth_request is not None:
                    self._auth_request.close()
                raise SheetsApiError(
                    "A credencial de serviço Google é inválida ou não pode ser lida."
                ) from None

    def read_values(
        self, spreadsheet_id: str, a1_range: str
    ) -> tuple[tuple[object, ...], ...]:
        url = self._values_url(spreadsheet_id, a1_range)
        try:
            response = self._request(
                "get",
                url,
                params={"majorDimension": "ROWS", "valueRenderOption": "FORMULA"},
                timeout=20,
            )
        except (GoogleAuthError, RequestException):
            raise SheetsApiError(
                "Falha de comunicação ao ler a planilha Google."
            ) from None
        body = self._response_body(response)
        values = body.get("values", [])
        if not isinstance(values, list) or any(
            not isinstance(row, list) for row in values
        ):
            raise SheetsApiError("A Google Sheets API retornou uma leitura inválida.")
        return tuple(tuple(row) for row in values)

    def batch_update_cells(
        self, spreadsheet_id: str, data: Sequence[SheetValueWrite]
    ) -> None:
        if not data:
            return
        sheet_ids: dict[str, int] = {}
        requests = []
        for item in data:
            match = _A1_WRITE_RANGE.fullmatch(item.range)
            if match is None:
                raise SheetsApiError(
                    "O intervalo de escrita está fora do escopo autorizado."
                )
            sheet_name = match.group(1)
            if sheet_name not in sheet_ids:
                sheet_ids[sheet_name] = self._sheet_id(spreadsheet_id, sheet_name)
            requests.append(_update_cells_request(item, sheet_ids[sheet_name]))
        url = f"{_API_BASE_URL}/{quote(spreadsheet_id, safe='')}:batchUpdate"
        try:
            response = self._request(
                "post", url, json={"requests": requests}, timeout=20
            )
        except (GoogleAuthError, RequestException):
            raise SheetsApiError(
                "Falha de comunicação ao publicar na planilha Google."
            ) from None
        self._response_body(response)

    def close(self) -> None:
        try:
            close = getattr(self._session, "close", None)
            if callable(close):
                close()
        finally:
            if self._auth_request is not None:
                self._auth_request.close()

    def _sheet_id(self, spreadsheet_id: str, sheet_name: str) -> int:
        url = f"{_API_BASE_URL}/{quote(spreadsheet_id, safe='')}"
        try:
            response = self._request(
                "get",
                url,
                params={"fields": "sheets.properties(sheetId,title)"},
                timeout=20,
            )
        except (GoogleAuthError, RequestException):
            raise SheetsApiError(
                "Falha de comunicação ao conferir a estrutura da planilha."
            ) from None
        body = self._response_body(response)
        sheets = body.get("sheets")
        if not isinstance(sheets, list):
            raise SheetsApiError("A planilha Google não contém a aba autorizada.")
        matches = []
        for sheet in sheets:
            properties = sheet.get("properties") if isinstance(sheet, dict) else None
            if isinstance(properties, dict) and properties.get("title") == sheet_name:
                matches.append(properties.get("sheetId"))
        if len(matches) != 1 or type(matches[0]) is not int:
            raise SheetsApiError("A planilha Google não contém a aba autorizada.")
        return matches[0]

    def _request(self, method: str, url: str, **kwargs: object) -> "SheetsResponse":
        for attempt in range(3):
            retry_after = 0.0
            try:
                response = getattr(self._session, method)(url, **kwargs)
            except AuthenticationTransientError as error:
                retry_after = error.retry_after_seconds
            except SSLError:
                raise SheetsApiError(
                    "A conexão TLS da Google Sheets API foi recusada."
                ) from None
            except (ConnectionError, Timeout):
                pass
            else:
                if response.status_code not in TRANSIENT_STATUSES:
                    return response
                retry_after = retry_after_seconds(response.headers.get("Retry-After"))
            if attempt == 2:
                if retry_after > 0:
                    raise RetryDeferredError(retry_after)
                raise SheetsApiError(
                    "A Google Sheets API permaneceu temporariamente indisponível."
                )
            wait_for_retry(
                max(uniform(0, 30 * (2**attempt)), retry_after),
                limit_seconds=self._retry_wait_limit_seconds,
            )
        raise SheetsApiError("Falha temporária na Google Sheets API.")

    @staticmethod
    def _values_url(spreadsheet_id: str, a1_range: str) -> str:
        encoded_id = quote(spreadsheet_id, safe="")
        encoded_range = quote(a1_range, safe="!:$")
        return f"{_API_BASE_URL}/{encoded_id}/values/{encoded_range}"

    @staticmethod
    def _response_body(response: "SheetsResponse") -> dict[str, object]:
        if response.status_code < 200 or response.status_code >= 300:
            raise SheetsApiError(
                f"A Google Sheets API recusou a operação (HTTP {response.status_code})."
            )
        try:
            body = response.json()
        except (TypeError, ValueError):
            raise SheetsApiError(
                "A Google Sheets API retornou uma resposta inválida."
            ) from None
        if not isinstance(body, dict):
            raise SheetsApiError("A Google Sheets API retornou uma resposta inválida.")
        return body


class SheetsResponse(Protocol):
    status_code: int
    headers: Mapping[str, str]

    def json(self) -> object: ...


class SheetsSession(Protocol):
    def get(
        self, url: str, *, params: dict[str, str], timeout: float
    ) -> SheetsResponse: ...

    def post(
        self, url: str, *, json: dict[str, object], timeout: float
    ) -> SheetsResponse: ...


def _update_cells_request(item: SheetValueWrite, sheet_id: int) -> dict[str, object]:
    match = _A1_WRITE_RANGE.fullmatch(item.range)
    if match is None:
        raise SheetsApiError("O intervalo de escrita está fora do escopo autorizado.")
    sheet_name, first_column, first_row, last_column, last_row = match.groups()
    row_start = int(first_row)
    row_end = int(last_row)
    start_column = _column_index(first_column)
    end_column = _column_index(last_column) + 1
    if (
        row_start != row_end
        or not any(
            first <= row_start <= last and (start_column, end_column) in columns
            for first, last, columns in _WRITE_AREAS[sheet_name]
        )
        or len(item.values) != 1
        or len(item.values[0]) != end_column - start_column
    ):
        raise SheetsApiError("O intervalo de escrita está fora do escopo autorizado.")

    cells = [_cell_data(value) for value in item.values[0]]
    return {
        "updateCells": {
            "range": {
                "sheetId": sheet_id,
                "startRowIndex": row_start - 1,
                "endRowIndex": row_start,
                "startColumnIndex": start_column,
                "endColumnIndex": end_column,
            },
            "rows": [{"values": cells}],
            "fields": "userEnteredValue",
        }
    }


def _cell_data(value: str | int | float) -> dict[str, object]:
    if isinstance(value, str):
        return {"userEnteredValue": {"stringValue": value}}
    if type(value) is int:
        return {"userEnteredValue": {"numberValue": value}}
    if type(value) is float and math.isfinite(value):
        return {"userEnteredValue": {"numberValue": value}}
    raise SheetsApiError("O valor de escrita está fora do formato autorizado.")


def _column_index(column: str) -> int:
    index = 0
    for character in column:
        index = index * 26 + ord(character) - ord("A") + 1
    return index - 1
