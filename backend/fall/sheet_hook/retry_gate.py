import json
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import UUID

from fall.integrations.retry_wait import RetryDeferredError
from fall.integrations.pluggy.errors import PluggyTransientError
from fall.sheet_hook.private_files import locked_file, write_private_json
from fall.sheet_hook.state import SheetHookStateError


class RetryGate:
    def __init__(
        self,
        journal_path: Path,
        item_id: UUID,
        spreadsheet_id: str,
        timeout_seconds: int = 30,
    ) -> None:
        self._path = journal_path.with_name(journal_path.name + ".retry")
        self._timeout = timeout_seconds
        self._binding = {
            "version": 1,
            "item_id": str(item_id),
            "spreadsheet_id": spreadsheet_id,
        }

    def _remaining(self) -> float:
        if not self._path.exists():
            return 0.0
        try:
            raw = json.loads(self._path.read_text(encoding="utf-8"))
            if not isinstance(raw, dict) or any(
                raw.get(key) != value for key, value in self._binding.items()
            ):
                raise ValueError
            until = datetime.fromisoformat(raw["retry_not_before"])
            if until.utcoffset() is None:
                raise ValueError
            return max(0.0, (until - datetime.now(UTC)).total_seconds())
        except (OSError, UnicodeError, ValueError, TypeError, KeyError):
            raise SheetHookStateError(
                "O prazo persistido de retomada é inválido; preserve o arquivo para conferência."
            ) from None

    @contextmanager
    def locked(self, *, offline: bool = False) -> Iterator[float]:
        lock = self._path.with_name(self._path.name + ".lock")
        with locked_file(lock, self._timeout):
            remaining = self._remaining()
            if remaining > 0 and not offline:
                raise RetryDeferredError(remaining)
            try:
                yield remaining
            except (RetryDeferredError, PluggyTransientError) as error:
                deferred = (
                    error
                    if isinstance(error, RetryDeferredError)
                    else RetryDeferredError(error.retry_after_seconds)
                )
                if deferred.retry_after_seconds is not None:
                    try:
                        until = datetime.now(UTC) + timedelta(
                            seconds=deferred.retry_after_seconds
                        )
                    except OverflowError:
                        until = datetime.max.replace(tzinfo=UTC)
                    try:
                        write_private_json(
                            self._path,
                            {**self._binding, "retry_not_before": until.isoformat()},
                        )
                    except (OSError, TypeError, ValueError):
                        raise SheetHookStateError(
                            "Não foi possível preservar o prazo de retomada; confira a operação antes de repetir."
                        ) from None
                    if isinstance(error, PluggyTransientError):
                        raise deferred from None
                raise
