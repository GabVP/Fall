from collections.abc import Mapping
from uuid import UUID

from fall.sheet_hook.source_labels import load_confirmed_source_labels


def load_loan_creditors(
    item_id: UUID, environ: Mapping[str, str] | None = None
) -> dict[UUID, str]:
    return load_confirmed_source_labels(
        item_id,
        variable="FALL_LOANS_CREDITORS_FILE",
        collection="creditors",
        identity_field="loan_id",
        label_field="creditor",
        required=True,
        environ=environ,
    )
