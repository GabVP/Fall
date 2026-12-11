"""Configura a saída operacional dos processos Fall."""

import json
import logging
from contextvars import ContextVar
from datetime import UTC, datetime
from enum import StrEnum
from logging.config import dictConfig
from uuid import UUID

from fall.config import Environment


request_id_context: ContextVar[UUID | None] = ContextVar(
    "fall_request_id", default=None
)
run_id_context: ContextVar[UUID | None] = ContextVar("fall_run_id", default=None)


class Component(StrEnum):
    API = "api"
    WORKER = "worker"
    SHEET_HOOK = "sheet_hook"


class Event(StrEnum):
    API_STARTED = "api_started"
    REQUEST_FINISHED = "request_finished"
    WORKER_STARTED = "worker_started"
    WORKER_FAILED = "worker_failed"
    SHEET_HOOK_STARTED = "sheet_hook_started"
    SHEET_HOOK_COMPLETED = "sheet_hook_completed"
    SHEET_HOOK_FAILED = "sheet_hook_failed"
    SHEET_HOOK_CHECKED = "sheet_hook_checked"
    SHEET_HOOK_AREA_COMPLETED = "sheet_hook_area_completed"
    SHEET_HOOK_INCOMPLETE = "sheet_hook_incomplete"


_LEVELS = (
    (logging.CRITICAL, "CRITICAL"),
    (logging.ERROR, "ERROR"),
    (logging.WARNING, "WARNING"),
    (logging.INFO, "INFO"),
)


class _OperationalFormatter(logging.Formatter):
    def __init__(self, component: Component) -> None:
        super().__init__()
        self.component = component

    def format(self, record: logging.LogRecord) -> str:
        level = next(
            (name for limit, name in _LEVELS if record.levelno >= limit), "DEBUG"
        )
        event = record.msg.value if isinstance(record.msg, Event) else "runtime_event"
        fields: dict[str, str | int] = {
            "timestamp": datetime.fromtimestamp(record.created, UTC).isoformat(),
            "level": level,
            "component": self.component.value,
            "event": event,
        }
        environment = getattr(record, "environment", None)
        if isinstance(environment, Environment):
            fields["environment"] = environment.value
        status_code = getattr(record, "status_code", None)
        if type(status_code) is int and 100 <= status_code <= 599:
            fields["status_code"] = status_code
        for name in (
            "eligible_transactions",
            "eligible_loans",
            "skipped_loans",
            "eligible_groups",
            "skipped_positions",
            "incomplete_groups",
            "newly_reserved_rows",
            "rows_written",
            "duration_ms",
            "areas_checked",
            "areas_completed",
            "retry_after_seconds",
        ):
            value = getattr(record, name, None)
            if type(value) is int and value >= 0:
                fields[name] = value
        failure_kind = getattr(record, "failure_kind", None)
        if isinstance(failure_kind, str) and failure_kind in {
            "pluggy",
            "google_sheets",
            "state",
            "mapping",
            "internal",
            "source",
            "retry_deferred",
            "configuration",
            "interrupted",
        }:
            fields["failure_kind"] = failure_kind
        allowed_fields = {
            "hook_area": {"bank_transactions", "loans", "investments"},
            "check_mode": {"local", "connected"},
            "availability_state": {
                "available",
                "not_provided",
                "pending_authorization",
                "temporarily_unavailable",
                "not_collected",
                "failed",
            },
            "last_run_status": {
                "none",
                "running",
                "completed",
                "partial",
                "failed",
                "interrupted",
                "incomplete",
            },
        }
        for name, allowed in allowed_fields.items():
            value = getattr(record, name, None)
            if isinstance(value, str) and value in allowed:
                fields[name] = value
        request_id = request_id_context.get()
        if isinstance(request_id, UUID):
            fields["request_id"] = request_id.hex
        run_id = run_id_context.get()
        if isinstance(run_id, UUID):
            fields["run_id"] = run_id.hex
        return json.dumps(fields)


def configure_logging(component: Component) -> None:
    """Aplica a mesma política de campos à aplicação e ao servidor."""
    dictConfig(
        {
            "version": 1,
            "disable_existing_loggers": False,
            "formatters": {
                "operational": {"()": _OperationalFormatter, "component": component}
            },
            "handlers": {
                "console": {
                    "class": "logging.StreamHandler",
                    "formatter": "operational",
                },
                "discard": {"class": "logging.NullHandler"},
            },
            "root": {"level": "INFO", "handlers": ["console"]},
            "loggers": {
                "uvicorn": {"level": "INFO", "handlers": [], "propagate": True},
                "uvicorn.access": {"handlers": ["discard"], "propagate": False},
            },
        }
    )
    logging.captureWarnings(True)
