"""Add 2FA columns to users, refresh_tokens table, and backfill verified existing users.

Revision ID: f9a0b1c2d3e4
Revises: d8e9f0a1b2c3
Create Date: 2026-12-30 14:00:00.000000
"""

from alembic import op
import sqlalchemy as sa


revision = "f9a0b1c2d3e4"
down_revision = "d8e9f0a1b2c3"
branch_labels = None
depends_on = None


def upgrade():
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    user_cols = {c["name"] for c in inspector.get_columns("users")}

    with op.batch_alter_table("users") as batch_op:
        if "totp_secret" not in user_cols:
            batch_op.add_column(sa.Column("totp_secret", sa.String(length=64), nullable=True))
        if "is_2fa_enabled" not in user_cols:
            batch_op.add_column(
                sa.Column("is_2fa_enabled", sa.Boolean(), nullable=False, server_default=sa.false())
            )
        if "two_factor_backup_codes" not in user_cols:
            batch_op.add_column(sa.Column("two_factor_backup_codes", sa.Text(), nullable=True))

    if "refresh_tokens" not in inspector.get_table_names():
        op.create_table(
            "refresh_tokens",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("user_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
            sa.Column("jti", sa.String(length=64), nullable=False, unique=True),
            sa.Column("family_id", sa.String(length=64), nullable=False),
            sa.Column("is_revoked", sa.Boolean(), nullable=False, server_default=sa.false()),
            sa.Column("expires_at", sa.DateTime(), nullable=False),
            sa.Column("created_at", sa.DateTime(), nullable=False),
        )
        op.create_index("ix_refresh_tokens_user_id", "refresh_tokens", ["user_id"])
        op.create_index("ix_refresh_tokens_jti", "refresh_tokens", ["jti"], unique=True)
        op.create_index("ix_refresh_tokens_family_id", "refresh_tokens", ["family_id"])

    # Only backfill superadmin or users with an explicit email_verified_at timestamp
    op.execute(
        sa.text(
            "UPDATE users SET is_email_verified = TRUE "
            "WHERE (role = 'superadmin' OR email_verified_at IS NOT NULL) "
            "AND (is_email_verified IS FALSE OR is_email_verified IS NULL)"
        )
    )


def downgrade():
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if "refresh_tokens" in inspector.get_table_names():
        op.drop_table("refresh_tokens")

    user_cols = {c["name"] for c in inspector.get_columns("users")}
    with op.batch_alter_table("users") as batch_op:
        if "two_factor_backup_codes" in user_cols:
            batch_op.drop_column("two_factor_backup_codes")
        if "is_2fa_enabled" in user_cols:
            batch_op.drop_column("is_2fa_enabled")
        if "totp_secret" in user_cols:
            batch_op.drop_column("totp_secret")
