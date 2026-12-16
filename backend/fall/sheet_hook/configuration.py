import os
import re
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import Mapping
from uuid import UUID

from fall.config import ConfigurationError


_SPREADSHEET_ID = re.compile(r"^[A-Za-z0-9_-]{20,200}$")


@dataclass(frozen=True, repr=False)
class SheetHookSettings:
    item_id: UUID = field(repr=False)
    spreadsheet_id: str = field(repr=False)
    service_account_file: Path = field(repr=False)
    state_file: Path = field(repr=False)
    initial_reconciliation_confirmed: bool
    transactions_from_date: date | None = None


def load_sheet_hook_settings(
    environ: Mapping[str, str] | None = None,
    *,
    state_variable: str = "FALL_SHEETS_HOOK_STATE_FILE",
) -> SheetHookSettings:
    values = os.environ if environ is None else environ
    item_raw = values.get("FALL_PLUGGY_ITEM_ID", "").strip()
    spreadsheet_id = values.get("FALL_SHEETS_SPREADSHEET_ID", "").strip()
    service_account_raw = values.get("FALL_GOOGLE_SERVICE_ACCOUNT_FILE", "").strip()
    state_file_raw = values.get(state_variable, "").strip()
    reconciliation_raw = (
        values.get("FALL_SHEETS_INITIAL_RECONCILIATION_CONFIRMED", "false")
        .strip()
        .lower()
    )

    if not item_raw:
        raise ConfigurationError(
            "FALL_PLUGGY_ITEM_ID é obrigatória para o hook da planilha"
        )
    try:
        item_id = UUID(item_raw)
    except ValueError:
        raise ConfigurationError(
            "FALL_PLUGGY_ITEM_ID deve ser um UUID válido"
        ) from None

    if not _SPREADSHEET_ID.fullmatch(spreadsheet_id):
        raise ConfigurationError("FALL_SHEETS_SPREADSHEET_ID ausente ou inválido")

    if not service_account_raw:
        raise ConfigurationError("FALL_GOOGLE_SERVICE_ACCOUNT_FILE é obrigatória")
    service_account_file = Path(service_account_raw).expanduser()
    if not service_account_file.is_absolute() or not service_account_file.is_file():
        raise ConfigurationError(
            "FALL_GOOGLE_SERVICE_ACCOUNT_FILE deve apontar para um arquivo absoluto disponível"
        )
    if _inside_git_repository(service_account_file):
        raise ConfigurationError(
            "FALL_GOOGLE_SERVICE_ACCOUNT_FILE deve ficar fora do repositório Git"
        )

    if not state_file_raw:
        raise ConfigurationError(f"{state_variable} é obrigatória")
    state_file = Path(state_file_raw).expanduser()
    if not state_file.is_absolute():
        raise ConfigurationError(f"{state_variable} deve ser um caminho absoluto")
    if _inside_git_repository(state_file):
        raise ConfigurationError(f"{state_variable} deve ficar fora do repositório Git")

    if reconciliation_raw not in {"true", "false"}:
        raise ConfigurationError(
            "FALL_SHEETS_INITIAL_RECONCILIATION_CONFIRMED deve ser true ou false"
        )

    transactions_from_date = None
    if state_variable == "FALL_SHEETS_HOOK_STATE_FILE":
        from_date_raw = values.get("FALL_SHEETS_TRANSACTIONS_FROM_DATE", "").strip()
        if from_date_raw:
            try:
                transactions_from_date = date.fromisoformat(from_date_raw)
                if transactions_from_date.isoformat() != from_date_raw:
                    raise ValueError
            except ValueError:
                raise ConfigurationError(
                    "FALL_SHEETS_TRANSACTIONS_FROM_DATE deve usar uma data válida em AAAA-MM-DD"
                ) from None

    return SheetHookSettings(
        item_id=item_id,
        spreadsheet_id=spreadsheet_id,
        service_account_file=service_account_file,
        state_file=state_file,
        initial_reconciliation_confirmed=reconciliation_raw == "true",
        transactions_from_date=transactions_from_date,
    )


def _inside_git_repository(path: Path) -> bool:
    target = path.resolve()
    starts = (Path(__file__).resolve(), Path.cwd().resolve())
    checked: set[Path] = set()
    for start in starts:
        for parent in (start, *start.parents):
            if parent in checked:
                continue
            checked.add(parent)
            if not (parent / ".git").exists():
                continue
            try:
                target.relative_to(parent.resolve())
            except ValueError:
                continue
            return True
    return False
