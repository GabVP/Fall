"""Persiste observações de disponibilidade de recursos Pluggy.

Revision ID: 0004_resource_availability
Revises: 0003_pluggy_connections
"""

import sqlalchemy as sa
from alembic import op


revision = "0004_resource_availability"
down_revision = "0003_pluggy_connections"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "resource_availability",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column(
            "connection_id",
            sa.Uuid(),
            sa.ForeignKey("pluggy_connections.id", name="fk_resource_availability_connection"),
            nullable=False,
        ),
        sa.Column("product", sa.String(32), nullable=False),
        sa.Column("resource_type", sa.String(64), nullable=True),
        sa.Column("state", sa.String(32), nullable=False),
        sa.Column("source", sa.String(32), nullable=False),
        sa.Column("observed_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("reason", sa.String(32), nullable=True),
        sa.CheckConstraint(
            "product IN ('accounts', 'transactions', 'credit_cards', 'credit_card_bills', 'loans', 'investments')",
            name="ck_resource_availability_product",
        ),
        sa.CheckConstraint(
            "state IN ('available', 'not_provided', 'pending_authorization', "
            "'temporarily_unavailable', 'not_collected', 'failed')",
            name="ck_resource_availability_state",
        ),
        sa.CheckConstraint(
            "source IN ('open_finance_resources', 'item_status', 'product_status', "
            "'product_collection', 'no_evidence')",
            name="ck_resource_availability_source",
        ),
        sa.CheckConstraint(
            "reason IS NULL OR reason IN ('authorization_required', 'not_provided', "
            "'temporarily_unavailable', 'collection_failed')",
            name="ck_resource_availability_reason",
        ),
        sa.CheckConstraint(
            "resource_type IS NULL OR resource_type ~ '^[A-Z][A-Z0-9_]{0,63}$'",
            name="ck_resource_availability_resource_type",
        ),
        sa.CheckConstraint(
            "state <> 'available' OR source IN ('product_status', 'product_collection')",
            name="ck_resource_availability_available_source",
        ),
        sa.CheckConstraint(
            "source <> 'no_evidence' OR state = 'not_collected'",
            name="ck_resource_availability_no_evidence_state",
        ),
        sa.CheckConstraint(
            "reason IS NULL OR "
            "(reason = 'authorization_required' AND state = 'pending_authorization') OR "
            "(reason = 'not_provided' AND state = 'not_provided') OR "
            "(reason = 'temporarily_unavailable' AND state = 'temporarily_unavailable') OR "
            "(reason = 'collection_failed' AND state = 'failed')",
            name="ck_resource_availability_reason_state",
        ),
    )
    op.create_index(
        "ix_resource_availability_connection_product_observed",
        "resource_availability",
        ["connection_id", "product", "observed_at"],
    )


def downgrade() -> None:
    op.drop_index(
        "ix_resource_availability_connection_product_observed",
        table_name="resource_availability",
    )
    op.drop_table("resource_availability")
