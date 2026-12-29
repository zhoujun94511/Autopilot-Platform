"""人审写回 Binding：手动固化 locator / keyword。"""

from __future__ import annotations

from pathlib import Path
from typing import Any

# noinspection PyUnresolvedReferences
import yaml

from .bindings import intent_signature, load_binding, upsert_step_binding


_DEFAULT_KW = {
    ("web", "click"): "web_element_click",
    ("web", "type"): "web_element_text_input",
    ("web", "assert"): "web_verify_element_existed",
    ("web", "open"): "web_browser_locate",
    ("web", "wait"): "web_common_sleep",
    ("android", "click"): "mobile_element_click",
    ("android", "type"): "mobile_element_text_input",
    ("android", "assert"): "mobile_verify_element_existed",
    ("android", "swipe"): "mobile_element_swipe",
    ("ios", "click"): "mobile_element_click",
    ("ios", "type"): "mobile_element_text_input",
    ("ios", "assert"): "mobile_verify_element_existed",
    ("ios", "swipe"): "mobile_element_swipe",
}


def default_keyword_id(platform: str, action: str) -> str:
    plat = (platform or "web").strip().lower()
    act = (action or "click").strip().lower()
    if plat not in ("web", "android", "ios"):
        plat = "web"
    return _DEFAULT_KW.get((plat, act)) or _DEFAULT_KW.get((plat, "click")) or "web_element_click"


def apply_manual_binding(
    project_dir: str,
    logical_case_id: str,
    intent_id: str,
    *,
    locator: str,
    keyword_id: str = "",
    platform: str = "web",
    action: str = "click",
    value: str = "",
    resolver: str = "manual",
) -> dict[str, Any]:
    """人工指定定位符并写入 Binding（前置到候选列表）。"""
    lid = (logical_case_id or "").strip()
    iid = (intent_id or "").strip()
    loc = (locator or "").strip()
    if not lid or not iid:
        raise ValueError("logical_case_id / intent_id 不能为空")
    if not loc:
        raise ValueError("locator 不能为空")
    plat = (platform or "web").strip().lower() or "web"
    kid = (keyword_id or "").strip() or default_keyword_id(plat, action)
    from .risk import assert_intent_keyword_allowed
    from .resolve import normalize_channel

    assert_intent_keyword_allowed(kid)
    params: dict[str, Any] = {"locator": loc}
    if action == "type" and value:
        params["text"] = value
    if action == "open":
        params = {"url": loc}
    if action == "assert" and plat != "web":
        params["outVar"] = "__intent_assert__"

    prev = load_binding(project_dir, lid)
    raw_steps = prev.get("steps")
    steps = raw_steps if isinstance(raw_steps, dict) else {}
    raw_old = steps.get(iid)
    old = raw_old if isinstance(raw_old, dict) else {}
    old_cands = list(old.get("candidates") or [])
    new_cand = {
        "locator": loc,
        "keyword_id": kid,
        "params": dict(params),
        "score": 1.0,
        "resolver": resolver,
    }
    # 人工候选置顶去重
    merged = [new_cand]
    seen = {f"{kid}|{loc}"}
    for c in old_cands:
        if not isinstance(c, dict):
            continue
        key = f"{c.get('keyword_id')}|{c.get('locator')}"
        if key in seen:
            continue
        seen.add(key)
        merged.append(c)

    # 尝试从工程 .tc.yaml 同步当前 revision_id 与 intent_signature（支持嵌套组与多文件）
    resolved_rev = str(prev.get("revision_id") or "")
    resolved_sig = ""
    root = Path(project_dir)

    def _walk_nodes(nodes: Any):
        if not isinstance(nodes, list):
            return
        for item in nodes:
            if not isinstance(item, dict):
                continue
            yield item
            yield from _walk_nodes(item.get("children") or item.get("steps"))

    if root.is_dir():
        found_step = False
        for tc_path in sorted(root.rglob("*.tc.yaml")):
            try:
                tc_data = yaml.safe_load(tc_path.read_text(encoding="utf-8"))
            except (OSError, TypeError, ValueError, UnicodeError, yaml.YAMLError):
                continue
            if not isinstance(tc_data, dict) or str(tc_data.get("logical_case_id") or "").strip() != lid:
                continue
            tc_rev = str(tc_data.get("revision_id") or "").strip()
            if tc_rev:
                resolved_rev = tc_rev
            raw_shells = tc_data.get("shells")
            shells = raw_shells if isinstance(raw_shells, dict) else {}
            for shell_steps in shells.values():
                for node in _walk_nodes(shell_steps):
                    st_id = str(node.get("step") or node.get("keyword") or "").strip()
                    raw_params = node.get("params")
                    p = raw_params if isinstance(raw_params, dict) else {}
                    if st_id == "intent_act" and str(p.get("intent_id") or "").strip() == iid:
                        step_rev = str(p.get("revision_id") or "").strip()
                        if step_rev:
                            resolved_rev = step_rev
                        resolved_sig = intent_signature(
                            str(p.get("action") or "custom"),
                            str(p.get("target") or ""),
                            str(p.get("value") or ""),
                            str(p.get("text") or ""),
                            normalize_channel(str(p.get("channel") or "ui")),
                        )
                        found_step = True
                        break
                if found_step:
                    break
            if found_step:
                break

    return upsert_step_binding(
        project_dir,
        lid,
        iid,
        platform=plat,
        keyword_id=kid,
        params=params,
        candidates=merged,
        resolver=resolver,
        heal_count=int(old.get("heal_count") or 0) if isinstance(old, dict) else 0,
        revision_id=resolved_rev,
        signature=resolved_sig,
    )
