import argparse
import logging
from math import ceil
from dataclasses import dataclass
from pathlib import Path
from time import monotonic
from uuid import uuid4

from fall.application.sheet_publication import ManagedSheetPublisher
from fall.config import ConfigurationError, Settings, load_settings
from fall.integrations.google_sheets.adapter import GoogleSheetsAdapter
from fall.integrations.pluggy.adapter import PluggyAdapter
from fall.integrations.pluggy.configuration import PluggyCredentials
from fall.integrations.pluggy.errors import PluggyConfigurationError
from fall.integrations.retry_wait import RetryDeferredError
from fall.observability import Component, Event, configure_logging, run_id_context
from fall.sheet_hook.private_files import FileLockError, locked_file
from fall.sheet_hook.run_journal import RunJournal
from fall.sheet_hook.retry_gate import RetryGate
from fall.sheet_hook.runtime import (
    AREA_LAYOUTS,
    AreaConfiguration,
    SourceNotReadyError,
    configured_areas,
    ensure_source_ready,
    execute_area,
    failure_kind,
    journal_path,
    operation_limit,
    retry_sleep,
    validate_paths,
)
from fall.sheet_hook.state import JsonSheetHookState, SheetHookStateError


_logger = logging.getLogger(__name__)


@dataclass(frozen=True, repr=False)
class _Configuration:
    settings: Settings
    credentials: PluggyCredentials
    areas: tuple[AreaConfiguration, ...]
    journal: Path
    lock_timeout: int
    retry_limit: int


def _load_configuration() -> _Configuration:
    settings = load_settings()
    credentials = PluggyCredentials.from_settings(settings)
    areas = configured_areas()
    journal = journal_path()
    try:
        validate_paths(areas, journal)
    except OSError:
        raise ConfigurationError(
            "Não foi possível conferir os caminhos operacionais"
        ) from None
    return _Configuration(
        settings,
        credentials,
        areas,
        journal,
        operation_limit("FALL_SHEETS_LOCK_TIMEOUT_SECONDS", 30),
        operation_limit("FALL_SHEETS_RETRY_WAIT_LIMIT_SECONDS", 60),
    )


def check_main() -> None:
    parser = argparse.ArgumentParser(
        description="Confere a prontidão do hook sem publicação financeira."
    )
    parser.add_argument(
        "--local",
        action="store_true",
        help="Valida somente arquivos e configuração, sem rede.",
    )
    args = parser.parse_args()
    _main(check_only=True, local=args.local)


def run_main() -> None:
    _main(check_only=False, local=False)


def _preflight(
    config: _Configuration,
    pluggy: PluggyAdapter,
    sheets: GoogleSheetsAdapter,
    *,
    local: bool,
) -> None:
    if not local:
        evidence = pluggy.get_resource_availability(config.areas[0].settings.item_id)
        for area in config.areas:
            ensure_source_ready(area.name, evidence)
    for area in config.areas:
        state = JsonSheetHookState(
            area.settings.state_file,
            area=area.name,
            lock_timeout_seconds=config.lock_timeout,
            transactions_from_date=area.settings.transactions_from_date,
        )
        if local:
            with state.locked():
                mapping = state.load(
                    area.settings.spreadsheet_id, area.settings.item_id
                )
                if (
                    mapping is None
                    and not area.settings.initial_reconciliation_confirmed
                ):
                    raise ConfigurationError(
                        "A primeira publicação ainda depende de backup e conciliação confirmados"
                    )
        else:
            ManagedSheetPublisher(sheets, state, AREA_LAYOUTS[area.name]).check(
                item_id=area.settings.item_id,
                spreadsheet_id=area.settings.spreadsheet_id,
                initial_reconciliation_confirmed=area.settings.initial_reconciliation_confirmed,
            )


def _main(*, check_only: bool, local: bool) -> None:
    try:
        config = _load_configuration()
    except KeyboardInterrupt:
        raise SystemExit(130) from None
    except (ConfigurationError, PluggyConfigurationError) as error:
        raise SystemExit(str(error)) from None
    except Exception:
        raise SystemExit(
            "Não foi possível validar a configuração operacional."
        ) from None
    configure_logging(Component.SHEET_HOOK)
    run_id = uuid4()
    token = run_id_context.set(run_id)
    started = monotonic()
    sheets = None
    completed = 0
    exit_code = 0
    try:
        lock = config.journal.with_name(config.journal.name + ".lock")
        first = config.areas[0].settings
        with (
            locked_file(lock, config.lock_timeout),
            RetryGate(
                config.journal, first.item_id, first.spreadsheet_id, config.lock_timeout
            ).locked(offline=local) as retry_delay,
        ):
            journal = RunJournal(config.journal, config.areas)
            if not check_only:
                journal.begin(run_id)
            try:
                _logger.info(
                    Event.SHEET_HOOK_STARTED,
                    extra={"environment": config.settings.environment},
                )
                pluggy = PluggyAdapter(
                    config.credentials, sleep=retry_sleep(config.retry_limit)
                )
                sheets = GoogleSheetsAdapter(
                    config.areas[0].settings.service_account_file,
                    retry_wait_limit_seconds=config.retry_limit,
                )
                _preflight(config, pluggy, sheets, local=local)
                if check_only:
                    previous = journal.data["current"]
                    last_status = previous["status"] if previous else "none"
                    _logger.info(
                        Event.SHEET_HOOK_CHECKED,
                        extra={
                            "areas_checked": len(config.areas),
                            "retry_after_seconds": ceil(retry_delay),
                            "check_mode": "local" if local else "connected",
                            "last_run_status": "interrupted"
                            if last_status == "running"
                            else last_status,
                        },
                    )
                else:
                    for area in config.areas:
                        journal.publishing(area.name)
                        counts = execute_area(area, pluggy, sheets, config.lock_timeout)
                        journal.area_completed(area.name, counts)
                        completed += 1
                        _logger.info(
                            Event.SHEET_HOOK_AREA_COMPLETED,
                            extra={"hook_area": area.name, **counts},
                        )
                    complete = journal.finish()
                    exit_code = 0 if complete else 2
                    _logger.log(
                        logging.INFO if complete else logging.WARNING,
                        Event.SHEET_HOOK_COMPLETED
                        if complete
                        else Event.SHEET_HOOK_INCOMPLETE,
                        extra={
                            "areas_completed": completed,
                            "duration_ms": int((monotonic() - started) * 1000),
                        },
                    )
            except Exception as error:
                if not check_only:
                    try:
                        journal.fail(failure_kind(error))
                    except SheetHookStateError:
                        raise SheetHookStateError(
                            "O registro final não pôde ser salvo; preserve os estados para recuperação."
                        ) from None
                raise
    except KeyboardInterrupt:
        _logger.error(
            Event.SHEET_HOOK_FAILED,
            extra={"failure_kind": "interrupted", "areas_completed": completed},
        )
        exit_code = 130
    except Exception as error:
        kind = "state" if isinstance(error, FileLockError) else failure_kind(error)
        extra = {
            "failure_kind": kind,
            "areas_completed": completed,
            "duration_ms": int((monotonic() - started) * 1000),
        }
        if isinstance(error, SourceNotReadyError):
            extra["availability_state"] = error.state.value
        if (
            isinstance(error, RetryDeferredError)
            and error.retry_after_seconds is not None
        ):
            extra["retry_after_seconds"] = ceil(error.retry_after_seconds)
        _logger.error(Event.SHEET_HOOK_FAILED, extra=extra)
        exit_code = 1
    finally:
        if sheets is not None:
            sheets.close()
        run_id_context.reset(token)
    if exit_code:
        raise SystemExit(exit_code)
