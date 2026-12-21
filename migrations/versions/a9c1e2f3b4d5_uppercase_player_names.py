"""Uppercase existing player names across players, users, and individual participants.

Revision ID: a9c1e2f3b4d5
Revises: e5f6a7b8c9d0
Create Date: 2026-12-21 11:32:00.000000
"""

from alembic import op
import sqlalchemy as sa


revision = "a9c1e2f3b4d5"
down_revision = "e5f6a7b8c9d0"
branch_labels = None
depends_on = None


def upgrade():
    conn = op.get_bind()
    conn.execute(
        sa.text(
            "UPDATE players SET name = UPPER(TRIM(name)) "
            "WHERE name IS NOT NULL AND name NOT LIKE 'TBD / Dummy%'"
        )
    )
    conn.execute(
        sa.text(
            "UPDATE users SET full_name = UPPER(TRIM(full_name)) "
            "WHERE role = 'player' AND full_name IS NOT NULL"
        )
    )
    conn.execute(
        sa.text(
            "UPDATE participants SET partner_name = UPPER(TRIM(partner_name)) "
            "WHERE partner_name IS NOT NULL"
        )
    )
    conn.execute(
        sa.text(
            "UPDATE participants SET name = UPPER(TRIM(name)) "
            "WHERE name IS NOT NULL "
            "AND player_id IS NOT NULL "
            "AND id NOT IN (SELECT DISTINCT participant_id FROM team_members)"
        )
    )


def downgrade():
    pass
