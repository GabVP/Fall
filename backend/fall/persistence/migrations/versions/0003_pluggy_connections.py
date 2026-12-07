"""Associa itens Pluggy a um usuário do Fall.

Revision ID: 0003_pluggy_connections
Revises: 0002_access
"""

import sqlalchemy as sa
from alembic import op


revision = "0003_pluggy_connections"
down_revision = "0002_access"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "pluggy_connections",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column(
            "user_id",
            sa.Uuid(),
            sa.ForeignKey("users.id", name="fk_pluggy_connections_user"),
            nullable=False,
        ),
        sa.Column("external_item_id", sa.Uuid(), nullable=False),
        sa.Column("pluggy_environment", sa.String(8), nullable=False),
        sa.Column("status", sa.String(16), nullable=False, server_default="active"),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint(
            "pluggy_environment",
            "external_item_id",
            name="uq_pluggy_connections_environment_item",
        ),
        sa.CheckConstraint(
            "pluggy_environment IN ('live', 'sandbox')",
            name="ck_pluggy_connections_environment",
        ),
        sa.CheckConstraint(
            "status IN ('active', 'suspended')",
            name="ck_pluggy_connections_status",
        ),
    )
    op.create_index("ix_pluggy_connections_user_id", "pluggy_connections", ["user_id"])


def downgrade() -> None:
    op.drop_index("ix_pluggy_connections_user_id", table_name="pluggy_connections")
    op.drop_table("pluggy_connections")
