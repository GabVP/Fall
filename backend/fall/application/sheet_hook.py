import json
from collections.abc import Mapping, Sequence
from contextlib import AbstractContextManager
from dataclasses import dataclass, field
from datetime import date, datetime
from hashlib import sha256
from math import isfinite
from typing import Protocol
from uuid import UUID
from zoneinfo import ZoneInfo

from fall.application.ports import BankTransactionsReader, ProviderBankTransaction


_FIRST_ROW = 4
_LAST_ROW = 203
_SHEETS_EPOCH = date(1899, 12, 30)
_SHEET_NAME = "'Lançamentos'"
_EXPECTED_HEADERS = (
    "Data",
    "Tipo",
    "Categoria",
    "Descrição",
    "Banco ou conta",
    "Valor",
    "Recorrente?",
    "Conferido?",
)
_SAO_PAULO = ZoneInfo("America/Sao_Paulo")


class SheetHookError(RuntimeError):
    pass


@dataclass(frozen=True, repr=False)
class SheetValueWrite:
    range: str = field(repr=False)
    values: tuple[tuple[str | int | float, ...], ...] = field(repr=False)


@dataclass(frozen=True, repr=False)
class ManagedSheetRow:
    row_number: int
    published_fingerprint: str | None
    pending_fingerprint: str | None = None


class BankTransactionsSheet(Protocol):
    def read_values(
        self, spreadsheet_id: str, a1_range: str
    ) -> tuple[tuple[object, ...], ...]: ...

    def batch_update_cells(
        self, spreadsheet_id: str, data: Sequence[SheetValueWrite]
    ) -> None: ...


class SheetHookState(Protocol):
    def locked(self) -> AbstractContextManager[None]: ...

    def load(
        self, spreadsheet_id: str, item_id: UUID
    ) -> dict[tuple[UUID, UUID], ManagedSheetRow] | None: ...

    def save(
        self,
        spreadsheet_id: str,
        item_id: UUID,
        rows: Mapping[tuple[UUID, UUID], ManagedSheetRow],
    ) -> None: ...


@dataclass(frozen=True)
class SheetHookResult:
    eligible_transactions: int
    newly_reserved_rows: int
    rows_written: int


@dataclass(frozen=True, repr=False)
class _NormalizedTransaction:
    account_id: UUID = field(repr=False)
    transaction_id: UUID = field(repr=False)
    sheet_date: int
    direction: str
    description: str = field(repr=False)
    account_name: str = field(repr=False)
    amount: float = field(repr=False)


class BankTransactionsSheetSync:
    def __init__(
        self,
        source: BankTransactionsReader,
        sheet: BankTransactionsSheet,
        state: SheetHookState,
    ) -> None:
        self._source = source
        self._sheet = sheet
        self._state = state

    def run(
        self,
        *,
        item_id: UUID,
        spreadsheet_id: str,
        initial_reconciliation_confirmed: bool,
    ) -> SheetHookResult:
        with self._state.locked():
            mapping = self._state.load(spreadsheet_id, item_id)
            if mapping is None and not initial_reconciliation_confirmed:
                raise SheetHookError(
                    "A primeira publicação exige backup e conciliação humana confirmados."
                )

            self._verify_headers(spreadsheet_id)
            existing_rows = self._sheet.read_values(
                spreadsheet_id, f"{_SHEET_NAME}!A{_FIRST_ROW}:H"
            )
            occupied_rows = _occupied_sheet_rows(existing_rows)
            transactions = self._read_eligible_transactions(item_id)
            row_mapping = {} if mapping is None else dict(mapping)
            _verify_managed_rows(existing_rows, row_mapping)

            managed_rows = {row.row_number for row in row_mapping.values()}
            last_used_row = max(occupied_rows | managed_rows, default=_FIRST_ROW - 1)
            available_rows = [
                row_number
                for row_number in range(last_used_row + 1, _LAST_ROW + 1)
                if row_number not in managed_rows and row_number not in occupied_rows
            ]
            new_transactions = [
                transaction
                for transaction in transactions
                if (transaction.account_id, transaction.transaction_id) not in row_mapping
            ]
            if len(new_transactions) > len(available_rows):
                raise SheetHookError(
                    "A área Lançamentos não tem linhas vazias suficientes; "
                    "nenhuma linha foi escrita."
                )

            for transaction, row_number in zip(new_transactions, available_rows):
                row_mapping[(transaction.account_id, transaction.transaction_id)] = ManagedSheetRow(
                    row_number=row_number,
                    published_fingerprint=None,
                    pending_fingerprint=_transaction_fingerprint(transaction),
                )

            for transaction in transactions:
                key = (transaction.account_id, transaction.transaction_id)
                row = row_mapping[key]
                fingerprint = _transaction_fingerprint(transaction)
                if row.pending_fingerprint is not None and row.pending_fingerprint != fingerprint:
                    raise SheetHookError(
                        "A fonte mudou durante uma publicação pendente; conciliação necessária."
                    )
                row_mapping[key] = ManagedSheetRow(
                    row.row_number, row.published_fingerprint, fingerprint
                )

            _verify_unique_fingerprints(existing_rows, row_mapping)
            current_rows = self._sheet.read_values(
                spreadsheet_id, f"{_SHEET_NAME}!A{_FIRST_ROW}:H"
            )
            if current_rows != existing_rows:
                raise SheetHookError("A planilha mudou durante a coleta; nenhuma linha foi escrita.")

            # Reserva antes do envio para que uma repetição reutilize as mesmas linhas.
            self._state.save(spreadsheet_id, item_id, row_mapping)
            writes = _writes_for_transactions(transactions, row_mapping)
            if writes:
                self._sheet.batch_update_cells(spreadsheet_id, writes)
            for transaction in transactions:
                key = (transaction.account_id, transaction.transaction_id)
                row = row_mapping[key]
                row_mapping[key] = ManagedSheetRow(row.row_number, row.pending_fingerprint)
            self._state.save(spreadsheet_id, item_id, row_mapping)
            return SheetHookResult(
                eligible_transactions=len(transactions),
                newly_reserved_rows=len(new_transactions),
                rows_written=len(transactions),
            )

    def _verify_headers(self, spreadsheet_id: str) -> None:
        rows = self._sheet.read_values(spreadsheet_id, f"{_SHEET_NAME}!A3:H3")
        if len(rows) != 1 or tuple(rows[0]) != _EXPECTED_HEADERS:
            raise SheetHookError(
                "Os cabeçalhos de Lançamentos diferem do mapeamento aprovado; "
                "nenhuma linha foi escrita."
            )

    def _read_eligible_transactions(
        self, item_id: UUID
    ) -> tuple[_NormalizedTransaction, ...]:
        normalized: dict[tuple[UUID, UUID], _NormalizedTransaction] = {}
        for account in self._source.list_accounts(item_id):
            if (
                account.type != "BANK"
                or account.currency_code != "BRL"
                or not isinstance(account.name, str)
                or not account.name.strip()
            ):
                continue
            for transaction in self._source.list_transactions(account.id):
                if transaction.account_id != account.id:
                    raise SheetHookError(
                        "A Pluggy retornou uma transação fora da conta consultada."
                    )
                if (
                    transaction.status != "POSTED"
                    or transaction.currency_code != "BRL"
                    or transaction.type not in {"CREDIT", "DEBIT"}
                ):
                    continue
                normalized_transaction = _normalize_transaction(account.name, transaction)
                key = (normalized_transaction.account_id, normalized_transaction.transaction_id)
                prior = normalized.get(key)
                if prior is not None and prior != normalized_transaction:
                    raise SheetHookError(
                        "A Pluggy repetiu uma identidade com conteúdo divergente; "
                        "publicação interrompida."
                    )
                normalized[key] = normalized_transaction
        return tuple(
            sorted(
                normalized.values(),
                key=lambda transaction: (
                    transaction.sheet_date,
                    transaction.account_name.casefold(),
                    str(transaction.account_id),
                    str(transaction.transaction_id),
                ),
            )
        )


def _normalize_transaction(
    account_name: str, transaction: ProviderBankTransaction
) -> _NormalizedTransaction:
    if not transaction.amount.is_finite():
        raise SheetHookError("A Pluggy retornou um valor inválido; nenhuma linha foi escrita.")
    try:
        instant = datetime.fromisoformat(transaction.date.replace("Z", "+00:00"))
    except ValueError:
        raise SheetHookError(
            "A Pluggy retornou uma data inválida; nenhuma linha foi escrita."
        ) from None
    if instant.tzinfo is None or instant.utcoffset() is None:
        raise SheetHookError("A Pluggy retornou uma data sem fuso; nenhuma linha foi escrita.")

    local_date = instant.astimezone(_SAO_PAULO).date()
    sheet_date = (local_date - _SHEETS_EPOCH).days
    direction = "Entrada" if transaction.type == "CREDIT" else "Saída"
    magnitude = float(abs(transaction.amount))
    if not isfinite(magnitude):
        raise SheetHookError("A Pluggy retornou um valor fora do intervalo suportado.")

    return _NormalizedTransaction(
        account_id=transaction.account_id,
        transaction_id=transaction.id,
        sheet_date=sheet_date,
        direction=direction,
        description=transaction.description,
        account_name=account_name,
        amount=magnitude,
    )


def _occupied_sheet_rows(rows: Sequence[Sequence[object]]) -> set[int]:
    occupied: set[int] = set()
    for offset, row in enumerate(rows):
        if len(row) > 8:
            raise SheetHookError("A leitura do Sheets excedeu as colunas autorizadas.")
        if offset <= _LAST_ROW - _FIRST_ROW and any(value not in (None, "") for value in row):
            occupied.add(_FIRST_ROW + offset)
    return occupied


def _row_fingerprint(row: Sequence[object]) -> str:
    cells = list(row) + [""] * (8 - len(row))
    values = [cells[index] for index in (0, 1, 3, 4, 5)]
    for index in (0, 4):
        value = values[index]
        if type(value) in (int, float):
            values[index] = float(value)
    encoded = json.dumps(values, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    return sha256(encoded.encode("utf-8")).hexdigest()


def _transaction_fingerprint(transaction: _NormalizedTransaction) -> str:
    return _row_fingerprint((
        transaction.sheet_date, transaction.direction, "", transaction.description,
        transaction.account_name, transaction.amount,
    ))


def _verify_managed_rows(
    rows: Sequence[Sequence[object]],
    mapping: Mapping[tuple[UUID, UUID], ManagedSheetRow],
) -> None:
    for managed in mapping.values():
        offset = managed.row_number - _FIRST_ROW
        row = rows[offset] if offset < len(rows) else ()
        if not any(value not in (None, "") for value in row):
            if managed.published_fingerprint is None:
                continue
        elif _row_fingerprint(row) in {
            managed.published_fingerprint, managed.pending_fingerprint
        }:
            continue
        raise SheetHookError(
            "Uma linha gerida foi alterada ou deslocada; conciliação necessária."
        )


def _verify_unique_fingerprints(
    rows: Sequence[Sequence[object]],
    mapping: Mapping[tuple[UUID, UUID], ManagedSheetRow],
) -> None:
    owners: dict[str, int] = {}
    for managed in mapping.values():
        for fingerprint in (managed.published_fingerprint, managed.pending_fingerprint):
            if fingerprint is None:
                continue
            if owners.setdefault(fingerprint, managed.row_number) != managed.row_number:
                raise SheetHookError("Linhas geridas indistinguíveis; conciliação necessária.")
    for offset, row in enumerate(rows):
        if not any(value not in (None, "") for value in row):
            continue
        owner = owners.get(_row_fingerprint(row))
        if owner is not None and owner != _FIRST_ROW + offset:
            raise SheetHookError("Uma linha gerida foi deslocada ou duplicada; conciliação necessária.")


def _writes_for_transactions(
    transactions: Sequence[_NormalizedTransaction],
    mapping: Mapping[tuple[UUID, UUID], ManagedSheetRow],
) -> tuple[SheetValueWrite, ...]:
    writes: list[SheetValueWrite] = []
    for transaction in transactions:
        row_number = mapping[(transaction.account_id, transaction.transaction_id)].row_number
        writes.append(
            SheetValueWrite(
                range=f"{_SHEET_NAME}!A{row_number}:B{row_number}",
                values=((transaction.sheet_date, transaction.direction),),
            )
        )
        writes.append(
            SheetValueWrite(
                range=f"{_SHEET_NAME}!D{row_number}:F{row_number}",
                values=((transaction.description, transaction.account_name, transaction.amount),),
            )
        )
    return tuple(writes)
