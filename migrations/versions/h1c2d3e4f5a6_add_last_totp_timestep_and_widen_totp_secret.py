"""Widen totp_secret for encrypted storage and add last_totp_timestep for replay protection.

Revision ID: h1c2d3e4f5a6
Revises: g0b1c2d3e4f5
Create Date: 2026-12-31 14:00:00.000000
"""

from alembic import op
import sqlalchemy as sa


revision = "h1c2d3e4f5a6"
down_revision = "g0b1c2d3e4f5"
branch_labels = None
depends_on = None


def upgrade():
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    user_cols = {c["name"] for c in inspector.get_columns("users")}

    with op.batch_alter_table("users") as batch_op:
        if "totp_secret" in user_cols:
            batch_op.alter_column(
                "totp_secret",
                existing_type=sa.String(length=64),
                type_=sa.String(length=255),
                existing_nullable=True,
            )
        if "last_totp_timestep" not in user_cols:
            batch_op.add_column(sa.Column("last_totp_timestep", sa.Integer(), nullable=True))


def downgrade():
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    user_cols = {c["name"] for c in inspector.get_columns("users")}

    with op.batch_alter_table("users") as batch_op:
        if "last_totp_timestep" in user_cols:
            batch_op.drop_column("last_totp_timestep")
        if "totp_secret" in user_cols:
            batch_op.alter_column(
                "totp_secret",
                existing_type=sa.String(length=255),
                type_=sa.String(length=64),
                existing_nullable=True,
            )
