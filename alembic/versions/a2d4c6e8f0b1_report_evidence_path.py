"""Store the published evidence location with the report row.

Revision ID: a2d4c6e8f0b1
Revises: f0b8c7d6e5a4
"""

import sqlalchemy as sa
from alembic import context, op

revision = "a2d4c6e8f0b1"
down_revision = "f0b8c7d6e5a4"
branch_labels = None
depends_on = None


def upgrade() -> None:
    if context.is_offline_mode():
        op.add_column("reports", sa.Column("evidence_path", sa.Text(), nullable=True))
        return
    insp = sa.inspect(op.get_bind())
    if insp.has_table("reports"):
        cols = {c["name"] for c in insp.get_columns("reports")}
        if "evidence_path" not in cols:
            op.add_column("reports", sa.Column("evidence_path", sa.Text(), nullable=True))


def downgrade() -> None:
    if context.is_offline_mode():
        op.drop_column("reports", "evidence_path")
        return
    insp = sa.inspect(op.get_bind())
    if insp.has_table("reports"):
        cols = {c["name"] for c in insp.get_columns("reports")}
        if "evidence_path" in cols:
            with op.batch_alter_table("reports") as batch:
                batch.drop_column("evidence_path")
