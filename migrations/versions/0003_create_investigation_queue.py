"""Create investigation queue table.

Revision ID: 0003_investigation_queue
Revises: 0002_investigations
"""
from alembic import op
import sqlalchemy as sa

revision = "0003_investigation_queue"
down_revision = "0002_investigations"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "investigation_queue",
        sa.Column("id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("investigation_id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("status", sa.String(length=20), nullable=False),
        sa.Column("enqueued_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("claimed_at", sa.DateTime(timezone=True), nullable=True),
        sa.ForeignKeyConstraint(["investigation_id"], ["investigations.id"]),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("investigation_id"),
    )


def downgrade() -> None:
    op.drop_table("investigation_queue")
