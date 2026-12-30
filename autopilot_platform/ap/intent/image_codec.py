"""Headless image cropping, scaling, WebP/JPEG compression, and 2 MiB hard-cap codec.

Supports OpenCV (``cv2``) with automatic Pillow (``PIL``) fallback so headless
environments without OpenCV still get tight ROI cropping, long-side clamping,
WebP/JPEG encoding, and strict ``HARD_MAX_IMAGE_BYTES`` enforcement.
"""

from __future__ import annotations

import io
import logging
import os
from collections.abc import Callable
from typing import Any

log = logging.getLogger(__name__)

# DeepSeek 官方硬上限是 8192，那是拒收线，不是发送目标。
# Midscene mobile 建议 shrink×2；定位任务裁后长边 384 足够（约 1 个 vision tile）。
DEEPSEEK_VISION_MAX_SIDE = 8192
CROP_PAD_PX = 16
CROP_PAD_RATIO = 0.08
CROP_SKIP_COVER = 0.70
CROP_FOCUS_MAX = 3
CROP_TARGET_LONG_SIDE = 384
CROP_ENHANCED_LONG_SIDE = 512
CROP_MAX_KB = 96
UNCROPPED_MAX_SIDE = 512
HARD_MAX_IMAGE_BYTES = 2 * 1024 * 1024  # 2 MiB strict ceiling
DEEPSEEK_VISION_LOW_SIDE = CROP_TARGET_LONG_SIDE
DEEPSEEK_VISION_TARGET_LONG_SIDE = CROP_TARGET_LONG_SIDE


def _valid_box(raw: tuple[Any, Any, Any, Any]) -> tuple[int, int, int, int] | None:
    try:
        x, y, w, h = int(raw[0]), int(raw[1]), int(raw[2]), int(raw[3])
    except (TypeError, ValueError):
        return None
    return (x, y, w, h) if w > 0 and h > 0 else None


def parse_element_bounds(el: dict[str, Any]) -> tuple[int, int, int, int] | None:
    """归一化 ``bounds`` / ``rect`` / compact ``p`` 为 ``(x, y, w, h)``。"""
    if not isinstance(el, dict):
        return None
    bounds = el.get("bounds") or el.get("rect")
    if isinstance(bounds, (list, tuple)) and len(bounds) >= 4:
        return _valid_box((bounds[0], bounds[1], bounds[2], bounds[3]))
    if isinstance(bounds, dict):
        return _valid_box(
            (
                bounds.get("x", 0),
                bounds.get("y", 0),
                bounds.get("w", bounds.get("width", 0)),
                bounds.get("h", bounds.get("height", 0)),
            )
        )
    pos = el.get("p")
    if isinstance(pos, str) and pos.count(",") >= 3:
        parts = pos.split(",")
        return _valid_box((parts[0], parts[1], parts[2], parts[3]))
    return None


def union_element_bounds(
    elements: list[dict[str, Any]],
    image_w: int,
    image_h: int,
    *,
    pad_ratio: float = CROP_PAD_RATIO,
    pad_px: int = CROP_PAD_PX,
    skip_cover: float = CROP_SKIP_COVER,
) -> tuple[int, int, int, int] | None:
    """意图控件外包 + 少量 padding。小目标保持小；铺满整屏则不裁。"""
    iw, ih = max(1, int(image_w)), max(1, int(image_h))
    boxes = [
        parsed
        for el in (elements or [])
        if isinstance(el, dict) and (parsed := parse_element_bounds(el))
    ]
    if not boxes:
        return None
    x0 = min(b[0] for b in boxes)
    y0 = min(b[1] for b in boxes)
    x1 = max(b[0] + b[2] for b in boxes)
    y1 = max(b[1] + b[3] for b in boxes)
    pad_x = max(int(pad_px), int(max(0, x1 - x0) * pad_ratio))
    pad_y = max(int(pad_px), int(max(0, y1 - y0) * pad_ratio))
    x0, y0 = max(0, x0 - pad_x), max(0, y0 - pad_y)
    x1, y1 = min(iw, x1 + pad_x), min(ih, y1 + pad_y)
    w, h = x1 - x0, y1 - y0
    if w <= 0 or h <= 0 or (w * h) / float(iw * ih) >= skip_cover:
        return None
    return int(x0), int(y0), int(w), int(h)


def shift_element_bounds(
    elements: list[dict[str, Any]],
    box: tuple[int, int, int, int],
) -> list[dict[str, Any]]:
    """把控件坐标平移到预裁剪后的图坐标系，避免 DOM ``p`` 与截图错位。"""
    ox, oy = int(box[0]), int(box[1])
    out: list[dict[str, Any]] = []
    for el in elements or []:
        if not isinstance(el, dict):
            continue
        copied = dict(el)
        parsed = parse_element_bounds(copied)
        if parsed:
            x, y, w, h = parsed
            shifted = [x - ox, y - oy, w, h]
            copied["bounds"] = shifted
            if "rect" in copied:
                copied["rect"] = shifted
        out.append(copied)
    return out


def scale_element_bounds(
    elements: list[dict[str, Any]],
    scale_x: float,
    scale_y: float,
) -> list[dict[str, Any]]:
    """按比例缩放控件 ``bounds`` / ``rect``（图被等比缩小后保持 SoM 与 DOM 对齐）。"""
    sx, sy = float(scale_x), float(scale_y)
    out: list[dict[str, Any]] = []
    for el in elements or []:
        if not isinstance(el, dict):
            continue
        copied = dict(el)
        parsed = parse_element_bounds(copied)
        if parsed and sx > 0.0 and sy > 0.0:
            x, y, w, h = parsed
            nx, ny = int(round(x * sx)), int(round(y * sy))
            nw, nh = max(1, int(round(w * sx))), max(1, int(round(h * sy)))
            scaled = [nx, ny, nw, nh]
            copied["bounds"] = scaled
            if "rect" in copied:
                copied["rect"] = scaled
            if isinstance(copied.get("p"), str):
                copied["p"] = f"{nx},{ny},{nw},{nh}"
        out.append(copied)
    return out


def _pil_lanczos(image_mod: Any) -> Any:
    resampling = getattr(image_mod, "Resampling", None)
    if resampling is not None and hasattr(resampling, "LANCZOS"):
        return resampling.LANCZOS
    return getattr(image_mod, "LANCZOS", 1)


def _crop_meta(reason: str = "skip") -> dict[str, Any]:
    return {"cropped": False, "box": None, "reason": reason, "scale_xy": [1.0, 1.0]}


def _clamp_target_size(
    w: int, h: int, *, cropped: bool, max_side: int
) -> tuple[int, int, int] | None:
    cap = max(64, int(max_side))
    if not cropped:
        cap = max(cap, UNCROPPED_MAX_SIDE)
    if max(w, h) <= cap:
        return None
    scale = float(cap) / float(max(w, h))
    return max(1, int(w * scale)), max(1, int(h * scale)), cap


def _precrop_pipeline(
    image_bytes: bytes,
    img: Any,
    elements: list[dict[str, Any]] | None,
    *,
    pad_ratio: float,
    max_side: int,
    size_fn: Callable[[Any], tuple[int, int]],
    crop_fn: Callable[[Any, int, int, int, int], Any | None],
    resize_fn: Callable[[Any, int, int], Any],
    encode_fn: Callable[[Any], bytes | None],
    backend: str,
) -> tuple[bytes, str, dict[str, Any]]:
    meta = _crop_meta()
    src_w, src_h = size_fn(img)
    crop_box = union_element_bounds(elements or [], src_w, src_h, pad_ratio=pad_ratio)
    cropped = img
    if crop_box is not None:
        x, y, cw, ch = crop_box
        roi = crop_fn(img, x, y, cw, ch)
        if roi is None:
            meta["reason"] = "empty_crop"
        else:
            cropped = roi
            meta = {
                "cropped": True,
                "box": [x, y, cw, ch],
                "reason": "element_union",
                "src_wh": [src_w, src_h],
                "scale_xy": [1.0, 1.0],
            }
    else:
        meta["reason"] = "no_elements" if not elements else "full_frame_or_no_bounds"

    pre_w, pre_h = size_fn(cropped)
    clamped = _clamp_target_size(pre_w, pre_h, cropped=bool(meta["cropped"]), max_side=max_side)
    if clamped is not None:
        dst_w, dst_h, cap = clamped
        cropped = resize_fn(cropped, dst_w, dst_h)
        meta["clamped_side"] = cap
        meta["scale_xy"] = [float(dst_w) / float(pre_w), float(dst_h) / float(pre_h)]
        if not meta["cropped"]:
            meta["reason"] = "max_side"
    else:
        meta["scale_xy"] = [1.0, 1.0]

    encoded = encode_fn(cropped)
    if encoded is None:
        return image_bytes, "image/png", {**meta, "reason": "encode_failed", "cropped": False}
    dst_w, dst_h = size_fn(cropped)
    meta["dst_wh"] = [int(dst_w), int(dst_h)]
    meta["backend"] = backend
    return encoded, "image/png", meta


def _precrop_with_pillow(
    image_bytes: bytes,
    elements: list[dict[str, Any]] | None,
    *,
    pad_ratio: float,
    max_side: int,
) -> tuple[bytes, str, dict[str, Any]]:
    try:
        from PIL import Image
    except ImportError:
        return image_bytes, "image/png", _crop_meta("image_backend_unavailable")
    try:
        with Image.open(io.BytesIO(image_bytes)) as opened:
            img = opened.convert("RGB") if opened.mode not in ("RGB", "RGBA") else opened.copy()
    except (OSError, ValueError, TypeError):
        return image_bytes, "image/png", _crop_meta("decode_failed")

    resample = _pil_lanczos(Image)

    def _crop(im: Any, x: int, y: int, cw: int, ch: int) -> Any | None:
        roi = im.crop((x, y, x + cw, y + ch))
        return roi if roi.size[0] > 0 and roi.size[1] > 0 else None

    def _encode(im: Any) -> bytes | None:
        try:
            buf = io.BytesIO()
            im.save(buf, format="PNG")
            return buf.getvalue()
        except (OSError, ValueError, TypeError):
            return None

    return _precrop_pipeline(
        image_bytes, img, elements, pad_ratio=pad_ratio, max_side=max_side,
        size_fn=lambda im: im.size, crop_fn=_crop,
        resize_fn=lambda im, rw, rh: im.resize((rw, rh), resample),
        encode_fn=_encode, backend="pillow",
    )


def precrop_screenshot(
    image_bytes: bytes,
    elements: list[dict[str, Any]] | None = None,
    *,
    pad_ratio: float = CROP_PAD_RATIO,
    max_side: int = CROP_TARGET_LONG_SIDE,
) -> tuple[bytes, str, dict[str, Any]]:
    """按意图控件紧裁，再把长边压到 ``max_side``（默认 384，不是 8192）。

    支持 OpenCV + Pillow 双后端；无焦点控件时不裁，只把整图缩到 ``UNCROPPED_MAX_SIDE``。
    ``meta["scale_xy"]`` 记录缩放比例 ``[sx, sy]``（未缩放为 ``[1.0, 1.0]``）。
    """
    if not image_bytes:
        return b"", "image/png", _crop_meta("empty")
    try:
        # noinspection PyPackageRequirements,PyUnresolvedReferences
        import cv2  # type: ignore[import-untyped]
        # noinspection PyPackageRequirements,PyUnresolvedReferences
        import numpy as np  # type: ignore[import-untyped]
    except ImportError:
        return _precrop_with_pillow(
            image_bytes, elements, pad_ratio=pad_ratio, max_side=max_side
        )

    img = cv2.imdecode(np.frombuffer(image_bytes, dtype=np.uint8), cv2.IMREAD_COLOR)
    if img is None:
        return image_bytes, "image/png", _crop_meta("decode_failed")

    def _crop(mat: Any, x: int, y: int, cw: int, ch: int) -> Any | None:
        roi = mat[y : y + ch, x : x + cw]
        return roi if roi.size > 0 else None

    def _encode(mat: Any) -> bytes | None:
        ok, buf = cv2.imencode(".png", mat)
        return bytes(buf) if ok else None

    return _precrop_pipeline(
        image_bytes, img, elements, pad_ratio=pad_ratio, max_side=max_side,
        size_fn=lambda mat: (mat.shape[1], mat.shape[0]), crop_fn=_crop,
        resize_fn=lambda mat, rw, rh: cv2.resize(mat, (rw, rh), interpolation=cv2.INTER_AREA),
        encode_fn=_encode, backend="cv2",
    )


def _resolve_target_format(preferred_format: str | None) -> str:
    raw = preferred_format
    if raw is None:
        raw = os.environ.get("AUTOPILOT_VISION_IMAGE_FORMAT") or "jpeg"
    return "webp" if str(raw).strip().lower() in ("webp", "auto") else "jpeg"


def _quality_steps(quality: int, min_quality: int) -> list[int]:
    lo = max(10, min(95, int(min_quality)))
    hi = max(lo, min(95, int(quality)))
    steps = list(range(hi, lo - 1, -10))
    if steps[-1] != lo:
        steps.append(lo)
    return steps


def _compute_resize_target(
    w: int, h: int, *, target_short_side: int, max_long_side: int | None
) -> tuple[int, int]:
    nw, nh = w, h
    if max_long_side:
        long_side, cap = max(nh, nw), max(64, int(max_long_side))
        if long_side > cap:
            scale = float(cap) / float(long_side)
            nw, nh = max(1, int(nw * scale)), max(1, int(nh * scale))
    short_side = min(nh, nw)
    if short_side > max(64, int(target_short_side)):
        scale = float(target_short_side) / float(short_side)
        nw, nh = max(1, int(nw * scale)), max(1, int(nh * scale))
    return nw, nh


def _encode_to_budget(
    img: Any,
    *,
    encode_fn: Callable[[Any, int], tuple[bytes | None, str]],
    size_fn: Callable[[Any], tuple[int, int]],
    resize_fn: Callable[[Any, int, int], Any],
    quality: int,
    min_quality: int,
    effective_limit: int,
) -> tuple[bytes | None, str, int]:
    enc: bytes | None = None
    mime = "image/jpeg"
    used_q = quality
    for q in _quality_steps(quality, min_quality):
        enc, mime = encode_fn(img, q)
        used_q = q
        if enc is not None and len(enc) <= effective_limit:
            break

    cur_img = img
    while enc is not None and len(enc) > effective_limit:
        cw, ch = size_fn(cur_img)
        if min(cw, ch) <= 64:
            break
        nw, nh = max(64, int(cw * 0.8)), max(64, int(ch * 0.8))
        if (nw, nh) == (cw, ch):
            break
        cur_img = resize_fn(cur_img, nw, nh)
        enc, mime = encode_fn(cur_img, used_q)
    return enc, mime, used_q


def _compress_with_pillow(
    image_bytes: bytes,
    *,
    target_short_side: int,
    effective_limit: int,
    quality: int,
    min_quality: int,
    max_long_side: int | None,
    target_fmt: str,
) -> tuple[bytes, str]:
    try:
        from PIL import Image
    except ImportError:
        log.debug("image_codec: opencv and pillow unavailable, keep raw screenshot")
        return image_bytes, "image/png"
    try:
        with Image.open(io.BytesIO(image_bytes)) as opened:
            img = opened.convert("RGB")
    except (OSError, ValueError, TypeError):
        return image_bytes, "image/png"

    resample = _pil_lanczos(Image)
    w, h = img.size
    nw, nh = _compute_resize_target(
        w, h, target_short_side=target_short_side, max_long_side=max_long_side
    )
    if (nw, nh) != (w, h):
        img = img.resize((nw, nh), resample)

    def _encode(pil_img: Any, q: int) -> tuple[bytes | None, str]:
        if target_fmt == "webp":
            try:
                buf = io.BytesIO()
                pil_img.save(buf, format="WEBP", quality=q)
                return buf.getvalue(), "image/webp"
            except (KeyError, OSError, ValueError):
                pass
        try:
            buf = io.BytesIO()
            pil_img.save(buf, format="JPEG", quality=q, optimize=True)
            return buf.getvalue(), "image/jpeg"
        except (KeyError, OSError, ValueError):
            return None, "image/png"

    enc, mime, used_q = _encode_to_budget(
        img, encode_fn=_encode, size_fn=lambda im: im.size,
        resize_fn=lambda im, rw, rh: im.resize((rw, rh), resample),
        quality=quality, min_quality=min_quality, effective_limit=effective_limit,
    )
    if not enc:
        return image_bytes, "image/png"
    log.debug("image_codec(pillow): %sB -> %sB %s q=%s", len(image_bytes), len(enc), mime, used_q)
    return enc, mime


def compress_screenshot(
    image_bytes: bytes,
    *,
    target_short_side: int = 480,
    max_kb: int = 200,
    quality: int = 85,
    min_quality: int = 40,
    max_long_side: int | None = None,
    preferred_format: str | None = None,
) -> tuple[bytes, str]:
    """缩放到短边并压成 WebP/JPEG，强制 ``<= 2 MiB`` 硬顶；无 OpenCV 时回退 Pillow。

    ``preferred_format``：``"webp"`` | ``"jpeg"`` | ``"auto"``；为 ``None`` 时读
    ``AUTOPILOT_VISION_IMAGE_FORMAT``（未设置时默认 ``jpeg`` 保持向后兼容）。
    """
    if not image_bytes:
        return b"", "image/png"

    effective_limit = min(max(16, int(max_kb)) * 1024, HARD_MAX_IMAGE_BYTES)
    target_fmt = _resolve_target_format(preferred_format)
    try:
        # opencv-python-headless 提供 cv2；IDE 检查器常认不出包名映射
        # noinspection PyPackageRequirements,PyUnresolvedReferences
        import cv2  # type: ignore[import-untyped]
        # noinspection PyPackageRequirements,PyUnresolvedReferences
        import numpy as np  # type: ignore[import-untyped]
    except ImportError:
        return _compress_with_pillow(
            image_bytes, target_short_side=target_short_side, effective_limit=effective_limit,
            quality=quality, min_quality=min_quality, max_long_side=max_long_side,
            target_fmt=target_fmt,
        )

    img = cv2.imdecode(np.frombuffer(image_bytes, dtype=np.uint8), cv2.IMREAD_COLOR)
    if img is None:
        return image_bytes, "image/png"

    h, w = img.shape[:2]
    nw, nh = _compute_resize_target(
        w, h, target_short_side=target_short_side, max_long_side=max_long_side
    )
    if (nw, nh) != (w, h):
        img = cv2.resize(img, (nw, nh), interpolation=cv2.INTER_AREA)

    def _encode_cv2(mat: Any, q: int) -> tuple[bytes | None, str]:
        if target_fmt == "webp":
            webp_flag = getattr(cv2, "IMWRITE_WEBP_QUALITY", None)
            if webp_flag is not None:
                ok, buf = cv2.imencode(".webp", mat, [int(webp_flag), q])
                if ok:
                    return bytes(buf), "image/webp"
        ok, buf = cv2.imencode(".jpg", mat, [int(cv2.IMWRITE_JPEG_QUALITY), q])
        return (bytes(buf), "image/jpeg") if ok else (None, "image/png")

    enc, mime, used_q = _encode_to_budget(
        img, encode_fn=_encode_cv2, size_fn=lambda mat: (mat.shape[1], mat.shape[0]),
        resize_fn=lambda mat, rw, rh: cv2.resize(mat, (rw, rh), interpolation=cv2.INTER_AREA),
        quality=quality, min_quality=min_quality, effective_limit=effective_limit,
    )
    if not enc:
        return image_bytes, "image/png"
    log.debug("image_codec: %sB -> %sB %s q=%s", len(image_bytes), len(enc), mime, used_q)
    return enc, mime


def image_profile(
    *,
    enhanced: bool = False,
    element_count: int = 0,
    short_side: int | None = None,
    max_kb: int | None = None,
    detail: str | None = None,
) -> dict[str, Any]:
    """截图画质档位（借鉴 Midscene：首轮省 token，失败/无 DOM 时升质）。

    - standard：短边约 560（≈手机 shrink×2）、≤220KB、detail=low
    - no_dom：无控件摘要时略升，detail=auto
    - enhanced：短边 720、≤350KB、detail=high（定位失败重试）
    """
    ss = int(short_side) if short_side else None
    mk = int(max_kb) if max_kb else None
    if enhanced:
        return {
            "tier": "enhanced", "short_side": max(ss or 720, 720),
            "max_kb": max(mk or 350, 350), "detail": detail or "high",
            "dom_mode": "full", "quality": 90,
        }
    if element_count <= 0:
        return {
            "tier": "no_dom", "short_side": max(ss or 640, 640),
            "max_kb": max(mk or 280, 280),
            "detail": detail if detail in ("high", "auto", "original") else "auto",
            "dom_mode": None, "quality": 85,
        }
    return {
        "tier": "standard", "short_side": ss or 560, "max_kb": mk or 220,
        "detail": detail or "low", "dom_mode": None, "quality": 85,
    }
