"""Track Runner stop acknowledgment and retryable report removal.

Revision ID: b3e5f709a1c2
Revises: a2d4c6e8f0b1
"""

import sqlalchemy as sa
from alembic import context, op

revision = "b3e5f709a1c2"
down_revision = "a2d4c6e8f0b1"
branch_labels = None
depends_on = None


def upgrade() -> None:
    if context.is_offline_mode():
        op.add_column(
            "jobs", sa.Column("cancel_ack_at", sa.DateTime(timezone=True), nullable=True)
        )
        op.add_column(
            "reports",
            sa.Column("pending_delete_at", sa.DateTime(timezone=True), nullable=True),
        )
        return
    insp = sa.inspect(op.get_bind())
    if insp.has_table("jobs"):
        job_cols = {c["name"] for c in insp.get_columns("jobs")}
        if "cancel_ack_at" not in job_cols:
            op.add_column(
                "jobs", sa.Column("cancel_ack_at", sa.DateTime(timezone=True), nullable=True)
            )
    if insp.has_table("reports"):
        rep_cols = {c["name"] for c in insp.get_columns("reports")}
        if "pending_delete_at" not in rep_cols:
            op.add_column(
                "reports",
                sa.Column("pending_delete_at", sa.DateTime(timezone=True), nullable=True),
            )


def downgrade() -> None:
    if context.is_offline_mode():
        op.drop_column("reports", "pending_delete_at")
        op.drop_column("jobs", "cancel_ack_at")
        return
    insp = sa.inspect(op.get_bind())
    if insp.has_table("reports"):
        rep_cols = {c["name"] for c in insp.get_columns("reports")}
        if "pending_delete_at" in rep_cols:
            with op.batch_alter_table("reports") as batch:
                batch.drop_column("pending_delete_at")
    if insp.has_table("jobs"):
        job_cols = {c["name"] for c in insp.get_columns("jobs")}
        if "cancel_ack_at" in job_cols:
            with op.batch_alter_table("jobs") as batch:
                batch.drop_column("cancel_ack_at")
