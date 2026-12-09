import json
import os
import re
import tempfile
import time
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any
from uuid import UUID

from fall.application.sheet_publication import ManagedSheetRow


class SheetHookStateError(RuntimeError):
    def __init__(
        self, message: str = "Não foi possível ler ou salvar o estado do hook."
    ) -> None:
        super().__init__(message)


class JsonSheetHookState:
    def __init__(self, path: Path, *, area: str = "bank_transactions") -> None:
        if not path.is_absolute():
            raise SheetHookStateError(
                "O arquivo de estado do hook precisa usar caminho absoluto."
            )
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

    @contextmanager
    def locked(self) -> Iterator[None]:
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            lock_file = self._lock_path.open("a+b")
        except OSError:
            raise SheetHookStateError() from None

        acquired = False
        try:
            if os.name == "nt":
                import msvcrt

                lock_file.seek(0, os.SEEK_END)
                if lock_file.tell() == 0:
                    lock_file.write(b"\0")
                    lock_file.flush()
                lock_file.seek(0)
                while True:
                    try:
                        msvcrt.locking(lock_file.fileno(), msvcrt.LK_NBLCK, 1)
                        break
                    except OSError:
                        time.sleep(0.1)
            else:
                import fcntl

                fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
            acquired = True
            yield
        except OSError:
            if not acquired:
                raise SheetHookStateError() from None
            raise
        finally:
            if acquired:
                try:
                    if os.name == "nt":
                        import msvcrt

                        lock_file.seek(0)
                        msvcrt.locking(lock_file.fileno(), msvcrt.LK_UNLCK, 1)
                    else:
                        import fcntl

                        fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)
                finally:
                    lock_file.close()
            else:
                lock_file.close()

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
            or raw.get("version") != 2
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
            "version": 2,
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
        descriptor: int | None = None
        temp_name: str | None = None
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            descriptor, temp_name = tempfile.mkstemp(
                prefix=self._path.name + ".", suffix=".tmp", dir=self._path.parent
            )
            os.chmod(temp_name, 0o600)
            temp_file_handle = os.fdopen(
                descriptor, "w", encoding="utf-8", newline="\n"
            )
            descriptor = None
            with temp_file_handle as temp_file:
                json.dump(data, temp_file, ensure_ascii=False, separators=(",", ":"))
                temp_file.write("\n")
                temp_file.flush()
                os.fsync(temp_file.fileno())
            os.replace(temp_name, self._path)
            os.chmod(self._path, 0o600)
        except (OSError, TypeError, ValueError):
            try:
                if descriptor is not None:
                    os.close(descriptor)
                if temp_name is not None:
                    Path(temp_name).unlink(missing_ok=True)
            except OSError:
                pass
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
