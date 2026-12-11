import json
from collections import defaultdict
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from math import isfinite
from unicodedata import normalize
from uuid import UUID, uuid5

from fall.application.ports import InvestmentsReader, ProviderInvestment
from fall.application.sheet_publication import (
    ManagedSheetPublisher,
    SheetGateway,
    SheetHookError,
    SheetHookState,
    SheetLayout,
    SheetRecord,
)


INVESTMENT_LAYOUT = SheetLayout(
    "Dívidas e investimentos",
    23,
    (
        "Classe",
        "Instituição",
        "Valor investido",
        "Valor atual",
        "Aporte mensal",
        "Liquidez",
        "Objetivo",
    ),
    24,
    35,
    ((0, 4),),
    append_only=False,
    conflict_columns=(0, 1),
    require_existing_records=True,
)
_SUBTYPES = {
    "FIXED_INCOME": {
        "CRI",
        "CRA",
        "LCI",
        "LCA",
        "LC",
        "TREASURY",
        "DEBENTURES",
        "CDB",
        "LIG",
        "LF",
    },
    "MUTUAL_FUND": {
        "INVESTMENT_FUND",
        "STOCK_FUND",
        "MULTIMARKET_FUND",
        "EXCHANGE_FUND",
        "FIXED_INCOME_FUND",
        "FIP_FUND",
        "OFFSHORE_FUND",
        "ETF_FUND",
    },
}
_CLASSES = {
    ("EQUITY", "STOCK"): "Ações",
    ("EQUITY", "BDR"): "Ações",
    ("EQUITY", "REAL_ESTATE_FUND"): "Fundos",
    ("ETF", "ETF"): "ETF",
    ("SECURITY", "RETIREMENT"): "Previdência",
    ("SECURITY", "PGBL"): "Previdência",
    ("SECURITY", "VGBL"): "Previdência",
    ("EQUITY", "DERIVATIVES"): "Outros",
    ("EQUITY", "OPTION"): "Outros",
    ("COE", "STRUCTURED_NOTE"): "Outros",
}


@dataclass(frozen=True)
class InvestmentSheetHookResult:
    eligible_groups: int
    skipped_positions: int
    incomplete_groups: int
    newly_reserved_rows: int
    rows_written: int


class InvestmentsSheetSync:
    def __init__(
        self,
        source: InvestmentsReader,
        sheet: SheetGateway,
        state: SheetHookState,
        institutions: Mapping[UUID, str],
    ) -> None:
        self._source = source
        self._publisher = ManagedSheetPublisher(sheet, state, INVESTMENT_LAYOUT)
        self._institutions = institutions

    def run(
        self,
        *,
        item_id: UUID,
        spreadsheet_id: str,
        initial_reconciliation_confirmed: bool,
    ) -> InvestmentSheetHookResult:
        skipped = 0
        incomplete = 0

        def read_records() -> tuple[SheetRecord, ...]:
            nonlocal skipped, incomplete
            groups: dict[tuple[str, str], list[ProviderInvestment]] = defaultdict(list)
            for position in self._source.list_investments(item_id):
                if position.status in {"PENDING", "TOTAL_WITHDRAWAL"} or (
                    position.currency_code is not None
                    and position.currency_code != "BRL"
                ):
                    skipped += 1
                    continue
                if position.status != "ACTIVE" or position.currency_code != "BRL":
                    raise SheetHookError(
                        "A fonte não confirma estado e moeda de todas as posições."
                    )
                class_name = _class_name(position)
                institution = (
                    position.institution_name or ""
                ).strip() or self._institutions.get(position.id)
                if not class_name or not institution or not institution.strip():
                    raise SheetHookError(
                        "Há posição sem classe ou instituição segura; confirme o mapeamento na origem."
                    )
                groups[(class_name, normalize("NFC", institution.strip()))].append(
                    position
                )

            records = []
            for (class_name, institution), positions in sorted(groups.items()):
                balance = _sum_values([position.balance for position in positions])
                original = _sum_values(
                    [position.amount_original for position in positions]
                )
                if (
                    balance is None
                    or original is None
                    or any(position.reference_date is None for position in positions)
                ):
                    incomplete += 1
                group_id = uuid5(
                    item_id, json.dumps([class_name, institution], ensure_ascii=False)
                )
                sources = tuple(
                    sorted(
                        (
                            (position.id, _reference_date(position.reference_date))
                            for position in positions
                        ),
                        key=lambda source: str(source[0]),
                    )
                )
                records.append(
                    SheetRecord(
                        (item_id, group_id),
                        (class_name, institution, original, balance, "", "", ""),
                        sources,
                        publish=balance is not None,
                    )
                )
            return tuple(records)

        result = self._publisher.run(
            item_id=item_id,
            spreadsheet_id=spreadsheet_id,
            initial_reconciliation_confirmed=initial_reconciliation_confirmed,
            read_records=read_records,
        )
        return InvestmentSheetHookResult(
            result.eligible_records,
            skipped,
            incomplete,
            result.newly_reserved_rows,
            result.rows_written,
        )


def _class_name(position: ProviderInvestment) -> str | None:
    if position.type in _SUBTYPES and position.subtype in _SUBTYPES[position.type]:
        return "Renda fixa" if position.type == "FIXED_INCOME" else "Fundos"
    return _CLASSES.get((position.type, position.subtype))


def _sum_values(values: list[Decimal | None]) -> float | None:
    if any(value is None or not value.is_finite() for value in values):
        return None
    total = float(sum(values, Decimal(0)))
    if not isfinite(total):
        raise SheetHookError("O total do grupo está fora do intervalo suportado.")
    return total


def _reference_date(value: str | None) -> str | None:
    if value is None:
        return None
    try:
        datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        raise SheetHookError("A fonte retornou data de referência inválida.") from None
    return value
