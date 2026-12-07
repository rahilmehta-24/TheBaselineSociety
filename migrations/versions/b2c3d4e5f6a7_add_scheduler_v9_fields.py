"""add scheduler v9 fields (court availability, category progression profiles, match locks/overflow/actuals)

Revision ID: b2c3d4e5f6a7
Revises: a1b2c3d4e5f6
Create Date: 2026-12-03 12:00:00.000000

"""

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision = "b2c3d4e5f6a7"
down_revision = "a1b2c3d4e5f6"
branch_labels = None
depends_on = None


def upgrade():
    bind = op.get_bind()
    inspector = sa.inspect(bind)

    t_cols = {c["name"] for c in inspector.get_columns("tournaments")}
    with op.batch_alter_table("tournaments", schema=None) as batch_op:
        if "timezone" not in t_cols:
            batch_op.add_column(
                sa.Column(
                    "timezone", sa.String(length=64), server_default="Asia/Kolkata", nullable=True
                )
            )
        if "court_availability" not in t_cols:
            batch_op.add_column(sa.Column("court_availability", sa.Text(), nullable=True))
        if "league_ko_gap_minutes" not in t_cols:
            batch_op.add_column(
                sa.Column("league_ko_gap_minutes", sa.Integer(), server_default="20", nullable=True)
            )
        if "sf_final_rest_minutes" not in t_cols:
            batch_op.add_column(
                sa.Column("sf_final_rest_minutes", sa.Integer(), server_default="30", nullable=True)
            )
        if "presentation_gap_minutes" not in t_cols:
            batch_op.add_column(
                sa.Column(
                    "presentation_gap_minutes", sa.Integer(), server_default="15", nullable=True
                )
            )
        if "third_place_gap_minutes" not in t_cols:
            batch_op.add_column(
                sa.Column(
                    "third_place_gap_minutes", sa.Integer(), server_default="30", nullable=True
                )
            )
        if "championship_final_court" not in t_cols:
            batch_op.add_column(
                sa.Column(
                    "championship_final_court",
                    sa.String(length=100),
                    server_default="Court 1",
                    nullable=True,
                )
            )
        if "published_order_days" not in t_cols:
            batch_op.add_column(sa.Column("published_order_days", sa.Text(), nullable=True))

    c_cols = {c["name"] for c in inspector.get_columns("categories")}
    with op.batch_alter_table("categories", schema=None) as batch_op:
        if "scheduling_profile" not in c_cols:
            batch_op.add_column(
                sa.Column(
                    "scheduling_profile",
                    sa.String(length=30),
                    server_default="organizer",
                    nullable=True,
                )
            )
        if "is_championship" not in c_cols:
            batch_op.add_column(
                sa.Column("is_championship", sa.Boolean(), server_default=sa.false(), nullable=True)
            )
        if "preferred_completion_day" not in c_cols:
            batch_op.add_column(sa.Column("preferred_completion_day", sa.Integer(), nullable=True))
        if "qf_scheduling" not in c_cols:
            batch_op.add_column(
                sa.Column(
                    "qf_scheduling",
                    sa.String(length=20),
                    server_default="configurable",
                    nullable=True,
                )
            )
        if "sf_final_day" not in c_cols:
            batch_op.add_column(
                sa.Column("sf_final_day", sa.Boolean(), server_default=sa.false(), nullable=True)
            )
        if "finals_final_day" not in c_cols:
            batch_op.add_column(
                sa.Column("finals_final_day", sa.Boolean(), server_default=sa.true(), nullable=True)
            )
        if "max_matches_per_player_day" not in c_cols:
            batch_op.add_column(
                sa.Column("max_matches_per_player_day", sa.Integer(), nullable=True)
            )
        if "planning_duration_minutes" not in c_cols:
            batch_op.add_column(sa.Column("planning_duration_minutes", sa.Integer(), nullable=True))

    m_cols = {c["name"] for c in inspector.get_columns("matches")}
    with op.batch_alter_table("matches", schema=None) as batch_op:
        if "actual_start_time" not in m_cols:
            batch_op.add_column(sa.Column("actual_start_time", sa.DateTime(), nullable=True))
        if "actual_end_time" not in m_cols:
            batch_op.add_column(sa.Column("actual_end_time", sa.DateTime(), nullable=True))
        if "manual_lock" not in m_cols:
            batch_op.add_column(
                sa.Column("manual_lock", sa.Boolean(), server_default=sa.false(), nullable=False)
            )
        if "overflow" not in m_cols:
            batch_op.add_column(
                sa.Column("overflow", sa.Boolean(), server_default=sa.false(), nullable=False)
            )
        if "is_bye" not in m_cols:
            batch_op.add_column(
                sa.Column("is_bye", sa.Boolean(), server_default=sa.false(), nullable=False)
            )


def downgrade():
    with op.batch_alter_table("matches", schema=None) as batch_op:
        batch_op.drop_column("is_bye")
        batch_op.drop_column("overflow")
        batch_op.drop_column("manual_lock")
        batch_op.drop_column("actual_end_time")
        batch_op.drop_column("actual_start_time")

    with op.batch_alter_table("categories", schema=None) as batch_op:
        batch_op.drop_column("planning_duration_minutes")
        batch_op.drop_column("max_matches_per_player_day")
        batch_op.drop_column("finals_final_day")
        batch_op.drop_column("sf_final_day")
        batch_op.drop_column("qf_scheduling")
        batch_op.drop_column("preferred_completion_day")
        batch_op.drop_column("is_championship")
        batch_op.drop_column("scheduling_profile")

    with op.batch_alter_table("tournaments", schema=None) as batch_op:
        batch_op.drop_column("published_order_days")
        batch_op.drop_column("championship_final_court")
        batch_op.drop_column("third_place_gap_minutes")
        batch_op.drop_column("presentation_gap_minutes")
        batch_op.drop_column("sf_final_rest_minutes")
        batch_op.drop_column("league_ko_gap_minutes")
        batch_op.drop_column("court_availability")
        batch_op.drop_column("timezone")
