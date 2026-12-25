"""Add venue_name to tournaments.

Revision ID: b3c4d5e6f7a8
Revises: a9c1e2f3b4d5
Create Date: 2026-12-25 16:20:00.000000
"""

from alembic import op
import sqlalchemy as sa


revision = "b3c4d5e6f7a8"
down_revision = "a9c1e2f3b4d5"
branch_labels = None
depends_on = None


def upgrade():
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    cols = {c["name"] for c in inspector.get_columns("tournaments")}
    if "venue_name" not in cols:
        with op.batch_alter_table("tournaments") as batch_op:
            batch_op.add_column(sa.Column("venue_name", sa.String(length=200), nullable=True))


def downgrade():
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    cols = {c["name"] for c in inspector.get_columns("tournaments")}
    if "venue_name" in cols:
        with op.batch_alter_table("tournaments") as batch_op:
            batch_op.drop_column("venue_name")
