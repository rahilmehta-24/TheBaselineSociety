"""Add user_sessions and account_link_requests tables.

Revision ID: g0b1c2d3e4f5
Revises: f9a0b1c2d3e4
Create Date: 2026-12-30 15:35:00.000000
"""

from alembic import op
import sqlalchemy as sa


revision = "g0b1c2d3e4f5"
down_revision = "f9a0b1c2d3e4"
branch_labels = None
depends_on = None


def upgrade():
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    tables = set(inspector.get_table_names())

    if "user_sessions" not in tables:
        op.create_table(
            "user_sessions",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("user_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
            sa.Column("session_id", sa.String(length=64), nullable=False, unique=True),
            sa.Column("is_revoked", sa.Boolean(), nullable=False, server_default=sa.false()),
            sa.Column("expires_at", sa.DateTime(), nullable=False),
            sa.Column("created_at", sa.DateTime(), nullable=False),
        )
        op.create_index("ix_user_sessions_user_id", "user_sessions", ["user_id"])
        op.create_index("ix_user_sessions_session_id", "user_sessions", ["session_id"], unique=True)

    if "account_link_requests" not in tables:
        op.create_table(
            "account_link_requests",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("primary_user_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
            sa.Column("secondary_user_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
            sa.Column("token", sa.String(length=100), nullable=False, unique=True),
            sa.Column("expires_at", sa.DateTime(), nullable=False),
            sa.Column("consumed_at", sa.DateTime(), nullable=True),
            sa.Column("created_at", sa.DateTime(), nullable=False),
        )
        op.create_index("ix_account_link_requests_primary_user_id", "account_link_requests", ["primary_user_id"])
        op.create_index("ix_account_link_requests_secondary_user_id", "account_link_requests", ["secondary_user_id"])
        op.create_index("ix_account_link_requests_token", "account_link_requests", ["token"], unique=True)


def downgrade():
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    tables = set(inspector.get_table_names())
    if "account_link_requests" in tables:
        op.drop_table("account_link_requests")
    if "user_sessions" in tables:
        op.drop_table("user_sessions")
