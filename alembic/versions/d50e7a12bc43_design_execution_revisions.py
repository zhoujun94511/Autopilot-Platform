"""Pin approved design revisions to jobs and guard unversioned legacy evidence."""
import sqlalchemy as sa
from alembic import context, op

revision = "d50e7a12bc43"
down_revision = "c4f6a81b3d20"
branch_labels = None
depends_on = None


def upgrade() -> None:
    if context.is_offline_mode():
        op.add_column("jobs", sa.Column("design_case_revisions", sa.JSON(), nullable=True))
        op.add_column(
            "design_logical_cases",
            sa.Column(
                "requires_versioned_evidence",
                sa.Boolean(),
                server_default=sa.true(),
                nullable=False,
            ),
        )
        op.execute(
            "UPDATE design_logical_cases SET revision_id = id "
            "WHERE revision_id IS NULL OR revision_id = ''"
        )
        return
    insp = sa.inspect(op.get_bind())
    if insp.has_table("jobs"):
        job_cols = {c["name"] for c in insp.get_columns("jobs")}
        if "design_case_revisions" not in job_cols:
            op.add_column("jobs", sa.Column("design_case_revisions", sa.JSON(), nullable=True))
    if insp.has_table("design_logical_cases"):
        case_cols = {c["name"] for c in insp.get_columns("design_logical_cases")}
        if "revision_id" not in case_cols:
            op.add_column(
                "design_logical_cases",
                sa.Column("revision_id", sa.String(64), server_default="", nullable=False),
            )
        # Prior edits cannot be reconstructed for pre-existing cases.
        if "requires_versioned_evidence" not in case_cols:
            op.add_column(
                "design_logical_cases",
                sa.Column(
                    "requires_versioned_evidence",
                    sa.Boolean(),
                    server_default=sa.true(),
                    nullable=False,
                ),
            )
        op.execute(
            "UPDATE design_logical_cases SET revision_id = id "
            "WHERE revision_id IS NULL OR revision_id = ''"
        )


def downgrade() -> None:
    if context.is_offline_mode():
        op.drop_column("jobs", "design_case_revisions")
        op.drop_column("design_logical_cases", "requires_versioned_evidence")
        return
    insp = sa.inspect(op.get_bind())
    if insp.has_table("jobs"):
        job_cols = {c["name"] for c in insp.get_columns("jobs")}
        if "design_case_revisions" in job_cols:
            with op.batch_alter_table("jobs") as batch:
                batch.drop_column("design_case_revisions")
    if insp.has_table("design_logical_cases"):
        case_cols = {c["name"] for c in insp.get_columns("design_logical_cases")}
        if "requires_versioned_evidence" in case_cols:
            with op.batch_alter_table("design_logical_cases") as batch:
                batch.drop_column("requires_versioned_evidence")
