"""从 Platform 导出的逻辑/意图用例生成 AutoPilot `.tc.yaml`（默认可跑 intent_act）。"""

from __future__ import annotations

import copy
import hashlib
import json
import logging
import re
import uuid
from pathlib import Path
from typing import Any

# noinspection PyUnresolvedReferences
import yaml

from ..model import serializer
from ..intent.expectations import expectation_coverage
from ..intent.bindings import ensure_empty_binding
from ..intent.normalize import logical_texts_to_intent_steps, normalize_intent_steps

_log = logging.getLogger(__name__)


def _safe_filename(title: str, case_key: str) -> str:
    base = (case_key or title or "case").strip()
    base = re.sub(r"[^\w.\-\u4e00-\u9fff]+", "_", base).strip("._") or "case"
    return f"{base[:80]}.tc.yaml"


def _intent_step_nodes(
    intent_steps: list[dict[str, Any]],
    *,
    logical_case_id: str = "",
    revision_id: str = "",
) -> list[dict[str, Any]]:
    nodes: list[dict[str, Any]] = []
    for step in intent_steps:
        sid = str(step.get("id") or "").strip() or f"s{len(nodes) + 1}"
        action = str(step.get("action") or "custom").strip()
        target = str(step.get("target") or "").strip()
        value = str(step.get("value") or "").strip()
        text = str(step.get("text") or target or sid).strip()
        params: dict[str, str] = {
            "intent_id": sid,
            "action": action,
            "target": target,
            "value": value,
            "text": text,
        }
        for key in ("platform_hint", "expected_result", "manual_expectation"):
            if step.get(key):
                params[key] = str(step[key])
        channel = str(step.get("channel") or "").strip().lower()
        if channel in ("ui", "http", "auto"):
            params["channel"] = channel
        if logical_case_id:
            params["logical_case_id"] = logical_case_id
        if revision_id:
            params["revision_id"] = revision_id
        nodes.append(
            {
                "step": "intent_act",
                "comment": text,
                "remark": f"intent:{sid}|{action}",
                "is_run": True,
                "params": params,
            }
        )
    if not nodes:
        nodes.append(
            {
                "step": "intent_act",
                "comment": "（空意图，请补充）",
                "remark": "intent:s1|custom",
                "is_run": True,
                "params": {
                    "intent_id": "s1",
                    "action": "custom",
                    "target": "",
                    "value": "",
                    "text": "（空意图，请补充）",
                    "logical_case_id": logical_case_id,
                },
            }
        )
    return nodes


def _session_shells(session: dict[str, Any] | None) -> tuple[list[dict[str, Any]], list[dict[str, Any]], str]:
    """根据目标应用参数生成 before/after；返回 (before, after, platform)。"""
    if not session:
        return [], [], ""
    pkg = str(session.get("package_name") or session.get("packageName") or "").strip()
    if not pkg:
        return [], [], ""
    plat = str(session.get("platform") or "android").strip().lower()
    typ = str(session.get("type") or ("Android" if plat == "android" else "iOS")).strip()
    params: dict[str, str] = {"type": typ, "packageName": pkg}
    act = str(session.get("main_activity") or session.get("activityName") or session.get("activity") or "").strip()
    if act:
        params["activityName"] = act
    before = [
        {"step": "appium_start", "comment": "确保 Appium 就绪", "is_run": True},
        {
            "step": "mobile_app_start",
            "comment": f"打开目标应用 {pkg}",
            "is_run": True,
            "params": params,
        },
    ]
    after = [{"step": "mobile_app_close", "comment": "关闭会话", "is_run": True}]
    return before, after, plat


def logical_case_to_tc_dict(
    case: dict[str, Any],
    *,
    project_id: str = "",
    session: dict[str, Any] | None = None,
) -> dict[str, Any]:
    logical_id = str(case.get("logical_case_id") or case.get("id") or "").strip()
    automation_id = uuid.uuid4().hex
    title = str(case.get("title") or "imported_case").strip()
    revision_id = str(case.get("revision_id") or "").strip()
    if not revision_id:
        # Legacy exports lack a revision. Only design fields affect their stable fingerprint.
        design = {k: case.get(k) for k in ("title", "description", "case_key", "preconditions",
                  "logical_steps", "steps", "intent_steps", "expected_results", "expected")}
        revision_id = "legacy-" + _digest(design)[:32]
    raw_intents = case.get("intent_steps")
    if isinstance(raw_intents, list) and raw_intents and isinstance(raw_intents[0], dict):
        intent_steps = normalize_intent_steps(raw_intents)
    else:
        steps = case.get("logical_steps") or case.get("steps") or []
        intent_steps = logical_texts_to_intent_steps(
            [str(x) for x in steps],
            [],
        )
    expected = case.get("expected_results") or case.get("expected") or []
    by_id = {s["id"]: s for s in intent_steps}
    for check in expectation_coverage(intent_steps, expected):
        text = check["expected_result"]
        if check["step_id"]:
            by_id[check["step_id"]]["expected_result"] = text
            continue
        sid = "expect-" + hashlib.sha256(text.encode()).hexdigest()[:16]
        while sid in by_id:
            sid += "-expect"
        step = {"id": sid, "action": "assert", "target": check["target"], "text": text, "expected_result": text}
        if check["status"] == "manual":
            step["manual_expectation"] = text
        by_id[sid] = step
        intent_steps.append(step)
    pre = case.get("preconditions") or []
    if isinstance(pre, str):
        pre_list = [pre]
    else:
        pre_list = [str(x) for x in (pre or []) if str(x).strip()]

    desc = {
        "description": str(case.get("description") or ""),
        "precondition": "；".join(pre_list),
    }
    before, after, plat = _session_shells(session)
    return {
        "type": "testcase",
        "format_version": 2,
        "schema_version": "2.0",
        "project_id": project_id or str(case.get("project_id") or ""),
        "logical_case_id": logical_id,
        "automation_case_id": automation_id,
        "revision_id": revision_id,
        "case_key": str(case.get("case_key") or ""),
        "expected_results": list(dict.fromkeys(str(text).strip() for text in expected if str(text).strip())),
        "name": title,
        "data_id": automation_id[:12],
        "tag": "INTENT",
        "platform": plat,
        "is_execute": True,
        "able_invoked": False,
        "datapool": "DATATABLE(NONE,false)",
        "desc": {k: v for k, v in desc.items() if v},
        "shells": {
            "before": before,
            "case": _intent_step_nodes(
                intent_steps, logical_case_id=logical_id, revision_id=revision_id
            ),
            "after": after,
            "fault": [],
        },
    }


def _digest(data: dict) -> str:
    return hashlib.sha256(json.dumps(data, ensure_ascii=False, sort_keys=True).encode()).hexdigest()


def import_content_hash(data: dict) -> str:
    """Hash the executable model as the IDE will save it, including stable trace IDs."""
    canonical = serializer.testcase_to_dict(serializer.dict_to_testcase(data))
    canonical.pop("import_content_sha256", None)
    return _digest(canonical)


def _has_platform_hint(doc: dict[str, Any]) -> bool:
    if doc.get("platform_hint"):
        return True
    shells = doc.get("shells")
    if isinstance(shells, dict):
        for section in shells.values():
            if not isinstance(section, list):
                continue
            for node in section:
                if isinstance(node, dict):
                    params = node.get("params")
                    if isinstance(params, dict) and "platform_hint" in params:
                        return True
    return False


def _strip_platform_hint(doc: dict[str, Any]) -> dict[str, Any]:
    out = copy.deepcopy(doc)
    out.pop("platform_hint", None)
    shells = out.get("shells")
    if isinstance(shells, dict):
        for section in shells.values():
            if not isinstance(section, list):
                continue
            for node in section:
                if isinstance(node, dict):
                    params = node.get("params")
                    if isinstance(params, dict):
                        params.pop("platform_hint", None)
    return out


def _strip_revision_id(doc: dict[str, Any]) -> dict[str, Any]:
    out = copy.deepcopy(doc)
    out.pop("revision_id", None)
    shells = out.get("shells")
    if isinstance(shells, dict):
        for section in shells.values():
            if not isinstance(section, list):
                continue
            for node in section:
                if isinstance(node, dict):
                    params = node.get("params")
                    if isinstance(params, dict):
                        params.pop("revision_id", None)
    return out


def _legacy_pre_expectation_variant(
    case: dict[str, Any],
    data: dict[str, Any],
) -> dict[str, Any]:
    """还原旧版本（尚未引入 expected_results 与 expectation_coverage）导入的模型形态。"""
    out = copy.deepcopy(data)
    out.pop("expected_results", None)
    raw_intents = case.get("intent_steps")
    expected = case.get("expected_results") or case.get("expected") or []
    if isinstance(raw_intents, list) and raw_intents and isinstance(raw_intents[0], dict):
        intent_steps = normalize_intent_steps(raw_intents)
    else:
        steps = case.get("logical_steps") or case.get("steps") or []
        intent_steps = logical_texts_to_intent_steps(
            [str(x) for x in steps],
            [str(x) for x in expected],
        )
    lid = str(out.get("logical_case_id") or "").strip()
    rev = str(out.get("revision_id") or "").strip()
    shells = out.get("shells")
    if isinstance(shells, dict):
        shells["case"] = _intent_step_nodes(
            intent_steps, logical_case_id=lid, revision_id=rev
        )
    return out


def _existing_drafts(directory: Path) -> tuple[dict[tuple[str, str], Path], dict[tuple[str, str], list[Path]]]:
    paths: dict[tuple[str, str], Path] = {}
    duplicates: dict[tuple[str, str], list[Path]] = {}
    for path in sorted(directory.rglob("*")):
        try:
            if not path.is_file() or not path.name.lower().endswith((".tc.yaml", ".tc.yml")):
                continue
            doc = yaml.safe_load(path.read_text(encoding="utf-8"))
        except OSError as exc:
            _log.warning("读取已有逻辑用例草稿失败，已跳过 %s: %s", path, exc)
            continue
        except (ValueError, yaml.YAMLError):
            continue
        if isinstance(doc, dict) and doc.get("logical_case_id"):
            key = (str(doc.get("project_id") or ""), str(doc["logical_case_id"]))
            if key in paths:
                duplicates.setdefault(key, [paths[key]]).append(path)
            else:
                paths[key] = path
    return paths, duplicates


def write_logical_cases_as_drafts(
    project_dir: str | Path,
    cases: list[dict[str, Any]],
    *,
    project_id: str = "",
    subdir: str = "imported_logical",
    session: dict[str, Any] | None = None,
) -> list[Path]:
    """把意图用例写入工程目录（可跑），并初始化空 Binding 文件。

    ``session`` 可选：目标应用参数（platform/package_name[/main_activity]），
    写入后自动补齐 appium_start + mobile_app_start / mobile_app_close。
    """
    root = Path(project_dir)
    if not root.is_dir():
        raise NotADirectoryError(f"工程目录不存在: {root}")
    out_dir = root / subdir
    out_dir.mkdir(parents=True, exist_ok=True)
    existing, duplicates = _existing_drafts(out_dir)
    written: list[Path] = []
    for case in cases:
        if not isinstance(case, dict):
            continue
        data = logical_case_to_tc_dict(case, project_id=project_id, session=session)
        name = _safe_filename(str(data.get("name") or ""), str(data.get("case_key") or ""))
        lid = str(data["logical_case_id"])
        key = (str(data["project_id"]), lid)
        if key in duplicates:
            dups = duplicates[key]
            raise ValueError(f"同一逻辑用例存在两个本地文件，请先合并：{dups[0]}、{dups[1]}")
        path = existing.get(key, out_dir / name)
        if path.exists() and path != existing.get(key):
            suffix = hashlib.sha256((key[0] + "/" + (lid or data["automation_case_id"])).encode()).hexdigest()[:12]
            path = out_dir / f"{name[:-8]}-{suffix}.tc.yaml"
        if path.exists():
            old = yaml.safe_load(path.read_text(encoding="utf-8"))
            if not isinstance(old, dict) or (old.get("project_id") or "", old.get("logical_case_id")) != key:
                raise ValueError(f"导入路径冲突：{path}")
            for field in ("automation_case_id", "data_id"):
                if old.get(field):
                    data[field] = old[field]
            baseline = old.pop("import_content_sha256", "")
            current_hash = import_content_hash(old)
            if not baseline:
                candidates: list[dict[str, Any]] = [copy.deepcopy(data)]
                if "expected_results" not in old:
                    no_exp = copy.deepcopy(data)
                    no_exp.pop("expected_results", None)
                    candidates.append(no_exp)
                    candidates.append(_legacy_pre_expectation_variant(case, data))
                if not old.get("revision_id"):
                    candidates.extend(_strip_revision_id(c) for c in list(candidates))
                if not _has_platform_hint(old):
                    candidates.extend(_strip_platform_hint(c) for c in list(candidates))
                allowed_hashes = {import_content_hash(c) for c in candidates}
                if current_hash not in allowed_hashes:
                    raise ValueError(f"旧用例缺少可核对的导入版本，请先合并：{path}")
            elif baseline not in (current_hash, _digest(old)):
                raise ValueError(f"导入用例已有本地修改，请先合并：{path}")
            if baseline == current_hash and current_hash == import_content_hash(data):
                if lid:
                    ensure_empty_binding(root, lid, revision_id=data["revision_id"])
                written.append(path)
                continue
        data["import_content_sha256"] = import_content_hash(data)
        serializer.save_testcase(serializer.dict_to_testcase(data), str(path))
        if lid:
            existing[key] = path
        lid = str(data.get("logical_case_id") or "").strip()
        if lid:
            ensure_empty_binding(
                root, lid, revision_id=str(data.get("revision_id") or "")
            )
        written.append(path)
    return written
