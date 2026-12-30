"""IntentRuntime：Binding 命中 → 解析 → 自愈 → 调用现有关键字。"""

from __future__ import annotations

import logging
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from functools import partial
from typing import Any

from ..keywords.registry import REGISTRY, KeywordError, LocatorLookupError
from .bindings import (
    binding_matches_intent,
    intent_signature,
    confirm_step_binding,
    note_step_run,
    load_binding,
    rollback_step_binding,
    upsert_step_binding,
)
from .config import heal_budget_ms, heal_candidate_timeout_ms
from .fingerprint import find_fingerprint_candidates, match_element_for_locator
from .heal_attr import classify_intent_failure
from .resolve import detect_platform, effective_channel, normalize_channel, resolve_candidates
from .risk import assert_intent_keyword_allowed
from .ui_context import collect_ui_elements

log = logging.getLogger(__name__)
MAX_HEAL_TRIES = 3


# A locator failure proves that these single-target actions never reached their dispatch.
_LOOKUP_FIRST_ACTIONS = {
    "web_element_click", "web_element_text_input", "mobile_element_click",
    "mobile_element_text_input", "mobile_element_swipe",
}


class _RetryCandidate(KeywordError):
    """A read-only check or a candidate which failed before the action was issued."""


def _is_verification(keyword_id: str) -> bool:
    return keyword_id.startswith(("web_verify_", "mobile_verify_", "http_assert_", "assert_"))


@contextmanager
def _record_binding(case_id: str, step_id: str):
    """Bookkeeping failures must never dispatch a successful business action again."""
    try:
        yield
    except (OSError, ValueError, TypeError) as exc:
        log.warning("Binding %s/%s could not be saved: %s", case_id, step_id, exc)



def _is_assert_action(action: str) -> bool:
    return (action or "").strip().lower() in {"assert", "verify", "expect", "check"}


def _strategy_from_resolver(resolver: str, *, healing: bool) -> str:
    r = (resolver or "").strip().lower()
    if r.startswith("vision"):
        return r
    if r == "fingerprint":
        return "fingerprint"
    if healing:
        return "heal"
    if r in {
        "heuristic",
        "accessibility",
        "dom",
        "cache",
        "http_heuristic",
        "http_cache",
    }:
        return r
    return r or "heuristic"


@dataclass
class IntentOutcome:
    intent_id: str
    binding_hit: str  # cache | resolved | healed | failed | rolled_back
    heal_applied: bool = False
    keyword_id: str = ""
    message: str = ""
    fail_reason: str = ""
    fail_reason_label: str = ""
    rolled_back: bool = False
    resolve_strategy: str = ""
    candidate_count: int = 0
    perception_platform: str = ""
    perception_element_count: int = 0
    perception_used_screenshot: bool = False
    latency_ms: int = 0
    vision_tokens: int = 0
    verification_status: str = ""  # passed | failed | skipped | missing
    extra: dict[str, Any] = field(default_factory=dict)


class IntentRuntime:
    def __init__(self, ctx: Any) -> None:
        self.ctx = ctx

    def _project_dir(self) -> str:
        return str(self.ctx.get_var("__project_path__") or "").strip() or "."

    def _logical_case_id(self) -> str:
        return str(
            self.ctx.get_var("__logical_case_id__")
            or self.ctx.get_var("logical_case_id")
            or ""
        ).strip()

    def _invoke(self, keyword_id: str, params: dict[str, Any]) -> None:

        kwdef = REGISTRY.get(keyword_id)
        if kwdef is None:
            raise _RetryCandidate(f"意图解析到未知关键字: {keyword_id}")
        import inspect as _inspect

        resolved: dict[str, Any] = {}
        for k, v in (params or {}).items():
            if isinstance(v, str):
                resolved[k] = self.ctx.resolve(v)
            else:
                resolved[k] = v
        sig = _inspect.signature(kwdef.func)
        accepts_varkw = any(
            p.kind == _inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
        )
        if not accepts_varkw:
            accepted = set(sig.parameters.keys()) - {"ctx"}
            resolved = {k: v for k, v in resolved.items() if k in accepted}
        kwdef.func(self.ctx, **resolved)

    def _dispatch_candidate(
        self, keyword_id: str, params: dict[str, Any], strategy: str,
        *, iid: str, plat: str, t0: float, count: int = 1,
    ) -> None:
        assert_intent_keyword_allowed(keyword_id, source="intent")
        try:
            self._invoke(keyword_id, params)
        except _RetryCandidate:
            raise
        except Exception as exc:  # noqa: BLE001  drivers use different exception hierarchies
            if (_is_verification(keyword_id) or keyword_id in {"http_get", "http_head", "http_options", "web_common_sleep"}
                    or (keyword_id in _LOOKUP_FIRST_ACTIONS and isinstance(exc, LocatorLookupError))):
                raise _RetryCandidate(str(exc)) from exc
            # A timeout or disconnect may arrive after the target applied the action.
            message = f"{keyword_id} 执行结果未确认，已停止自动重试。请先检查操作后的业务状态（{type(exc).__name__}）。"
            out = IntentOutcome(intent_id=iid, keyword_id=keyword_id, binding_hit="failed",
                                fail_reason="dispatch_outcome_unknown", fail_reason_label="执行结果未确认",
                                message=message)
            self._fill_trace(out, plat=plat, t0=t0, candidate_count=count, resolve_strategy=strategy,
                             success=False)
            self._publish_meta(out)
            raise KeywordError(message) from exc

    @staticmethod
    def _ui_action_matches(action: str, platform: str, keyword_id: str) -> bool:
        if _is_assert_action(action):
            return _is_verification(keyword_id)
        if action == "open" and platform in ("android", "ios"):
            return keyword_id != "web_common_sleep"
        return True

    @staticmethod
    def _cache_matches(cached: dict[str, Any] | None, *, channel: str, ui_plat: str) -> bool:
        if not isinstance(cached, dict) or not cached.get("keyword_id"):
            return False
        if channel == "http":
            cch = str(cached.get("channel") or "").strip().lower()
            plat = str(cached.get("platform") or "").strip().lower()
            return cch == "http" or plat == "http" or str(
                cached.get("keyword_id") or ""
            ).startswith("http_")
        # ui：要求 platform 与当前 UI 平台一致，且非纯 HTTP Binding
        cch = str(cached.get("channel") or "").strip().lower()
        plat = str(cached.get("platform") or "").strip().lower()
        if cch == "http" or plat == "http":
            return False
        return plat == ui_plat

    @staticmethod
    def _with_short_timeout(params: dict[str, Any], timeout_ms: int) -> dict[str, Any]:
        out = dict(params or {})
        # 多数查找类关键字认 timeout（毫秒字符串）
        out["timeout"] = str(timeout_ms)
        return out

    def _vision_tokens(self) -> int:
        raw = self.ctx.get_var("__last_vision_usage__")
        if not isinstance(raw, dict):
            return 0
        try:
            return max(0, int(raw.get("total_tokens") or 0))
        except (TypeError, ValueError):
            return 0

    def _perception_snapshot(self, plat: str) -> tuple[int, bool]:
        """尽量轻量：优先读上下文已有摘要，避免二次全量采集。"""
        count = 0
        raw_n = self.ctx.get_var("__last_ui_elements_count__")
        if raw_n is not None:
            try:
                count = max(0, int(raw_n))
            except (TypeError, ValueError):
                count = 0
        if count <= 0:
            elems = self.ctx.get_var("__last_ui_elements__")
            if isinstance(elems, list):
                count = len(elems)
        shot = bool(self.ctx.get_var("__last_vision_used_screenshot__"))
        _ = plat
        return count, shot

    def _fill_trace(
        self,
        out: IntentOutcome,
        *,
        plat: str,
        t0: float,
        candidate_count: int = 0,
        resolve_strategy: str = "",
        used_screenshot: bool | None = None,
        action: str = "",
        success: bool = True,
    ) -> IntentOutcome:
        el_count, shot_ctx = self._perception_snapshot(plat)
        out.perception_platform = plat
        out.perception_element_count = el_count
        out.perception_used_screenshot = (
            bool(used_screenshot) if used_screenshot is not None else shot_ctx
        )
        out.candidate_count = max(0, int(candidate_count))
        out.resolve_strategy = resolve_strategy or out.resolve_strategy
        out.latency_ms = max(0, int((time.monotonic() - t0) * 1000))
        out.vision_tokens = self._vision_tokens()
        if out.binding_hit == "failed":
            out.verification_status = out.verification_status or "skipped"
        elif success and _is_verification(out.keyword_id):
            out.verification_status = "passed"
        elif success:
            # 非断言动作：缺独立验证点时软标记（不改变 PASS）
            out.verification_status = out.verification_status or "missing"
        else:
            out.verification_status = "failed" if _is_assert_action(action) else "skipped"
        return out

    def _run_http(
        self,
        *,
        iid: str,
        lid: str,
        action: str,
        target: str,
        value: str,
        text: str,
        revision_id: str,
        project_dir: str,
        cached: dict[str, Any] | None,
        signature: str,
        intent_blob: str,
        t0: float,
    ) -> IntentOutcome:
        """HTTP 通道：Binding cache → 启发式候选 → follow_ups → upsert。"""
        plat = "http"
        dispatch = partial(self._dispatch_candidate, iid=iid, plat=plat, t0=t0)

        def _fail_http(
            msg: str,
            *,
            had_candidates: bool,
            fail_errors: list[str] | None = None,
            verification: str = "",
        ) -> None:
            attr = classify_intent_failure(
                fail_errors,
                message=msg,
                had_candidates=had_candidates,
                intent_text=intent_blob,
                channel="http",
            )
            fail_out = IntentOutcome(
                intent_id=iid,
                binding_hit="failed",
                message=attr["detail"],
                fail_reason=attr["code"],
                fail_reason_label=attr["label"],
            )
            fail_out.verification_status = verification
            self._fill_trace(
                fail_out,
                plat=plat,
                t0=t0,
                candidate_count=len(fail_errors or []) if had_candidates else 0,
                resolve_strategy="http_heuristic",
                action=action,
                success=False,
            )
            self._publish_meta(fail_out)
            raise KeywordError(fail_out.message)

        def finish_request(candidate: dict[str, Any], hit: str, strategy: str, count: int) -> IntentOutcome:
            primary_kid = str(candidate["keyword_id"])
            verified = _is_verification(primary_kid)
            for step in candidate.get("follow_ups") or []:
                if not isinstance(step, dict) or not step.get("keyword_id"):
                    continue
                check = str(step["keyword_id"])
                try:
                    dispatch(check, dict(step.get("params") or {}), strategy, count=count)
                except _RetryCandidate as exc:
                    # The HTTP action already ran. A failing check is terminal for this request.
                    _fail_http(str(exc), had_candidates=True, fail_errors=[str(exc)],
                               verification="failed" if _is_verification(check) else "skipped")
                verified = verified or _is_verification(check)
            if _is_assert_action(action) and not verified:
                _fail_http("HTTP 断言缺少实际校验步骤", had_candidates=True, verification="missing")
            out = IntentOutcome(intent_id=iid, binding_hit=hit, keyword_id=primary_kid,
                                rolled_back=hit == "rolled_back")
            self._fill_trace(out, plat=plat, t0=t0, candidate_count=count,
                             resolve_strategy=strategy, action=action)
            if verified:
                out.verification_status = "passed"
            self._publish_meta(out)
            return out

        if cached and self._cache_matches(cached, channel="http", ui_plat=""):
            try:
                dispatch(str(cached["keyword_id"]), dict(cached.get("params") or {}), "http_cache")
            except _RetryCandidate as exc:
                with _record_binding(lid, iid):
                    note_step_run(project_dir, lid, iid, success=False)
                previous = cached.get("previous")
                if cached.get("provisional") and isinstance(previous, dict) and binding_matches_intent(previous, revision_id, signature):
                    rolled = rollback_step_binding(project_dir, lid, iid, reason=str(exc)[:240])
                    if rolled:
                        try:
                            dispatch(str(rolled["keyword_id"]), dict(rolled.get("params") or {}), "rolled_back")
                        except _RetryCandidate:
                            pass
                        else:
                            return finish_request(rolled, "rolled_back", "rolled_back", 1)
            else:
                try:
                    outcome = finish_request(cached, "cache", "http_cache", 1)
                except KeywordError as exc:
                    with _record_binding(lid, iid):
                        note_step_run(project_dir, lid, iid, success=False)
                    previous = cached.get("previous")
                    if cached.get("provisional") and isinstance(previous, dict) and binding_matches_intent(previous, revision_id, signature):
                        rollback_step_binding(project_dir, lid, iid, reason=str(exc)[:240])
                    raise
                with _record_binding(lid, iid):
                    if cached.get("provisional"):
                        confirm_step_binding(project_dir, lid, iid)
                    note_step_run(project_dir, lid, iid, success=True, signature=signature)
                return outcome

        act = (action or "custom").strip().lower()
        tgt = target or text
        risk_blocked: list[str] = []
        candidates = resolve_candidates(
            action=act,
            target=tgt,
            value=value,
            platform=plat,
            ctx=self.ctx,
            channel="http",
            text=text,
            blocked_out=risk_blocked,
        )
        if not candidates:
            if risk_blocked:
                # 唯一候选被风险闸门拦掉时，报风险原因而不是含糊的“解析失败”

                assert_intent_keyword_allowed(risk_blocked[0], source="intent_http")
            _fail_http(
                f"无法解析 HTTP 意图: {text or target or iid}",
                had_candidates=False,
            )

        attempt_errors: list[str] = []
        for cand in candidates:
            if not isinstance(cand, dict):
                continue
            kid = str(cand.get("keyword_id") or "").strip()
            params = dict(cand.get("params") or {})
            if not kid:
                continue
            try:
                dispatch(kid, params, "http_heuristic", count=len(candidates))
            except _RetryCandidate as exc:
                attempt_errors.append(f"{kid}: {exc}")
                continue
            outcome = finish_request(cand, "resolved", "http_heuristic", len(candidates))
            if lid:
                with _record_binding(lid, iid):
                    upsert_step_binding(
                        project_dir, lid, iid, platform="http", keyword_id=kid,
                        params=params, candidates=candidates,
                        resolver=str(cand.get("resolver") or "http_heuristic"),
                        revision_id=revision_id, signature=signature, channel="http",
                        method=str(cand.get("method") or ""),
                        path=str(cand.get("path") or params.get("url") or ""),
                        assert_spec=cand.get("assert"), follow_ups=cand.get("follow_ups") or [],
                    )
            return outcome

        _fail_http(
            "; ".join(attempt_errors[:3]) or f"HTTP 意图执行失败: {text or target}",
            had_candidates=True,
            fail_errors=attempt_errors,
        )
        raise AssertionError("unreachable")  # pragma: no cover

    def run(
        self,
        *,
        intent_id: str,
        action: str,
        target: str = "",
        value: str = "",
        text: str = "",
        logical_case_id: str = "",
        revision_id: str = "",
        channel: str = "ui",
    ) -> IntentOutcome:

        iid = (intent_id or "").strip() or "s1"
        lid = (logical_case_id or self._logical_case_id()).strip()
        plat = detect_platform(self.ctx)
        project_dir = self._project_dir()
        doc = load_binding(project_dir, lid) if lid else {"steps": {}}
        steps = doc["steps"]
        cached = steps.get(iid) if isinstance(steps.get(iid), dict) else None
        signature = intent_signature(action, target, value, text, normalize_channel(channel))
        if cached and not binding_matches_intent(cached, revision_id, signature):
            cached = None
        budget_ms = heal_budget_ms()
        cand_timeout = heal_candidate_timeout_ms()
        t0 = time.monotonic()
        intent_blob = " ".join(
            x for x in (text, action, target, value) if x
        ).strip()
        eff = effective_channel(
            normalize_channel(channel),
            cached=cached,
            intent_text=intent_blob,
            action=action,
            target=target,
            value=value,
        )
        if eff == "http":
            return self._run_http(
                iid=iid,
                lid=lid,
                action=action,
                target=target,
                value=value,
                text=text,
                revision_id=revision_id,
                project_dir=project_dir,
                cached=cached,
                signature=signature,
                intent_blob=intent_blob,
                t0=t0,
            )

        if cached and not self._ui_action_matches(action, plat, str(cached.get("keyword_id") or "")):
            cached = None
        dispatch = partial(self._dispatch_candidate, iid=iid, plat=plat, t0=t0)
        # 1) cache
        if cached and self._cache_matches(cached, channel="ui", ui_plat=plat):
            try:
                dispatch(str(cached["keyword_id"]), dict(cached.get("params") or {}), "cache")
            except _RetryCandidate as cache_exc:
                if lid:
                    with _record_binding(lid, iid):
                        note_step_run(project_dir, lid, iid, success=False)
                # 误愈：provisional 缓存失败 → 回滚上一版再试一次
                previous = cached.get("previous")
                if (lid and cached.get("provisional") and isinstance(previous, dict)
                        and binding_matches_intent(previous, revision_id, signature)
                        and self._ui_action_matches(action, plat, str(previous.get("keyword_id") or ""))):
                    rolled = rollback_step_binding(
                        project_dir,
                        lid,
                        iid,
                        reason=str(cache_exc)[:240],
                    )
                    if rolled and rolled.get("keyword_id"):
                        try:
                            dispatch(
                                str(rolled["keyword_id"]),
                                dict(rolled.get("params") or {}), "rolled_back",
                            )
                            out = IntentOutcome(
                                intent_id=iid,
                                binding_hit="rolled_back",
                                keyword_id=str(rolled["keyword_id"]),
                                rolled_back=True,
                                message="误愈已回滚并采用上一版 Binding",
                            )
                            self._fill_trace(
                                out,
                                plat=plat,
                                t0=t0,
                                candidate_count=1,
                                resolve_strategy="rolled_back",
                                action=action,
                                success=True,
                            )
                            self._publish_meta(out)
                            return out
                        except _RetryCandidate:
                            pass
                # fall through to heal / resolve
                cached = load_binding(project_dir, lid).get("steps", {}).get(iid) if lid else cached
                if not isinstance(cached, dict) or not binding_matches_intent(cached, revision_id, signature):
                    cached = None
            else:
                with _record_binding(lid, iid):
                    if lid and cached.get("provisional"):
                        confirm_step_binding(project_dir, lid, iid)
                    if lid:
                        note_step_run(project_dir, lid, iid, success=True, signature=signature)
                out = IntentOutcome(
                    intent_id=iid,
                    binding_hit="cache",
                    keyword_id=str(cached["keyword_id"]),
                )
                self._fill_trace(
                    out,
                    plat=plat,
                    t0=t0,
                    candidate_count=1,
                    resolve_strategy="cache",
                    action=action,
                    success=True,
                )
                self._publish_meta(out)
                return out

        # 自愈预算从「开始换候选」起算，不把 cache 失败耗时算进去
        heal_t0 = time.monotonic()
        act = (action or "custom").strip().lower()
        tgt = target or text
        failed_loc = str((cached.get("params") or {}).get("locator") or "") if cached else ""

        errors: list[str] = []
        verifier_failed = False
        heal_count = int((cached or {}).get("heal_count") or 0)
        tried: set[str] = set()
        budget_exhausted = False
        vision_shot_used = False
        live_elements_cache: list[dict[str, Any]] | None = None

        def _elapsed_ms() -> int:
            return int((time.monotonic() - heal_t0) * 1000)

        def _get_live_elements() -> list[dict[str, Any]]:
            nonlocal live_elements_cache
            if live_elements_cache is not None:
                return live_elements_cache
            try:
                elems = collect_ui_elements(self.ctx, platform=plat)
            except (AttributeError, OSError, RuntimeError, TypeError, ValueError):
                elems = []
            live_elements_cache = elems if isinstance(elems, list) else []
            if live_elements_cache:
                self.ctx.set_var("__last_ui_elements_count__", len(live_elements_cache))
            return live_elements_cache

        def _attempt(cands: list[dict[str, Any]], *, healing: bool) -> IntentOutcome | None:
            nonlocal budget_exhausted, vision_shot_used, verifier_failed
            for cand in cands[: MAX_HEAL_TRIES + 1]:
                if healing and _elapsed_ms() >= budget_ms:
                    budget_exhausted = True
                    errors.append(f"heal_budget_exceeded:{budget_ms}ms")
                    break
                kid = str(cand.get("keyword_id") or "").strip()
                params = dict(cand.get("params") or {})
                if not kid or not self._ui_action_matches(action, plat, kid):
                    continue
                try_key = f"{kid}|{cand.get('locator')}"
                if try_key in tried:
                    continue
                tried.add(try_key)
                invoke_params = (
                    self._with_short_timeout(params, cand_timeout) if healing else params
                )
                try:
                    dispatch(kid, invoke_params, str(cand.get("resolver") or "heuristic"), count=len(cands))
                except _RetryCandidate as exc:
                    verifier_failed |= _is_verification(kid)
                    errors.append(f"{kid}: {exc}")
                    continue
                hit_kind = "healed" if (cached or len(tried) > 1) else "resolved"
                resolver = str(cand.get("resolver") or "heuristic")
                if resolver.startswith("vision"):
                    vision_shot_used = bool(
                        self.ctx.get_var("__last_vision_used_screenshot__")
                    )
                if lid:
                    fresh_fp = (
                        cand.get("fingerprint")
                        if isinstance(cand.get("fingerprint"), dict) and cand.get("fingerprint")
                        else None
                    )
                    if not fresh_fp and params.get("locator"):
                        live_elems = _get_live_elements()
                        if live_elems:
                            fresh_fp = match_element_for_locator(
                                str(params.get("locator") or ""), live_elems
                            )
                    with _record_binding(lid, iid):
                        upsert_step_binding(
                            project_dir,
                            lid,
                            iid,
                            platform=plat,
                            keyword_id=kid,
                            params=params,
                            candidates=cands,
                            resolver=resolver,
                            heal_count=heal_count + (1 if hit_kind == "healed" else 0),
                            revision_id=revision_id,
                            signature=signature,
                            provisional=(hit_kind == "healed"),
                            fingerprint=fresh_fp,
                        )
                        note_step_run(
                            project_dir,
                            lid,
                            iid,
                            success=True,
                            healed=(hit_kind == "healed"),
                        )
                outcome = IntentOutcome(
                    intent_id=iid,
                    binding_hit=hit_kind,
                    heal_applied=hit_kind == "healed",
                    keyword_id=kid,
                )
                self._fill_trace(
                    outcome,
                    plat=plat,
                    t0=t0,
                    candidate_count=len(cands),
                    resolve_strategy=_strategy_from_resolver(
                        resolver, healing=hit_kind == "healed"
                    ),
                    used_screenshot=vision_shot_used if resolver.startswith("vision") else False,
                    action=action,
                    success=True,
                )
                self._publish_meta(outcome)
                return outcome
            return None

        # Layer 1: 0-LLM Fingerprint Self-Healing before heuristic / Vision fallback
        if cached and isinstance(cached.get("fingerprint"), dict) and cached.get("fingerprint"):
            live_elems = _get_live_elements()
            if live_elems:
                fp_candidates = find_fingerprint_candidates(
                    cached["fingerprint"],
                    live_elems,
                    keyword_id=str(cached.get("keyword_id") or ""),
                    action=act,
                    value=value,
                    exclude_locators={failed_loc} if failed_loc else None,
                )
                if fp_candidates:
                    fp_hit = _attempt(fp_candidates, healing=True)
                    if fp_hit is not None:
                        return fp_hit

        candidates = resolve_candidates(
            action=act,
            target=tgt,
            value=value,
            platform=plat,
            ctx=self.ctx,
            channel="ui",
        )
        # 自愈时优先新鲜候选；跳过与失败 cache locator 相同的项
        if cached and isinstance(cached.get("candidates"), list):
            merged = list(candidates) + list(cached.get("candidates") or [])
            seen: set[str] = set()
            uniq: list[dict[str, Any]] = []
            for c in merged:
                if not isinstance(c, dict):
                    continue
                loc = str(c.get("locator") or (c.get("params") or {}).get("locator") or "")
                if failed_loc and loc == failed_loc:
                    continue
                key = f"{c.get('keyword_id')}|{loc}"
                if key in seen:
                    continue
                seen.add(key)
                uniq.append(c)
            candidates = uniq

        if not candidates:
            candidates = resolve_candidates(
                action=act,
                target=tgt,
                value=value,
                platform=plat,
                ctx=self.ctx,
                include_vision=True,
                channel="ui",
            )

        if not candidates and not errors:
            attr = classify_intent_failure(
                had_candidates=False,
                message=f"无法解析意图: {text or target or iid}",
                intent_text=intent_blob,
                channel="ui",
            )
            out = IntentOutcome(
                intent_id=iid,
                binding_hit="failed",
                message=attr["detail"],
                fail_reason=attr["code"],
                fail_reason_label=attr["label"],
            )
            self._fill_trace(
                out,
                plat=plat,
                t0=t0,
                candidate_count=0,
                resolve_strategy="heuristic",
                action=action,
                success=False,
            )
            self._publish_meta(out)
            raise KeywordError(out.message)

        attempt_hit = _attempt(candidates, healing=bool(cached)) if candidates else None
        if attempt_hit is not None:
            return attempt_hit

        try:
            from .config import vision_when  # 延迟：仅 Vision 回退
            from .vision import vision_enabled

            if vision_enabled() and vision_when() == "fallback" and _elapsed_ms() < budget_ms:
                for enh in (False, True):
                    if _elapsed_ms() >= budget_ms:
                        budget_exhausted = True
                        break
                    boosted = resolve_candidates(
                        action=act,
                        target=tgt,
                        value=value,
                        platform=plat,
                        ctx=self.ctx,
                        include_vision=True,
                        vision_enhanced=enh,
                        channel="ui",
                    )
                    extra = [
                        c
                        for c in boosted
                        if isinstance(c, dict)
                        and str(c.get("resolver") or "").startswith("vision")
                        and f"{c.get('keyword_id')}|{c.get('locator')}" not in tried
                    ]
                    if not extra:
                        continue
                    attempt_hit = _attempt(extra, healing=True)
                    if attempt_hit is not None:
                        return attempt_hit
                    if enh:
                        break
        except (ImportError, OSError, RuntimeError, TypeError, ValueError, AttributeError):
            pass

        attr = classify_intent_failure(
            errors,
            message="; ".join(errors[:3]) or f"意图执行失败: {text or target}",
            had_candidates=True,
            intent_text=intent_blob,
            channel="ui",
        )
        if budget_exhausted and attr["code"] not in ("timeout",):
            attr = {
                "code": "timeout",
                "label": "超时",
                "detail": f"自愈预算用尽({budget_ms}ms); {attr['detail']}"[:240],
            }
        if lid:
            with _record_binding(lid, iid):
                note_step_run(project_dir, lid, iid, success=False)
        out = IntentOutcome(
            intent_id=iid,
            binding_hit="failed",
            heal_applied=False,
            verification_status="failed" if verifier_failed else "skipped",
            message=attr["detail"],
            fail_reason=attr["code"],
            fail_reason_label=attr["label"],
        )
        self._fill_trace(
            out,
            plat=plat,
            t0=t0,
            candidate_count=len(candidates),
            resolve_strategy="heal" if cached else "heuristic",
            used_screenshot=vision_shot_used,
            action=action,
            success=False,
        )
        self._publish_meta(out)
        raise KeywordError(out.message)

    def _publish_meta(self, out: IntentOutcome) -> None:
        self.ctx.set_var(
            "__last_intent_meta__",
            {
                "intent_id": out.intent_id,
                "binding_hit": out.binding_hit,
                "heal_applied": out.heal_applied,
                "keyword_id": out.keyword_id,
                "fail_reason": out.fail_reason,
                "fail_reason_label": out.fail_reason_label,
                "rolled_back": out.rolled_back,
                "resolve_strategy": out.resolve_strategy,
                "candidate_count": out.candidate_count,
                "perception_platform": out.perception_platform,
                "perception_element_count": out.perception_element_count,
                "perception_used_screenshot": out.perception_used_screenshot,
                "latency_ms": out.latency_ms,
                "vision_tokens": out.vision_tokens,
                "verification_status": out.verification_status,
            },
        )


def run_intent_act(ctx: Any, **params: Any) -> None:
    IntentRuntime(ctx).run(
        intent_id=str(params.get("intent_id") or ""),
        action=str(params.get("action") or "custom"),
        target=str(params.get("target") or ""),
        value=str(params.get("value") or ""),
        text=str(params.get("text") or ""),
        logical_case_id=str(params.get("logical_case_id") or ""),
        revision_id=str(params.get("revision_id") or ""),
        channel=str(params.get("channel") or "ui"),
    )
