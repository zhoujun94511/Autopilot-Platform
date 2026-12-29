"""Host driver failures through the session factories and the persisted case report."""

import sys
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from selenium.common.exceptions import NoSuchDriverException, WebDriverException

from autopilot_platform.ap.engine import Executor
from autopilot_platform.ap.keywords.context import ExecutionContext
from autopilot_platform.ap.keywords.mobile import driver as mobile
from autopilot_platform.ap.keywords.registry import KeywordError
from autopilot_platform.ap.keywords.web import driver as web
from autopilot_platform.ap.model.testcase import ParamValue, Step, TestCase
from autopilot_platform.ap.report.result_json import cases_from_suite


@pytest.mark.parametrize(("platform", "driver_name"), [("Android", "UiAutomator2"), ("iOS", "XCUITest")])
def test_appium_driver_is_reported_by_service(monkeypatch, platform, driver_name):
    from appium import webdriver

    error = WebDriverException(
        f"Could not find a driver for automationName '{driver_name}' and platformName '{platform}'."
    )
    monkeypatch.setattr(webdriver, "Remote", Mock(side_effect=error))
    with pytest.raises(mobile.AppiumDriverUnavailable) as failure:
        mobile.default_appium_factory(platform, "", "", "http://127.0.0.1:4723")
    assert mobile.missing_appium_driver(failure.value) == driver_name.lower()
    assert failure.value.__cause__ is error
    assert "appium driver list --installed --json" in str(failure.value)


def test_unrelated_appium_error_is_unchanged(monkeypatch):
    from appium import webdriver

    error = WebDriverException("No Android device connected")
    monkeypatch.setattr(webdriver, "Remote", Mock(side_effect=error))
    with pytest.raises(WebDriverException) as failure:
        mobile.default_appium_factory("Android", "", "", "http://127.0.0.1:4723")
    assert failure.value is error
    assert mobile.missing_appium_driver(error) == ""


def test_playwright_missing_package(monkeypatch):
    monkeypatch.setattr(web._PW_TLS, "runtime", None, raising=False)
    monkeypatch.setattr(web._PW_TLS, "refs", 0, raising=False)
    monkeypatch.setitem(sys.modules, "playwright.sync_api", None)
    with pytest.raises(KeywordError, match="python -m pip install playwright") as failure:
        web.playwright_driver_factory("headless")
    assert isinstance(failure.value.__cause__, ImportError)


@pytest.mark.parametrize("browser_type", ["chrome", "headless", "firefox"])
def test_playwright_missing_browser_releases_runtime(monkeypatch, browser_type):
    pw = Mock()
    name = "firefox" if browser_type == "firefox" else "chromium"
    launch = getattr(pw, name).launch
    error = RuntimeError("BrowserType.launch: Executable doesn't exist at /absent/browser")
    launch.side_effect = error
    monkeypatch.setattr(web._PW_TLS, "runtime", pw, raising=False)
    monkeypatch.setattr(web._PW_TLS, "refs", 0, raising=False)
    with pytest.raises(KeywordError, match=f"python -m playwright install {name}") as failure:
        web.playwright_driver_factory(browser_type)
    assert failure.value.__cause__ is error
    assert launch.call_count == (2 if browser_type == "chrome" else 1)
    pw.stop.assert_called_once_with()
    assert getattr(web._PW_TLS, "runtime", None) is None and getattr(web._PW_TLS, "refs", 0) == 0


def test_selenium_other_session_errors_are_unchanged(monkeypatch):
    error = WebDriverException("session not created: invalid capability")
    monkeypatch.setattr(web.webdriver, "Chrome", Mock(side_effect=error))
    with pytest.raises(WebDriverException) as failure:
        web.default_driver_factory("headless")
    assert failure.value is error


@pytest.mark.parametrize(("keyword", "engine", "tip"), [
    ("web_browser_open", "selenium", "Selenium 无法获取 Chrome 驱动"),
    ("web_browser_open", "playwright", "python -m playwright install chromium"),
    ("mobile_app_start", "selenium", "Appium 服务未加载 uiautomator2 驱动"),
])
def test_missing_driver_reaches_case_report(monkeypatch, keyword, engine, tip):
    from appium import webdriver

    monkeypatch.setattr(web.webdriver, "Chrome", Mock(side_effect=NoSuchDriverException()))
    pw = Mock()
    pw.chromium.launch.side_effect = RuntimeError("Executable doesn't exist at /absent/chromium")
    monkeypatch.setattr(web._PW_TLS, "runtime", pw, raising=False)
    monkeypatch.setattr(web._PW_TLS, "refs", 0, raising=False)
    monkeypatch.setattr(webdriver, "Remote", Mock(side_effect=WebDriverException(
        "Could not find a driver for automationName 'UIAutomator2' and platformName 'Android'."
    )))
    ctx = ExecutionContext()
    ctx.set_var("__web_engine__", engine)
    case = TestCase(name="driver prerequisites")
    kind = "headless" if keyword == "web_browser_open" else "Android"
    case.case.steps = [Step(keyword, params=[ParamValue("type", kind)])]
    result = Executor(ctx).run_testcase(case)
    step, = result.results
    assert step.status == "FAIL" and tip in step.message
    assert step.fail_class == "environment" and step.attribution == "env_issue"
    row, = cases_from_suite(SimpleNamespace(results=[result]))
    assert tip in row["error_message"]
    assert tip in row["steps"][0]["error_message"]


@pytest.mark.parametrize(("kid", "module", "distribution", "params"), [
    ("redis_connect_redis", "redis", "redis", {}),
    ("readKafkaMsg", "kafka", "kafka-python", {"offset": "0"}),
    ("hbase_connect", "happybase", "happybase", {}),
    ("es_query_dsl", "elasticsearch", "elasticsearch", {"dsl": "{}"}),
    ("linux_ssh_connect", "paramiko", "paramiko", {}),
    ("database_open", "sqlalchemy", "SQLAlchemy", {"type": "mysql", "url": "mysql://localhost/test"}),
    ("common_excel_readCellValue", "openpyxl", "openpyxl", {"filePath": "sample.xlsx"}),
    ("json_assert_schema", "jsonschema", "jsonschema", {}),
])
def test_package_failure_at_step_and_report(monkeypatch, kid, module, distribution, params):
    monkeypatch.setitem(sys.modules, module, None)
    case = TestCase(name="运行环境")
    case.case.steps = [Step(kid, params=[ParamValue(k, v) for k, v in params.items()])]
    result = Executor(ExecutionContext()).run_testcase(case)
    assert not result.passed
    step, = result.results
    assert step.status == "FAIL" and step.fail_class == "environment"
    row, = cases_from_suite(SimpleNamespace(results=[result]))
    assert row["error_message"] == row["steps"][0]["error_message"]
    assert f"python -m pip install {distribution}" in row["error_message"]


def test_excel_loop_missing_dependency_is_reported_at_loop_start(tmp_path, monkeypatch):
    path = tmp_path / "pool.xlsx"
    path.touch()
    monkeypatch.setitem(sys.modules, "openpyxl", None)
    case = TestCase(name="Excel 循环")
    case.case.steps = [
        Step("keyword_loop_start", params=[ParamValue("datapool_source_type", "Excel"),
                                           ParamValue("datapool_source_path", str(path))]),
        Step("keyword_loop_end"),
    ]
    result = Executor(ExecutionContext()).run_testcase(case)
    step, = result.results
    assert step.keyword_id == "keyword_loop_start" and step.status == "FAIL"
    assert step.fail_class == "environment" and "pip install openpyxl" in step.message


def test_sqlite_available_without_optional_db_clients(monkeypatch):
    monkeypatch.setitem(sys.modules, "sqlalchemy", None)
    case = TestCase(name="SQLite")
    case.case.steps = [Step("database_open", params=[ParamValue("url", ":memory:")]), Step("database_close")]
    assert Executor(ExecutionContext()).run_testcase(case).passed


def test_broken_package_is_not_diagnosed_as_missing():
    from autopilot_platform.ap.keywords.registry import DependencyUnavailable, python_dependency

    with pytest.raises(DependencyUnavailable) as failure:
        with python_dependency("Kafka 消息操作", "kafka", "kafka-python"):
            raise ModuleNotFoundError("No module named compression", name="compression")
    assert "pip check" in str(failure.value) and "compression" in str(failure.value)
    assert "pip install kafka-python" not in str(failure.value)


def test_local_service_startup_failures(monkeypatch):
    from autopilot_platform.ap.keywords.mobile import appium_server

    service = appium_server.AppiumServer(host="192.0.2.23", port=17429)
    monkeypatch.setattr(service, "is_running", lambda: False)
    monkeypatch.setattr(appium_server, "resolve_appium_binary", lambda: "")
    with pytest.raises(appium_server.AppiumCliMissing, match="appium --version"):
        service.ensure_running()

    proc = Mock()
    monkeypatch.setattr(appium_server, "resolve_appium_binary", lambda: "appium")
    monkeypatch.setattr(appium_server, "apply_android_env", lambda: None)
    launch = Mock(return_value=proc)
    monkeypatch.setattr(appium_server, "popen_hidden", launch)
    monkeypatch.setattr(appium_server, "register_started_appium_server", lambda _service: None)
    with pytest.raises(RuntimeError, match="未就绪") as timed_out:
        service.ensure_running(timeout=0)
    proc.terminate.assert_called_once_with()
    assert not service.started_by_us()

    proc.poll.return_value = 1
    with pytest.raises(RuntimeError, match="退出码 1") as exited:
        service.ensure_running(timeout=1)
    assert launch.call_args.args[0] == ["appium", "-a", service.host, "-p", str(service.port)]

    cause = PermissionError(f"appium -a {service.host} -p {service.port}")
    launch.side_effect = cause
    with pytest.raises(RuntimeError, match="执行权限") as denied:
        service.ensure_running()
    assert denied.value.__cause__ is cause
    for error in (timed_out, exited, denied):
        assert service.host not in str(error.value)
        assert str(service.port) not in str(error.value)
