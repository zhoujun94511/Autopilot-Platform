"""APPROVED 逻辑用例 → 创建批跑 Job 的最小桥。

前提：制品已由 IDE 打包上传，且 case 文件 / manifest.case_index 含 logical_case_id。
仅允许 review_status=APPROVED 的用例入队。
入口解析优先用本机解压目录；解压缺失时回退扫描制品 zip。
"""
from __future__ import annotations
import json
import zipfile
from pathlib import Path
from typing import Any
from sqlalchemy import select
from sqlalchemy.orm import Session
from autopilot_platform.core.entries import entry_kind, list_runnable_entries, norm_rel, strip_zip_arcroot
from autopilot_platform.core.schemas import JobCreate, JobOut
from autopilot_platform.platform.design.design_models import LogicalCaseRow
from autopilot_platform.platform.design.design_schemas import LogicalCaseEnqueueJobIn
from autopilot_platform.platform.core.models import ArtifactRow, db_get
from autopilot_platform.platform.services.execution.jobs.creation import create_job
from autopilot_platform.platform.artifacts.artifact_manifest import find_manifest_path

def _load_manifest(extract_root: str) -> dict[str, Any] | None:
    path = find_manifest_path(extract_root or '')
    if path is None or not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding='utf-8'))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return None
    return data if isinstance(data, dict) else None

def _artifact_zip_path(art: ArtifactRow) -> str:
    stored = str(getattr(art, "stored_path", "") or "").strip()
    if not stored:
        return ""
    try:
        from autopilot_platform.platform.artifacts.storage import get_artifact_store

        path = get_artifact_store().resolve_zip_path(stored)
    except (OSError, FileNotFoundError, RuntimeError, ValueError, TypeError):
        return ""
    return str(path) if path and path.is_file() else ""


def _zip_rel_map(zf: zipfile.ZipFile) -> dict[str, str]:
    members = [n for n in zf.namelist() if n and not str(n).endswith("/")]
    rels = strip_zip_arcroot(members)
    out: dict[str, str] = {}
    if len(rels) == len(members):
        for member, rel in zip(members, rels):
            key = norm_rel(rel)
            if key:
                out[key] = member
        return out
    prefix = ""
    if members and rels:
        m0 = norm_rel(members[0])
        r0 = norm_rel(rels[0])
        if r0 and m0.endswith(r0):
            prefix = m0[: -len(r0)]
    for member in members:
        nm = norm_rel(member)
        rel = nm[len(prefix) :] if prefix and nm.startswith(prefix) else nm
        rel = rel.lstrip("/")
        if rel:
            out[rel] = member
    return out


def _load_manifest_from_zip(zip_path: str) -> dict[str, Any] | None:
    try:
        with zipfile.ZipFile(zip_path, "r") as zf:
            rel_map = _zip_rel_map(zf)
            for cand in ("manifest.json", "ArtifactManifest.json", "META/manifest.json"):
                member = rel_map.get(cand)
                if not member:
                    continue
                data = json.loads(zf.read(member).decode("utf-8"))
                return data if isinstance(data, dict) else None
    except (OSError, UnicodeDecodeError, json.JSONDecodeError, zipfile.BadZipFile, ValueError):
        return None
    return None


class AmbiguousEntries(ValueError):
    def __init__(self, choices: dict[str, list[str]]):
        super().__init__("请选择执行入口；无修订的旧入口只记录任务结果")
        self.choices = choices


def _normalize_channel(channel: str | None) -> str:
    """Zero-dependency channel normalization (avoids importing ap.intent.resolve -> selenium)."""
    ch = (channel or "ui").strip().lower()
    if ch in ("ui", "http", "auto"):
        return ch
    return "ui"


def _binding_counts(logical_case_id: str, data: dict[str, Any], read_binding) -> tuple[int, int, int]:
    """Count enabled, confirmed, and provisional intent steps without pulling in selenium."""
    from autopilot_platform.ap.intent.bindings import binding_matches_intent, intent_signature
    from autopilot_platform.ap.mgmt.binding_coverage import active_steps

    total = ready = provisional = 0
    documents: dict[str, dict[str, Any]] = {}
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
        if (
            not isinstance(entry, dict)
            or not entry.get("keyword_id")
            or (revision and doc.get("revision_id") != revision)
        ):
            continue
        signature = intent_signature(
            str(params.get("action") or "custom"),
            str(params.get("target") or ""),
            str(params.get("value") or ""),
            str(params.get("text") or ""),
            _normalize_channel(str(params.get("channel") or "ui")),
        )
        if binding_matches_intent(entry, revision, signature):
            if entry.get("provisional"):
                provisional += 1
            else:
                ready += 1
    return total, ready, provisional


def _binding_warning(read, names, case, data):
    def read_binding(lid):
        path = f'bindings/{lid}.json'
        try:
            doc = json.loads(read(path)) if path in names else {}
        except (ValueError, UnicodeError):
            return {}
        return doc if isinstance(doc, dict) else {}

    if not isinstance(data.get('shells'), dict):
        # Older manifests and legacy case formats carry no executable step metadata.
        nodes = []
        for step in case.intent_steps:
            if isinstance(step, dict) and step.get('id'):
                nodes.append({'step': 'intent_act', 'params': {**step, 'intent_id': step['id']}})
        data = {'revision_id': case.revision_id, 'shells': {'case': nodes}}
    total, stable, provisional = _binding_counts(case.id, data, read_binding)
    if stable == total:
        return ''
    return (f'{case.title}：Binding 已绑定 {stable}/{total} 步，'
            f'临时绑定 {provisional} 步，待解析 {total - stable - provisional} 步')


def _inspect_files(names, read, manifest, cases, choices):
    try:
        import yaml
    except ImportError:
        yaml = None  # Standalone Platform installs can resolve manifest-only artifacts.

    indexed = {}
    for item in (manifest or {}).get('case_index') or []:
        if isinstance(item, dict) and item.get('logical_case_id'):
            indexed[norm_rel(str(item.get('relative_path') or ''))] = item
    documents = {}
    entries: dict[str, dict[str, str]] = {cid: {} for cid in cases}
    for path in sorted(names):
        if entry_kind(path) != 'case':
            continue
        item = indexed.get(path, {})
        doc = {}
        if yaml and path.lower().endswith(('.yaml', '.yml')):
            try:
                parsed = yaml.safe_load(read(path))
                doc = parsed if isinstance(parsed, dict) else {}
            except (yaml.YAMLError, UnicodeError) as exc:
                if item.get('logical_case_id') in cases:
                    raise ValueError(f'用例文件无法解析：{path}') from exc
                continue
        cid = str(doc.get('logical_case_id') or item.get('logical_case_id') or '')
        if cid not in cases and item.get('logical_case_id') not in cases:
            continue
        if item.get('logical_case_id') and item['logical_case_id'] != cid:
            raise ValueError(f'清单与用例的 logical_case_id 不一致：{path}')
        revision = str(doc.get('revision_id') or item.get('revision_id') or '')
        if item.get('revision_id') and revision != item['revision_id']:
            raise ValueError(f'清单与用例的修订版本不一致：{path}')
        entries[cid][path] = revision
        documents[path] = doc

    selected = []
    pinned = {}
    warnings = []
    ambiguous = {}
    if set(choices) - set(cases):
        raise ValueError('显式指定的入口不属于本次用例')
    for cid, case in cases.items():
        available = entries[cid]
        if not available:
            raise ValueError(f'制品中找不到 logical_case_id 的入口：{cid}')
        matches = [path for path, revision in available.items() if revision == case.revision_id and revision]
        legacy = not matches
        if legacy:
            matches = [path for path, revision in available.items() if not revision]
        if not matches:
            raise ValueError(f'{case.title}：制品中缺少当前修订的用例，请在 IDE 重新导入并打包')
        if cid in choices:
            if choices[cid] not in matches:
                raise ValueError(f'{case.title}：所选入口不匹配当前修订')
            path = choices[cid]
        elif len(matches) == 1 and not (legacy and case.requires_versioned_evidence):
            path = matches[0]
        else:
            ambiguous[cid] = matches
            continue
        selected.append(path)
        pinned[cid] = available[path]
        if legacy:
            warnings.append(f'{case.title}：旧制品入口未记录修订，本次结果仅保存在任务报告中')

        warning = _binding_warning(read, names, case, documents[path])
        if warning:
            warnings.append(warning)
    if ambiguous:
        raise AmbiguousEntries(ambiguous)
    return selected, warnings, pinned


def _artifact_entries(art, rows, choices):
    cases = {row.id: row for row in rows}
    extract = art.extract_path or ''
    if extract and Path(extract).is_dir():
        root = Path(extract).resolve()
        manifest_path = find_manifest_path(extract)
        manifest = _load_manifest(extract)
        if manifest_path:
            root = manifest_path.parent
            if root.name == 'META':
                root = root.parent
        names = {item['path'] for item in list_runnable_entries(str(root))}
        bind_dir = root / 'bindings'
        if bind_dir.is_dir():
            names.update(p.relative_to(root).as_posix() for p in bind_dir.glob('*.json'))
        def read_local(path):
            target = (root / path).resolve()
            if not target.is_relative_to(root.resolve()):
                raise ValueError('用例入口超出制品目录')
            return target.read_bytes()
        return _inspect_files(names, read_local, manifest, cases, choices)
    zip_path = _artifact_zip_path(art)
    if not zip_path:
        raise ValueError('制品无法解析用例入口（解压目录与 zip 均不可用）')
    with zipfile.ZipFile(zip_path) as archive:
        names = _zip_rel_map(archive)
        manifest = _load_manifest_from_zip(zip_path)
        return _inspect_files(set(names), lambda p: archive.read(names[p]), manifest, cases, choices)


def enqueue_approved_cases_job(db: Session, body: LogicalCaseEnqueueJobIn, auth) -> JobOut:
    pid = (body.project_id or '').strip()
    if not pid:
        raise ValueError('project_id 必填')
    aid = (body.artifact_id or '').strip()
    if not aid:
        raise ValueError('artifact_id 必填（APPROVED 用例需经 IDE 打包制品后批跑）')
    ids = [str(x).strip() for x in body.logical_case_ids or [] if str(x).strip()]
    if ids:
        rows = []
        for cid in ids:
            row = db_get(db, LogicalCaseRow, cid)
            if row is None:
                raise LookupError(f'逻辑用例不存在: {cid}')
            if str(row.project_id or '').strip() != pid:
                raise PermissionError(f'用例 {cid} 不属于项目 {pid}')
            if str(row.review_status or '') != 'APPROVED':
                raise ValueError(f'用例 {cid} 未 APPROVED（当前 {row.review_status}）')
            rows.append(row)
    else:
        rows = list(db.scalars(select(LogicalCaseRow).where(LogicalCaseRow.project_id == pid, LogicalCaseRow.review_status == 'APPROVED')).all())
        if not rows:
            raise ValueError('项目内无 APPROVED 逻辑用例')
        ids = [str(r.id) for r in rows]
    art = db_get(db, ArtifactRow, aid)
    if art is None:
        raise LookupError(f'制品不存在: {aid}')
    from autopilot_platform.platform.authz.acl import assert_can_access_resource
    assert_can_access_resource(db, auth, resource_type="artifact", resource_id=aid,
                               project_id=art.project_id or "", owner_username=art.uploaded_by or "")
    art_pid = str(art.project_id or '').strip()
    if art_pid and art_pid != pid:
        raise PermissionError(f'制品属于项目 {art_pid}，不能跨项目提交到项目 {pid}')
    entry_paths, readiness_warnings, pinned = _artifact_entries(art, rows, body.entry_paths_by_case)
    plat = (body.platform or 'android').strip() or 'android'
    job_body = JobCreate(name=(body.name or '').strip() or f'approved-{pid[:8]}', artifact_id=aid, app_build_id=(body.app_build_id or '').strip() or None, project_id=pid, platform=plat, web_engine=getattr(body, 'web_engine', None) or 'selenium', backend_mode=getattr(body, 'backend_mode', None) or 'auto', wda_bundle=getattr(body, 'wda_bundle', None) or '', parallel=bool(getattr(body, 'parallel', False)), parallel_workers=int(getattr(body, 'parallel_workers', 0) or 0), device_udids=list(body.device_udids or []), entry_paths=entry_paths, preferred_runner_id=body.preferred_runner_id or None, webhook_url=body.webhook_url or '')
    out = create_job(db, job_body, auth=auth, design_case_revisions=pinned)
    merged = [*(out.warnings or []), *readiness_warnings]
    if merged:
        # 去重保序
        seen: set[str] = set()
        uniq: list[str] = []
        for w in merged:
            s = str(w or "").strip()
            if s and s not in seen:
                seen.add(s)
                uniq.append(s)
        try:
            return out.model_copy(update={'warnings': uniq})
        except AttributeError:
            data = out.model_dump()
            data['warnings'] = uniq
            return JobOut(**data)
    return out
