import json
import re
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from datetime import date, datetime
from pathlib import Path
from typing import Any
from uuid import UUID

from fall.application.sheet_publication import ManagedSheetRow
from fall.sheet_hook.private_files import FileLockError, locked_file, write_private_json


class SheetHookStateError(RuntimeError):
    def __init__(
        self, message: str = "Não foi possível ler ou salvar o estado do hook."
    ) -> None:
        super().__init__(message)


class JsonSheetHookState:
    def __init__(
        self,
        path: Path,
        *,
        area: str = "bank_transactions",
        lock_timeout_seconds: float = 30,
        transactions_from_date: date | None = None,
    ) -> None:
        if not path.is_absolute():
            raise SheetHookStateError(
                "O arquivo de estado do hook precisa usar caminho absoluto."
            )
        self._lock_timeout_seconds = lock_timeout_seconds
        self._path = path
        self._lock_path = path.with_name(path.name + ".lock")
        areas = {
            "bank_transactions": (4, 203, ("account_id", "transaction_id")),
            "loans": (5, 16, ("item_id", "loan_id")),
            "investments": (24, 35, ("item_id", "group_id")),
        }
        if area not in areas:
            raise SheetHookStateError("A área do estado é inválida.")
        self._area = area
        self._first_row, self._last_row, self._identity_fields = areas[area]
        if transactions_from_date is not None and (
            area != "bank_transactions" or type(transactions_from_date) is not date
        ):
            raise SheetHookStateError("A data inicial é válida somente para lançamentos.")
        self._transactions_from_date = (
            transactions_from_date.isoformat()
            if transactions_from_date is not None
            else None
        )
        self._version = 3 if transactions_from_date is not None else 2

    @contextmanager
    def locked(self) -> Iterator[None]:
        try:
            with locked_file(self._lock_path, self._lock_timeout_seconds):
                yield
        except FileLockError:
            raise SheetHookStateError(
                "O lock do estado está ocupado ou indisponível."
            ) from None

    def load(
        self,
        spreadsheet_id: str,
        item_id: UUID,
    ) -> dict[tuple[UUID, UUID], ManagedSheetRow] | None:
        if not self._path.exists():
            return None
        try:
            raw = json.loads(self._path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            raise SheetHookStateError(
                "O estado do hook está ilegível; nenhuma linha foi alterada."
            ) from None
        if (
            not isinstance(raw, dict)
            or type(raw.get("version")) is not int
            or raw.get("version") not in (2, 3)
        ):
            raise SheetHookStateError(
                "O estado não tem verificações de integridade compatíveis; "
                "concilie antes de substituir ou migrar o arquivo."
            )
        if raw.get("spreadsheet_id") != spreadsheet_id or raw.get("item_id") != str(
            item_id
        ):
            raise SheetHookStateError(
                "O destino ou item difere do estado existente; configure outro arquivo de estado."
            )
        if raw.get("area", "bank_transactions") != self._area:
            raise SheetHookStateError(
                "A área difere do estado existente; use um arquivo separado."
            )
        if (
            raw.get("version") != self._version
            or raw.get("transactions_from_date") != self._transactions_from_date
        ):
            raise SheetHookStateError(
                "A data inicial difere do estado existente; preserve os arquivos "
                "e concilie antes de alterar o período."
            )
        if raw.get("reconciled") is not True or not isinstance(raw.get("rows"), list):
            raise SheetHookStateError(
                "O estado do hook não contém uma reconciliação inicial válida."
            )

        mapping: dict[tuple[UUID, UUID], ManagedSheetRow] = {}
        occupied_rows: set[int] = set()
        for entry in raw["rows"]:
            if not isinstance(entry, dict):
                raise SheetHookStateError(
                    "O estado do hook contém um registro inválido."
                )
            scope_id = _uuid(entry.get(self._identity_fields[0]))
            record_id = _uuid(entry.get(self._identity_fields[1]))
            row_number = entry.get("row_number")
            published = entry.get("published_fingerprint")
            pending = entry.get("pending_fingerprint")
            published_positions = _positions(entry.get("published_positions", []))
            pending_positions = _positions(entry.get("pending_positions", []))
            owned_position_ids = _position_ids(entry.get("owned_position_ids", []))
            if (
                scope_id is None
                or record_id is None
                or (self._area != "bank_transactions" and scope_id != item_id)
                or type(row_number) is not int
                or not self._first_row <= row_number <= self._last_row
                or (scope_id, record_id) in mapping
                or row_number in occupied_rows
                or not _valid_fingerprint(published)
                or not _valid_fingerprint(pending)
                or (published is None and pending is None)
                or (
                    self._area == "investments"
                    and (
                        (published is not None and not published_positions)
                        or (pending is not None and not pending_positions)
                        or not {
                            position_id
                            for position_id, _ in published_positions
                            + pending_positions
                        }.issubset(owned_position_ids)
                    )
                )
            ):
                raise SheetHookStateError(
                    "O estado do hook contém uma identidade ou linha inválida."
                )
            mapping[(scope_id, record_id)] = ManagedSheetRow(
                row_number,
                published,
                pending,
                published_positions,
                pending_positions,
                owned_position_ids,
            )
            occupied_rows.add(row_number)
        return mapping

    def save(
        self,
        spreadsheet_id: str,
        item_id: UUID,
        rows: Mapping[tuple[UUID, UUID], ManagedSheetRow],
    ) -> None:
        data = {
            "version": self._version,
            **(
                {"transactions_from_date": self._transactions_from_date}
                if self._transactions_from_date is not None
                else {}
            ),
            "area": self._area,
            "spreadsheet_id": spreadsheet_id,
            "item_id": str(item_id),
            "reconciled": True,
            "rows": [
                {
                    self._identity_fields[0]: str(scope_id),
                    self._identity_fields[1]: str(record_id),
                    "row_number": row.row_number,
                    "published_fingerprint": row.published_fingerprint,
                    "pending_fingerprint": row.pending_fingerprint,
                    **(
                        {
                            "owned_position_ids": [
                                str(position_id)
                                for position_id in row.owned_position_ids
                            ],
                            "published_positions": [
                                {
                                    "id": str(position_id),
                                    "reference_date": reference_date,
                                }
                                for position_id, reference_date in row.published_positions
                            ],
                            "pending_positions": [
                                {
                                    "id": str(position_id),
                                    "reference_date": reference_date,
                                }
                                for position_id, reference_date in row.pending_positions
                            ],
                        }
                        if self._area == "investments"
                        else {}
                    ),
                }
                for (scope_id, record_id), row in sorted(
                    rows.items(), key=lambda item: (str(item[0][0]), str(item[0][1]))
                )
            ],
        }
        try:
            write_private_json(self._path, data)
        except (OSError, TypeError, ValueError):
            raise SheetHookStateError() from None


def _position_ids(raw: object) -> tuple[UUID, ...]:
    if not isinstance(raw, list):
        raise SheetHookStateError("O vínculo histórico das posições é inválido.")
    ids = tuple(_uuid(value) for value in raw)
    if any(value is None for value in ids) or len(set(ids)) != len(ids):
        raise SheetHookStateError(
            "O vínculo histórico contém identidade inválida ou repetida."
        )
    return ids


def _positions(raw: object) -> tuple[tuple[UUID, str | None], ...]:
    if not isinstance(raw, list):
        raise SheetHookStateError("A proveniência das posições é inválida.")
    positions = []
    seen = set()
    for entry in raw:
        if not isinstance(entry, dict):
            raise SheetHookStateError("A proveniência das posições é inválida.")
        position_id = _uuid(entry.get("id"))
        reference_date = entry.get("reference_date")
        if position_id is None or position_id in seen:
            raise SheetHookStateError(
                "A proveniência contém posição inválida ou repetida."
            )
        if reference_date is not None:
            try:
                if not isinstance(reference_date, str):
                    raise ValueError
                datetime.fromisoformat(reference_date.replace("Z", "+00:00"))
            except ValueError:
                raise SheetHookStateError(
                    "A data de referência da posição é inválida."
                ) from None
        seen.add(position_id)
        positions.append((position_id, reference_date))
    return tuple(positions)


def _valid_fingerprint(value: object) -> bool:
    return value is None or (
        isinstance(value, str) and re.fullmatch(r"[0-9a-f]{64}", value) is not None
    )


def _uuid(value: Any) -> UUID | None:
    if not isinstance(value, str):
        return None
    try:
        return UUID(value)
    except ValueError:
        return None
