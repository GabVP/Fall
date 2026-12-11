import logging
from math import ceil
from time import monotonic
from uuid import uuid4

from fall.config import ConfigurationError, load_settings
from fall.integrations.google_sheets.adapter import GoogleSheetsAdapter
from fall.integrations.pluggy.adapter import PluggyAdapter
from fall.integrations.pluggy.configuration import PluggyCredentials
from fall.integrations.pluggy.errors import PluggyConfigurationError
from fall.integrations.retry_wait import RetryDeferredError
from fall.observability import Component, Event, configure_logging, run_id_context
from fall.sheet_hook.retry_gate import RetryGate
from fall.sheet_hook.runtime import (
    SourceNotReadyError,
    ensure_source_ready,
    execute_area,
    failure_kind,
    load_area_configuration,
    journal_path,
    operation_limit,
    retry_sleep,
    validate_paths,
)


_logger = logging.getLogger(__name__)


def main() -> None:
    _run("bank_transactions")


def loans_main() -> None:
    _run("loans")


def investments_main() -> None:
    _run("investments")


def _run(name: str) -> None:
    try:
        settings = load_settings()
        area = load_area_configuration(name)
        credentials = PluggyCredentials.from_settings(settings)
        lock_timeout = operation_limit("FALL_SHEETS_LOCK_TIMEOUT_SECONDS", 30)
        retry_limit = operation_limit("FALL_SHEETS_RETRY_WAIT_LIMIT_SECONDS", 60)
        journal = journal_path()
        validate_paths((area,), journal)
    except KeyboardInterrupt:
        raise SystemExit(130) from None
    except (ConfigurationError, PluggyConfigurationError) as error:
        raise SystemExit(str(error)) from None
    except Exception:
        raise SystemExit(
            "Não foi possível validar a configuração operacional."
        ) from None

    configure_logging(Component.SHEET_HOOK)
    token = run_id_context.set(uuid4())
    started = monotonic()
    sheets = None
    try:
        with RetryGate(
            journal, area.settings.item_id, area.settings.spreadsheet_id, lock_timeout
        ).locked():
            _logger.info(
                Event.SHEET_HOOK_STARTED, extra={"environment": settings.environment}
            )
            pluggy = PluggyAdapter(credentials, sleep=retry_sleep(retry_limit))
            sheets = GoogleSheetsAdapter(
                area.settings.service_account_file, retry_wait_limit_seconds=retry_limit
            )
            ensure_source_ready(
                name, pluggy.get_resource_availability(area.settings.item_id)
            )
            counts = execute_area(area, pluggy, sheets, lock_timeout)
            _logger.info(
                Event.SHEET_HOOK_COMPLETED,
                extra={**counts, "duration_ms": int((monotonic() - started) * 1000)},
            )
    except KeyboardInterrupt:
        _logger.error(Event.SHEET_HOOK_FAILED, extra={"failure_kind": "interrupted"})
        raise SystemExit(130) from None
    except Exception as error:
        extra = {
            "duration_ms": int((monotonic() - started) * 1000),
            "failure_kind": failure_kind(error),
        }
        if isinstance(error, SourceNotReadyError):
            extra["availability_state"] = error.state.value
        if (
            isinstance(error, RetryDeferredError)
            and error.retry_after_seconds is not None
        ):
            extra["retry_after_seconds"] = ceil(error.retry_after_seconds)
        _logger.error(Event.SHEET_HOOK_FAILED, extra=extra)
        raise SystemExit(1) from None
    finally:
        if sheets is not None:
            sheets.close()
        run_id_context.reset(token)


if __name__ == "__main__":
    main()
