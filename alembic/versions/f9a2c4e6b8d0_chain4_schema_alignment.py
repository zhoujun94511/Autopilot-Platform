"""Align requires_versioned_evidence default, remote session created_at, and user SSO indexes.

Revision ID: f9a2c4e6b8d0
Revises: e61f8b23cd54
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import context, op

revision = "f9a2c4e6b8d0"
down_revision = "e61f8b23cd54"
branch_labels = None
depends_on = None


def upgrade() -> None:
    if context.is_offline_mode():
        dialect = context.get_context().dialect.name
        op.execute(
            "UPDATE device_remote_sessions SET created_at = CURRENT_TIMESTAMP "
            "WHERE created_at IS NULL"
        )
        op.execute("DROP INDEX IF EXISTS ix_users_oidc_sub")
        op.execute("DROP INDEX IF EXISTS ix_users_saml_nameid")
        if dialect != "sqlite":
            op.alter_column(
                "design_logical_cases",
                "requires_versioned_evidence",
                existing_type=sa.Boolean(),
                existing_nullable=False,
                server_default=sa.false(),
            )
            op.alter_column(
                "device_remote_sessions",
                "created_at",
                existing_type=sa.DateTime(timezone=True),
                nullable=False,
            )
        return

    bind = op.get_bind()
    insp = sa.inspect(bind)

    if insp.has_table("design_logical_cases"):
        case_cols = {c["name"] for c in insp.get_columns("design_logical_cases")}
        if "requires_versioned_evidence" in case_cols:
            with op.batch_alter_table("design_logical_cases") as batch:
                batch.alter_column(
                    "requires_versioned_evidence",
                    existing_type=sa.Boolean(),
                    existing_nullable=False,
                    server_default=sa.false(),
                )

    if insp.has_table("device_remote_sessions"):
        drs_cols = {c["name"] for c in insp.get_columns("device_remote_sessions")}
        if "created_at" in drs_cols:
            op.execute(
                "UPDATE device_remote_sessions SET created_at = CURRENT_TIMESTAMP "
                "WHERE created_at IS NULL"
            )
            with op.batch_alter_table("device_remote_sessions") as batch:
                batch.alter_column(
                    "created_at",
                    existing_type=sa.DateTime(timezone=True),
                    nullable=False,
                )

    if insp.has_table("users"):
        user_indexes = {ix["name"] for ix in insp.get_indexes("users")}
        if "ix_users_oidc_sub" in user_indexes:
            op.drop_index("ix_users_oidc_sub", table_name="users")
        if "ix_users_saml_nameid" in user_indexes:
            op.drop_index("ix_users_saml_nameid", table_name="users")


def downgrade() -> None:
    if context.is_offline_mode():
        dialect = context.get_context().dialect.name
        op.create_index("ix_users_oidc_sub", "users", ["oidc_sub"], unique=False)
        op.create_index("ix_users_saml_nameid", "users", ["saml_nameid"], unique=False)
        if dialect != "sqlite":
            op.alter_column(
                "device_remote_sessions",
                "created_at",
                existing_type=sa.DateTime(timezone=True),
                nullable=True,
            )
            op.alter_column(
                "design_logical_cases",
                "requires_versioned_evidence",
                existing_type=sa.Boolean(),
                existing_nullable=False,
                server_default=sa.true(),
            )
        return

    bind = op.get_bind()
    insp = sa.inspect(bind)

    if insp.has_table("users"):
        user_indexes = {ix["name"] for ix in insp.get_indexes("users")}
        if "ix_users_oidc_sub" not in user_indexes:
            op.create_index("ix_users_oidc_sub", "users", ["oidc_sub"], unique=False)
        if "ix_users_saml_nameid" not in user_indexes:
            op.create_index("ix_users_saml_nameid", "users", ["saml_nameid"], unique=False)

    if insp.has_table("device_remote_sessions"):
        drs_cols = {c["name"] for c in insp.get_columns("device_remote_sessions")}
        if "created_at" in drs_cols:
            with op.batch_alter_table("device_remote_sessions") as batch:
                batch.alter_column(
                    "created_at",
                    existing_type=sa.DateTime(timezone=True),
                    nullable=True,
                )

    if insp.has_table("design_logical_cases"):
        case_cols = {c["name"] for c in insp.get_columns("design_logical_cases")}
        if "requires_versioned_evidence" in case_cols:
            with op.batch_alter_table("design_logical_cases") as batch:
                batch.alter_column(
                    "requires_versioned_evidence",
                    existing_type=sa.Boolean(),
                    existing_nullable=False,
                    server_default=sa.true(),
                )
