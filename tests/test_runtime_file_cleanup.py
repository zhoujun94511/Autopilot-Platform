from pathlib import Path
from unittest.mock import Mock
from zipfile import ZipFile

import pytest

from autopilot_platform.ap.engine.executor import datatable_columns
from autopilot_platform.runner.client import PlatformClient
from autopilot_platform.runner.contract import JobOut, JobStatus
from autopilot_platform.runner.execute import execute_job


def test_excel_file_released_if_lazy_row_read_fails(tmp_path, monkeypatch):
    import openpyxl

    workbook = openpyxl.Workbook()
    assert workbook.active is not None
    workbook.active.append(["name"])
    original_path = tmp_path / "input.xlsx"
    workbook.save(original_path)
    workbook.close()

    load_workbook = openpyxl.load_workbook
    row_error = ValueError("row could not be read")
    close_workbook = Mock()

    def fail_rows(*, values_only):
        assert values_only
        raise row_error

    def load_with_failing_rows(*args, **kwargs):
        loaded = load_workbook(*args, **kwargs)
        close_workbook.side_effect = loaded.close
        monkeypatch.setattr(loaded, "close", close_workbook)
        monkeypatch.setattr(loaded.active, "iter_rows", fail_rows)
        return loaded

    monkeypatch.setattr(openpyxl, "load_workbook", load_with_failing_rows)
    assert datatable_columns(f"DATATABLE({original_path},false)") == []

    # Keep the traceback live so close cannot rely on object destruction.
    assert row_error.__traceback__ is not None
    close_workbook.assert_called_once_with()
    renamed = original_path.rename(tmp_path / "renamed.xlsx")
    assert renamed.is_file()


@pytest.mark.parametrize(
    ("resource", "download_method", "error_message"),
    [
        ("artifact_id", "download_artifact", "制品下载失败"),
        ("app_build_id", "download_app_build", "应用构建下载失败"),
    ],
)
def test_runner_cleans_partial_downloads(tmp_path, monkeypatch, resource, download_method, error_message):
    staging_dirs: list[Path] = []

    def download(resource_id, destination):
        assert resource_id == "test-resource"
        staging_dirs.append(Path(destination))
        partial = Path(destination) / "partial"
        partial.write_bytes(b"partial")
        if resource == "artifact_id":
            with ZipFile(partial):
                pytest.fail("invalid archive unexpectedly opened")
        raise OSError("download stopped")

    job = JobOut(id="job", name="cleanup", status=JobStatus.CLAIMED, platform="http", project_dir=str(tmp_path))
    setattr(job, resource, "test-resource")
    with PlatformClient("http://localhost") as client:
        monkeypatch.setattr(client, download_method, download)
        result = execute_job(job, client)

    assert result.status == JobStatus.FAILED
    assert error_message in (result.error or "")
    assert len(staging_dirs) == 1
    assert not staging_dirs[0].exists()
