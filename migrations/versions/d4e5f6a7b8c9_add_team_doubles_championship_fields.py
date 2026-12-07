"""Add Team Doubles Championship (3-Player Squad) fields.

Revision ID: d4e5f6a7b8c9
Revises: c3d4e5f6a7b8
Create Date: 2026-12-07 15:40:00.000000
"""

from alembic import op
import sqlalchemy as sa

revision = "d4e5f6a7b8c9"
down_revision = "c3d4e5f6a7b8"
branch_labels = None
depends_on = None


def upgrade():
    bind = op.get_bind()
    inspector = sa.inspect(bind)

    c_cols = {c["name"] for c in inspector.get_columns("categories")}
    if "stage_scoring_config" not in c_cols:
        with op.batch_alter_table("categories", schema=None) as batch_op:
            batch_op.add_column(sa.Column("stage_scoring_config", sa.Text(), nullable=True))

    p_cols = {c["name"] for c in inspector.get_columns("participants")}
    if "dummy_active" not in p_cols:
        with op.batch_alter_table("participants", schema=None) as batch_op:
            batch_op.add_column(
                sa.Column("dummy_active", sa.Boolean(), nullable=False, server_default=sa.false())
            )

    pl_cols = {c["name"] for c in inspector.get_columns("players")}
    if "is_dummy" not in pl_cols:
        with op.batch_alter_table("players", schema=None) as batch_op:
            batch_op.add_column(
                sa.Column("is_dummy", sa.Boolean(), nullable=False, server_default=sa.false())
            )

    tm_cols = {c["name"] for c in inspector.get_columns("team_members")}
    with op.batch_alter_table("team_members", schema=None) as batch_op:
        if "is_absent" not in tm_cols:
            batch_op.add_column(
                sa.Column("is_absent", sa.Boolean(), nullable=False, server_default=sa.false())
            )
        if "is_unfit" not in tm_cols:
            batch_op.add_column(
                sa.Column("is_unfit", sa.Boolean(), nullable=False, server_default=sa.false())
            )

    m_cols = {c["name"] for c in inspector.get_columns("matches")}
    with op.batch_alter_table("matches", schema=None) as batch_op:
        if "p1_out_player_id" not in m_cols:
            batch_op.add_column(sa.Column("p1_out_player_id", sa.Integer(), nullable=True))
        if "p2_out_player_id" not in m_cols:
            batch_op.add_column(sa.Column("p2_out_player_id", sa.Integer(), nullable=True))
        if "no_draw_reason" not in m_cols:
            batch_op.add_column(sa.Column("no_draw_reason", sa.String(length=30), nullable=True))


def downgrade():
    bind = op.get_bind()
    inspector = sa.inspect(bind)

    m_cols = {c["name"] for c in inspector.get_columns("matches")}
    with op.batch_alter_table("matches", schema=None) as batch_op:
        if "no_draw_reason" in m_cols:
            batch_op.drop_column("no_draw_reason")
        if "p2_out_player_id" in m_cols:
            batch_op.drop_column("p2_out_player_id")
        if "p1_out_player_id" in m_cols:
            batch_op.drop_column("p1_out_player_id")

    tm_cols = {c["name"] for c in inspector.get_columns("team_members")}
    with op.batch_alter_table("team_members", schema=None) as batch_op:
        if "is_unfit" in tm_cols:
            batch_op.drop_column("is_unfit")
        if "is_absent" in tm_cols:
            batch_op.drop_column("is_absent")

    pl_cols = {c["name"] for c in inspector.get_columns("players")}
    if "is_dummy" in pl_cols:
        with op.batch_alter_table("players", schema=None) as batch_op:
            batch_op.drop_column("is_dummy")

    p_cols = {c["name"] for c in inspector.get_columns("participants")}
    if "dummy_active" in p_cols:
        with op.batch_alter_table("participants", schema=None) as batch_op:
            batch_op.drop_column("dummy_active")

    c_cols = {c["name"] for c in inspector.get_columns("categories")}
    if "stage_scoring_config" in c_cols:
        with op.batch_alter_table("categories", schema=None) as batch_op:
            batch_op.drop_column("stage_scoring_config")
