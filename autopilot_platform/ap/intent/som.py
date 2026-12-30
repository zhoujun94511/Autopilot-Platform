"""Set-of-Mark (SoM) 视觉标注与坐标点击解析（无 GUI / 纯无头 Python）。

核心能力：
1. ``build_som_index``：为有合法 bounds 的可见/交互控件分配 1-based 编号 ``1..N``；
2. ``annotate_som_screenshot``：使用可选 ``PIL`` 在截图上绘制高对比度编号边框 ``[1]``, ``[2]``；
3. ``format_som_legend``：生成紧凑单行图例 ``[1] button "登录" (loc=id=btn_login)``；
4. ``resolve_som_candidate``：将模型返回的 ``mark_id`` / ``bbox`` / ``point`` 映射回已验证 locator 或坐标点击候选。
"""

from __future__ import annotations

import io
from typing import Any

from .context_budget import parse_element_bounds
from .manual_bind import default_keyword_id

_SOM_PALETTE: tuple[tuple[int, int, int], ...] = (
    (229, 57, 53),   # red
    (30, 136, 229),  # blue
    (46, 125, 50),   # green
    (245, 124, 0),   # orange
    (142, 36, 170),  # purple
    (0, 137, 123),   # teal
)


def _clean_text(raw: Any, max_len: int = 40) -> str:
    text = " ".join(str(raw or "").split())
    if len(text) > max_len:
        return text[: max_len - 1] + "…"
    return text


def _extract_locator(el: dict[str, Any]) -> str:
    for key in ("locator", "l"):
        val = str(el.get(key) or "").strip()
        if val:
            return val
    return ""


def _extract_text(el: dict[str, Any]) -> str:
    for key in ("text", "tx", "label", "lb", "content_desc", "cd", "name", "nm", "value", "vl"):
        val = str(el.get(key) or "").strip()
        if val:
            return _clean_text(val)
    return ""


def _extract_type(el: dict[str, Any]) -> str:
    for key in ("type", "t", "tag", "class"):
        val = str(el.get(key) or "").strip()
        if val:
            short = val.rsplit(".", 1)[-1]
            return short.lower()
    return "el"


def _is_visible(el: dict[str, Any]) -> bool:
    for key in ("visible", "displayed"):
        if key in el and el[key] is False:
            return False
    return True


def _infer_screen_size(
    entries: list[tuple[int, int, int, int]],
    screen_size: tuple[int, int] | None,
) -> tuple[int, int]:
    if screen_size is not None and len(screen_size) >= 2:
        try:
            sw, sh = int(screen_size[0]), int(screen_size[1])
            if sw > 0 and sh > 0:
                return sw, sh
        except (TypeError, ValueError):
            pass
    if not entries:
        return 1, 1
    max_x = max(x + w for x, _y, w, _h in entries)
    max_y = max(y + h for _x, y, _w, h in entries)
    return max(1, max_x), max(1, max_y)


def build_som_index(
    elements: list[dict[str, Any]],
    *,
    max_marks: int = 40,
    screen_size: tuple[int, int] | None = None,
) -> dict[int, dict[str, Any]]:
    """为可见且具备有效 bounds 的控件分配 1-based SoM 编号。"""
    cap = max(0, int(max_marks))
    if cap == 0 or not elements:
        return {}

    valid_items: list[tuple[dict[str, Any], tuple[int, int, int, int]]] = []
    for el in elements:
        if not isinstance(el, dict) or not _is_visible(el):
            continue
        box = parse_element_bounds(el)
        if box is None:
            continue
        valid_items.append((el, box))
        if len(valid_items) >= cap:
            break

    if not valid_items:
        return {}

    sw, sh = _infer_screen_size([b for _, b in valid_items], screen_size)
    index_map: dict[int, dict[str, Any]] = {}
    for idx, (el, (x, y, w, h)) in enumerate(valid_items, start=1):
        cx = x + w // 2
        cy = y + h // 2
        nx = round(min(1.0, max(0.0, cx / float(sw))), 4)
        ny = round(min(1.0, max(0.0, cy / float(sh))), 4)
        index_map[idx] = {
            "mark_id": idx,
            "locator": _extract_locator(el),
            "text": _extract_text(el),
            "type": _extract_type(el),
            "bounds": [x, y, w, h],
            "center": (cx, cy),
            "norm_center": (nx, ny),
        }
    return index_map


def annotate_som_screenshot(
    png_bytes: bytes,
    index_map: dict[int, dict[str, Any]],
) -> bytes:
    """在截图上叠加高对比度 SoM 编号框；PIL 缺失或图片无效时原样返回。"""
    if not png_bytes or not index_map:
        return png_bytes
    try:
        from PIL import Image, ImageDraw, ImageFont
    except ImportError:
        return png_bytes

    try:
        img = Image.open(io.BytesIO(png_bytes))
        if img.mode not in ("RGB", "RGBA"):
            img = img.convert("RGB")
        else:
            img = img.copy()
        draw = ImageDraw.Draw(img)
        font = ImageFont.load_default()
        iw, ih = img.size

        for mark_id in sorted(index_map):
            entry = index_map[mark_id]
            bounds = entry.get("bounds")
            if not isinstance(bounds, (list, tuple)) or len(bounds) < 4:
                continue
            x, y, w, h = int(bounds[0]), int(bounds[1]), int(bounds[2]), int(bounds[3])
            if w <= 0 or h <= 0:
                continue
            x1 = max(0, min(iw - 1, x))
            y1 = max(0, min(ih - 1, y))
            x2 = max(x1 + 1, min(iw - 1, x + w))
            y2 = max(y1 + 1, min(ih - 1, y + h))
            color = _SOM_PALETTE[(mark_id - 1) % len(_SOM_PALETTE)]

            draw.rectangle([x1, y1, x2, y2], outline=color, width=2)

            label = f"[{mark_id}]"
            try:
                tb = draw.textbbox((0, 0), label, font=font)
                tw = max(1, tb[2] - tb[0])
                th = max(1, tb[3] - tb[1])
            except AttributeError:
                tw, th = len(label) * 7, 11

            pad_x, pad_y = 3, 2
            bx1 = max(0, min(iw - (tw + pad_x * 2), x1))
            by1 = max(0, y1 - (th + pad_y * 2)) if y1 >= (th + pad_y * 2) else y1
            bx2 = min(iw - 1, bx1 + tw + pad_x * 2)
            by2 = min(ih - 1, by1 + th + pad_y * 2)
            draw.rectangle([bx1, by1, bx2, by2], fill=color)
            draw.text((bx1 + pad_x, by1 + pad_y), label, fill=(255, 255, 255), font=font)

        buf = io.BytesIO()
        img.save(buf, format="PNG")
        return buf.getvalue()
    except (OSError, ValueError, TypeError):
        return png_bytes


def format_som_legend(
    index_map: dict[int, dict[str, Any]],
    *,
    max_chars: int = 6000,
) -> str:
    """将 SoM 索引格式化为紧凑单行图例。"""
    if not index_map or max_chars <= 0:
        return ""
    lines: list[str] = []
    used = 0
    for mark_id in sorted(index_map):
        entry = index_map[mark_id]
        el_type = str(entry.get("type") or "el")
        text = str(entry.get("text") or "").strip()
        loc = str(entry.get("locator") or "").strip()
        center = entry.get("center") or (0, 0)

        parts = [f"[{mark_id}]", el_type]
        if text:
            safe_txt = text.replace('"', "'")
            parts.append(f'"{safe_txt}"')
        if loc:
            parts.append(f"(loc={loc})")
        else:
            parts.append(f"(xy={center[0]},{center[1]})")
        line = " ".join(parts)

        add_len = len(line) + (1 if lines else 0)
        if used + add_len > max_chars:
            break
        lines.append(line)
        used += add_len
    return "\n".join(lines)


def _normalize_locator(loc: str) -> str:
    cleaned = (loc or "").strip()
    if cleaned.startswith("//") or cleaned.startswith("(//"):
        return f"xpath::{cleaned}"
    return cleaned


def _build_locator_candidate(
    *,
    locator: str,
    action: str,
    value: str,
    platform: str,
    confidence: float,
    reason: str,
    resolver: str,
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    plat = (platform or "web").strip().lower() or "web"
    act = (action or "click").strip().lower() or "click"
    kid = default_keyword_id(plat, act)
    loc = _normalize_locator(locator)
    params: dict[str, Any] = {"locator": loc}
    if act == "type":
        params["text"] = value or ""
    if act == "open":
        params = {"url": loc}
    if act == "assert" and plat != "web":
        params["outVar"] = "__intent_assert__"
    score = round(min(0.95, 0.35 + 0.5 * confidence), 3)
    cand: dict[str, Any] = {
        "keyword_id": kid,
        "params": params,
        "locator": loc if act != "open" else params.get("url", loc),
        "score": score,
        "resolver": resolver,
        "reason": reason,
    }
    if extra:
        cand.update(extra)
    return cand


def _coordinate_keyword_id(platform: str) -> str:
    plat = (platform or "web").strip().lower() or "web"
    try:
        from ..keywords.registry import REGISTRY
    except ImportError:
        REGISTRY = {}
    if plat in ("android", "ios"):
        for candidate_kid in ("mobile_element_click_xy", "mobile_tap_xy", "mobile_tap"):
            if candidate_kid in REGISTRY:
                return candidate_kid
        return "mobile_tap"
    if "web_click_xy" in REGISTRY:
        return "web_click_xy"
    return "web_click_xy"


def _inverse_transform_point(
    cx: int,
    cy: int,
    *,
    crop_box: tuple[int, int, int, int] | None = None,
    scale_xy: tuple[float, float] = (1.0, 1.0),
) -> tuple[int, int]:
    """将裁剪/缩放后图像坐标逆变换回原始设备/视口屏幕坐标。"""
    sx, sy = 1.0, 1.0
    if isinstance(scale_xy, (list, tuple)) and len(scale_xy) >= 2:
        try:
            cand_sx, cand_sy = float(scale_xy[0]), float(scale_xy[1])
            if cand_sx > 0:
                sx = cand_sx
            if cand_sy > 0:
                sy = cand_sy
        except (TypeError, ValueError):
            pass
    bx, by = 0, 0
    if isinstance(crop_box, (list, tuple)) and len(crop_box) >= 2:
        try:
            bx, by = int(crop_box[0]), int(crop_box[1])
        except (TypeError, ValueError):
            bx, by = 0, 0
    orig_x = int(round(cx / sx)) + bx
    orig_y = int(round(cy / sy)) + by
    return orig_x, orig_y


def _build_coordinate_candidate(
    *,
    cx: int,
    cy: int,
    platform: str,
    confidence: float,
    reason: str,
    resolver: str,
    extra: dict[str, Any] | None = None,
    crop_box: tuple[int, int, int, int] | None = None,
    scale_xy: tuple[float, float] = (1.0, 1.0),
) -> dict[str, Any]:
    plat = (platform or "web").strip().lower() or "web"
    orig_x, orig_y = _inverse_transform_point(
        cx, cy, crop_box=crop_box, scale_xy=scale_xy
    )
    kid = _coordinate_keyword_id(plat)
    params: dict[str, Any] = (
        {"x": str(orig_x), "y": str(orig_y)}
        if plat in ("android", "ios")
        else {"x": orig_x, "y": orig_y}
    )
    score = round(min(0.92, 0.35 + 0.5 * confidence), 3)
    cand: dict[str, Any] = {
        "keyword_id": kid,
        "params": params,
        "locator": f"xy::{orig_x},{orig_y}",
        "score": score,
        "resolver": resolver,
        "reason": reason or f"som coordinate ({orig_x},{orig_y})",
        "coordinate_click": {"x": orig_x, "y": orig_y},
    }
    if extra:
        cand.update(extra)
    return cand


def _screen_size_for_resolve(
    index_map: dict[int, dict[str, Any]],
    screen_size: tuple[int, int] | None,
) -> tuple[int, int]:
    if screen_size is not None and len(screen_size) >= 2:
        try:
            sw, sh = int(screen_size[0]), int(screen_size[1])
            if sw > 0 and sh > 0:
                return sw, sh
        except (TypeError, ValueError):
            pass
    boxes: list[tuple[int, int, int, int]] = []
    for entry in (index_map or {}).values():
        b = entry.get("bounds")
        if isinstance(b, (list, tuple)) and len(b) >= 4:
            boxes.append((int(b[0]), int(b[1]), int(b[2]), int(b[3])))
    if boxes:
        return _infer_screen_size(boxes, None)
    return 1000, 1000


def _extract_center_from_bbox_or_point(
    item: dict[str, Any],
    *,
    sw: int,
    sh: int,
) -> tuple[int, int] | None:
    coord_space = str(item.get("coord_space") or "").strip().lower()
    is_1000 = coord_space in ("1000", "norm_1000", "0..1000") or bool(item.get("bbox_1000"))

    raw_bbox = item.get("bbox") if item.get("bbox") is not None else item.get("bbox_1000")
    if isinstance(raw_bbox, (list, tuple)) and len(raw_bbox) >= 4:
        try:
            x1, y1, x2, y2 = (
                float(raw_bbox[0]),
                float(raw_bbox[1]),
                float(raw_bbox[2]),
                float(raw_bbox[3]),
            )
        except (TypeError, ValueError):
            return None
        if 0.0 <= min(x1, y1, x2, y2) and max(x1, y1, x2, y2) <= 1.0:
            cx = int(round(((x1 + x2) / 2.0) * sw))
            cy = int(round(((y1 + y2) / 2.0) * sh))
            return cx, cy
        if is_1000 and 0.0 <= min(x1, y1, x2, y2) and max(x1, y1, x2, y2) <= 1000.0:
            cx = int(round(((x1 + x2) / 2000.0) * sw))
            cy = int(round(((y1 + y2) / 2000.0) * sh))
            return cx, cy
        cx = int(round((x1 + x2) / 2.0))
        cy = int(round((y1 + y2) / 2.0))
        return cx, cy

    raw_point = item.get("point")
    if isinstance(raw_point, (list, tuple)) and len(raw_point) >= 2:
        try:
            px, py = float(raw_point[0]), float(raw_point[1])
        except (TypeError, ValueError):
            return None
        if (
            0.0 <= px <= 1.0
            and 0.0 <= py <= 1.0
            and (isinstance(raw_point[0], float) or isinstance(raw_point[1], float))
        ):
            return int(round(px * sw)), int(round(py * sh))
        if is_1000 and 0.0 <= px <= 1000.0 and 0.0 <= py <= 1000.0:
            return int(round((px / 1000.0) * sw)), int(round((py / 1000.0) * sh))
        return int(round(px)), int(round(py))

    return None


def _find_containing_mark(
    index_map: dict[int, dict[str, Any]],
    cx: int,
    cy: int,
) -> tuple[int, dict[str, Any]] | None:
    hits: list[tuple[int, int, int, dict[str, Any]]] = []
    for mark_id, entry in (index_map or {}).items():
        bounds = entry.get("bounds")
        if not isinstance(bounds, (list, tuple)) or len(bounds) < 4:
            continue
        bx, by, bw, bh = int(bounds[0]), int(bounds[1]), int(bounds[2]), int(bounds[3])
        if bx <= cx <= bx + bw and by <= cy <= by + bh:
            area = max(1, bw * bh)
            ecx = bx + bw // 2
            ecy = by + bh // 2
            dist2 = (cx - ecx) ** 2 + (cy - ecy) ** 2
            hits.append((area, dist2, mark_id, entry))
    if not hits:
        return None
    hits.sort(key=lambda row: (row[0], row[1]))
    _, _, best_id, best_entry = hits[0]
    return best_id, best_entry


def resolve_som_candidate(
    item: dict[str, Any],
    index_map: dict[int, dict[str, Any]],
    *,
    action: str,
    value: str,
    platform: str,
    screen_size: tuple[int, int] | None = None,
    crop_box: tuple[int, int, int, int] | None = None,
    scale_xy: tuple[float, float] = (1.0, 1.0),
) -> dict[str, Any] | None:
    """将模型输出项（``mark_id`` / ``index`` / ``bbox`` / ``point``）解析为执行候选。"""
    if not isinstance(item, dict):
        return None

    try:
        raw_conf = item.get("confidence")
        conf = float(raw_conf) if raw_conf is not None else 0.7
    except (TypeError, ValueError):
        conf = 0.7
    conf = max(0.0, min(1.0, conf))
    reason = str(item.get("reason") or "")[:200]

    # Priority 1: mark_id / index
    raw_mark = item.get("mark_id") if item.get("mark_id") is not None else item.get("index")
    if raw_mark is not None and not isinstance(raw_mark, bool):
        try:
            mark_id = int(raw_mark)
        except (TypeError, ValueError):
            mark_id = -1
        entry = (index_map or {}).get(mark_id)
        if isinstance(entry, dict):
            loc = str(entry.get("locator") or "").strip()
            center = entry.get("center") or (0, 0)
            cx, cy = int(center[0]), int(center[1])
            if loc:
                orig_x, orig_y = _inverse_transform_point(
                    cx, cy, crop_box=crop_box, scale_xy=scale_xy
                )
                return _build_locator_candidate(
                    locator=loc,
                    action=action,
                    value=value,
                    platform=platform,
                    confidence=conf,
                    reason=reason or f"som mark [{mark_id}]",
                    resolver="vision_som",
                    extra={"mark_id": mark_id, "coordinate_click": {"x": orig_x, "y": orig_y}},
                )
            return _build_coordinate_candidate(
                cx=cx,
                cy=cy,
                platform=platform,
                confidence=conf,
                reason=reason or f"som mark [{mark_id}] coordinate",
                resolver="vision_som",
                extra={"mark_id": mark_id},
                crop_box=crop_box,
                scale_xy=scale_xy,
            )

    # Priority 2: bbox / point
    sw, sh = _screen_size_for_resolve(index_map, screen_size)
    center = _extract_center_from_bbox_or_point(item, sw=sw, sh=sh)
    if center is not None:
        cx, cy = center
        hit = _find_containing_mark(index_map, cx, cy)
        if hit is not None:
            hit_id, hit_entry = hit
            hit_loc = str(hit_entry.get("locator") or "").strip()
            if hit_loc:
                orig_x, orig_y = _inverse_transform_point(
                    cx, cy, crop_box=crop_box, scale_xy=scale_xy
                )
                return _build_locator_candidate(
                    locator=hit_loc,
                    action=action,
                    value=value,
                    platform=platform,
                    confidence=conf,
                    reason=reason or f"som bbox->mark [{hit_id}]",
                    resolver="vision_som",
                    extra={
                        "mark_id": hit_id,
                        "coordinate_click": {"x": orig_x, "y": orig_y},
                    },
                )
        return _build_coordinate_candidate(
            cx=cx,
            cy=cy,
            platform=platform,
            confidence=conf,
            reason=reason,
            resolver="vision_som_coord",
            crop_box=crop_box,
            scale_xy=scale_xy,
        )

    return None
