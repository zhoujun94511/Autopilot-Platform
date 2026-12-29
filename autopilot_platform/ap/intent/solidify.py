"""把已固化 Binding 的 Intent 步降级为确定性关键字步骤（roadmap D2）。"""

from __future__ import annotations

import os
import tempfile
from pathlib import Path
from typing import Any

# noinspection PyUnresolvedReferences
import yaml

from .bindings import binding_matches_intent, confirm_step_binding, intent_signature, list_stable_bindings, load_binding


def _scan_tc_yaml_cache(
    project_dir: str | Path,
) -> tuple[dict[str, list[Path]], dict[Path, dict[str, Any]]]:
    """一次扫描工程下所有 .tc.yaml/.tc.yml 并缓存解析结果，避免批量固化重复解析。"""
    root = Path(project_dir)
    lid_to_paths: dict[str, list[Path]] = {}
    yaml_cache: dict[Path, dict[str, Any]] = {}
    if not root.is_dir():
        return lid_to_paths, yaml_cache
    seen: set[Path] = set()
    for pattern in ("*.tc.yaml", "*.tc.yml"):
        for path in sorted(root.rglob(pattern)):
            if path in seen:
                continue
            seen.add(path)
            try:
                data = yaml.safe_load(path.read_text(encoding="utf-8"))
            except (OSError, TypeError, ValueError, UnicodeError, yaml.YAMLError):
                continue
            if not isinstance(data, dict):
                continue
            yaml_cache[path] = data
            lid = str(data.get("logical_case_id") or "").strip()
            if lid:
                lid_to_paths.setdefault(lid, []).append(path)
    return lid_to_paths, yaml_cache


def _atomic_write_yaml(path: Path, data: dict[str, Any]) -> None:
    dumped = yaml.safe_dump(data, allow_unicode=True, sort_keys=False)
    tmp = tempfile.NamedTemporaryFile(
        mode="w",
        dir=path.parent,
        encoding="utf-8",
        delete=False,
    )
    try:
        with tmp:
            tmp.write(dumped)
        os.replace(tmp.name, path)
    finally:
        Path(tmp.name).unlink(missing_ok=True)


def _find_tc_paths(project_dir: str | Path, logical_case_id: str) -> list[Path]:
    root = Path(project_dir)
    lid = (logical_case_id or "").strip()
    if not lid or not root.is_dir():
        return []
    lid_to_paths, _cache = _scan_tc_yaml_cache(root)
    return list(lid_to_paths.get(lid) or [])


def _stringify_params(params: dict[str, Any] | None) -> dict[str, str]:
    out: dict[str, str] = {}
    for k, v in (params or {}).items():
        if v is None:
            continue
        out[str(k)] = v if isinstance(v, str) else str(v)
    return out


def solidify_intent_step(
    project_dir: str | Path,
    logical_case_id: str,
    intent_id: str,
    *,
    confirm_binding: bool = True,
    dry_run: bool = False,
    _tc_index: dict[str, list[Path]] | None = None,
    _yaml_cache: dict[Path, dict[str, Any]] | None = None,
    _dirty_paths: set[Path] | None = None,
) -> dict[str, Any]:
    """将 ``intent_act`` 步替换为 Binding 中的 ``keyword_id`` + ``params``。

    - 保留原 comment；remark 追加 ``solidified:intent:{id}``
    - 仅当 Binding 已有 keyword_id 时成功
    - 返回 {ok, path, keyword_id, changed, message}
    """
    root = Path(project_dir)
    lid = (logical_case_id or "").strip()
    iid = (intent_id or "").strip() or "s1"
    if not lid:
        return {"ok": False, "message": "logical_case_id 为空"}

    doc = load_binding(root, lid)
    steps = doc["steps"]
    entry = steps.get(iid) if isinstance(steps.get(iid), dict) else None
    if not entry or not str(entry.get("keyword_id") or "").strip():
        return {
            "ok": False,
            "message": f"Binding 无可用 keyword_id: case={lid} intent={iid}",
        }
    kid = str(entry["keyword_id"]).strip()
    from ..keywords.registry import KeywordError
    from .risk import assert_intent_keyword_allowed
    from .resolve import normalize_channel

    try:
        assert_intent_keyword_allowed(kid)
    except (PermissionError, KeywordError) as exc:
        return {"ok": False, "keyword_id": kid, "message": str(exc)}

    raw_follow_ups = [
        f for f in (entry.get("follow_ups") or [])
        if isinstance(f, dict) and str(f.get("keyword_id") or "").strip()
    ]
    for fup in raw_follow_ups:
        fkid_chk = str(fup.get("keyword_id") or "").strip()
        try:
            assert_intent_keyword_allowed(fkid_chk)
        except (PermissionError, KeywordError) as exc:
            return {"ok": False, "keyword_id": fkid_chk, "message": str(exc)}

    params = _stringify_params(entry.get("params") if isinstance(entry.get("params"), dict) else {})

    paths = list(_tc_index.get(lid) or []) if _tc_index is not None else _find_tc_paths(root, lid)
    if not paths:
        return {"ok": False, "message": f"未找到 logical_case_id={lid} 的 .tc.yaml"}

    def _transform_step_list(step_list: list[Any], doc_rev: str) -> tuple[list[Any], bool]:
        local_touched = False
        out_steps: list[Any] = []
        for node in step_list:
            if not isinstance(node, dict):
                out_steps.append(node)
                continue
            for child_key in ("children", "steps"):
                child_nodes = node.get(child_key)
                if isinstance(child_nodes, list):
                    new_children, child_hit = _transform_step_list(child_nodes, doc_rev)
                    if child_hit:
                        node[child_key] = new_children
                        local_touched = True
            step_id = str(node.get("step") or node.get("keyword") or "").strip()
            p = node.get("params")
            if not isinstance(p, dict):
                out_steps.append(node)
                continue
            node_iid = str(p.get("intent_id") or "").strip()
            if step_id != "intent_act" or node_iid != iid:
                out_steps.append(node)
                continue
            revision = str(p.get("revision_id") or doc_rev or "")
            signature = intent_signature(
                str(p.get("action") or "custom"),
                str(p.get("target") or ""),
                str(p.get("value") or ""),
                str(p.get("text") or ""),
                normalize_channel(str(p.get("channel") or "ui")),
            )
            if not binding_matches_intent(entry, revision, signature):
                out_steps.append(node)
                continue
            expected_res = str(p.get("expected_result") or "").strip()
            remark = str(node.get("remark") or "")
            if "solidified:" not in remark:
                tag = f"solidified:intent:{iid}"
                node["remark"] = f"{remark}|{tag}" if remark else tag
            step_params = dict(params)
            if expected_res and not raw_follow_ups:
                step_params["expected_result"] = expected_res
            node["step"] = kid
            node["params"] = step_params
            if not str(node.get("comment") or "").strip():
                node["comment"] = str(p.get("text") or p.get("target") or iid)
            out_steps.append(node)
            for idx, follow_item in enumerate(raw_follow_ups):
                fkid = str(follow_item.get("keyword_id") or "").strip()
                fparams = _stringify_params(
                    follow_item.get("params") if isinstance(follow_item.get("params"), dict) else {}
                )
                if expected_res and idx == len(raw_follow_ups) - 1:
                    fparams["expected_result"] = expected_res
                fnode: dict[str, Any] = {
                    "step": fkid,
                    "comment": f"{node['comment']} [check {idx + 1}]",
                    "remark": f"solidified:intent:{iid}:followup:{idx + 1}",
                    "params": fparams,
                }
                if node.get("is_run") is False:
                    fnode["is_run"] = False
                out_steps.append(fnode)
            local_touched = True
        return out_steps, local_touched

    changed_paths: list[str] = []
    for path in paths:
        if _yaml_cache is not None and path in _yaml_cache:
            data = _yaml_cache[path]
        else:
            try:
                data = yaml.safe_load(path.read_text(encoding="utf-8"))
            except (OSError, TypeError, ValueError, UnicodeError, yaml.YAMLError) as exc:
                return {"ok": False, "message": f"读取失败 {path}: {exc}"}
            if _yaml_cache is not None and isinstance(data, dict):
                _yaml_cache[path] = data
        if not isinstance(data, dict):
            continue
        shells = data.get("shells")
        if not isinstance(shells, dict):
            continue
        touched = False
        doc_rev = str(data.get("revision_id") or "")
        for shell_name in ("before", "case", "after", "fault"):
            shell_steps = shells.get(shell_name)
            if not isinstance(shell_steps, list):
                continue
            new_shell_steps, shell_hit = _transform_step_list(shell_steps, doc_rev)
            if shell_hit:
                shells[shell_name] = new_shell_steps
                touched = True
        if not touched:
            continue
        if dry_run:
            changed_paths.append(str(path))
            continue
        if _dirty_paths is not None:
            _dirty_paths.add(path)
        else:
            _atomic_write_yaml(path, data)
        changed_paths.append(str(path))

    if not changed_paths:
        return {
            "ok": False,
            "keyword_id": kid,
            "message": f"用例中未找到 intent_act intent_id={iid}",
        }

    if confirm_binding and not dry_run:
        confirm_step_binding(root, lid, iid)

    return {
        "ok": True,
        "keyword_id": kid,
        "params": params,
        "paths": changed_paths,
        "changed": len(changed_paths),
        "dry_run": dry_run,
        "message": f"已固化 {len(changed_paths)} 个用例文件 → {kid}",
    }


def solidify_stable(
    project_dir: str | Path,
    *,
    min_streak: int = 3,
    dry_run: bool = False,
    confirm_binding: bool = True,
) -> dict[str, Any]:
    """批量固化 success_streak 达到阈值的 Intent 步（单次扫描并缓存 YAML）。"""

    root = Path(project_dir)
    candidates = list_stable_bindings(root, min_streak=min_streak)
    tc_index, yaml_cache = _scan_tc_yaml_cache(root) if candidates else ({}, {})
    dirty_paths: set[Path] = set()
    results: list[dict[str, Any]] = []
    ok_n = 0
    for item in candidates:
        out = solidify_intent_step(
            root,
            str(item["logical_case_id"]),
            str(item["intent_id"]),
            confirm_binding=confirm_binding,
            dry_run=dry_run,
            _tc_index=tc_index,
            _yaml_cache=yaml_cache,
            _dirty_paths=dirty_paths,
        )
        results.append({**item, **out})
        if out.get("ok"):
            ok_n += 1
    if not dry_run:
        for path in dirty_paths:
            data = yaml_cache.get(path)
            if isinstance(data, dict):
                _atomic_write_yaml(path, data)
    return {
        "ok": ok_n > 0 or not candidates,
        "min_streak": int(min_streak or 3),
        "candidates": len(candidates),
        "solidified": ok_n,
        "dry_run": dry_run,
        "results": results,
        "message": f"稳定步 {len(candidates)}，成功固化 {ok_n}",
    }
