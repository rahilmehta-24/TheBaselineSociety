"""Add require_partner_on_registration to Category for Single Elimination Doubles.

Revision ID: c3d4e5f6a7b8
Revises: b2c3d4e5f6a7
Create Date: 2026-12-04 11:32:00.000000
"""

from alembic import op
import sqlalchemy as sa

revision = "c3d4e5f6a7b8"
down_revision = "b2c3d4e5f6a7"
branch_labels = None
depends_on = None


def upgrade():
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    c_cols = {c["name"] for c in inspector.get_columns("categories")}
    if "require_partner_on_registration" not in c_cols:
        with op.batch_alter_table("categories", schema=None) as batch_op:
            batch_op.add_column(
                sa.Column(
                    "require_partner_on_registration",
                    sa.Boolean(),
                    nullable=False,
                    server_default=sa.true(),
                )
            )


def downgrade():
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    c_cols = {c["name"] for c in inspector.get_columns("categories")}
    if "require_partner_on_registration" in c_cols:
        with op.batch_alter_table("categories", schema=None) as batch_op:
            batch_op.drop_column("require_partner_on_registration")
