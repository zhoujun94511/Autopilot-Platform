"""Add midterm enterprise tables: api_tokens, webhooks, case_runs, ai_usage_daily, device health_json.

Revision ID: a7c3d5e9f1b2
Revises: f9a2c4e6b8d0
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import context, op

revision = "a7c3d5e9f1b2"
down_revision = "f9a2c4e6b8d0"
branch_labels = None
depends_on = None


def upgrade() -> None:
    if context.is_offline_mode():
        _create_all(insp=None)
        return
    bind = op.get_bind()
    insp = sa.inspect(bind)
    _create_all(insp=insp)


def _create_all(*, insp: sa.Inspector | None) -> None:
    def _has_table(name: str) -> bool:
        return insp is not None and insp.has_table(name)

    if insp is None or (insp.has_table("devices") and "health_json" not in {c["name"] for c in insp.get_columns("devices")}):
        op.add_column(
            "devices",
            sa.Column("health_json", sa.Text(), nullable=False, server_default="{}"),
        )

    if insp is None or (insp.has_table("schedules") and "ix_schedules_last_job_id" not in {ix["name"] for ix in insp.get_indexes("schedules")}):
        op.create_index("ix_schedules_last_job_id", "schedules", ["last_job_id"], unique=False)

    if not _has_table("api_tokens"):
        op.create_table(
            "api_tokens",
            sa.Column("id", sa.String(64), primary_key=True),
            sa.Column("name", sa.String(128), nullable=False, server_default=""),
            sa.Column("token_prefix", sa.String(24), nullable=False),
            sa.Column("token_hash", sa.String(128), nullable=False, unique=True),
            sa.Column("user_id", sa.String(64), sa.ForeignKey("users.id"), nullable=False),
            sa.Column("org_id", sa.String(128), nullable=False, server_default=""),
            sa.Column("project_id", sa.String(128), nullable=False, server_default=""),
            sa.Column("scopes_json", sa.Text(), nullable=False, server_default="[]"),
            sa.Column("expires_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("last_used_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        )
        op.create_index("ix_api_tokens_token_prefix", "api_tokens", ["token_prefix"])
        op.create_index("ix_api_tokens_token_hash", "api_tokens", ["token_hash"], unique=True)
        op.create_index("ix_api_tokens_user_id", "api_tokens", ["user_id"])
        op.create_index("ix_api_tokens_org_id", "api_tokens", ["org_id"])
        op.create_index("ix_api_tokens_project_id", "api_tokens", ["project_id"])
        op.create_index("ix_api_tokens_expires_at", "api_tokens", ["expires_at"])
        op.create_index("ix_api_tokens_revoked_at", "api_tokens", ["revoked_at"])

    if not _has_table("webhook_subscriptions"):
        op.create_table(
            "webhook_subscriptions",
            sa.Column("id", sa.String(64), primary_key=True),
            sa.Column("name", sa.String(128), nullable=False, server_default=""),
            sa.Column("org_id", sa.String(128), nullable=False, server_default=""),
            sa.Column("project_id", sa.String(128), nullable=False, server_default=""),
            sa.Column("url", sa.String(1024), nullable=False, server_default=""),
            sa.Column("secret_enc", sa.Text(), nullable=False, server_default=""),
            sa.Column("events_json", sa.Text(), nullable=False, server_default="[]"),
            sa.Column("enabled", sa.Boolean(), nullable=False, server_default=sa.true()),
            sa.Column("created_by", sa.String(128), nullable=False, server_default=""),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        )
        op.create_index("ix_webhook_subscriptions_org_id", "webhook_subscriptions", ["org_id"])
        op.create_index("ix_webhook_subscriptions_project_id", "webhook_subscriptions", ["project_id"])

    if not _has_table("webhook_deliveries"):
        op.create_table(
            "webhook_deliveries",
            sa.Column("id", sa.String(64), primary_key=True),
            sa.Column("subscription_id", sa.String(64), nullable=False, server_default=""),
            sa.Column("job_id", sa.String(64), nullable=False, server_default=""),
            sa.Column("event", sa.String(64), nullable=False, server_default=""),
            sa.Column("url", sa.String(1024), nullable=False, server_default=""),
            sa.Column("secret_enc", sa.Text(), nullable=False, server_default=""),
            sa.Column("payload_json", sa.Text(), nullable=False, server_default="{}"),
            sa.Column("status", sa.String(32), nullable=False, server_default="pending"),
            sa.Column("attempt_count", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("max_attempts", sa.Integer(), nullable=False, server_default="5"),
            sa.Column("next_retry_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("last_status_code", sa.Integer(), nullable=True),
            sa.Column("last_error", sa.Text(), nullable=False, server_default=""),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("delivered_at", sa.DateTime(timezone=True), nullable=True),
        )
        op.create_index("ix_webhook_deliveries_subscription_id", "webhook_deliveries", ["subscription_id"])
        op.create_index("ix_webhook_deliveries_job_id", "webhook_deliveries", ["job_id"])
        op.create_index("ix_webhook_deliveries_event", "webhook_deliveries", ["event"])
        op.create_index("ix_webhook_deliveries_status", "webhook_deliveries", ["status"])
        op.create_index("ix_webhook_deliveries_next_retry_at", "webhook_deliveries", ["next_retry_at"])
        op.create_index("ix_webhook_deliveries_created_at", "webhook_deliveries", ["created_at"])

    if not _has_table("case_runs"):
        op.create_table(
            "case_runs",
            sa.Column("id", sa.String(64), primary_key=True),
            sa.Column("job_id", sa.String(64), sa.ForeignKey("jobs.id"), nullable=False),
            sa.Column("project_id", sa.String(128), nullable=False, server_default=""),
            sa.Column("case_name", sa.String(256), nullable=False, server_default=""),
            sa.Column("case_id", sa.String(128), nullable=False, server_default=""),
            sa.Column("status", sa.String(32), nullable=False, server_default="PASS"),
            sa.Column("flaky", sa.Boolean(), nullable=False, server_default=sa.false()),
            sa.Column("retry_count", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("duration_ms", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("fail_class", sa.String(64), nullable=False, server_default=""),
            sa.Column("error_message", sa.Text(), nullable=False, server_default=""),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        )
        op.create_index("ix_case_runs_job_id", "case_runs", ["job_id"])
        op.create_index("ix_case_runs_project_id", "case_runs", ["project_id"])
        op.create_index("ix_case_runs_case_name", "case_runs", ["case_name"])
        op.create_index("ix_case_runs_case_id", "case_runs", ["case_id"])
        op.create_index("ix_case_runs_status", "case_runs", ["status"])
        op.create_index("ix_case_runs_created_at", "case_runs", ["created_at"])

    if not _has_table("ai_usage_daily"):
        op.create_table(
            "ai_usage_daily",
            sa.Column("bucket_key", sa.String(256), primary_key=True),
            sa.Column("day", sa.String(16), nullable=False),
            sa.Column("scope_type", sa.String(32), nullable=False, server_default="global"),
            sa.Column("scope_id", sa.String(128), nullable=False, server_default=""),
            sa.Column("prompt_tokens", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("completion_tokens", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("total_tokens", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("cached_tokens", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("cost_usd_micros", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("calls", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        )
        op.create_index("ix_ai_usage_daily_day", "ai_usage_daily", ["day"])
        op.create_index("ix_ai_usage_daily_scope_type", "ai_usage_daily", ["scope_type"])
        op.create_index("ix_ai_usage_daily_scope_id", "ai_usage_daily", ["scope_id"])


def downgrade() -> None:
    if context.is_offline_mode():
        for tbl in ("ai_usage_daily", "case_runs", "webhook_deliveries", "webhook_subscriptions", "api_tokens"):
            op.drop_table(tbl)
        op.drop_index("ix_schedules_last_job_id", table_name="schedules")
        op.drop_column("devices", "health_json")
        return

    bind = op.get_bind()
    insp = sa.inspect(bind)
    for tbl in ("ai_usage_daily", "case_runs", "webhook_deliveries", "webhook_subscriptions", "api_tokens"):
        if insp.has_table(tbl):
            op.drop_table(tbl)
    if insp.has_table("schedules") and "ix_schedules_last_job_id" in {ix["name"] for ix in insp.get_indexes("schedules")}:
        op.drop_index("ix_schedules_last_job_id", table_name="schedules")
    if insp.has_table("devices") and "health_json" in {c["name"] for c in insp.get_columns("devices")}:
        with op.batch_alter_table("devices") as batch:
            batch.drop_column("health_json")
