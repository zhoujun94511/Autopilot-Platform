"""Verify legacy data moves keep the prior destination intact on failure."""

import errno
import os
from pathlib import Path

import pytest

from autopilot_platform.platform.core import settings
from tools import init_platform


@pytest.mark.parametrize("replace_error", [None, errno.EACCES, errno.EXDEV])
def test_migrate_newer_database_preserves_previous_copy(tmp_path, monkeypatch, replace_error):
    legacy = tmp_path / "legacy"
    target = tmp_path / "data"
    legacy.mkdir()
    target.mkdir()
    source = legacy / "autopilot_platform.db"
    destination = target / source.name
    source.write_bytes(b"incoming db")
    destination.write_bytes(b"existing db")
    os.utime(destination, (1_700_000_000, 1_700_000_000))
    os.utime(source, (1_700_001_000, 1_700_001_000))
    monkeypatch.setattr(settings, "legacy_data_dir", lambda: legacy)
    monkeypatch.setenv("MC_DATA_DIR", str(target))

    replace = os.replace

    def replace_with_failure(old, new):
        if old == source and new == destination and replace_error:
            raise OSError(replace_error, "cannot rename database directly")
        replace(old, new)

    monkeypatch.setattr(init_platform.os, "replace", replace_with_failure)
    code = init_platform.cmd_migrate_data(yes=True)
    assert (target / "autopilot_platform.db.pre_migrate.bak").read_bytes() == b"existing db"
    if replace_error == errno.EACCES:
        assert code == 1
        assert source.read_bytes() == b"incoming db"
        assert destination.read_bytes() == b"existing db"
    else:
        assert code == 0
        assert not source.exists()
        assert destination.read_bytes() == b"incoming db"
    assert not list(target.glob(".migration-*"))


def test_migrate_preserves_database_and_journal(tmp_path, monkeypatch):
    legacy = tmp_path / "legacy"
    legacy.mkdir()
    target = tmp_path / "data"
    source = legacy / "autopilot_platform.db"
    journal = legacy / "autopilot_platform.db-wal"
    source.write_bytes(b"main database")
    journal.write_bytes(b"uncheckpointed transaction")
    monkeypatch.setattr(settings, "legacy_data_dir", lambda: legacy)
    monkeypatch.setattr(settings, "default_data_dir", lambda: target)
    monkeypatch.delenv("MC_DATA_DIR", raising=False)

    assert init_platform.cmd_migrate_data(yes=True) == 1
    assert source.read_bytes() == b"main database"
    assert journal.read_bytes() == b"uncheckpointed transaction"
    assert not target.exists()


def test_cross_volume_copy_can_retry_after_interruption(tmp_path, monkeypatch):
    legacy = tmp_path / "legacy"
    target = tmp_path / "data"
    source = legacy / "reports"
    source.mkdir(parents=True)
    (source / "first").write_bytes(b"complete")
    (source / "second").write_bytes(b"also complete")
    monkeypatch.setattr(settings, "legacy_data_dir", lambda: legacy)
    monkeypatch.setenv("MC_DATA_DIR", str(target))
    rename = Path.rename
    copytree = init_platform.shutil.copytree
    interrupted = True

    def cross_volume_rename(path, destination):
        if path == source:
            raise OSError(errno.EXDEV, "other volume")
        return rename(path, destination)

    def copy_with_interruption(path, destination, *args, **kwargs):
        if interrupted and path == source:
            destination.mkdir()
            (destination / "first").write_bytes(b"incomplete")
            raise OSError(errno.EIO, "copy interrupted")
        return copytree(path, destination, *args, **kwargs)

    monkeypatch.setattr(Path, "rename", cross_volume_rename)
    monkeypatch.setattr(init_platform.shutil, "copytree", copy_with_interruption)
    assert init_platform.cmd_migrate_data(yes=True) == 1
    assert (source / "first").read_bytes() == b"complete"
    assert not (target / "reports").exists()
    assert not list(target.glob(".migration-*"))

    interrupted = False
    assert init_platform.cmd_migrate_data(yes=True) == 0
    assert (target / "reports" / "first").read_bytes() == b"complete"
    assert (target / "reports" / "second").read_bytes() == b"also complete"
    assert not source.exists()
