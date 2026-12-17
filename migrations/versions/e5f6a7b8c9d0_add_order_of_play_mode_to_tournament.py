"""Add order_of_play_mode to tournaments.

Revision ID: e5f6a7b8c9d0
Revises: d4e5f6a7b8c9
Create Date: 2026-12-17 11:35:00.000000
"""

from alembic import op
import sqlalchemy as sa

revision = "e5f6a7b8c9d0"
down_revision = "d4e5f6a7b8c9"
branch_labels = None
depends_on = None


def upgrade():
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    t_cols = {c["name"] for c in inspector.get_columns("tournaments")}
    if "order_of_play_mode" not in t_cols:
        with op.batch_alter_table("tournaments", schema=None) as batch_op:
            batch_op.add_column(
                sa.Column(
                    "order_of_play_mode",
                    sa.String(length=20),
                    nullable=False,
                    server_default="dynamic",
                )
            )


def downgrade():
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    t_cols = {c["name"] for c in inspector.get_columns("tournaments")}
    if "order_of_play_mode" in t_cols:
        with op.batch_alter_table("tournaments", schema=None) as batch_op:
            batch_op.drop_column("order_of_play_mode")
