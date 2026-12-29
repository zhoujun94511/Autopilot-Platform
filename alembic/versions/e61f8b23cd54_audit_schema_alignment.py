"""Align artifacts.sha256 and device_remote_sessions active/reservation indexes.

Revision ID: e61f8b23cd54
Revises: d50e7a12bc43
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import context, op

revision = "e61f8b23cd54"
down_revision = "d50e7a12bc43"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    if context.is_offline_mode():
        op.add_column(
            "artifacts",
            sa.Column("sha256", sa.String(64), server_default="", nullable=False),
        )
        op.create_index("ix_artifacts_sha256", "artifacts", ["sha256"])
        op.create_index(
            "ix_device_remote_sessions_reservation_id",
            "device_remote_sessions",
            ["reservation_id"],
        )
        if bind.dialect.name in ("sqlite", "postgresql"):
            op.execute(
                "UPDATE device_remote_sessions SET status = 'closed', "
                "closed_at = CURRENT_TIMESTAMP WHERE id IN ("
                "SELECT id FROM ("
                "SELECT id, ROW_NUMBER() OVER (PARTITION BY device_id "
                "ORDER BY created_at DESC, id DESC) AS rn "
                "FROM device_remote_sessions "
                "WHERE status IN ('pending', 'ready', 'connected')"
                ") ranked WHERE rn > 1)"
            )
        op.create_index(
            "uq_device_remote_session_active",
            "device_remote_sessions",
            ["device_id"],
            unique=True,
            sqlite_where=sa.text("status IN ('pending', 'ready', 'connected')"),
            postgresql_where=sa.text("status IN ('pending', 'ready', 'connected')"),
        )
        return
    insp = sa.inspect(bind)

    if insp.has_table("artifacts"):
        art_cols = {c["name"] for c in insp.get_columns("artifacts")}
        if "sha256" not in art_cols:
            op.add_column(
                "artifacts",
                sa.Column("sha256", sa.String(64), server_default="", nullable=False),
            )
        art_indexes = {ix["name"] for ix in insp.get_indexes("artifacts")}
        if "ix_artifacts_sha256" not in art_indexes:
            op.create_index("ix_artifacts_sha256", "artifacts", ["sha256"])

    if insp.has_table("device_remote_sessions"):
        drs_cols = {c["name"] for c in insp.get_columns("device_remote_sessions")}
        drs_indexes = {ix["name"] for ix in insp.get_indexes("device_remote_sessions")}
        if (
            "reservation_id" in drs_cols
            and "ix_device_remote_sessions_reservation_id" not in drs_indexes
        ):
            op.create_index(
                "ix_device_remote_sessions_reservation_id",
                "device_remote_sessions",
                ["reservation_id"],
            )
        if {"id", "device_id", "status"} <= drs_cols:
            order_col = "created_at DESC, id DESC" if "created_at" in drs_cols else "id DESC"
            if bind.dialect.name in ("sqlite", "postgresql"):
                set_closed = (
                    "status = 'closed', closed_at = CURRENT_TIMESTAMP"
                    if "closed_at" in drs_cols
                    else "status = 'closed'"
                )
                op.execute(
                    f"UPDATE device_remote_sessions SET {set_closed} WHERE id IN ("
                    "SELECT id FROM ("
                    "SELECT id, ROW_NUMBER() OVER (PARTITION BY device_id "
                    f"ORDER BY {order_col}) AS rn "
                    "FROM device_remote_sessions "
                    "WHERE status IN ('pending', 'ready', 'connected')"
                    ") ranked WHERE rn > 1)"
                )
            if "uq_device_remote_session_active" not in drs_indexes:
                op.create_index(
                    "uq_device_remote_session_active",
                    "device_remote_sessions",
                    ["device_id"],
                    unique=True,
                    sqlite_where=sa.text("status IN ('pending', 'ready', 'connected')"),
                    postgresql_where=sa.text("status IN ('pending', 'ready', 'connected')"),
                )


def downgrade() -> None:
    if context.is_offline_mode():
        op.execute("DROP INDEX IF EXISTS uq_device_remote_session_active")
        op.execute("DROP INDEX IF EXISTS ix_device_remote_sessions_reservation_id")
        op.execute("DROP INDEX IF EXISTS ix_artifacts_sha256")
        op.drop_column("artifacts", "sha256")
        return
    bind = op.get_bind()
    insp = sa.inspect(bind)

    if insp.has_table("device_remote_sessions"):
        op.execute("DROP INDEX IF EXISTS uq_device_remote_session_active")
        op.execute("DROP INDEX IF EXISTS ix_device_remote_sessions_reservation_id")

    if insp.has_table("artifacts"):
        op.execute("DROP INDEX IF EXISTS ix_artifacts_sha256")
        art_cols = {c["name"] for c in insp.get_columns("artifacts")}
        if "sha256" in art_cols:
            with op.batch_alter_table("artifacts") as batch:
                batch.drop_column("sha256")
