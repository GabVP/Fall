import json
import os
from collections.abc import Mapping
from pathlib import Path
from uuid import UUID

from fall.config import ConfigurationError
from fall.sheet_hook.configuration import _inside_git_repository


def load_loan_creditors(
    item_id: UUID, environ: Mapping[str, str] | None = None
) -> dict[UUID, str]:
    values = os.environ if environ is None else environ
    path_raw = values.get("FALL_LOANS_CREDITORS_FILE", "").strip()
    if not path_raw:
        raise ConfigurationError("FALL_LOANS_CREDITORS_FILE é obrigatória")
    path = Path(path_raw).expanduser()
    if not path.is_absolute() or _inside_git_repository(path):
        raise ConfigurationError(
            "A configuração de credores deve usar caminho absoluto fora do Git"
        )
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValueError):
        raise ConfigurationError(
            "A configuração de credores não pode ser lida"
        ) from None
    if (
        not isinstance(data, dict)
        or data.get("item_id") != str(item_id)
        or not isinstance(data.get("creditors"), list)
    ):
        raise ConfigurationError(
            "A configuração de credores não corresponde ao item configurado"
        )
    creditors = {}
    for entry in data["creditors"]:
        if not isinstance(entry, dict):
            raise ConfigurationError(
                "A configuração contém uma confirmação de credor inválida"
            )
        try:
            loan_id = UUID(entry["loan_id"])
        except (KeyError, TypeError, ValueError, AttributeError):
            raise ConfigurationError(
                "A configuração contém uma identidade de empréstimo inválida"
            ) from None
        creditor = entry.get("creditor")
        evidence = entry.get("source_reference")
        if (
            loan_id in creditors
            or entry.get("confirmed") is not True
            or not isinstance(creditor, str)
            or not creditor.strip()
            or not isinstance(evidence, str)
            or not evidence.strip()
        ):
            raise ConfigurationError(
                "A configuração contém um credor não confirmado ou duplicado"
            )
        creditors[loan_id] = creditor.strip()
    return creditors
