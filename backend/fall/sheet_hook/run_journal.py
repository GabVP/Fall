import json
from collections.abc import Sequence
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path
from uuid import UUID

from fall.sheet_hook.private_files import write_private_json
from fall.sheet_hook.runtime import AreaConfiguration
from fall.sheet_hook.state import SheetHookStateError


_STATUSES = {"running", "completed", "partial", "failed", "interrupted", "incomplete"}
_COUNTS = {
    "eligible_transactions",
    "eligible_loans",
    "skipped_loans",
    "eligible_groups",
    "skipped_positions",
    "incomplete_groups",
    "newly_reserved_rows",
    "rows_written",
}
_FAILURES = {
    "source",
    "pluggy",
    "google_sheets",
    "state",
    "mapping",
    "configuration",
    "retry_deferred",
    "internal",
}


def now_utc() -> str:
    return datetime.now(UTC).isoformat()


class RunJournal:
    def __init__(self, path: Path, areas: Sequence[AreaConfiguration]) -> None:
        self._path = path
        first = areas[0].settings
        self._binding = {
            "version": 1,
            "item_id": str(first.item_id),
            "spreadsheet_id": first.spreadsheet_id,
            "areas": [area.name for area in areas],
            "state_bindings": {
                area.name: sha256(
                    str(area.settings.state_file.resolve()).encode("utf-8")
                ).hexdigest()
                for area in areas
            },
        }
        self.data = self._load()

    def _load(self) -> dict:
        if not self._path.exists():
            return {
                **self._binding,
                "current": None,
                "previous_run": None,
                "last_successful": None,
            }
        try:
            raw = json.loads(self._path.read_text(encoding="utf-8"))
            if not isinstance(raw, dict) or any(
                raw.get(key) != value for key, value in self._binding.items()
            ):
                raise ValueError
            runs = {
                key: self._validated_run(raw.get(key))
                for key in ("current", "previous_run", "last_successful")
            }
            if (
                runs["last_successful"] is not None
                and runs["last_successful"]["status"] != "completed"
            ):
                raise ValueError
            return {**self._binding, **runs}
        except (OSError, UnicodeError, ValueError, TypeError, KeyError):
            raise SheetHookStateError(
                "O registro de execução é inválido ou pertence a outra configuração; preserve-o para recuperação."
            ) from None

    def _validated_run(self, value: object) -> dict | None:
        if value is None:
            return None
        if not isinstance(value, dict):
            raise ValueError
        run_id = str(UUID(value["run_id"]))
        status = value["status"]
        if status not in _STATUSES:
            raise ValueError
        for name in ("started_at", "finished_at"):
            timestamp = value.get(name)
            if timestamp is None and name == "finished_at":
                continue
            instant = datetime.fromisoformat(timestamp)
            if instant.utcoffset() is None:
                raise ValueError
        completed = value["completed_areas"]
        if (
            not isinstance(completed, list)
            or len(set(completed)) != len(completed)
            or any(area not in self._binding["areas"] for area in completed)
        ):
            raise ValueError
        active = value.get("active_area")
        if active is not None and active not in self._binding["areas"]:
            raise ValueError
        counts = value["counts"]
        if not isinstance(counts, dict) or set(counts) != set(completed):
            raise ValueError
        for area_counts in counts.values():
            if not isinstance(area_counts, dict) or any(
                key not in _COUNTS or type(number) is not int or number < 0
                for key, number in area_counts.items()
            ):
                raise ValueError
        times = value["area_finished_at"]
        if not isinstance(times, dict) or set(times) != set(completed):
            raise ValueError
        for timestamp in times.values():
            if datetime.fromisoformat(timestamp).utcoffset() is None:
                raise ValueError
        failure = value.get("failure_kind")
        if failure is not None and failure not in _FAILURES:
            raise ValueError
        if status == "completed" and (
            set(completed) != set(self._binding["areas"])
            or value.get("finished_at") is None
        ):
            raise ValueError
        return {
            "run_id": run_id,
            "status": status,
            "started_at": value["started_at"],
            "finished_at": value.get("finished_at"),
            "completed_areas": completed,
            "active_area": active,
            "counts": counts,
            "failure_kind": failure,
            "area_finished_at": times,
        }

    def begin(self, run_id: UUID) -> None:
        previous = self.data["current"]
        if previous is not None:
            self.data["previous_run"] = {
                **previous,
                "status": "interrupted"
                if previous["status"] == "running"
                else previous["status"],
            }
        self.data["current"] = {
            "run_id": str(run_id),
            "status": "running",
            "started_at": now_utc(),
            "finished_at": None,
            "completed_areas": [],
            "active_area": None,
            "counts": {},
            "failure_kind": None,
            "area_finished_at": {},
        }
        self.save()

    def publishing(self, area: str) -> None:
        self.data["current"]["active_area"] = area
        self.save()

    def area_completed(self, area: str, counts: dict[str, int]) -> None:
        current = self.data["current"]
        current["completed_areas"].append(area)
        current["counts"][area] = counts
        current["area_finished_at"][area] = now_utc()
        current["active_area"] = None
        self.save()

    def finish(self) -> bool:
        current = self.data["current"]
        incomplete = any(
            counts.get("incomplete_groups", 0) or counts.get("skipped_loans", 0)
            for counts in current["counts"].values()
        )
        current.update(
            status="incomplete" if incomplete else "completed", finished_at=now_utc()
        )
        if not incomplete:
            self.data["last_successful"] = dict(current)
        self.save()
        return not incomplete

    def fail(self, kind: str) -> None:
        current = self.data["current"]
        current.update(
            status="partial"
            if current["completed_areas"] or current["active_area"] is not None
            else "failed",
            finished_at=now_utc(),
            failure_kind=kind,
        )
        self.save()

    def save(self) -> None:
        try:
            write_private_json(self._path, self.data)
        except (OSError, TypeError, ValueError):
            raise SheetHookStateError(
                "Não foi possível preservar o registro de execução; verifique os estados antes de retomar."
            ) from None
