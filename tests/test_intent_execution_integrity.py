"""Regression checks at the instruction, keyword-dispatch and evidence boundaries."""
from concurrent.futures import ThreadPoolExecutor
import logging
from unittest.mock import patch

import pytest

from autopilot_platform.ap.intent import vision
from autopilot_platform.ap.intent.bindings import ensure_empty_binding, intent_signature, upsert_step_binding
from autopilot_platform.ap.intent.resolve import resolve_candidates
from autopilot_platform.ap.intent.runtime import IntentRuntime
from autopilot_platform.ap.keywords.context import ExecutionContext
from autopilot_platform.ap.keywords.registry import KeywordError


def runtime(tmp_path):
    ctx = ExecutionContext()
    ctx.set_var("__project_path__", str(tmp_path))
    ctx.set_var("__run_platform__", "web")
    return IntentRuntime(ctx)


@pytest.mark.parametrize("revision", ["r1", "r2"])
def test_changed_instruction_resolves_again_even_with_reused_step_id(tmp_path, monkeypatch, revision):
    rt = runtime(tmp_path)
    calls = []
    monkeypatch.setattr(rt, "_invoke", lambda kid, params: calls.append((kid, params)))
    rt.run(intent_id="s1", action="click", target="submit", logical_case_id="C", revision_id="r1")
    ensure_empty_binding(tmp_path, "C", revision_id=revision)
    out = rt.run(intent_id="s1", action="assert", target="receipt", logical_case_id="C", revision_id=revision)
    kid, params = calls[-1]
    assert kid == "web_verify_element_existed" and "receipt" in params["locator"]
    assert out.binding_hit == "resolved" and out.verification_status == "passed"


def test_binding_storage_failure_never_repeats_successful_click(tmp_path, monkeypatch):
    rt = runtime(tmp_path)
    calls = []
    monkeypatch.setattr(rt, "_invoke", lambda kid, params: calls.append(kid))

    # A file at the binding directory forces a real filesystem failure on all platforms.
    blocked = tmp_path / "bindings"
    blocked.write_text("present", encoding="utf-8")
    with patch.object(logging.getLogger("autopilot_platform.ap.intent.runtime"), "warning") as warned:
        out = rt.run(intent_id="s1", action="click", target="submit", logical_case_id="C")
    assert calls == ["web_element_click"]
    assert out.binding_hit == "resolved" and out.verification_status == "missing"
    warned.assert_called_once()
    fmt, case_id, step_id, error = warned.call_args.args
    assert "could not be saved" in fmt and (case_id, step_id) == ("C", "s1")
    assert isinstance(error, OSError) and error.filename == str(blocked)
    assert blocked.read_text(encoding="utf-8") == "present"


def test_failed_http_postcondition_does_not_repeat_request(tmp_path, monkeypatch):
    rt = runtime(tmp_path)
    upsert_step_binding(
        tmp_path, "C", "s1", platform="http", keyword_id="http_post",
        signature=intent_signature("custom", "/orders", "", "POST /orders", "http"),
        params={"url": "/orders"}, channel="http",
        follow_ups=[{"keyword_id": "http_assert_status", "params": {"expected": "201"}}],
    )
    calls = []

    def dispatch(kid, _params):
        calls.append(kid)
        if kid == "http_assert_status":
            raise KeywordError("expected 201")

    monkeypatch.setattr(rt, "_invoke", dispatch)
    with pytest.raises(KeywordError):
        rt.run(intent_id="s1", action="custom", target="/orders", text="POST /orders",
               logical_case_id="C", channel="http")
    assert calls == ["http_post", "http_assert_status"]
    assert rt.ctx.get_var("__last_intent_meta__")["verification_status"] == "failed"


def test_each_execution_context_has_its_own_vision_allowance(monkeypatch):
    monkeypatch.setattr(vision, "vision_max_calls_per_case", lambda: 1)
    first, second = ExecutionContext(), ExecutionContext()
    vision.reset_vision_call_budget(first)
    with ThreadPoolExecutor(max_workers=2) as pool:
        assert pool.submit(vision._take_vision_call, first).result()
        vision.reset_vision_call_budget(second)
        assert not pool.submit(vision._take_vision_call, first).result()
        assert pool.submit(vision._take_vision_call, second).result()


@pytest.mark.parametrize("platform, session_type", [("ios", "iOS"), ("android", "Android")])
def test_mobile_open_resolution_requires_app_identity(platform, session_type):
    def candidates(target):
        return resolve_candidates(action="open", target=target, value="", platform=platform, include_vision=False)
    assert candidates("receipt") == []
    [candidate] = candidates("com.example.checkout")
    assert candidate["keyword_id"] == "mobile_app_start"
    assert candidate["params"] == {"type": session_type, "packageName": "com.example.checkout"}


def test_legacy_binding_and_runtime_schema(tmp_path):
    import json
    from pathlib import Path

    import jsonschema

    from autopilot_platform.ap.intent.bindings import load_binding

    bindings = tmp_path / "bindings"
    bindings.mkdir()
    (bindings / "C.json").write_text(json.dumps({
        "logical_case_id": "C", "revision_id": "old", "steps": {
            "s1": {"platform": "web", "keyword_id": "web_common_sleep",
                   "params": {"millis": "1"}, "resolver": "heuristic"}
        }}), encoding="utf-8")
    ensure_empty_binding(tmp_path, "C", revision_id="new")
    rt = runtime(tmp_path)
    out = rt.run(intent_id="s1", action="wait", target="briefly", logical_case_id="C", revision_id="new")
    assert out.binding_hit == "resolved" and out.verification_status == "missing"
    # A second run has an exact match and honors the persisted instruction.
    assert rt.run(intent_id="s1", action="wait", target="briefly", logical_case_id="C",
                  revision_id="new").binding_hit == "cache"
    schema_path = Path(__file__).resolve().parents[1] / "contracts/jsonschema/step_binding.v1.json"
    schema = json.loads(schema_path.read_text(encoding="utf-8"))
    jsonschema.Draft202012Validator(schema).validate(load_binding(tmp_path, "C"))


@pytest.mark.parametrize("stage", ["resolved", "cache", "rollback"])
def test_post_read_timeout_after_effect_never_resends(tmp_path, stage, monkeypatch):
    import httpx
    from autopilot_platform.ap.intent import runtime as runtime_module
    from autopilot_platform.ap.keywords.http.session import HttpSessionState

    rt = runtime(tmp_path)
    orders = []

    def endpoint(request):
        if request.method == "GET":
            raise httpx.ConnectError("connection unavailable", request=request)
        orders.append(request.url.path)
        raise httpx.ReadTimeout("order accepted, reply lost", request=request)

    def candidate(method):
        return {"keyword_id": "http_" + method.lower(), "params": {"url": "/orders"},
                "method": method, "channel": "http"}

    post = candidate("POST")
    monkeypatch.setattr(runtime_module, "resolve_candidates", lambda **_: [post, post])
    if stage != "resolved":
        signature = intent_signature("custom", "/orders", "", "POST /orders", "http")
        upsert_step_binding(tmp_path, "C", "s1", platform="http", signature=signature, **post)
        if stage == "rollback":
            upsert_step_binding(tmp_path, "C", "s1", platform="http", signature=signature,
                                provisional=True, **candidate("GET"))
    with httpx.Client(transport=httpx.MockTransport(endpoint)) as client:
        rt.ctx.http_session = HttpSessionState(client, base_url="https://orders.invalid")
        with pytest.raises(KeywordError, match="请先检查") as caught:
            rt.run(intent_id="s1", action="custom", target="/orders", text="POST /orders",
                   logical_case_id="C", channel="http")
    assert isinstance(caught.value.__cause__, httpx.ReadTimeout)
    assert orders == ["/orders"]
    meta = rt.ctx.get_var("__last_intent_meta__")
    assert (meta["fail_reason"], meta["keyword_id"]) == ("dispatch_outcome_unknown", "http_post")
    assert meta["resolve_strategy"] == {"resolved": "http_heuristic", "cache": "http_cache",
                                        "rollback": "rolled_back"}[stage]


@pytest.mark.parametrize("stage", ["resolved", "cache", "rollback", "vision", "lookup_only"])
def test_click_retries_only_before_dispatch(tmp_path, monkeypatch, stage):
    from unittest.mock import Mock
    from selenium.common.exceptions import NoSuchElementException
    from urllib3.exceptions import ProtocolError

    from autopilot_platform.ap.intent import config, runtime as runtime_module

    rt = runtime(tmp_path)
    clicks = []
    resolved = []

    def candidate(locator, strategy="heuristic"):
        return {"keyword_id": "web_element_click", "locator": locator, "resolver": strategy,
                "params": {"locator": "id::" + locator}}

    def candidates(**options):
        with_vision = options.get("include_vision", False)
        resolved.append(with_vision)
        if stage == "vision" and not with_vision:
            return [candidate("missing")]
        strategy = "vision" if with_vision else "heuristic"
        entries = [candidate("submit", strategy), candidate("alternate", strategy)]
        return [candidate("missing")] + entries if stage == "lookup_only" else entries

    def find_element(_by, value):
        if value == "missing":
            raise NoSuchElementException("not present")

        def click():
            clicks.append(value)
            if stage != "lookup_only":
                raise ProtocolError("remote accepted click, acknowledgement lost")

        return Mock(click=click)

    rt.ctx.web = Mock(engine="selenium")
    rt.ctx.web.driver.return_value.find_element.side_effect = find_element
    monkeypatch.setattr(runtime_module, "resolve_candidates", candidates)
    monkeypatch.setattr(vision, "vision_enabled", lambda: True)
    monkeypatch.setattr(config, "vision_when", lambda: "fallback")
    if stage in {"cache", "rollback"}:
        signature = intent_signature("click", "submit", "", "", "ui")
        upsert_step_binding(tmp_path, "C", "s1", platform="web", signature=signature,
                            keyword_id="web_element_click", params={"locator": "id::submit"})
        if stage == "rollback":
            upsert_step_binding(tmp_path, "C", "s1", platform="web", signature=signature,
                                keyword_id="web_element_click", params={"locator": "id::missing"}, provisional=True)
    if stage == "lookup_only":
        result = rt.run(intent_id="s1", action="click", target="submit", logical_case_id="C")
        assert result.binding_hit == "healed"
    else:
        with pytest.raises(KeywordError, match="请先检查") as caught:
            rt.run(intent_id="s1", action="click", target="submit", logical_case_id="C")
        assert isinstance(caught.value.__cause__, ProtocolError)
        meta = rt.ctx.get_var("__last_intent_meta__")
        assert (meta["binding_hit"], meta["fail_reason"], meta["verification_status"]) == (
            "failed", "dispatch_outcome_unknown", "skipped")
        assert meta["resolve_strategy"] == {"resolved": "heuristic", "cache": "cache",
                                            "rollback": "rolled_back", "vision": "vision"}[stage]
    assert clicks == ["submit"]
    assert resolved == {"cache": [], "rollback": [], "vision": [False, True]}.get(stage, [False])


@pytest.mark.parametrize("append", [True, False])
def test_playwright_text_input_reply_lost_does_not_retype(tmp_path, monkeypatch, append):
    from unittest.mock import Mock
    from autopilot_platform.ap.keywords.web import driver, element

    rt = runtime(tmp_path)
    applied = []
    handle = Mock()

    def apply_and_disconnect(value):
        applied.append(value)
        raise ConnectionResetError("reply lost")

    def evaluate(script, *args):
        if args:
            apply_and_disconnect(args[0])
        return True

    def fill(value):
        if value:
            apply_and_disconnect(value)

    handle.evaluate.side_effect = evaluate
    handle.get_attribute.return_value = "text"
    handle.fill.side_effect = fill
    rt.ctx.web = Mock(engine="playwright")
    field = driver._PwElement(handle, Mock())
    monkeypatch.setattr(element, "find_element", lambda *_args, **_kwargs: field)
    sig = intent_signature("type", "name", "sample", "", "ui")
    upsert_step_binding(tmp_path, "C", "s1", platform="web", keyword_id="web_element_text_input",
                        signature=sig, params={"locator": "id::name", "text": "sample",
                                               "isClear": "否" if append else "是"})
    with pytest.raises(KeywordError, match="请先检查"):
        rt.run(intent_id="s1", action="type", target="name", value="sample", logical_case_id="C")
    assert applied == ["sample"]
    handle.type.assert_not_called()
    if append:
        handle.fill.assert_not_called()
