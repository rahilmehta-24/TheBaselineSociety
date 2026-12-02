"""add team draft progress, rubber split counts, and group session label

Revision ID: a1b2c3d4e5f6
Revises: f4a5b6c7d8e9
Create Date: 2026-12-02 15:00:00.000000

"""

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision = "a1b2c3d4e5f6"
down_revision = "f4a5b6c7d8e9"
branch_labels = None
depends_on = None


def upgrade():
    bind = op.get_bind()
    inspector = sa.inspect(bind)

    cat_cols = [c["name"] for c in inspector.get_columns("categories")]
    with op.batch_alter_table("categories", schema=None) as batch_op:
        if "singles_count" not in cat_cols:
            batch_op.add_column(
                sa.Column("singles_count", sa.Integer(), server_default="1", nullable=True)
            )
        if "doubles_count" not in cat_cols:
            batch_op.add_column(
                sa.Column("doubles_count", sa.Integer(), server_default="2", nullable=True)
            )
        if "draft_progress" not in cat_cols:
            batch_op.add_column(sa.Column("draft_progress", sa.Text(), nullable=True))

    group_cols = [c["name"] for c in inspector.get_columns("groups")]
    with op.batch_alter_table("groups", schema=None) as batch_op:
        if "session_label" not in group_cols:
            batch_op.add_column(sa.Column("session_label", sa.String(length=80), nullable=True))


def downgrade():
    with op.batch_alter_table("groups", schema=None) as batch_op:
        batch_op.drop_column("session_label")

    with op.batch_alter_table("categories", schema=None) as batch_op:
        batch_op.drop_column("draft_progress")
        batch_op.drop_column("doubles_count")
        batch_op.drop_column("singles_count")
