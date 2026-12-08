"""Add persisted report to investigations.

Revision ID: 0005_investigation_report
Revises: 0004_queue_leases
"""
from alembic import op
import sqlalchemy as sa

revision = "0005_investigation_report"
down_revision = "0004_queue_leases"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("investigations", sa.Column("report", sa.JSON(), nullable=True))


def downgrade() -> None:
    op.drop_column("investigations", "report")
