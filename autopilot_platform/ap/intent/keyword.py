"""注册 intent_act 关键字（薄封装 → IntentRuntime）。"""

from __future__ import annotations

from ..keywords.registry import keyword
from ..keywords.context import ExecutionContext


@keyword(
    "intent_act",
    name="意图动作",
    category="Public",
)
def intent_act(
    ctx: ExecutionContext,
    intent_id: str = "",
    action: str = "custom",
    target: str = "",
    value: str = "",
    text: str = "",
    logical_case_id: str = "",
    revision_id: str = "",
    channel: str = "ui",
    manual_expectation: str = "",
    **_kw,
) -> None:
    from .runtime import run_intent_act  # 延迟：执行时再加载；intent 包 PEP 562 亦不急切导出 runtime

    if manual_expectation:
        has_bound_override = False
        lid = str(logical_case_id or ctx.get_var("__logical_case_id__", "") or "").strip()
        proj = str(ctx.get_var("__project_path__", "") or "").strip()
        iid = str(intent_id or "").strip()
        if lid and proj and iid:
            try:
                from .bindings import binding_matches_intent, intent_signature, load_binding
                from .resolve import normalize_channel

                doc = load_binding(proj, lid)
                steps = doc.get("steps") if isinstance(doc, dict) else None
                entry = steps.get(iid) if isinstance(steps, dict) else None
                if isinstance(entry, dict) and str(entry.get("keyword_id") or "").strip():
                    sig = intent_signature(
                        str(action or "custom"),
                        str(target or ""),
                        str(value or ""),
                        str(text or ""),
                        normalize_channel(str(channel or "ui")),
                    )
                    if binding_matches_intent(entry, str(revision_id or ""), sig):
                        has_bound_override = True
            except Exception:  # noqa: BLE001
                has_bound_override = False
        if not has_bound_override:
            ctx.set_var("__last_intent_meta__", {"intent_id": intent_id, "verification_status": "missing",
                                                 "fail_reason": "manual_expectation"})
            raise AssertionError(f"业务期望待核验：{manual_expectation}")
    run_intent_act(
        ctx,
        intent_id=intent_id,
        action=action,
        target=target,
        value=value,
        text=text,
        logical_case_id=logical_case_id,
        revision_id=revision_id,
        channel=channel,
    )
