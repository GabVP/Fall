import json
from collections.abc import Callable, Mapping, Sequence
from contextlib import AbstractContextManager
from dataclasses import dataclass, field, replace
from hashlib import sha256
from typing import Protocol
from uuid import UUID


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
    published_positions: tuple[tuple[UUID, str | None], ...] = ()
    pending_positions: tuple[tuple[UUID, str | None], ...] = ()
    owned_position_ids: tuple[UUID, ...] = ()


class SheetGateway(Protocol):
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
class SheetLayout:
    sheet_name: str
    header_row: int
    headers: tuple[str, ...]
    first_row: int
    last_row: int
    write_groups: tuple[tuple[int, int], ...]
    append_only: bool = True
    conflict_columns: tuple[int, ...] = ()
    require_existing_records: bool = False

    @property
    def owned_columns(self) -> tuple[int, ...]:
        return tuple(
            column for start, end in self.write_groups for column in range(start, end)
        )

    @property
    def read_range(self) -> str:
        return f"'{self.sheet_name}'!A{self.first_row}:{chr(64 + len(self.headers))}"


@dataclass(frozen=True, repr=False)
class SheetRecord:
    key: tuple[UUID, UUID]
    values: tuple[str | int | float | None, ...]
    source_positions: tuple[tuple[UUID, str | None], ...] = ()
    publish: bool = True


@dataclass(frozen=True)
class SheetPublicationResult:
    eligible_records: int
    newly_reserved_rows: int
    rows_written: int


class ManagedSheetPublisher:
    def __init__(
        self, sheet: SheetGateway, state: SheetHookState, layout: SheetLayout
    ) -> None:
        self._sheet = sheet
        self._state = state
        self._layout = layout

    def run(
        self,
        *,
        item_id: UUID,
        spreadsheet_id: str,
        initial_reconciliation_confirmed: bool,
        read_records: Callable[[], Sequence[SheetRecord]],
    ) -> SheetPublicationResult:
        layout = self._layout
        with self._state.locked():
            mapping = self._state.load(spreadsheet_id, item_id)
            if mapping is None and not initial_reconciliation_confirmed:
                raise SheetHookError(
                    "A primeira publicação exige backup e conciliação humana confirmados."
                )
            self._verify_headers(spreadsheet_id)
            existing_rows = self._sheet.read_values(spreadsheet_id, layout.read_range)
            records = tuple(read_records())
            if any(len(record.values) != len(layout.headers) for record in records):
                raise SheetHookError(
                    "A projeção não corresponde ao mapeamento aprovado."
                )
            row_mapping = {} if mapping is None else dict(mapping)
            self._verify_managed_rows(existing_rows, row_mapping)
            position_owners = {}
            for key, row in row_mapping.items():
                for position_id in row.owned_position_ids:
                    if position_owners.setdefault(position_id, key) != key:
                        raise SheetHookError(
                            "O estado contém posições em grupos conflitantes."
                        )
            for record in records:
                for position_id, _ in record.source_positions:
                    if (
                        position_owners.setdefault(position_id, record.key)
                        != record.key
                    ):
                        raise SheetHookError(
                            "Uma posição mudou de grupo; conciliação necessária."
                        )
            records = tuple(record for record in records if record.publish)
            if layout.require_existing_records and set(row_mapping) - {
                record.key for record in records
            }:
                raise SheetHookError(
                    "Um grupo gerido está ausente ou incompleto; conciliação necessária."
                )
            if len({record.key for record in records}) != len(records):
                raise SheetHookError(
                    "A fonte repetiu uma identidade; publicação interrompida."
                )
            occupied = {
                layout.first_row + offset
                for offset, row in enumerate(existing_rows)
                if offset <= layout.last_row - layout.first_row
                and any(value not in (None, "") for value in row)
            }
            managed = {row.row_number for row in row_mapping.values()}
            if layout.conflict_columns:
                incoming = {
                    tuple(record.values[index] for index in layout.conflict_columns)
                    for record in records
                }
                for offset, row in enumerate(
                    existing_rows[: layout.last_row - layout.first_row + 1]
                ):
                    if layout.first_row + offset in managed:
                        continue
                    label = tuple(
                        row[index] if index < len(row) else ""
                        for index in layout.conflict_columns
                    )
                    if label in incoming:
                        raise SheetHookError(
                            "Há uma linha manual coincidente; conciliação necessária."
                        )
            start = (
                max(occupied | managed, default=layout.first_row - 1) + 1
                if layout.append_only
                else layout.first_row
            )
            available = [
                row
                for row in range(start, layout.last_row + 1)
                if row not in occupied | managed
            ]
            new_records = [
                record for record in records if record.key not in row_mapping
            ]
            if len(new_records) > len(available):
                raise SheetHookError(
                    "A área não tem linhas vazias suficientes; nenhuma linha foi escrita."
                )
            for record, row_number in zip(new_records, available):
                row_mapping[record.key] = ManagedSheetRow(row_number, None)

            resolved = []
            for record in records:
                managed_row = row_mapping[record.key]
                offset = managed_row.row_number - layout.first_row
                prior = existing_rows[offset] if offset < len(existing_rows) else ()
                values = tuple(
                    value
                    if value is not None
                    else (prior[index] if index < len(prior) else "")
                    for index, value in enumerate(record.values)
                )
                resolved_record = replace(record, values=values)
                fingerprint = self._fingerprint(values)
                if (
                    managed_row.pending_fingerprint is not None
                    and managed_row.pending_fingerprint != fingerprint
                ):
                    raise SheetHookError(
                        "A fonte mudou durante uma publicação pendente; conciliação necessária."
                    )
                row_mapping[record.key] = replace(
                    managed_row,
                    pending_fingerprint=fingerprint,
                    pending_positions=record.source_positions,
                    owned_position_ids=tuple(
                        sorted(
                            set(managed_row.owned_position_ids)
                            | {
                                position_id
                                for position_id, _ in record.source_positions
                            },
                            key=str,
                        )
                    ),
                )
                resolved.append(resolved_record)

            self._verify_unique_fingerprints(existing_rows, row_mapping)
            current_rows = self._sheet.read_values(spreadsheet_id, layout.read_range)
            if current_rows != existing_rows:
                raise SheetHookError(
                    "A planilha mudou durante a coleta; nenhuma linha foi escrita."
                )
            # Reserva antes do envio para que uma repetição reutilize as mesmas linhas.
            self._state.save(spreadsheet_id, item_id, row_mapping)
            writes = []
            for record in resolved:
                row_number = row_mapping[record.key].row_number
                for start_column, end_column in layout.write_groups:
                    writes.append(
                        SheetValueWrite(
                            range=f"'{layout.sheet_name}'!{chr(65 + start_column)}{row_number}:{chr(64 + end_column)}{row_number}",
                            values=(record.values[start_column:end_column],),
                        )
                    )
            if writes:
                self._sheet.batch_update_cells(spreadsheet_id, writes)
            for record in resolved:
                row = row_mapping[record.key]
                row_mapping[record.key] = replace(
                    row,
                    published_fingerprint=row.pending_fingerprint,
                    pending_fingerprint=None,
                    published_positions=row.pending_positions,
                    pending_positions=(),
                )
            self._state.save(spreadsheet_id, item_id, row_mapping)
            return SheetPublicationResult(len(records), len(new_records), len(records))

    def check(
        self,
        *,
        item_id: UUID,
        spreadsheet_id: str,
        initial_reconciliation_confirmed: bool,
    ) -> None:
        with self._state.locked():
            mapping = self._state.load(spreadsheet_id, item_id)
            if mapping is None and not initial_reconciliation_confirmed:
                raise SheetHookError(
                    "A primeira publicação exige backup e conciliação humana confirmados."
                )
            self._verify_headers(spreadsheet_id)
            rows = self._sheet.read_values(spreadsheet_id, self._layout.read_range)
            self._verify_managed_rows(rows, mapping or {})
            self._verify_unique_fingerprints(rows, mapping or {})

    def _verify_headers(self, spreadsheet_id: str) -> None:
        layout = self._layout
        headers = self._sheet.read_values(
            spreadsheet_id,
            f"'{layout.sheet_name}'!A{layout.header_row}:{chr(64 + len(layout.headers))}{layout.header_row}",
        )
        if headers != (layout.headers,):
            raise SheetHookError(
                "Os cabeçalhos diferem do mapeamento aprovado; nenhuma linha foi escrita."
            )

    def _fingerprint(self, row: Sequence[object]) -> str:
        cells = list(row) + [""] * (len(self._layout.headers) - len(row))
        values = [cells[index] for index in self._layout.owned_columns]
        for index, value in enumerate(values):
            if type(value) in (int, float):
                values[index] = float(value)
        encoded = json.dumps(
            values, ensure_ascii=False, separators=(",", ":"), allow_nan=False
        )
        return sha256(encoded.encode("utf-8")).hexdigest()

    def _verify_managed_rows(
        self,
        rows: Sequence[Sequence[object]],
        mapping: Mapping[tuple[UUID, UUID], ManagedSheetRow],
    ) -> None:
        for managed in mapping.values():
            offset = managed.row_number - self._layout.first_row
            row = rows[offset] if offset < len(rows) else ()
            if not any(value not in (None, "") for value in row):
                if managed.published_fingerprint is None:
                    continue
            elif self._fingerprint(row) in {
                managed.published_fingerprint,
                managed.pending_fingerprint,
            }:
                continue
            raise SheetHookError(
                "Uma linha gerida foi alterada ou deslocada; conciliação necessária."
            )

    def _verify_unique_fingerprints(
        self,
        rows: Sequence[Sequence[object]],
        mapping: Mapping[tuple[UUID, UUID], ManagedSheetRow],
    ) -> None:
        owners: dict[str, int] = {}
        for managed in mapping.values():
            for fingerprint in (
                managed.published_fingerprint,
                managed.pending_fingerprint,
            ):
                if (
                    fingerprint is not None
                    and owners.setdefault(fingerprint, managed.row_number)
                    != managed.row_number
                ):
                    raise SheetHookError(
                        "Linhas geridas indistinguíveis; conciliação necessária."
                    )
        for offset, row in enumerate(rows):
            if not any(value not in (None, "") for value in row):
                continue
            owner = owners.get(self._fingerprint(row))
            if owner is not None and owner != self._layout.first_row + offset:
                raise SheetHookError(
                    "Uma linha gerida foi deslocada ou duplicada; conciliação necessária."
                )
