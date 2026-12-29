"""Runner 任务间设备洁净室复位（device_hygiene）单元测试。"""

from __future__ import annotations

import subprocess
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from autopilot_platform.runner.device_hygiene import run_post_job_cleanroom


def test_cleanroom_disabled_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("MC_RUNNER_DEVICE_CLEANROOM", raising=False)
    with patch("autopilot_platform.runner.device_hygiene.subprocess.run") as mock_run:
        res = run_post_job_cleanroom("android", ["emulator-5554"], package_name="com.example.app")
    assert res["enabled"] is False
    assert res["skipped_reason"] == "disabled"
    assert res["devices"] == []
    mock_run.assert_not_called()


def test_cleanroom_android_runs_pm_clear_rotation_and_home(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MC_RUNNER_DEVICE_CLEANROOM", "1")
    monkeypatch.delenv("MC_RUNNER_CLEANROOM_CLEAR_DATA", raising=False)
    monkeypatch.delenv("MC_RUNNER_CLEANROOM_UNINSTALL_APP", raising=False)
    monkeypatch.setenv("MC_RUNNER_CLEANROOM_TIMEOUT_S", "10")

    calls: list[tuple[list[str], dict]] = []

    def _fake_run(cmd, **kwargs):
        calls.append((list(cmd), dict(kwargs)))
        return SimpleNamespace(returncode=0, stdout="Success\n", stderr="")

    logs: list[str] = []
    with (
        patch("autopilot_platform.runner.device_hygiene.shutil.which", return_value="adb"),
        patch("autopilot_platform.runner.device_hygiene.subprocess.run", side_effect=_fake_run),
    ):
        res = run_post_job_cleanroom(
            "android",
            ["emulator-5554"],
            package_name="com.example.app",
            log_fn=logs.append,
        )

    assert res["enabled"] is True
    assert res["ok"] is True
    assert len(calls) == 3
    assert calls[0][0] == ["adb", "-s", "emulator-5554", "shell", "pm", "clear", "com.example.app"]
    assert calls[1][0] == [
        "adb",
        "-s",
        "emulator-5554",
        "shell",
        "settings",
        "put",
        "system",
        "accelerometer_rotation",
        "1",
    ]
    assert calls[2][0] == ["adb", "-s", "emulator-5554", "shell", "input", "keyevent", "KEYCODE_HOME"]
    for _cmd, kw in calls:
        assert kw["shell"] is False
        assert kw["timeout"] == 10.0
    assert any("cleanroom done" in line for line in logs)


def test_cleanroom_android_optional_uninstall(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MC_RUNNER_DEVICE_CLEANROOM", "1")
    monkeypatch.setenv("MC_RUNNER_CLEANROOM_CLEAR_DATA", "0")
    monkeypatch.setenv("MC_RUNNER_CLEANROOM_UNINSTALL_APP", "1")

    cmds: list[list[str]] = []

    def _fake_run(cmd, **_kwargs):
        cmds.append(list(cmd))
        return SimpleNamespace(returncode=0, stdout="Success", stderr="")

    with (
        patch("autopilot_platform.runner.device_hygiene.shutil.which", return_value="adb"),
        patch("autopilot_platform.runner.device_hygiene.subprocess.run", side_effect=_fake_run),
    ):
        res = run_post_job_cleanroom("android", ["dev1"], package_name="com.example.demo")

    assert res["ok"] is True
    assert cmds[0] == ["adb", "-s", "dev1", "uninstall", "com.example.demo"]
    assert len(cmds) == 3


def test_cleanroom_invalid_package_name_skipped_safely(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MC_RUNNER_DEVICE_CLEANROOM", "1")
    cmds: list[list[str]] = []
    logs: list[str] = []

    def _fake_run(cmd, **_kwargs):
        cmds.append(list(cmd))
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    with (
        patch("autopilot_platform.runner.device_hygiene.shutil.which", return_value="adb"),
        patch("autopilot_platform.runner.device_hygiene.subprocess.run", side_effect=_fake_run),
    ):
        res = run_post_job_cleanroom(
            "android",
            ["emulator-5554"],
            package_name="com.bad; rm -rf /",
            log_fn=logs.append,
        )

    assert res["enabled"] is True
    # Only rotation + home run; pm clear is skipped
    assert len(cmds) == 2
    assert all("pm" not in c for c in cmds)
    assert any("invalid package_name" in line for line in logs)
    actions = res["devices"][0]["actions"]
    assert actions[0]["action"] == "validate_package"
    assert actions[0]["skipped"] is True


def test_cleanroom_subprocess_errors_swallowed_cleanly(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MC_RUNNER_DEVICE_CLEANROOM", "1")
    effects = [
        subprocess.TimeoutExpired(cmd=["adb"], timeout=15),
        FileNotFoundError("adb not found"),
        SimpleNamespace(returncode=1, stdout="", stderr="device offline"),
    ]
    it = iter(effects)

    def _fake_run(_cmd, **_kwargs):
        nxt = next(it)
        if isinstance(nxt, BaseException):
            raise nxt
        return nxt

    with (
        patch("autopilot_platform.runner.device_hygiene.shutil.which", return_value="adb"),
        patch("autopilot_platform.runner.device_hygiene.subprocess.run", side_effect=_fake_run),
    ):
        res = run_post_job_cleanroom(
            "android",
            ["emulator-5554"],
            package_name="com.example.app",
        )

    assert res["enabled"] is True
    assert res["ok"] is False
    actions = res["devices"][0]["actions"]
    assert len(actions) == 3
    assert all(a["ok"] is False for a in actions)


def test_cleanroom_ios_noop_hook(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MC_RUNNER_DEVICE_CLEANROOM", "1")
    with patch("autopilot_platform.runner.device_hygiene.subprocess.run") as mock_run:
        res = run_post_job_cleanroom("ios", ["00008110-001234567890001E"])
    assert res["enabled"] is True
    assert res["ok"] is True
    assert res["devices"][0]["actions"][0]["action"] == "ios_home_noop"
    mock_run.assert_not_called()
