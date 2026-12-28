"""Redesign academies security, unverified/merge fields, batches, and guardian consents.

Revision ID: d8e9f0a1b2c3
Revises: c4d5e6f7a8b9
Create Date: 2026-12-28 14:25:00.000000
"""

import re
from alembic import op
import sqlalchemy as sa


revision = "d8e9f0a1b2c3"
down_revision = "c4d5e6f7a8b9"
branch_labels = None
depends_on = None


def _normalize_name(val: str | None) -> str:
    cleaned = re.sub(r"\s+", " ", (val or "").strip())
    return re.sub(r"[^a-z0-9\s]+", "", cleaned.lower()).strip()


def upgrade():
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    existing_tables = set(inspector.get_table_names())

    # 1. Create academy_batches table
    if "academy_batches" not in existing_tables:
        op.create_table(
            "academy_batches",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("academy_id", sa.Integer(), sa.ForeignKey("academies.id"), nullable=False),
            sa.Column("name", sa.String(length=120), nullable=False),
            sa.Column("days_of_week", sa.String(length=120), nullable=True),
            sa.Column("start_time", sa.Time(), nullable=False),
            sa.Column("end_time", sa.Time(), nullable=False),
            sa.Column("coach_id", sa.Integer(), sa.ForeignKey("users.id"), nullable=True),
            sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.true()),
            sa.Column("created_at", sa.DateTime(), nullable=True),
        )
        op.create_index("ix_academy_batches_academy_id", "academy_batches", ["academy_id"])

    # 2. Create guardian_consents table
    if "guardian_consents" not in existing_tables:
        op.create_table(
            "guardian_consents",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("player_id", sa.Integer(), sa.ForeignKey("players.id"), nullable=False),
            sa.Column("academy_id", sa.Integer(), sa.ForeignKey("academies.id"), nullable=True),
            sa.Column("guardian_name", sa.String(length=120), nullable=False),
            sa.Column("guardian_relationship", sa.String(length=50), nullable=False),
            sa.Column("guardian_phone", sa.String(length=20), nullable=True),
            sa.Column("guardian_email", sa.String(length=120), nullable=True),
            sa.Column("recorded_by_id", sa.Integer(), sa.ForeignKey("users.id"), nullable=True),
            sa.Column("token_hash", sa.String(length=128), nullable=False),
            sa.Column("expires_at", sa.DateTime(), nullable=False),
            sa.Column("consented_at", sa.DateTime(), nullable=True),
            sa.Column("method", sa.String(length=20), nullable=False, server_default="link"),
            sa.Column("notice_version", sa.String(length=30), nullable=False, server_default="v1.0"),
            sa.Column("revoked_at", sa.DateTime(), nullable=True),
            sa.Column("created_at", sa.DateTime(), nullable=True),
        )
        op.create_index("ix_guardian_consents_player_id", "guardian_consents", ["player_id"])
        op.create_index("ix_guardian_consents_academy_id", "guardian_consents", ["academy_id"])
        op.create_index("ix_guardian_consents_token_hash", "guardian_consents", ["token_hash"])

    # 3. Alter academies: nullable owner_id, normalized_name, merged_into_id
    acad_cols = {c["name"] for c in inspector.get_columns("academies")}
    with op.batch_alter_table("academies") as batch_op:
        batch_op.alter_column("owner_id", existing_type=sa.Integer(), nullable=True)
        if "normalized_name" not in acad_cols:
            batch_op.add_column(
                sa.Column("normalized_name", sa.String(length=200), nullable=False, server_default="")
            )
        if "merged_into_id" not in acad_cols:
            batch_op.add_column(sa.Column("merged_into_id", sa.Integer(), nullable=True))

    # Backfill normalized_name
    rows = bind.execute(sa.text("SELECT id, name FROM academies")).fetchall()
    for row in rows:
        bind.execute(
            sa.text("UPDATE academies SET normalized_name = :norm WHERE id = :aid"),
            {"norm": _normalize_name(row[1]), "aid": row[0]},
        )

    acad_indexes = {idx["name"] for idx in inspector.get_indexes("academies")}
    if "ix_academies_normalized_name" not in acad_indexes:
        op.create_index("ix_academies_normalized_name", "academies", ["normalized_name"])

    # 4. Alter academy_members: migrate roles, add source & batch_id, deduplicate, add partial unique indexes
    mem_cols = {c["name"] for c in inspector.get_columns("academy_members")}
    with op.batch_alter_table("academy_members") as batch_op:
        if "source" not in mem_cols:
            batch_op.add_column(
                sa.Column("source", sa.String(length=30), nullable=False, server_default="direct")
            )
        if "batch_id" not in mem_cols:
            batch_op.add_column(sa.Column("batch_id", sa.Integer(), nullable=True))

    # Migrate admin & head_coach -> manager
    bind.execute(
        sa.text(
            "UPDATE academy_members SET role = 'manager' WHERE role IN ('admin', 'head_coach')"
        )
    )

    # Deduplicate any existing duplicate ACTIVE memberships per user (keep newest id)
    dup_active = bind.execute(
        sa.text(
            "SELECT user_id, MAX(id) AS keep_id FROM academy_members "
            "WHERE membership_status = 'ACTIVE' GROUP BY user_id HAVING COUNT(*) > 1"
        )
    ).fetchall()
    for user_id, keep_id in dup_active:
        bind.execute(
            sa.text(
                "UPDATE academy_members SET membership_status = 'TRANSFERRED' "
                "WHERE user_id = :uid AND membership_status = 'ACTIVE' AND id != :kid"
            ),
            {"uid": user_id, "kid": keep_id},
        )

    # Deduplicate any existing duplicate PENDING memberships per (academy_id, user_id)
    dup_pending = bind.execute(
        sa.text(
            "SELECT academy_id, user_id, MAX(id) AS keep_id FROM academy_members "
            "WHERE membership_status = 'PENDING' GROUP BY academy_id, user_id HAVING COUNT(*) > 1"
        )
    ).fetchall()
    for acad_id, user_id, keep_id in dup_pending:
        bind.execute(
            sa.text(
                "UPDATE academy_members SET membership_status = 'INACTIVE' "
                "WHERE academy_id = :aid AND user_id = :uid AND membership_status = 'PENDING' AND id != :kid"
            ),
            {"aid": acad_id, "uid": user_id, "kid": keep_id},
        )

    mem_indexes = {idx["name"] for idx in inspector.get_indexes("academy_members")}
    if "ix_academy_members_batch_id" not in mem_indexes:
        op.create_index("ix_academy_members_batch_id", "academy_members", ["batch_id"])
    if "uq_academy_members_one_active_per_user" not in mem_indexes:
        op.create_index(
            "uq_academy_members_one_active_per_user",
            "academy_members",
            ["user_id"],
            unique=True,
            sqlite_where=sa.text("membership_status = 'ACTIVE'"),
            postgresql_where=sa.text("membership_status = 'ACTIVE'"),
        )
    if "uq_academy_members_no_dup_pending" not in mem_indexes:
        op.create_index(
            "uq_academy_members_no_dup_pending",
            "academy_members",
            ["academy_id", "user_id"],
            unique=True,
            sqlite_where=sa.text("membership_status = 'PENDING'"),
            postgresql_where=sa.text("membership_status = 'PENDING'"),
        )


def downgrade():
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    mem_indexes = {idx["name"] for idx in inspector.get_indexes("academy_members")}
    for idx_name in (
        "uq_academy_members_no_dup_pending",
        "uq_academy_members_one_active_per_user",
        "ix_academy_members_batch_id",
    ):
        if idx_name in mem_indexes:
            op.drop_index(idx_name, table_name="academy_members")

    mem_cols = {c["name"] for c in inspector.get_columns("academy_members")}
    with op.batch_alter_table("academy_members") as batch_op:
        if "batch_id" in mem_cols:
            batch_op.drop_column("batch_id")
        if "source" in mem_cols:
            batch_op.drop_column("source")

    acad_indexes = {idx["name"] for idx in inspector.get_indexes("academies")}
    if "ix_academies_normalized_name" in acad_indexes:
        op.drop_index("ix_academies_normalized_name", table_name="academies")

    acad_cols = {c["name"] for c in inspector.get_columns("academies")}
    with op.batch_alter_table("academies") as batch_op:
        if "merged_into_id" in acad_cols:
            batch_op.drop_column("merged_into_id")
        if "normalized_name" in acad_cols:
            batch_op.drop_column("normalized_name")

    existing_tables = set(inspector.get_table_names())
    if "guardian_consents" in existing_tables:
        op.drop_table("guardian_consents")
    if "academy_batches" in existing_tables:
        op.drop_table("academy_batches")
