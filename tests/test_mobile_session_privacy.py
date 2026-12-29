"""Session inputs reach the selected driver, not normal logs or job reports."""

import json
import logging
from unittest.mock import Mock

import pytest
from appium import webdriver
from selenium.common.exceptions import WebDriverException

from autopilot_platform.ap.engine import Executor
from autopilot_platform.ap.engine.suite import SuiteResult
from autopilot_platform.ap.keywords.context import ExecutionContext
from autopilot_platform.ap.keywords.mobile import driver, session
from autopilot_platform.ap.model.testcase import ParamValue, Step, TestCase
from autopilot_platform.ap.report.result_json import cases_from_suite


def test_appium_inputs_are_forwarded_without_logging(monkeypatch, caplog):
    remote = Mock()
    monkeypatch.setattr(webdriver, "Remote", remote)
    ctx = ExecutionContext()
    endpoint = "https://demo:fixture-password@appium.example.test/wd/hub"
    ctx.set_var("__appium_server__", endpoint)
    ctx.set_var("__appium_caps__", {"cloud:options": {"accessKey": "fixture-secret"}})
    with caplog.at_level(logging.INFO, logger=driver.logger.name):
        session.appium_start(ctx)
        session.app_start(ctx, "Android", "test.app.private", "private-activity", "fixture-serial")
    remote.assert_called_once()
    assert remote.call_args.args == (endpoint,)
    caps = remote.call_args.kwargs["options"].to_capabilities()
    assert caps["appium:udid"] == "fixture-serial"
    assert caps["cloud:options"] == {"accessKey": "fixture-secret"}
    assert caps["appium:appPackage"] == "test.app.private"
    assert caps["appium:appActivity"] == "private-activity"
    records = caplog.text + " ".join(ctx.logs)
    assert "Appium 服务已就绪" in records
    for value in (endpoint, "fixture-password", "appium.example.test", "test.app.private",
                  "private-activity", "fixture-serial", "fixture-secret"):
        assert value not in records


@pytest.mark.parametrize(("cause", "expected"), [
    ("HTTPConnectionPool host=fixture-secret", "Appium 服务和设备连接"),
    ("device unauthorized: fixture-secret", "设备未授权"),
    ("Neither ANDROID_HOME nor ANDROID_SDK_ROOT set fixture-secret", "ANDROID_HOME"),
])
def test_raw_session_error_does_not_reach_report(monkeypatch, cause, expected):
    monkeypatch.setattr(webdriver, "Remote", Mock(side_effect=WebDriverException(cause)))
    case = TestCase(name="Appium")
    case.case.steps = [Step("mobile_app_start", params=[ParamValue("type", "Android")])]
    result = Executor(ExecutionContext()).run_testcase(case)
    step, = result.results
    assert step.status == "FAIL" and expected in step.message
    payload = cases_from_suite(SuiteResult(name="privacy", results=[result]))
    assert expected in payload[0]["error_message"]
    assert "fixture-secret" not in json.dumps(payload)


def test_device_ip_available_as_output_only(monkeypatch):
    ctx = ExecutionContext()
    monkeypatch.setattr(session, "adb_shell", lambda *_args, **_kw: "inet 192.0.2.17/24")
    assert session.get_device_ip(ctx, outVar="ip") == {"ip": "192.0.2.17"}
    assert "192.0.2.17" not in " ".join(ctx.logs)
