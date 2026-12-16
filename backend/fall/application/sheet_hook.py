from dataclasses import dataclass, field
from datetime import date, datetime
from math import isfinite
from uuid import UUID
from zoneinfo import ZoneInfo

from fall.application.ports import BankTransactionsReader, ProviderBankTransaction
from fall.application.sheet_publication import (
    ManagedSheetPublisher,
    SheetGateway,
    SheetHookError,
    SheetHookState,
    SheetLayout,
    SheetRecord,
)


_SHEETS_EPOCH = date(1899, 12, 30)
_SAO_PAULO = ZoneInfo("America/Sao_Paulo")
BANK_LAYOUT = SheetLayout(
    "Lançamentos",
    3,
    (
        "Data",
        "Tipo",
        "Categoria",
        "Descrição",
        "Banco ou conta",
        "Valor",
        "Recorrente?",
        "Conferido?",
    ),
    4,
    203,
    ((0, 2), (3, 6)),
)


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
        sheet: SheetGateway,
        state: SheetHookState,
        *,
        transactions_from_date: date | None = None,
    ) -> None:
        self._source = source
        self._publisher = ManagedSheetPublisher(sheet, state, BANK_LAYOUT)
        self._transactions_from_date = transactions_from_date

    def run(
        self,
        *,
        item_id: UUID,
        spreadsheet_id: str,
        initial_reconciliation_confirmed: bool,
    ) -> SheetHookResult:
        result = self._publisher.run(
            item_id=item_id,
            spreadsheet_id=spreadsheet_id,
            initial_reconciliation_confirmed=initial_reconciliation_confirmed,
            read_records=lambda: tuple(
                SheetRecord(
                    (transaction.account_id, transaction.transaction_id),
                    (
                        transaction.sheet_date,
                        transaction.direction,
                        "",
                        transaction.description,
                        transaction.account_name,
                        transaction.amount,
                        "",
                        "",
                    ),
                )
                for transaction in self._read_eligible_transactions(item_id)
            ),
        )
        return SheetHookResult(
            result.eligible_records, result.newly_reserved_rows, result.rows_written
        )

    def _read_eligible_transactions(
        self, item_id: UUID
    ) -> tuple[_NormalizedTransaction, ...]:
        first_sheet_date = (
            (self._transactions_from_date - _SHEETS_EPOCH).days
            if self._transactions_from_date is not None
            else None
        )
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
                normalized_transaction = _normalize_transaction(
                    account.name, transaction
                )
                key = (
                    normalized_transaction.account_id,
                    normalized_transaction.transaction_id,
                )
                prior = normalized.get(key)
                if prior is not None and prior != normalized_transaction:
                    raise SheetHookError(
                        "A Pluggy repetiu uma identidade com conteúdo divergente; "
                        "publicação interrompida."
                    )
                normalized[key] = normalized_transaction
        return tuple(
            sorted(
                (
                    transaction
                    for transaction in normalized.values()
                    if first_sheet_date is None
                    or transaction.sheet_date >= first_sheet_date
                ),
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
        raise SheetHookError(
            "A Pluggy retornou um valor inválido; nenhuma linha foi escrita."
        )
    try:
        instant = datetime.fromisoformat(transaction.date.replace("Z", "+00:00"))
    except ValueError:
        raise SheetHookError(
            "A Pluggy retornou uma data inválida; nenhuma linha foi escrita."
        ) from None
    if instant.tzinfo is None or instant.utcoffset() is None:
        raise SheetHookError(
            "A Pluggy retornou uma data sem fuso; nenhuma linha foi escrita."
        )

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
