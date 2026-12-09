from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from math import isfinite
from uuid import UUID

from fall.application.ports import LoansReader
from fall.application.sheet_publication import (
    SheetGateway,
    ManagedSheetPublisher,
    SheetHookError,
    SheetHookState,
    SheetLayout,
    SheetRecord,
)


_LOAN_LAYOUT = SheetLayout(
    "Dívidas e investimentos",
    4,
    (
        "Tipo",
        "Credor",
        "Saldo original",
        "Saldo atual",
        "Juros a.a.",
        "Parcela mensal",
        "Vencimento",
        "Prioridade",
        "Status",
        "Observação",
    ),
    5,
    16,
    ((0, 4), (6, 7)),
    append_only=False,
    conflict_columns=(0, 1),
)
_EPOCH = date(1899, 12, 30)


@dataclass(frozen=True)
class LoanSheetHookResult:
    eligible_loans: int
    skipped_loans: int
    newly_reserved_rows: int
    rows_written: int


class LoansSheetSync:
    def __init__(
        self,
        source: LoansReader,
        sheet: SheetGateway,
        state: SheetHookState,
        creditors: Mapping[UUID, str],
    ) -> None:
        self._source = source
        self._publisher = ManagedSheetPublisher(sheet, state, _LOAN_LAYOUT)
        self._creditors = creditors

    def run(
        self,
        *,
        item_id: UUID,
        spreadsheet_id: str,
        initial_reconciliation_confirmed: bool,
    ) -> LoanSheetHookResult:
        skipped = 0

        def read_records() -> tuple[SheetRecord, ...]:
            nonlocal skipped
            records = []
            for loan in self._source.list_loans(item_id):
                creditor = self._creditors.get(loan.id)
                if (
                    loan.currency_code != "BRL"
                    or not creditor
                    or loan.outstanding_balance is None
                ):
                    skipped += 1
                    continue
                records.append(
                    SheetRecord(
                        (item_id, loan.id),
                        (
                            loan.product_name,
                            creditor,
                            _amount(loan.contract_amount),
                            _amount(loan.outstanding_balance),
                            "",
                            "",
                            _due_date(loan.due_date),
                            "",
                            "",
                            "",
                        ),
                    )
                )
            return tuple(records)

        result = self._publisher.run(
            item_id=item_id,
            spreadsheet_id=spreadsheet_id,
            initial_reconciliation_confirmed=initial_reconciliation_confirmed,
            read_records=read_records,
        )
        return LoanSheetHookResult(
            result.eligible_records,
            skipped,
            result.newly_reserved_rows,
            result.rows_written,
        )


def _amount(value: Decimal | None) -> float | None:
    if value is None:
        return None
    if not value.is_finite() or value < 0:
        raise SheetHookError("A fonte retornou um valor de empréstimo inválido.")
    number = float(value)
    if not isfinite(number):
        raise SheetHookError("A fonte retornou um valor fora do intervalo suportado.")
    return number


def _due_date(value: str | None) -> int | None:
    if value is None:
        return None
    try:
        contract_date = datetime.fromisoformat(value.replace("Z", "+00:00")).date()
    except ValueError:
        raise SheetHookError(
            "A fonte retornou um vencimento de empréstimo inválido."
        ) from None
    return (contract_date - _EPOCH).days
