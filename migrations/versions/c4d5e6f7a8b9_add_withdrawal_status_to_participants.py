"""Add withdrawal_status to participants.

Revision ID: c4d5e6f7a8b9
Revises: b3c4d5e6f7a8
Create Date: 2026-12-25 23:47:00.000000
"""

from alembic import op
import sqlalchemy as sa


revision = "c4d5e6f7a8b9"
down_revision = "b3c4d5e6f7a8"
branch_labels = None
depends_on = None


def upgrade():
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    cols = {c["name"] for c in inspector.get_columns("participants")}
    if "withdrawal_status" not in cols:
        with op.batch_alter_table("participants") as batch_op:
            batch_op.add_column(sa.Column("withdrawal_status", sa.String(length=20), nullable=True))


def downgrade():
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    cols = {c["name"] for c in inspector.get_columns("participants")}
    if "withdrawal_status" in cols:
        with op.batch_alter_table("participants") as batch_op:
            batch_op.drop_column("withdrawal_status")
