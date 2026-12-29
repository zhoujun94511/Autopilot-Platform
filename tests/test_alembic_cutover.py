"""AUD-2026-07：init_db Alembic 切流。"""

from __future__ import annotations

import pytest

pytest.importorskip("alembic")
pytest.importorskip("sqlalchemy")

from sqlalchemy import create_engine, inspect, text

from autopilot_platform.platform.core.alembic_align import (
    apply_schema_cutover,
    command_downgrade,
    command_upgrade,
)
from autopilot_platform.platform.core.db import init_db, reset_engine, session_factory


@pytest.fixture()
def scratch_url(tmp_path, monkeypatch):
    db_path = tmp_path / "cutover.db"
    url = f"sqlite:///{db_path.as_posix()}"
    monkeypatch.setenv("MC_DATABASE_URL", url)
    monkeypatch.setenv("MC_SCHEDULE_ENABLED", "0")
    reset_engine()
    yield url
    reset_engine()


def test_init_db_empty_creates_alembic_version(scratch_url):
    init_db(scratch_url)
    eng = create_engine(scratch_url)
    try:
        names = set(inspect(eng).get_table_names())
    finally:
        eng.dispose()
    assert "alembic_version" in names
    assert "users" in names
    assert "jobs" in names
    assert "design_documents" in names
    factory = session_factory()
    assert factory is not None


def test_legacy_db_stamps_without_rerunning_baseline(scratch_url):
    """已有业务表、无 alembic_version → stamp，不因 baseline 冲突失败。"""
    from autopilot_platform.platform.core.db import Base, get_engine, migrate_schema
    import autopilot_platform.platform.core.models  # noqa: F401  # pyright: ignore[reportUnusedImport]
    import autopilot_platform.platform.design.design_models  # noqa: F401  # pyright: ignore[reportUnusedImport]

    engine = get_engine(scratch_url)
    Base.metadata.create_all(bind=engine)
    migrate_schema(engine)
    assert "alembic_version" not in set(inspect(engine).get_table_names())

    mode = apply_schema_cutover(engine, scratch_url)
    assert mode.startswith("create_all_migrate")
    names = set(inspect(engine).get_table_names())
    assert "alembic_version" in names
    with engine.connect() as conn:
        ver = conn.execute(text("SELECT version_num FROM alembic_version")).scalar()
    assert ver == "a7c3d5e9f1b2"


@pytest.mark.parametrize("compatibility_column_exists", [False, True])
def test_versioned_db_upgrades_from_historical_revision(scratch_url, compatibility_column_exists):
    command_upgrade(scratch_url, "e9a7b6c5d4f3")
    engine = create_engine(scratch_url)
    try:
        if compatibility_column_exists:
            with engine.begin() as conn:
                conn.execute(text("ALTER TABLE jobs ADD COLUMN claimed_at DATETIME"))
        assert apply_schema_cutover(engine, scratch_url) == "alembic_upgrade"
        assert [col["name"] for col in inspect(engine).get_columns("jobs")].count("claimed_at") == 1
        with engine.connect() as conn:
            assert conn.execute(text("SELECT version_num FROM alembic_version")).scalar_one() == "a7c3d5e9f1b2"
    finally:
        engine.dispose()


def test_versioned_db_propagates_upgrade_failure(scratch_url, monkeypatch):
    command_upgrade(scratch_url, "e9a7b6c5d4f3")

    def fail_upgrade(_database_url, _revision):
        raise RuntimeError("migration failed")

    monkeypatch.setattr("autopilot_platform.platform.core.alembic_align.command_upgrade", fail_upgrade)
    engine = create_engine(scratch_url)
    try:
        with pytest.raises(RuntimeError, match="migration failed"):
            apply_schema_cutover(engine, scratch_url)
        assert "claimed_at" not in {col["name"] for col in inspect(engine).get_columns("jobs")}
    finally:
        engine.dispose()


def test_postgres_startup_holds_lock_while_applying_schema(monkeypatch):
    from contextlib import contextmanager
    from unittest.mock import MagicMock

    from sqlalchemy import Engine

    from autopilot_platform.platform.core import alembic_align as align

    events = []
    engine = MagicMock(spec=Engine)
    engine.dialect = MagicMock(name="postgresql_dialect")
    engine.dialect.name = "postgresql"
    url = "postgresql://local/test"
    engine.url = url

    @contextmanager
    def lock_transaction():
        events.append("begin")
        try:
            connection = MagicMock()
            connection.execute.side_effect = lambda query, *_params: events.append(str(query))
            yield connection
        finally:
            events.append("end")

    lock_engine = MagicMock(spec=Engine)
    lock_engine.begin.side_effect = lock_transaction
    lock_engine.dispose.side_effect = lambda: events.append("dispose")
    def make_lock_engine(database_url, *, poolclass):
        assert database_url == url
        assert poolclass is align.NullPool
        return lock_engine

    monkeypatch.setattr(align, "create_engine", make_lock_engine)

    def fail_under_lock(_engine, _database_url):
        events.append("cutover")
        raise RuntimeError("upgrade failed")

    monkeypatch.setattr(align, "_apply_schema_cutover", fail_under_lock)
    with pytest.raises(RuntimeError, match="upgrade failed"):
        apply_schema_cutover(engine, url)
    assert events == [
        "begin", "SET LOCAL lock_timeout = '120s'", "SELECT pg_advisory_xact_lock(:key)",
        "cutover", "end", "dispose",
    ]


def test_schedule_ids_backfilled_only_for_accounts_existing_at_creation(scratch_url):
    from datetime import datetime

    from sqlalchemy.orm import Session
    from autopilot_platform.platform.core.models import ScheduleRow, UserRow

    command_upgrade(scratch_url, "head")
    engine = create_engine(scratch_url)
    try:
        earlier, later = datetime(2024, 1, 1), datetime(2025, 1, 1)
        with Session(engine) as db:
            db.add_all([UserRow(id="original", username="original", created_at=earlier),
                        UserRow(id="reused", username="reused", created_at=later)])
            for name in ("original", "reused", "missing"):
                db.add(ScheduleRow(id=name, created_by=name, created_at=earlier, next_run_at=later))
            db.commit()
        command_downgrade(scratch_url, "b3e5f709a1c2")
        command_upgrade(scratch_url, "head")
        with engine.connect() as conn:
            rows = conn.execute(text(
                "SELECT id, creator_user_id, enabled, next_run_at FROM schedules ORDER BY id"
            )).all()
        assert [(r.id, r.creator_user_id, bool(r.enabled), r.next_run_at is not None) for r in rows] == [
            ("missing", None, False, False), ("original", "original", True, True), ("reused", None, False, False)
        ]
    finally:
        engine.dispose()


def test_scratch_upgrade_downgrade_upgrade_drill(tmp_path, monkeypatch):
    """回滚演练：upgrade → downgrade base → upgrade。"""
    db_path = tmp_path / "drill.db"
    url = f"sqlite:///{db_path.as_posix()}"
    monkeypatch.setenv("MC_DATABASE_URL", url)
    command_upgrade(url, "head")
    assert db_path.is_file()
    command_downgrade(url, "base")
    eng = create_engine(url)
    try:
        names = set(inspect(eng).get_table_names())
    finally:
        eng.dispose()
    # downgrade base 后业务表应清空；version 表可能仍在
    assert "users" not in names
    command_upgrade(url, "head")
    eng = create_engine(url)
    try:
        names = set(inspect(eng).get_table_names())
    finally:
        eng.dispose()
    assert "users" in names
    assert "alembic_version" in names


@pytest.mark.parametrize("unversioned", [False, True])
def test_adopts_legacy_case_without_revision(scratch_url, unversioned):
    from sqlalchemy.orm import Session
    from autopilot_platform.platform.auth import AuthContext
    from autopilot_platform.platform.design.design_schemas import LogicalCaseCreate
    from autopilot_platform.platform.services.design.automation_sync import apply_result_json_to_logical_cases
    from autopilot_platform.platform.services.design.cases.crud import create_logical_case, get_logical_case

    command_upgrade(scratch_url, "head")
    engine = create_engine(scratch_url)
    try:
        admin = AuthContext(kind="user", user_id="fixture", username="fixture", role="admin")
        with Session(engine) as db:
            original = create_logical_case(db, LogicalCaseCreate(project_id="p", title="Legacy",
                logical_steps=["Open"], review_status="APPROVED", automation_status="PENDING_VERIFY"), admin)
        command_downgrade(scratch_url, "c4f6a81b3d20")
        with engine.begin() as conn:
            conn.execute(text("UPDATE design_logical_cases SET revision_id = ''"))
            if unversioned:
                conn.execute(text("DROP TABLE alembic_version"))

        apply_schema_cutover(engine, scratch_url)
        with Session(engine) as db:
            adopted = get_logical_case(db, original.logical_case_id)
            assert adopted.revision_id and adopted.review_status == "APPROVED"
            report = {"cases": [{"logical_case_id": original.logical_case_id, "status": "passed"}]}
            assert apply_result_json_to_logical_cases(db, report, project_id="p")["updated"] == 0
            report["cases"][0]["revision_id"] = adopted.revision_id
            assert apply_result_json_to_logical_cases(db, report, project_id="p")["updated"] == 1
    finally:
        engine.dispose()
