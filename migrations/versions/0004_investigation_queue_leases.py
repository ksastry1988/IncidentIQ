"""Add ownership tokens to investigation queue leases.

Revision ID: 0004_queue_leases
Revises: 0003_investigation_queue
"""
from alembic import op
import sqlalchemy as sa

revision = "0004_queue_leases"
down_revision = "0003_investigation_queue"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "investigation_queue",
        sa.Column("claim_token", sa.Uuid(as_uuid=True), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("investigation_queue", "claim_token")
