"""Match design expectations to explicit assertions or unambiguous visible-text checks."""
from __future__ import annotations

import re

_VISIBLE = re.compile(
    r"^(?:页面|界面|屏幕)?(?:应当|应该|应)?(?:显示|展示|出现|看到)\s*[:：]?\s*(.+?)$"
    r"|^(.+?)\s+(?:appears|is visible|is displayed)$", re.IGNORECASE,
)


def expectation_coverage(steps: list[dict], expected: list[str]) -> list[dict[str, str]]:
    assertions = [
        s for s in steps
        if s.get("id") and s.get("action") == "assert" and s.get("target")
    ]
    used: set[str] = set()
    rows = []
    for text in dict.fromkeys(x.strip() for x in expected if x.strip()):
        match = _VISIBLE.fullmatch(text.rstrip("。.!！"))
        target = (match.group(1) or match.group(2)).strip(" 「」“”\"'") if match else ""
        step = next((
            s for s in assertions
            if s["id"] not in used and (
                s.get("expected_result") == text if s.get("expected_result")
                else text in (s.get("text"), s.get("target")) or (target and target == s["target"])
            )
        ), None)
        if step:
            used.add(step["id"])
            rows.append(dict(expected_result=text, status="linked", step_id=str(step["id"]), target=str(step["target"])))
        elif target and all(s.get("channel") != "http" for s in steps):
            rows.append(dict(expected_result=text, status="visible", step_id="", target=target))
        else:
            rows.append(dict(expected_result=text, status="manual", step_id="", target=""))
    return rows
