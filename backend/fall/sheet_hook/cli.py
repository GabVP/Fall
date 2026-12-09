import logging
from time import monotonic
from uuid import uuid4

from fall.application.investment_sheet_hook import InvestmentsSheetSync
from fall.application.loan_sheet_hook import LoansSheetSync
from fall.application.sheet_hook import BankTransactionsSheetSync
from fall.application.sheet_publication import SheetHookError
from fall.config import ConfigurationError, load_settings
from fall.integrations.google_sheets.adapter import GoogleSheetsAdapter, SheetsApiError
from fall.integrations.pluggy.adapter import PluggyAdapter
from fall.integrations.pluggy.configuration import PluggyCredentials
from fall.integrations.pluggy.errors import PluggyConfigurationError, PluggyError
from fall.observability import (
    Component,
    Event,
    configure_logging,
    run_id_context,
)
from fall.sheet_hook.configuration import load_sheet_hook_settings
from fall.sheet_hook.loan_configuration import load_loan_creditors
from fall.sheet_hook.source_labels import load_confirmed_source_labels
from fall.sheet_hook.state import JsonSheetHookState, SheetHookStateError


_logger = logging.getLogger(__name__)


def main() -> None:
    _run("bank_transactions")


def loans_main() -> None:
    _run("loans")


def investments_main() -> None:
    _run("investments")


def _run(area: str) -> None:
    try:
        settings = load_settings()
        hook_settings = load_sheet_hook_settings(
            state_variable={
                "bank_transactions": "FALL_SHEETS_HOOK_STATE_FILE",
                "loans": "FALL_LOANS_HOOK_STATE_FILE",
                "investments": "FALL_INVESTMENTS_HOOK_STATE_FILE",
            }[area]
        )
        pluggy_credentials = PluggyCredentials.from_settings(settings)
        creditors = (
            load_loan_creditors(hook_settings.item_id) if area == "loans" else {}
        )
        institutions = (
            load_confirmed_source_labels(
                hook_settings.item_id,
                variable="FALL_INVESTMENTS_INSTITUTIONS_FILE",
                collection="institutions",
                identity_field="investment_id",
                label_field="institution",
                required=False,
            )
            if area == "investments"
            else {}
        )
    except (ConfigurationError, PluggyConfigurationError) as error:
        raise SystemExit(str(error)) from None

    configure_logging(Component.SHEET_HOOK)
    run_token = run_id_context.set(uuid4())
    started = monotonic()
    sheets: GoogleSheetsAdapter | None = None
    try:
        _logger.info(
            Event.SHEET_HOOK_STARTED, extra={"environment": settings.environment}
        )
        pluggy = PluggyAdapter(pluggy_credentials)
        sheets = GoogleSheetsAdapter(hook_settings.service_account_file)
        state = JsonSheetHookState(hook_settings.state_file, area=area)
        if area == "loans":
            sync = LoansSheetSync(pluggy, sheets, state, creditors)
        elif area == "investments":
            sync = InvestmentsSheetSync(pluggy, sheets, state, institutions)
        else:
            sync = BankTransactionsSheetSync(pluggy, sheets, state)
        result = sync.run(
            item_id=hook_settings.item_id,
            spreadsheet_id=hook_settings.spreadsheet_id,
            initial_reconciliation_confirmed=(
                hook_settings.initial_reconciliation_confirmed
            ),
        )
        if area == "loans":
            counts = {
                "eligible_loans": result.eligible_loans,
                "skipped_loans": result.skipped_loans,
            }
        elif area == "investments":
            counts = {
                "eligible_groups": result.eligible_groups,
                "skipped_positions": result.skipped_positions,
                "incomplete_groups": result.incomplete_groups,
            }
        else:
            counts = {"eligible_transactions": result.eligible_transactions}
        _logger.info(
            Event.SHEET_HOOK_COMPLETED,
            extra={
                **counts,
                "newly_reserved_rows": result.newly_reserved_rows,
                "rows_written": result.rows_written,
                "duration_ms": max(0, int((monotonic() - started) * 1000)),
            },
        )
    except Exception as error:
        if isinstance(error, PluggyError):
            failure_kind = "pluggy"
        elif isinstance(error, SheetsApiError):
            failure_kind = "google_sheets"
        elif isinstance(error, SheetHookStateError):
            failure_kind = "state"
        elif isinstance(error, SheetHookError):
            failure_kind = "mapping"
        else:
            failure_kind = "internal"
        _logger.error(
            Event.SHEET_HOOK_FAILED,
            extra={
                "duration_ms": max(0, int((monotonic() - started) * 1000)),
                "failure_kind": failure_kind,
            },
        )
        raise SystemExit(1) from None
    finally:
        if sheets is not None:
            sheets.close()
        run_id_context.reset(run_token)


if __name__ == "__main__":
    main()
