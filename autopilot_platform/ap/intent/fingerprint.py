"""Runtime multi-attribute element fingerprint extraction and 0-LLM self-healing."""

from __future__ import annotations

from difflib import SequenceMatcher
import math
import re
from typing import Any

_WEIGHTS: dict[str, float] = {
    "id": 0.35,
    "text": 0.25,
    "role": 0.15,
    "geometry": 0.15,
    "neighbors": 0.10,
}

_ANDROID_BOUNDS_RE = re.compile(r"\[(-?\d+),\s*(-?\d+)\]\[(-?\d+),\s*(-?\d+)\]")
_ID_SPLIT_RE = re.compile(r"[^a-zA-Z0-9]+|(?<=[a-z])(?=[A-Z])")
_LOCATOR_PREFIX_RE = re.compile(
    r"^(id|accessibility_id|css|xpath|name|class_name|tag_name|text)(?:::|=)(.*)$",
    re.IGNORECASE | re.DOTALL,
)

_ROLE_FAMILIES: dict[str, tuple[str, ...]] = {
    "button": ("button", "imagebutton", "togglebutton", "floatingactionbutton", "submit"),
    "input": ("input", "edittext", "textfield", "securetextfield", "textview", "textarea", "searchfield", "searchview"),
    "text": ("text", "statictext", "label", "span", "p", "h1", "h2", "h3", "h4"),
    "link": ("a", "link"),
    "switch": ("switch", "checkbox", "radiobutton", "checkedtextview"),
    "image": ("img", "image", "imageview", "icon"),
    "list_item": ("cell", "li", "menuitem", "tab", "chip"),
}


def _clean_str(value: Any, *, max_len: int = 120) -> str:
    if value is None:
        return ""
    s = str(value).strip()
    return s[:max_len] if s else ""


def _parse_bounds(raw: Any) -> tuple[float, float, float, float] | None:
    """Parse element bounds into ``(x, y, w, h)`` with ``w > 0`` and ``h > 0``."""
    if isinstance(raw, (list, tuple)) and len(raw) == 4:
        try:
            x, y, w, h = (float(v) for v in raw)
        except (TypeError, ValueError):
            return None
        if w > 0 and h > 0:
            return (x, y, w, h)
        return None
    if isinstance(raw, str):
        m = _ANDROID_BOUNDS_RE.search(raw)
        if m:
            x1, y1, x2, y2 = (float(v) for v in m.groups())
            w, h = x2 - x1, y2 - y1
            if w > 0 and h > 0:
                return (x1, y1, w, h)
    return None


def _compute_screen_size(
    el: dict[str, Any],
    all_elements: list[dict[str, Any]] | None,
    screen_size: tuple[int, int] | None,
) -> tuple[float, float] | None:
    if screen_size and len(screen_size) == 2:
        sw, sh = float(screen_size[0]), float(screen_size[1])
        if sw > 0 and sh > 0:
            return (sw, sh)
    max_x = 0.0
    max_y = 0.0
    pool = list(all_elements) if all_elements else []
    if el not in pool:
        pool.append(el)
    for item in pool:
        if not isinstance(item, dict):
            continue
        rect = _parse_bounds(item.get("bounds"))
        if rect is None:
            continue
        x, y, w, h = rect
        max_x = max(max_x, x + w)
        max_y = max(max_y, y + h)
    if max_x > 0 and max_y > 0:
        return (max_x, max_y)
    return None


def _extract_resource_id(el: dict[str, Any]) -> str:
    attrs = el.get("attrs") if isinstance(el.get("attrs"), dict) else {}
    locs = el.get("locators") if isinstance(el.get("locators"), dict) else {}
    for candidate in (
        el.get("resource_id"),
        el.get("rid"),
        el.get("id"),
        attrs.get("resource-id"),
        locs.get("testid"),
        locs.get("id"),
    ):
        val = _clean_str(candidate, max_len=120)
        if val:
            return val
    return ""


def _extract_accessibility_id(el: dict[str, Any]) -> str:
    attrs = el.get("attrs") if isinstance(el.get("attrs"), dict) else {}
    locs = el.get("locators") if isinstance(el.get("locators"), dict) else {}
    for candidate in (
        el.get("accessibility_id"),
        el.get("content_desc"),
        el.get("name"),
        attrs.get("content-desc"),
        locs.get("accessibility_id"),
    ):
        val = _clean_str(candidate, max_len=120)
        if val:
            return val
    return ""


def _extract_text(el: dict[str, Any]) -> str:
    for candidate in (
        el.get("text"),
        el.get("label"),
        el.get("placeholder"),
        el.get("value"),
    ):
        val = _clean_str(candidate, max_len=120)
        if val:
            return val
    return ""


def _extract_class_name(el: dict[str, Any]) -> str:
    for candidate in (
        el.get("class_name"),
        el.get("class"),
        el.get("type"),
        el.get("tag"),
    ):
        val = _clean_str(candidate, max_len=120)
        if val:
            return val
    return ""


def _anchor_text(el: dict[str, Any]) -> str:
    for candidate in (
        el.get("text"),
        el.get("label"),
        el.get("content_desc"),
        el.get("placeholder"),
        el.get("name"),
    ):
        val = _clean_str(candidate, max_len=60)
        if val:
            return val
    return ""


def _extract_neighbors(
    el: dict[str, Any],
    all_elements: list[dict[str, Any]] | None,
    *,
    max_neighbors: int = 4,
) -> list[str]:
    if not all_elements:
        raw = el.get("neighbors")
        if isinstance(raw, list):
            return [_clean_str(x, max_len=60) for x in raw if _clean_str(x, max_len=60)][:max_neighbors]
        return []

    self_rect = _parse_bounds(el.get("bounds"))
    self_text = _anchor_text(el)
    self_rid = _extract_resource_id(el)

    self_idx = -1
    for idx, other in enumerate(all_elements):
        if other is el:
            self_idx = idx
            break

    ranked: list[tuple[float, str]] = []
    for idx, other in enumerate(all_elements):
        if not isinstance(other, dict) or other is el:
            continue
        other_rect = _parse_bounds(other.get("bounds"))
        other_text = _anchor_text(other)
        if not other_text:
            continue
        if (
            self_idx < 0
            and other_rect == self_rect
            and other_text == self_text
            and _extract_resource_id(other) == self_rid
        ):
            continue
        if self_rect is not None and other_rect is not None:
            cx1 = self_rect[0] + self_rect[2] / 2.0
            cy1 = self_rect[1] + self_rect[3] / 2.0
            cx2 = other_rect[0] + other_rect[2] / 2.0
            cy2 = other_rect[1] + other_rect[3] / 2.0
            dist = math.hypot(cx1 - cx2, cy1 - cy2)
        elif self_idx >= 0:
            dist = float(abs(idx - self_idx))
        else:
            dist = float(idx + 1)
        ranked.append((dist, other_text))

    ranked.sort(key=lambda item: item[0])
    out: list[str] = []
    seen: set[str] = set()
    for _dist, label in ranked:
        key = label.lower()
        if key in seen:
            continue
        seen.add(key)
        out.append(label)
        if len(out) >= max_neighbors:
            break
    return out


def extract_element_fingerprint(
    el: dict[str, Any],
    *,
    all_elements: list[dict[str, Any]] | None = None,
    screen_size: tuple[int, int] | None = None,
) -> dict[str, Any]:
    """Extract a compact, deterministic multi-attribute element fingerprint."""
    if not isinstance(el, dict):
        return {}

    fp: dict[str, Any] = {}
    rid = _extract_resource_id(el)
    if rid:
        fp["resource_id"] = rid
    aid = _extract_accessibility_id(el)
    if aid:
        fp["accessibility_id"] = aid
    text = _extract_text(el)
    if text:
        fp["text"] = text
    cls = _extract_class_name(el)
    if cls:
        fp["class_name"] = cls
    if "clickable" in el and el.get("clickable") is not None:
        fp["clickable"] = bool(el.get("clickable"))
    if "editable" in el and el.get("editable") is not None:
        fp["editable"] = bool(el.get("editable"))

    raw_rel = el.get("rel_bounds")
    if isinstance(raw_rel, (list, tuple)) and len(raw_rel) == 4:
        try:
            fp["rel_bounds"] = [round(max(0.0, min(1.0, float(v))), 4) for v in raw_rel]
        except (TypeError, ValueError):
            pass
    else:
        rect = _parse_bounds(el.get("bounds"))
        env = _compute_screen_size(el, all_elements, screen_size) if rect else None
        if rect is not None and env is not None:
            x, y, w, h = rect
            sw, sh = env
            fp["rel_bounds"] = [
                round(max(0.0, min(1.0, x / sw)), 4),
                round(max(0.0, min(1.0, y / sh)), 4),
                round(max(0.0, min(1.0, w / sw)), 4),
                round(max(0.0, min(1.0, h / sh)), 4),
            ]

    neighbors = _extract_neighbors(el, all_elements)
    if neighbors:
        fp["neighbors"] = neighbors
    return fp


def _id_tokens(identifier: str) -> set[str]:
    tail = identifier.rsplit("/", 1)[-1]
    parts = [p.lower() for p in _ID_SPLIT_RE.split(tail) if len(p) >= 2]
    return set(parts)


def _score_single_id(saved_id: str, cand_id: str) -> float:
    s = saved_id.strip().lower()
    c = cand_id.strip().lower()
    if not s or not c:
        return 0.0
    if s == c:
        return 1.0
    s_tail = s.rsplit("/", 1)[-1]
    c_tail = c.rsplit("/", 1)[-1]
    if s_tail and s_tail == c_tail:
        return 0.9
    s_toks = _id_tokens(saved_id)
    c_toks = _id_tokens(cand_id)
    if s_toks and c_toks:
        overlap = len(s_toks & c_toks)
        if overlap > 0:
            return round(0.8 * (overlap / len(s_toks | c_toks)), 4)
    return 0.0


def _score_id(saved_fp: dict[str, Any], cand_fp: dict[str, Any]) -> float | None:
    sub_scores: list[float] = []
    if saved_fp.get("resource_id"):
        sub_scores.append(
            _score_single_id(str(saved_fp["resource_id"]), str(cand_fp.get("resource_id") or ""))
        )
    if saved_fp.get("accessibility_id"):
        sub_scores.append(
            _score_single_id(
                str(saved_fp["accessibility_id"]), str(cand_fp.get("accessibility_id") or "")
            )
        )
    if not sub_scores:
        return None
    return sum(sub_scores) / len(sub_scores)


def _score_text(saved_fp: dict[str, Any], cand_fp: dict[str, Any]) -> float | None:
    s = _clean_str(saved_fp.get("text")).lower()
    if not s:
        return None
    c = _clean_str(cand_fp.get("text")).lower()
    if not c:
        return 0.0
    if s == c:
        return 1.0
    if s in c or c in s:
        shorter, longer = (s, c) if len(s) <= len(c) else (c, s)
        return round(0.65 + 0.35 * (len(shorter) / max(len(longer), 1)), 4)
    seq = SequenceMatcher(None, s, c).ratio()
    s_toks = set(re.findall(r"[a-z0-9]+|[\u4e00-\u9fff]", s))
    c_toks = set(re.findall(r"[a-z0-9]+|[\u4e00-\u9fff]", c))
    jac = (len(s_toks & c_toks) / len(s_toks | c_toks)) if (s_toks and c_toks) else 0.0
    return round(max(seq, jac), 4)


def _role_family(class_name: str) -> str:
    low = class_name.strip().lower().split(".")[-1]
    low = low.replace("xcuielementtype", "")
    for family, keywords in _ROLE_FAMILIES.items():
        if any(k in low for k in keywords):
            return family
    return ""


def _score_class_name(saved_cls: str, cand_cls: str) -> float:
    s = saved_cls.strip().lower()
    c = cand_cls.strip().lower()
    if not s or not c:
        return 0.0
    if s == c:
        return 1.0
    s_short = s.split(".")[-1].replace("xcuielementtype", "")
    c_short = c.split(".")[-1].replace("xcuielementtype", "")
    if s_short and s_short == c_short:
        return 0.9
    sf = _role_family(s)
    cf = _role_family(c)
    if sf and sf == cf:
        return 0.8
    return 0.0


def _score_role(saved_fp: dict[str, Any], cand_fp: dict[str, Any]) -> float | None:
    weighted = 0.0
    total_w = 0.0
    if saved_fp.get("class_name"):
        weighted += 0.5 * _score_class_name(
            str(saved_fp["class_name"]), str(cand_fp.get("class_name") or "")
        )
        total_w += 0.5
    if "clickable" in saved_fp and saved_fp.get("clickable") is not None:
        if "clickable" in cand_fp and cand_fp.get("clickable") is not None:
            weighted += 0.25 * (1.0 if bool(saved_fp["clickable"]) == bool(cand_fp["clickable"]) else 0.0)
        total_w += 0.25
    if "editable" in saved_fp and saved_fp.get("editable") is not None:
        if "editable" in cand_fp and cand_fp.get("editable") is not None:
            weighted += 0.25 * (1.0 if bool(saved_fp["editable"]) == bool(cand_fp["editable"]) else 0.0)
        total_w += 0.25
    if total_w <= 0.0:
        return None
    return round(weighted / total_w, 4)


def _score_geometry(saved_fp: dict[str, Any], cand_fp: dict[str, Any]) -> float | None:
    sb = saved_fp.get("rel_bounds")
    if not (isinstance(sb, (list, tuple)) and len(sb) == 4):
        return None
    cb = cand_fp.get("rel_bounds")
    if not (isinstance(cb, (list, tuple)) and len(cb) == 4):
        return 0.0
    try:
        rx1, ry1, rw1, rh1 = (float(v) for v in sb)
        rx2, ry2, rw2, rh2 = (float(v) for v in cb)
    except (TypeError, ValueError):
        return 0.0
    cx1, cy1 = rx1 + rw1 / 2.0, ry1 + rh1 / 2.0
    cx2, cy2 = rx2 + rw2 / 2.0, ry2 + rh2 / 2.0
    dist = math.hypot(cx1 - cx2, cy1 - cy2)
    pos_score = max(0.0, 1.0 - dist / 0.5)

    w_sim = min(rw1, rw2) / max(rw1, rw2, 1e-6)
    h_sim = min(rh1, rh2) / max(rh1, rh2, 1e-6)
    ar1 = rw1 / max(rh1, 1e-6)
    ar2 = rw2 / max(rh2, 1e-6)
    ar_sim = min(ar1, ar2) / max(ar1, ar2, 1e-6)
    size_score = 0.5 * ((w_sim + h_sim) / 2.0) + 0.5 * ar_sim
    return round(0.7 * pos_score + 0.3 * size_score, 4)


def _score_neighbors(saved_fp: dict[str, Any], cand_fp: dict[str, Any]) -> float | None:
    saved_nb = saved_fp.get("neighbors")
    if not (isinstance(saved_nb, list) and saved_nb):
        return None
    cand_nb = cand_fp.get("neighbors")
    if not (isinstance(cand_nb, list) and cand_nb):
        return 0.0
    s_set = {str(x).strip().lower() for x in saved_nb if str(x).strip()}
    c_set = {str(x).strip().lower() for x in cand_nb if str(x).strip()}
    if not s_set:
        return None
    if not c_set:
        return 0.0
    matched = 0
    for s_item in s_set:
        if any(s_item == c_item or s_item in c_item or c_item in s_item for c_item in c_set):
            matched += 1
    union_size = len(s_set | c_set)
    return round(matched / max(union_size, 1), 4)


def _score_fingerprint_pair(
    saved_fp: dict[str, Any],
    cand_fp: dict[str, Any],
) -> tuple[float, dict[str, float]]:
    dim_scores: dict[str, float | None] = {
        "id": _score_id(saved_fp, cand_fp),
        "text": _score_text(saved_fp, cand_fp),
        "role": _score_role(saved_fp, cand_fp),
        "geometry": _score_geometry(saved_fp, cand_fp),
        "neighbors": _score_neighbors(saved_fp, cand_fp),
    }

    breakdown: dict[str, float] = {}
    weighted_sum = 0.0
    active_weight = 0.0
    for dim, val in dim_scores.items():
        if val is None:
            continue
        clamped = max(0.0, min(1.0, float(val)))
        breakdown[dim] = round(clamped, 4)
        w = _WEIGHTS[dim]
        weighted_sum += w * clamped
        active_weight += w

    if active_weight <= 0.0:
        return 0.0, {}
    total = max(0.0, min(1.0, weighted_sum / active_weight))
    return round(total, 4), breakdown


def score_fingerprint_match(
    saved_fp: dict[str, Any],
    candidate_el: dict[str, Any],
    *,
    all_elements: list[dict[str, Any]] | None = None,
    screen_size: tuple[int, int] | None = None,
) -> tuple[float, dict[str, float]]:
    """Compute weighted similarity in ``[0.0, 1.0]`` and per-dimension breakdown."""
    if not isinstance(saved_fp, dict) or not saved_fp or not isinstance(candidate_el, dict):
        return 0.0, {}

    cand_fp = extract_element_fingerprint(
        candidate_el, all_elements=all_elements, screen_size=screen_size
    )
    return _score_fingerprint_pair(saved_fp, cand_fp)


def _xpath_lit(value: str) -> str:
    if '"' not in value:
        return f'"{value}"'
    if "'" not in value:
        return f"'{value}'"
    parts = value.split('"')
    joined = ', \'"\', '.join(f'"{p}"' for p in parts)
    return f"concat({joined})"


def _format_locator(prefix: str, value: str) -> str:
    val = (value or "").strip()
    if not val:
        return ""
    if _LOCATOR_PREFIX_RE.match(val):
        return val
    return f"{prefix}::{val}"


def _element_locator(el: dict[str, Any], *, keyword_id: str) -> str:
    direct = _clean_str(el.get("locator"), max_len=240)
    if direct:
        return direct
    locs = el.get("locators") if isinstance(el.get("locators"), dict) else {}
    plat = _clean_str(el.get("platform")).lower()
    if not plat:
        plat = "android" if keyword_id.startswith("mobile_") else "web"

    if plat == "android":
        for prefix, raw in (
            ("id", locs.get("id") or el.get("resource_id") or el.get("rid")),
            ("accessibility_id", locs.get("accessibility_id") or el.get("content_desc")),
            ("xpath", locs.get("xpath")),
        ):
            loc = _format_locator(prefix, _clean_str(raw, max_len=240))
            if loc:
                return loc
        txt = _clean_str(el.get("text"), max_len=80)
        if txt:
            return f"xpath:://*[@text={_xpath_lit(txt)}]"
        return ""

    if plat == "ios":
        for prefix, raw in (
            ("accessibility_id", locs.get("accessibility_id") or el.get("name")),
            ("id", locs.get("id")),
            ("xpath", locs.get("xpath")),
        ):
            loc = _format_locator(prefix, _clean_str(raw, max_len=240))
            if loc:
                return loc
        lbl = _clean_str(el.get("label") or el.get("text"), max_len=80)
        if lbl:
            return f"xpath:://*[@label={_xpath_lit(lbl)}]"
        return ""

    # web
    testid = _clean_str(locs.get("testid"), max_len=120)
    for prefix, raw in (
        ("id", locs.get("id") or el.get("id") or el.get("resource_id")),
        ("css", f'[data-testid="{testid}"]' if testid else ""),
        ("css", locs.get("css")),
        ("xpath", locs.get("xpath")),
    ):
        loc = _format_locator(prefix, _clean_str(raw, max_len=240))
        if loc:
            return loc
    txt = _clean_str(el.get("text"), max_len=80)
    if txt:
        return f"xpath:://*[normalize-space(.)={_xpath_lit(txt)}]"
    return ""


def _build_params(
    *,
    keyword_id: str,
    action: str,
    locator: str,
    value: str,
) -> dict[str, Any]:
    act = (action or "").strip().lower()
    params: dict[str, Any] = {"locator": locator}
    if act == "type" or "text_input" in keyword_id:
        params["text"] = value
    elif act in {"assert", "verify", "expect", "check"} and keyword_id.startswith("mobile_verify_"):
        params["isExisted"] = "true"
        params["timeout"] = "5000"
    elif act == "swipe" or "swipe" in keyword_id:
        params["direction"] = value or "上"
    return params


def _extract_neighbors_precomputed(
    self_idx: int,
    self_rect: tuple[float, float, float, float] | None,
    parsed_items: list[tuple[int, dict[str, Any], tuple[float, float, float, float] | None, str]],
    *,
    max_neighbors: int = 4,
) -> list[str]:
    ranked: list[tuple[float, str]] = []
    if self_rect is not None:
        cx1 = self_rect[0] + self_rect[2] / 2.0
        cy1 = self_rect[1] + self_rect[3] / 2.0
    else:
        cx1 = cy1 = 0.0

    for other_idx, _other, other_rect, other_text in parsed_items:
        if other_idx == self_idx or not other_text:
            continue
        if self_rect is not None and other_rect is not None:
            cx2 = other_rect[0] + other_rect[2] / 2.0
            cy2 = other_rect[1] + other_rect[3] / 2.0
            dist = math.hypot(cx1 - cx2, cy1 - cy2)
        else:
            dist = float(abs(other_idx - self_idx))
        ranked.append((dist, other_text))

    ranked.sort(key=lambda item: item[0])
    out: list[str] = []
    seen: set[str] = set()
    for _dist, label in ranked:
        key = label.lower()
        if key in seen:
            continue
        seen.add(key)
        out.append(label)
        if len(out) >= max_neighbors:
            break
    return out


def _extract_fingerprint_precomputed(
    self_idx: int,
    el: dict[str, Any],
    rect: tuple[float, float, float, float] | None,
    env_screen: tuple[float, float] | None,
    parsed_items: list[tuple[int, dict[str, Any], tuple[float, float, float, float] | None, str]],
) -> dict[str, Any]:
    fp: dict[str, Any] = {}
    rid = _extract_resource_id(el)
    if rid:
        fp["resource_id"] = rid
    aid = _extract_accessibility_id(el)
    if aid:
        fp["accessibility_id"] = aid
    text = _extract_text(el)
    if text:
        fp["text"] = text
    cls = _extract_class_name(el)
    if cls:
        fp["class_name"] = cls
    if "clickable" in el and el.get("clickable") is not None:
        fp["clickable"] = bool(el.get("clickable"))
    if "editable" in el and el.get("editable") is not None:
        fp["editable"] = bool(el.get("editable"))

    raw_rel = el.get("rel_bounds")
    if isinstance(raw_rel, (list, tuple)) and len(raw_rel) == 4:
        try:
            fp["rel_bounds"] = [round(max(0.0, min(1.0, float(v))), 4) for v in raw_rel]
        except (TypeError, ValueError):
            pass
    elif rect is not None and env_screen is not None:
        x, y, w, h = rect
        sw, sh = env_screen
        fp["rel_bounds"] = [
            round(max(0.0, min(1.0, x / sw)), 4),
            round(max(0.0, min(1.0, y / sh)), 4),
            round(max(0.0, min(1.0, w / sw)), 4),
            round(max(0.0, min(1.0, h / sh)), 4),
        ]

    neighbors = _extract_neighbors_precomputed(self_idx, rect, parsed_items)
    if neighbors:
        fp["neighbors"] = neighbors
    return fp


def find_fingerprint_candidates(
    saved_fp: dict[str, Any],
    live_elements: list[dict[str, Any]],
    *,
    keyword_id: str,
    action: str,
    value: str,
    threshold: float = 0.55,
    top_k: int = 3,
    screen_size: tuple[int, int] | None = None,
    exclude_locators: set[str] | None = None,
) -> list[dict[str, Any]]:
    """Score live elements against ``saved_fp`` and return top-K IntentRuntime candidates."""
    if not isinstance(saved_fp, dict) or not saved_fp or not live_elements or not keyword_id:
        return []
    excluded = exclude_locators or set()

    # Pre-compute parsed bounds, anchor texts, and screen_size ONCE for all elements.
    parsed_items: list[tuple[int, dict[str, Any], tuple[float, float, float, float] | None, str]] = []
    max_x = 0.0
    max_y = 0.0
    for idx, el in enumerate(live_elements):
        if not isinstance(el, dict):
            continue
        rect = _parse_bounds(el.get("bounds"))
        if rect is not None:
            x, y, w, h = rect
            if x + w > max_x:
                max_x = x + w
            if y + h > max_y:
                max_y = y + h
        parsed_items.append((idx, el, rect, _anchor_text(el)))

    env_screen: tuple[float, float] | None = None
    if screen_size and len(screen_size) == 2:
        sw, sh = float(screen_size[0]), float(screen_size[1])
        if sw > 0 and sh > 0:
            env_screen = (sw, sh)
    if env_screen is None and max_x > 0 and max_y > 0:
        env_screen = (max_x, max_y)

    scored: list[dict[str, Any]] = []
    seen_locs: set[str] = set()
    for idx, el, rect, _anchor in parsed_items:
        loc = _element_locator(el, keyword_id=keyword_id)
        if not loc or loc in excluded or loc in seen_locs:
            continue
        cand_fp = _extract_fingerprint_precomputed(idx, el, rect, env_screen, parsed_items)
        score, breakdown = _score_fingerprint_pair(saved_fp, cand_fp)
        if score < threshold:
            continue
        seen_locs.add(loc)
        scored.append(
            {
                "keyword_id": keyword_id,
                "params": _build_params(
                    keyword_id=keyword_id, action=action, locator=loc, value=value
                ),
                "locator": loc,
                "resolver": "fingerprint",
                "score": score,
                "fingerprint": cand_fp,
                "match_breakdown": breakdown,
            }
        )
    scored.sort(key=lambda item: float(item.get("score") or 0.0), reverse=True)
    return scored[: max(1, int(top_k))]


def match_element_for_locator(
    locator: str,
    live_elements: list[dict[str, Any]],
    *,
    screen_size: tuple[int, int] | None = None,
) -> dict[str, Any] | None:
    """Find the live element corresponding to ``locator`` and return its fingerprint."""
    loc = (locator or "").strip()
    if not loc or not live_elements:
        return None
    m = _LOCATOR_PREFIX_RE.match(loc)
    strategy = m.group(1).lower() if m else ""
    target_val = m.group(2).strip() if m else loc

    for el in live_elements:
        if not isinstance(el, dict):
            continue
        if _clean_str(el.get("locator"), max_len=240) == loc:
            return extract_element_fingerprint(el, all_elements=live_elements, screen_size=screen_size)
        locs = el.get("locators") if isinstance(el.get("locators"), dict) else {}
        if strategy == "id":
            if target_val in {
                _clean_str(locs.get("id")),
                _clean_str(locs.get("id_short")),
                _clean_str(el.get("resource_id")),
                _clean_str(el.get("rid")),
                _clean_str(el.get("id")),
            }:
                return extract_element_fingerprint(el, all_elements=live_elements, screen_size=screen_size)
        elif strategy == "accessibility_id":
            if target_val in {
                _clean_str(locs.get("accessibility_id")),
                _clean_str(el.get("content_desc")),
                _clean_str(el.get("name")),
            }:
                return extract_element_fingerprint(el, all_elements=live_elements, screen_size=screen_size)
        elif strategy == "css":
            if target_val and target_val == _clean_str(locs.get("css")):
                return extract_element_fingerprint(el, all_elements=live_elements, screen_size=screen_size)
        elif strategy == "xpath":
            if target_val and target_val == _clean_str(locs.get("xpath")):
                return extract_element_fingerprint(el, all_elements=live_elements, screen_size=screen_size)

    # Secondary fallback for xpath contains/text predicates
    if strategy == "xpath" and target_val:
        for el in live_elements:
            if not isinstance(el, dict):
                continue
            txt = _extract_text(el)
            if txt and txt in target_val:
                return extract_element_fingerprint(el, all_elements=live_elements, screen_size=screen_size)
    return None
