import os
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from uuid import UUID

from fall.application.investment_sheet_hook import (
    INVESTMENT_LAYOUT,
    InvestmentsSheetSync,
)
from fall.application.loan_sheet_hook import LOAN_LAYOUT, LoansSheetSync
from fall.application.resource_availability import (
    AvailabilityProduct,
    AvailabilitySource,
    AvailabilityState,
    ProviderAvailabilityEvidence,
)
from fall.application.sheet_hook import BANK_LAYOUT, BankTransactionsSheetSync
from fall.application.sheet_publication import SheetHookError
from fall.config import ConfigurationError
from fall.integrations.google_sheets.adapter import GoogleSheetsAdapter, SheetsApiError
from fall.integrations.pluggy.adapter import PluggyAdapter
from fall.integrations.pluggy.errors import PluggyError
from fall.integrations.retry_wait import RetryDeferredError, wait_for_retry
from fall.sheet_hook.configuration import (
    SheetHookSettings,
    _inside_git_repository,
    load_sheet_hook_settings,
)
from fall.sheet_hook.loan_configuration import load_loan_creditors
from fall.sheet_hook.source_labels import load_confirmed_source_labels
from fall.sheet_hook.state import JsonSheetHookState, SheetHookStateError
from fall.sheet_hook.private_files import FileLockError


AREA_VARIABLES = {
    "bank_transactions": "FALL_SHEETS_HOOK_STATE_FILE",
    "loans": "FALL_LOANS_HOOK_STATE_FILE",
    "investments": "FALL_INVESTMENTS_HOOK_STATE_FILE",
}
AREA_LAYOUTS = {
    "bank_transactions": BANK_LAYOUT,
    "loans": LOAN_LAYOUT,
    "investments": INVESTMENT_LAYOUT,
}
AREA_PRODUCTS = {
    "bank_transactions": (
        AvailabilityProduct.ACCOUNTS,
        AvailabilityProduct.TRANSACTIONS,
    ),
    "loans": (AvailabilityProduct.LOANS,),
    "investments": (AvailabilityProduct.INVESTMENTS,),
}


class SourceNotReadyError(RuntimeError):
    def __init__(self, state: AvailabilityState) -> None:
        super().__init__(
            "A coleta da fonte não está disponível para todas as áreas configuradas."
        )
        self.state = state


@dataclass(frozen=True, repr=False)
class AreaConfiguration:
    name: str
    settings: SheetHookSettings
    labels: Mapping[UUID, str]


def load_area_configuration(
    area: str, environ: Mapping[str, str] | None = None
) -> AreaConfiguration:
    settings = load_sheet_hook_settings(environ, state_variable=AREA_VARIABLES[area])
    if area == "loans":
        labels = load_loan_creditors(settings.item_id, environ)
    elif area == "investments":
        labels = load_confirmed_source_labels(
            settings.item_id,
            variable="FALL_INVESTMENTS_INSTITUTIONS_FILE",
            collection="institutions",
            identity_field="investment_id",
            label_field="institution",
            required=False,
            environ=environ,
        )
    else:
        labels = {}
    return AreaConfiguration(area, settings, labels)


def operation_limit(
    variable: str, default: int, environ: Mapping[str, str] | None = None
) -> int:
    values = os.environ if environ is None else environ
    raw = values.get(variable, str(default)).strip()
    try:
        number = int(raw)
        if not 1 <= number <= 3600:
            raise ValueError
    except ValueError:
        raise ConfigurationError(
            f"{variable} deve ser um inteiro entre 1 e 3600"
        ) from None
    return number


def configured_areas(
    environ: Mapping[str, str] | None = None,
) -> tuple[AreaConfiguration, ...]:
    values = os.environ if environ is None else environ
    areas = tuple(
        part.strip()
        for part in values.get("FALL_SHEETS_AREAS", ",".join(AREA_VARIABLES)).split(",")
    )
    if (
        not areas
        or len(set(areas)) != len(areas)
        or any(area not in AREA_VARIABLES for area in areas)
    ):
        raise ConfigurationError("FALL_SHEETS_AREAS contém área inválida ou repetida")
    return tuple(load_area_configuration(area, values) for area in areas)


def journal_path(environ: Mapping[str, str] | None = None) -> Path:
    values = os.environ if environ is None else environ
    raw = values.get("FALL_SHEETS_RUN_STATE_FILE", "").strip()
    path = Path(raw).expanduser()
    if not raw or not path.is_absolute() or _inside_git_repository(path):
        raise ConfigurationError(
            "FALL_SHEETS_RUN_STATE_FILE deve ser um caminho absoluto fora do Git"
        )
    return path


def validate_paths(
    areas: Sequence[AreaConfiguration], journal: Path | None = None
) -> None:
    raw_paths = [area.settings.state_file for area in areas]
    if journal is not None:
        raw_paths.append(journal)
        raw_paths.append(journal.with_name(journal.name + ".retry"))
    state_paths = [path.resolve() for path in raw_paths]
    write_paths = state_paths + [
        path.with_name(path.name + ".lock").resolve() for path in raw_paths
    ]
    read_paths = {area.settings.service_account_file.resolve() for area in areas}
    for variable in ("FALL_LOANS_CREDITORS_FILE", "FALL_INVESTMENTS_INSTITUTIONS_FILE"):
        raw = os.environ.get(variable, "").strip()
        if raw:
            read_paths.add(Path(raw).expanduser().resolve())
    for index, path in enumerate(write_paths):
        for other in [*write_paths[index + 1 :], *read_paths]:
            if path == other or (
                path.exists() and other.exists() and path.samefile(other)
            ):
                raise ConfigurationError(
                    "Os arquivos de estado, locks e credenciais precisam usar caminhos distintos"
                )
    if os.name != "nt":
        for path in state_paths:
            if path.exists() and path.stat().st_mode & 0o077:
                raise ConfigurationError(
                    "Os arquivos de estado e execução precisam de permissão 0600"
                )
        for path in read_paths:
            if path.exists() and path.stat().st_mode & 0o027:
                raise ConfigurationError(
                    "Credenciais e confirmações precisam de acesso restrito, sem escrita de grupo"
                )


def ensure_source_ready(
    area: str, evidence: Sequence[ProviderAvailabilityEvidence]
) -> None:
    for product in AREA_PRODUCTS[area]:
        observations = [entry for entry in evidence if entry.product == product]
        summaries = [entry for entry in observations if entry.resource_type is None]
        if not summaries:
            raise SourceNotReadyError(AvailabilityState.NOT_COLLECTED)
        observations = [
            entry
            for entry in observations
            if not (
                entry.declared_available
                and entry.resource_type is not None
                and entry.source is AvailabilitySource.OPEN_FINANCE_RESOURCES
                and entry.state is AvailabilityState.NOT_COLLECTED
            )
        ]
        for state in (
            AvailabilityState.FAILED,
            AvailabilityState.PENDING_AUTHORIZATION,
            AvailabilityState.TEMPORARILY_UNAVAILABLE,
            AvailabilityState.NOT_PROVIDED,
            AvailabilityState.NOT_COLLECTED,
        ):
            if any(entry.state == state for entry in observations):
                raise SourceNotReadyError(state)
        if any(entry.state != AvailabilityState.AVAILABLE for entry in summaries):
            raise SourceNotReadyError(AvailabilityState.NOT_PROVIDED)


def execute_area(
    area: AreaConfiguration,
    pluggy: PluggyAdapter,
    sheets: GoogleSheetsAdapter,
    lock_timeout: int,
) -> dict[str, int]:
    state = JsonSheetHookState(
        area.settings.state_file,
        area=area.name,
        lock_timeout_seconds=lock_timeout,
        transactions_from_date=area.settings.transactions_from_date,
    )
    if area.name == "loans":
        sync = LoansSheetSync(pluggy, sheets, state, area.labels)
    elif area.name == "investments":
        sync = InvestmentsSheetSync(pluggy, sheets, state, area.labels)
    else:
        sync = BankTransactionsSheetSync(
            pluggy,
            sheets,
            state,
            transactions_from_date=area.settings.transactions_from_date,
        )
    result = sync.run(
        item_id=area.settings.item_id,
        spreadsheet_id=area.settings.spreadsheet_id,
        initial_reconciliation_confirmed=area.settings.initial_reconciliation_confirmed,
    )
    if area.name == "loans":
        counts = {
            "eligible_loans": result.eligible_loans,
            "skipped_loans": result.skipped_loans,
        }
    elif area.name == "investments":
        counts = {
            "eligible_groups": result.eligible_groups,
            "skipped_positions": result.skipped_positions,
            "incomplete_groups": result.incomplete_groups,
        }
    else:
        counts = {"eligible_transactions": result.eligible_transactions}
    return {
        **counts,
        "newly_reserved_rows": result.newly_reserved_rows,
        "rows_written": result.rows_written,
    }


def retry_sleep(limit: int):
    return partial(wait_for_retry, limit_seconds=limit)


def failure_kind(error: Exception) -> str:
    if isinstance(error, RetryDeferredError):
        return "retry_deferred"
    if isinstance(error, SourceNotReadyError):
        return "source"
    if isinstance(error, PluggyError):
        return "pluggy"
    if isinstance(error, SheetsApiError):
        return "google_sheets"
    if isinstance(error, (SheetHookStateError, FileLockError)):
        return "state"
    if isinstance(error, SheetHookError):
        return "mapping"
    if isinstance(error, ConfigurationError):
        return "configuration"
    return "internal"
