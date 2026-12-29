"""Bind scheduled work to an account and persist outstanding storage deletions."""

import sqlalchemy as sa
from alembic import context, op

revision = "c4f6a81b3d20"
down_revision = "b3e5f709a1c2"
branch_labels = None
depends_on = None


def upgrade() -> None:
    if context.is_offline_mode():
        op.add_column("schedules", sa.Column("creator_user_id", sa.String(64), nullable=True))
        op.execute(
            """UPDATE schedules SET creator_user_id = (
    SELECT u.id FROM users u WHERE u.username = schedules.created_by
      AND u.created_at <= schedules.created_at
) WHERE creator_user_id IS NULL"""
        )
        op.execute(
            "UPDATE schedules SET enabled = false, next_run_at = NULL WHERE creator_user_id IS NULL"
        )
        op.create_table(
            "storage_deletions",
            sa.Column("kind", sa.String(16), primary_key=True),
            sa.Column("resource_id", sa.String(64), primary_key=True),
            sa.Column("stored_path", sa.Text(), nullable=False),
        )
        return
    insp = sa.inspect(op.get_bind())
    if insp.has_table("schedules"):
        sched_cols = {c["name"] for c in insp.get_columns("schedules")}
        if "creator_user_id" not in sched_cols:
            op.add_column("schedules", sa.Column("creator_user_id", sa.String(64), nullable=True))
        if insp.has_table("users"):
            op.execute(
                """UPDATE schedules SET creator_user_id = (
    SELECT u.id FROM users u WHERE u.username = schedules.created_by
      AND u.created_at <= schedules.created_at
) WHERE creator_user_id IS NULL"""
            )
            op.execute(
                "UPDATE schedules SET enabled = false, next_run_at = NULL WHERE creator_user_id IS NULL"
            )
    if not insp.has_table("storage_deletions"):
        op.create_table(
            "storage_deletions",
            sa.Column("kind", sa.String(16), primary_key=True),
            sa.Column("resource_id", sa.String(64), primary_key=True),
            sa.Column("stored_path", sa.Text(), nullable=False),
        )


def downgrade() -> None:
    if context.is_offline_mode():
        op.drop_table("storage_deletions")
        op.drop_column("schedules", "creator_user_id")
        return
    insp = sa.inspect(op.get_bind())
    if insp.has_table("storage_deletions"):
        op.drop_table("storage_deletions")
    if insp.has_table("schedules"):
        sched_cols = {c["name"] for c in insp.get_columns("schedules")}
        if "creator_user_id" in sched_cols:
            with op.batch_alter_table("schedules") as batch:
                batch.drop_column("creator_user_id")
