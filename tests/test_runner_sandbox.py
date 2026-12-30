"""Runner 任务级文件沙箱。"""

from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path
import threading
from types import SimpleNamespace

import pytest

from autopilot_platform.ap.engine import Executor
from autopilot_platform.ap.engine import suite as suite_mod
from autopilot_platform.ap.keywords.context import ExecutionContext
from autopilot_platform.ap.keywords.data import ftp, ssh
from autopilot_platform.ap.keywords.mobile import misc, session
from autopilot_platform.ap.keywords.registry import REGISTRY
from autopilot_platform.ap.keywords.web import image as web_image
from autopilot_platform.ap.model.serializer import save_testcase
from autopilot_platform.ap.model.testcase import ParamValue, Step, TestCase
from autopilot_platform.ap.runtime import paths
from autopilot_platform.ap.runtime.job_log import JOB_LOG_ID
from autopilot_platform.runner.contract import JobOut, JobStatus
from autopilot_platform.runner.execute import execute_job
from autopilot_platform.runner.sandbox import job_sandbox


@pytest.fixture()
def layout(tmp_path, monkeypatch):
    monkeypatch.delenv("MC_RUNNER_PROJECT_ROOT", raising=False)
    monkeypatch.delenv("MC_RUNNER_ALLOWED_ROOTS", raising=False)
    monkeypatch.delenv("MC_DISABLE_LOCAL_PROJECT_DIR", raising=False)
    proj = tmp_path / "proj"
    proj.mkdir()
    (proj / "inside.txt").write_text(str(tmp_path), encoding="utf-8")
    outside = tmp_path / "outside.txt"
    outside.write_text("secret", encoding="utf-8")
    return SimpleNamespace(root=tmp_path, proj=proj, outside=outside)


def _step(kid: str, **params: str) -> Step:
    return Step(kid, params=[ParamValue(k, v) for k, v in params.items()])


def _run_job(layout, steps, monkeypatch):
    monkeypatch.setattr(tempfile, "tempdir", str(layout.root))
    case = TestCase(name="sandbox")
    case.case.steps = steps
    save_testcase(case, str(layout.proj / "case.tc.yaml"))
    return execute_job(JobOut(id="sbx", name="sbx", status=JobStatus.CLAIMED,
                              project_dir=str(layout.proj), platform="http"))


def test_job_reads_project_file(layout, monkeypatch):
    result = _run_job(layout, [_step("read_file", path="inside.txt", out="v")], monkeypatch)
    assert result.status == JobStatus.SUCCEEDED, result.log


def test_job_cannot_rewrite_project_root(layout, monkeypatch):
    result = _run_job(layout, [
        _step("read_file", path="inside.txt", out="__project_path__"),
        _step("read_file", path=str(layout.outside), out="leak"),
    ], monkeypatch)
    assert result.status == JobStatus.FAILED
    assert result.report is not None
    payload = json.loads(Path(result.report.report_path).with_name("result.json").read_text(encoding="utf-8"))
    steps = payload["cases"][0]["steps"]
    assert len(steps) == 1
    assert "沙箱" in steps[0]["error_message"] and "outside.txt" in steps[0]["error_message"]


def test_pinned_variables_resist_mutation(layout):
    with job_sandbox(str(layout.proj)):
        ctx = ExecutionContext()
        root = str(layout.proj)
        ctx.set_var("__project_path__", "/")
        ctx.variables.update({"__project_path__": "/", "__app_build_path__": "/x.apk"})
        ctx.variables.setdefault("__app_build_path__", "/x.apk")
        ctx.variables.pop("__project_path__", None)
        ctx.variables.clear()
        assert ctx.get_var("__project_path__") == root
        assert "__app_build_path__" not in ctx.variables
    assert ExecutionContext().variables == {}


def test_absolute_paths_outside_project_are_rejected(layout):
    with job_sandbox(str(layout.proj)):
        ctx = ExecutionContext()
        with pytest.raises(ValueError):
            paths.assert_contained_path(str(layout.outside), raw_path=str(layout.outside),
                                        project_dir=str(layout.proj))
        with pytest.raises(ValueError, match="沙箱"):
            Executor(ctx)._datatable_rows(f"DATATABLE({layout.outside},false)")
        with pytest.raises(ValueError):
            paths.safe_path_under_project(str(layout.root), "outside.txt")
    assert paths.assert_contained_path(str(layout.outside), raw_path=str(layout.outside))


def test_transfer_paths_are_rebased_into_project(layout):
    with job_sandbox(str(layout.proj)):
        ctx = ExecutionContext()
        expected = os.path.join(str(layout.proj), "inside.txt")
        assert ssh._resolve_transfer_path(ctx, "本地", "inside.txt") == expected
        assert ftp._resolve_ftp_local_path(ctx, "本地", "inside.txt") == expected
        with pytest.raises(ValueError):
            ssh._resolve_transfer_path(ctx, str(layout.root), "outside.txt")
        with pytest.raises(ValueError):
            ssh._open_client(ctx, "h", 22, "u", "p", allow_unknown_host=False,
                             known_hosts=str(layout.outside))


def test_app_build_is_only_allowed_for_install(layout):
    app = layout.root / "app.apk"
    app.write_bytes(b"apk")
    with job_sandbox(str(layout.proj), app_build_path=str(app)):
        assert ExecutionContext().get_var("__app_build_path__") == str(app)
        assert session.resolve_project_file(str(layout.proj), str(app)) == str(app)
        with pytest.raises(ValueError):
            paths.assert_contained_path(str(app), raw_path=str(app))
        with pytest.raises(ValueError):
            session.resolve_project_file(str(layout.proj), str(layout.outside))
        moved = session.resolve_project_file(str(layout.proj), str(layout.root / "gone" / "inside.txt"))
        assert moved == os.path.join(str(layout.proj), "inside.txt")


def test_mobile_and_image_keywords_are_scoped(layout, monkeypatch):
    shots: list[str] = []
    pushes: list[list[str]] = []
    monkeypatch.setattr(session, "_drv", lambda _ctx: SimpleNamespace(get_screenshot_as_file=shots.append))
    monkeypatch.setattr(misc, "_serial", lambda _ctx: "dev")
    monkeypatch.setattr(misc, "run_adb", lambda args, **_k: pushes.append(args) or "")
    with job_sandbox(str(layout.proj)):
        ctx = ExecutionContext()
        ctx.set_var("__device_udid__", "abc")
        REGISTRY["mobile_app_snapshot"].func(ctx, select_if_timestamp="否")
        assert shots == [os.path.join(str(layout.proj), "snapshot_abc.png")]
        with pytest.raises(ValueError):
            REGISTRY["mobile_app_snapshot"].func(ctx, fileName=str(layout.root / "x.png"))
        with pytest.raises(ValueError):
            session._screen_record_path(ctx, str(layout.root / "x.mp4"))
        with pytest.raises(ValueError):
            session._screen_record_path(ctx, "../../../x.mp4")
        REGISTRY["mobile_pull_file_to_mobile"].func(ctx, path="inside.txt", remotPath="/sdcard/a")
        assert pushes[0][1] == os.path.join(str(layout.proj), "inside.txt")
        with pytest.raises(ValueError):
            REGISTRY["compare_ImageXY"].func(ctx, imgPath1=str(layout.outside), imgPath2="a.png")
        with pytest.raises(ValueError):
            web_image.find_template(b"", str(layout.outside))
        with pytest.raises(ValueError):
            REGISTRY["http_get_download"].func(ctx, url="http://127.0.0.1/a.bin", file_path=str(layout.root))


def test_plan_dataconfig_outside_project_is_ignored(layout):
    (layout.root / "cfg.properties").write_text("k=v\n", encoding="utf-8")
    (layout.proj / "config").mkdir()
    (layout.proj / "config" / "ok.properties").write_text("k=v\n", encoding="utf-8")
    outside = str(layout.root / "cfg.properties")
    assert suite_mod._merge_dataconfig_vars(str(layout.proj), outside, {}) == {"k": "v"}
    with job_sandbox(str(layout.proj)):
        assert suite_mod._merge_dataconfig_vars(str(layout.proj), outside, {}) == {}
        assert suite_mod._merge_dataconfig_vars(str(layout.proj), "ok.properties", {}) == {"k": "v"}


def test_concurrent_jobs_are_isolated(layout):
    other = layout.root / "other"
    other.mkdir()
    (other / "o.txt").write_text("o", encoding="utf-8")
    barrier = threading.Barrier(2)
    seen: dict[str, str] = {}

    def worker_view(job_id: str) -> str:
        box: list[str] = []

        def run():
            JOB_LOG_ID.set(job_id)
            box.append(ExecutionContext().get_var("__project_path__"))

        t = threading.Thread(target=run)
        t.start()
        t.join()
        return box[0]

    def job(job_id: str, proj: str) -> None:
        token = JOB_LOG_ID.set(job_id)
        try:
            with job_sandbox(proj):
                barrier.wait(5)
                seen[job_id] = worker_view(job_id)
                ex = Executor(ExecutionContext(), step_timeout_ms=5000)
                seen[job_id + "-kw"] = ex._call_keyword(
                    lambda _ctx: paths.resolve_keyword_file("f.txt", ""), {})
                barrier.wait(5)
        finally:
            JOB_LOG_ID.reset(token)

    threads = [threading.Thread(target=job, args=("a", str(layout.proj))),
               threading.Thread(target=job, args=("b", str(other)))]
    for t in threads:
        t.start()
    for t in threads:
        t.join(10)
    assert seen == {
        "a": str(layout.proj), "a-kw": os.path.join(str(layout.proj), "f.txt"),
        "b": str(other), "b-kw": os.path.join(str(other), "f.txt"),
    }


def test_sandboxed_ssh_open_passes_timeout_through(layout):
    """Runner sandbox wraps ssh._open_client; new kwargs such as timeout must not be rejected."""
    seen: dict = {}

    def factory(ip, port, user, passwd, *, allow_unknown_host=False, known_hosts="", timeout=15.0):
        seen.update(ip=ip, timeout=timeout)
        return object()

    with job_sandbox(str(layout.proj)):
        ctx = ExecutionContext()
        ctx.ssh_factory = factory
        client = ssh._open_client(ctx, "h", 22, "u", "p", allow_unknown_host=False,
                                  known_hosts="", timeout=7.0)
        assert client is not None
    assert seen == {"ip": "h", "timeout": 7.0}
