"""根据用例 intent 步与工程 Binding 覆盖度判断 automation_status 细化态。"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any


def active_steps(data: dict[str, Any], *, include_mapping_placeholders: bool = False):
    """Yield enabled steps in every shell, including nested groups and condition bodies."""
    def walk(nodes, ancestors):
        if not isinstance(nodes, list) or id(nodes) in ancestors:
            return
        seen = ancestors | {id(nodes)}
        for node in nodes:
            if not isinstance(node, dict):
                continue
            if node.get("is_run") is False:
                # Legacy Inspector drafts use a disabled placeholder specifically to indicate missing mapping.
                if (include_mapping_placeholders and node.get("step") == "web_common_sleep"
                        and "mapping_required" in str(node.get("remark") or "")):
                    yield node
                continue
            yield node
            yield from walk(node.get("children") or node.get("steps"), seen)

    shells = data.get("shells")
    if isinstance(shells, dict):
        for shell in ("before", "case", "after", "fault"):
            yield from walk(shells.get(shell), set())


def binding_coverage(project_dir: str | Path, logical_case_id: str, data: dict[str, Any]) -> tuple[int, int]:
    from ..intent.bindings import load_binding

    total, ready, _ = binding_counts(logical_case_id, data, lambda lid: load_binding(project_dir, lid))
    return total, ready


def binding_counts(logical_case_id: str, data: dict[str, Any], read_binding: Callable[[str], dict]) -> tuple[int, int, int]:
    """Count enabled, confirmed and provisional steps using project or archive bindings."""
    from ..intent.bindings import binding_matches_intent, intent_signature
    from ..intent.resolve import normalize_channel

    total = ready = provisional = 0
    documents = {}
    for step in active_steps(data):
        if step.get("step") != "intent_act":
            continue
        total += 1
        params = step.get("params")
        if not isinstance(params, dict):
            continue
        lid = str(params.get("logical_case_id") or logical_case_id)
        if not lid:
            continue
        if lid not in documents:
            documents[lid] = read_binding(lid)
        doc = documents[lid]
        revision = str(data.get("revision_id") or params.get("revision_id") or "")
        if revision and params.get("revision_id") not in (None, "", revision):
            continue
        entries = doc.get("steps")
        entry = entries.get(str(params.get("intent_id") or "s1")) if isinstance(entries, dict) else None
        if (not isinstance(entry, dict) or not entry.get("keyword_id")
                or (revision and doc.get("revision_id") != revision)):
            continue
        signature = intent_signature(str(params.get("action") or "custom"), str(params.get("target") or ""),
                                     str(params.get("value") or ""), str(params.get("text") or ""),
                                     normalize_channel(str(params.get("channel") or "ui")))
        if binding_matches_intent(entry, revision, signature):
            if entry.get("provisional"):
                provisional += 1
            else:
                ready += 1
    return total, ready, provisional


def status_for_passed_case(
    *, tc_path: str, logical_case_id: str, project_dir: str | Path | None = None,
) -> str:
    from .case_trace import load_tc_yaml

    data = load_tc_yaml(str(tc_path))
    if not data:
        return "PENDING_VERIFY"
    root = Path(project_dir) if project_dir else Path(tc_path).resolve().parent
    if not project_dir and root.name in ("imported_logical", "testcases", "cases"):
        root = root.parent
    total, ready = binding_coverage(root, logical_case_id, data)
    return "EXECUTABLE" if ready == total else "BINDING_PARTIAL"


def enrich_failed_row_with_binding(
    row: dict[str, Any],
    *,
    project_dir: str | Path,
) -> dict[str, Any]:
    """为人审列表附加 heal_count / 候选摘要。"""
    from ..intent.bindings import load_binding

    out = dict(row)
    lid = str(out.get("logical_case_id") or "").strip()
    iid = str(out.get("intent_id") or "").strip()
    if not lid or not iid:
        return out
    doc = load_binding(project_dir, lid)
    steps = doc.get("steps") if isinstance(doc.get("steps"), dict) else {}
    entry = steps.get(iid) if isinstance(steps.get(iid), dict) else None
    if not entry:
        out.setdefault("heal_count", 0)
        out.setdefault("candidates_summary", "")
        return out
    out["heal_count"] = int(entry.get("heal_count") or 0)
    out["keyword_id"] = str(entry.get("keyword_id") or "")
    out["platform"] = str(entry.get("platform") or out.get("platform") or "")
    out["action"] = str(entry.get("action") or out.get("action") or "")
    out["value"] = str(entry.get("value") or out.get("value") or "")
    cands = entry.get("candidates") if isinstance(entry.get("candidates"), list) else []
    bits: list[str] = []
    for c in cands[:3]:
        if not isinstance(c, dict):
            continue
        loc = str(c.get("locator") or "")[:60]
        score = c.get("score")
        bits.append(f"{loc}({score})" if score is not None else loc)
    out["candidates_summary"] = "; ".join(bits)
    return out
