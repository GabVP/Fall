import json
import os
from collections.abc import Mapping
from pathlib import Path
from uuid import UUID

from fall.config import ConfigurationError
from fall.sheet_hook.configuration import _inside_git_repository


def load_confirmed_source_labels(
    item_id: UUID,
    *,
    variable: str,
    collection: str,
    identity_field: str,
    label_field: str,
    required: bool,
    environ: Mapping[str, str] | None = None,
) -> dict[UUID, str]:
    values = os.environ if environ is None else environ
    path_raw = values.get(variable, "").strip()
    if not path_raw:
        if not required:
            return {}
        raise ConfigurationError(f"{variable} é obrigatória")
    path = Path(path_raw).expanduser()
    if not path.is_absolute() or _inside_git_repository(path):
        raise ConfigurationError(
            "A configuração de origem deve usar caminho absoluto fora do Git"
        )
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValueError):
        raise ConfigurationError("A configuração de origem não pode ser lida") from None
    if (
        not isinstance(data, dict)
        or data.get("item_id") != str(item_id)
        or not isinstance(data.get(collection), list)
    ):
        raise ConfigurationError(
            "A configuração de origem não corresponde ao item configurado"
        )
    labels = {}
    for entry in data[collection]:
        if not isinstance(entry, dict):
            raise ConfigurationError(
                "A configuração contém uma confirmação de origem inválida"
            )
        try:
            record_id = UUID(entry[identity_field])
        except (KeyError, TypeError, ValueError, AttributeError):
            raise ConfigurationError(
                "A configuração contém uma identidade de origem inválida"
            ) from None
        label = entry.get(label_field)
        evidence = entry.get("source_reference")
        if (
            record_id in labels
            or entry.get("confirmed") is not True
            or not isinstance(label, str)
            or not label.strip()
            or not isinstance(evidence, str)
            or not evidence.strip()
        ):
            raise ConfigurationError(
                "A configuração contém origem não confirmada ou duplicada"
            )
        labels[record_id] = label.strip()
    return labels
