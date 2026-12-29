"""舰队健康告警（薄版）：Runner 离线边沿 + 设备池清空边沿 + 冷却。"""

from __future__ import annotations

import json
import logging
import os
import time
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session, selectinload

from ...core.models import DeviceRow, RunnerRow, utcnow
from ...core.settings import (
    alert_on_device_empty,
    alert_on_runner_offline,
    alert_runner_offline_cooldown_sec,
    alert_webhook_url,
)
from ..shared import BEST_EFFORT_ERRS, is_online

logger = logging.getLogger(__name__)

# 进程内边沿状态；重启后不告警历史离线，避免冷启动风暴
_last_online: dict[str, bool] = {}
_last_alert_mono: dict[str, float] = {}
_last_online_device_count: int | None = None
_device_empty_alert_mono: float = 0.0

_DEVICE_EMPTY_KEY = "__device_pool_empty__"


def reset_fleet_alert_state() -> None:
    """测试用：清空边沿与冷却记忆。"""
    global _last_online_device_count, _device_empty_alert_mono
    _last_online.clear()
    _last_alert_mono.clear()
    _last_online_device_count = None
    _device_empty_alert_mono = 0.0


def runner_offline_cooldown_sec() -> int:

    return alert_runner_offline_cooldown_sec()


def check_runner_offline_alerts(db: Session) -> list[str]:
    """扫描 Runner：若某节点由在线变为离线则告警。

    返回本次发出告警的 runner_id 列表（便于单测/日志）。
    """

    if not alert_on_runner_offline():
        return []
    if not alert_webhook_url():
        return []

    now = utcnow()
    cooldown = max(60, int(runner_offline_cooldown_sec()))
    rows = list(db.scalars(select(RunnerRow)).all())
    newly: list[tuple[str, str]] = []
    mono = time.monotonic()

    for row in rows:
        rid = str(row.runner_id or "").strip()
        if not rid:
            continue
        online = is_online(row.last_heartbeat_at, now=now)
        prev = _last_online.get(rid)
        _last_online[rid] = online
        if prev is not True or online:
            continue
        last = _last_alert_mono.get(rid, 0.0)
        if mono - last < cooldown:
            continue
        _last_alert_mono[rid] = mono
        label = str(row.hostname or "").strip() or rid
        newly.append((rid, label))

    if not newly:
        return []

    ids = [r for r, _ in newly]
    try:
        from ...ops.notify import notify_alert  # 延迟：通知通道可选

        detail: dict[str, Any] = {
            "runner_ids": ids[:20],
            "count": len(ids),
        }
        if len(newly) == 1:
            summary = f"Runner 离线: {newly[0][1]} ({newly[0][0]})"
        else:
            summary = f"{len(newly)} 个 Runner 离线: {', '.join(ids[:5])}"
        notify_alert("runners.offline", summary=summary, detail=detail)
    except BEST_EFFORT_ERRS as exc:
        logger.warning("runner offline alert failed: %s", exc)
    return ids


def _count_online_runners(db: Session, *, now) -> int:
    n = 0
    for row in db.scalars(select(RunnerRow)).all():
        if is_online(row.last_heartbeat_at, now=now):
            n += 1
    return n


def _count_online_devices(db: Session, *, now) -> int:
    rows = list(
        db.scalars(select(DeviceRow).options(selectinload(DeviceRow.runner))).all()
    )
    n = 0
    for d in rows:
        r = d.runner
        if r is not None and is_online(r.last_heartbeat_at, now=now):
            n += 1
    return n


def check_device_pool_empty_alerts(db: Session) -> bool:
    """在线 Runner>0 且在线设备数由 >0 变为 0 时告警。

    返回是否发出告警。
    """
    global _last_online_device_count, _device_empty_alert_mono


    if not alert_on_device_empty():
        return False
    if not alert_webhook_url():
        return False

    now = utcnow()
    online_runners = _count_online_runners(db, now=now)
    online_devices = _count_online_devices(db, now=now)
    prev = _last_online_device_count
    _last_online_device_count = online_devices

    if prev is None or prev <= 0 or online_devices > 0:
        return False
    if online_runners <= 0:
        # 无在线 Runner 时由 Runner 离线告警覆盖，避免双响
        return False

    cooldown = max(60, int(runner_offline_cooldown_sec()))
    mono = time.monotonic()
    if mono - _device_empty_alert_mono < cooldown:
        return False
    _device_empty_alert_mono = mono
    _last_alert_mono[_DEVICE_EMPTY_KEY] = mono

    try:
        from ...ops.notify import notify_alert  # 延迟：通知通道可选

        notify_alert(
            "devices.pool_empty",
            summary=f"在线设备池已清空（仍有 {online_runners} 个 Runner 在线）",
            detail={
                "online_runners": online_runners,
                "prev_online_devices": prev,
                "online_devices": online_devices,
            },
        )
    except BEST_EFFORT_ERRS as exc:
        logger.warning("device pool empty alert failed: %s", exc)
    return True


def _device_alert_temp_c() -> float:
    raw = os.environ.get("MC_DEVICE_ALERT_TEMP_C", "").strip()
    if not raw:
        return 42.0
    try:
        return float(raw)
    except ValueError:
        return 42.0


def _device_alert_battery_pct() -> float:
    raw = os.environ.get("MC_DEVICE_ALERT_BATTERY_PCT", "").strip()
    if not raw:
        return 15.0
    try:
        return float(raw)
    except ValueError:
        return 15.0


def _device_auto_quarantine_enabled() -> bool:
    raw = os.environ.get("MC_DEVICE_AUTO_QUARANTINE", "").strip().lower()
    return raw in ("1", "true", "yes", "on")


def _parse_device_health(device: DeviceRow) -> dict[str, Any]:
    raw = getattr(device, "health_json", None) or "{}"
    if isinstance(raw, dict):
        return raw
    try:
        parsed = json.loads(str(raw))
        return parsed if isinstance(parsed, dict) else {}
    except (TypeError, ValueError, json.JSONDecodeError):
        return {}


def check_device_health_alerts(db: Session) -> dict[str, list[str]]:
    """巡检在线设备 health_json：高温 / 低电量告警与可选空闲设备自动隔离。"""
    now = utcnow()
    mono = time.monotonic()
    cooldown = max(60, int(runner_offline_cooldown_sec()))
    temp_limit = _device_alert_temp_c()
    battery_limit = _device_alert_battery_pct()
    auto_quarantine = _device_auto_quarantine_enabled()

    rows = list(
        db.scalars(select(DeviceRow).options(selectinload(DeviceRow.runner))).all()
    )
    overheating_alerts: list[dict[str, Any]] = []
    low_battery_alerts: list[dict[str, Any]] = []
    quarantined_ids: list[str] = []
    dirty = False

    for device in rows:
        runner = device.runner
        if runner is None or not is_online(runner.last_heartbeat_at, now=now):
            continue
        health = _parse_device_health(device)
        if not health:
            continue

        reasons: list[str] = []
        dev_key = str(device.id or device.udid or "")

        raw_temp = health.get("battery_temp_c")
        if raw_temp is not None:
            try:
                temp_c = float(raw_temp)
            except (TypeError, ValueError):
                temp_c = None
            if temp_c is not None and temp_c > temp_limit:
                reasons.append(f"overheating ({temp_c:.1f}°C > {temp_limit:.1f}°C)")
                alert_key = f"devices.overheating:{dev_key}"
                if mono - _last_alert_mono.get(alert_key, 0.0) >= cooldown:
                    _last_alert_mono[alert_key] = mono
                    overheating_alerts.append(
                        {
                            "device_id": device.id,
                            "udid": device.udid,
                            "runner_id": device.runner_id,
                            "battery_temp_c": temp_c,
                            "threshold_c": temp_limit,
                        }
                    )

        raw_lvl = health.get("battery_level")
        if raw_lvl is not None:
            try:
                lvl = float(raw_lvl)
            except (TypeError, ValueError):
                lvl = None
            if lvl is not None and lvl < battery_limit:
                reasons.append(f"low battery ({int(lvl)}% < {int(battery_limit)}%)")
                alert_key = f"devices.low_battery:{dev_key}"
                if mono - _last_alert_mono.get(alert_key, 0.0) >= cooldown:
                    _last_alert_mono[alert_key] = mono
                    low_battery_alerts.append(
                        {
                            "device_id": device.id,
                            "udid": device.udid,
                            "runner_id": device.runner_id,
                            "battery_level": lvl,
                            "threshold_pct": battery_limit,
                        }
                    )

        if auto_quarantine and reasons:
            is_busy = bool((device.busy_job_id or "").strip())
            if not is_busy and not device.admin_disabled:
                device.admin_disabled = True
                device.health_note = f"auto-quarantined: {'; '.join(reasons)}"
                quarantined_ids.append(str(device.udid or device.id))
                dirty = True

    if dirty:
        db.commit()

    webhook = alert_webhook_url()
    if webhook and overheating_alerts:
        try:
            from ...ops.notify import notify_alert

            udids = [str(item["udid"]) for item in overheating_alerts]
            notify_alert(
                "devices.overheating",
                summary=f"{len(overheating_alerts)} 台设备高温告警: {', '.join(udids[:5])}",
                detail={"devices": overheating_alerts[:20], "count": len(overheating_alerts)},
            )
        except BEST_EFFORT_ERRS as exc:
            logger.warning("device overheating alert failed: %s", exc)

    if webhook and low_battery_alerts:
        try:
            from ...ops.notify import notify_alert

            udids = [str(item["udid"]) for item in low_battery_alerts]
            notify_alert(
                "devices.low_battery",
                summary=f"{len(low_battery_alerts)} 台设备低电量告警: {', '.join(udids[:5])}",
                detail={"devices": low_battery_alerts[:20], "count": len(low_battery_alerts)},
            )
        except BEST_EFFORT_ERRS as exc:
            logger.warning("device low battery alert failed: %s", exc)

    return {
        "overheating": [str(item["udid"]) for item in overheating_alerts],
        "low_battery": [str(item["udid"]) for item in low_battery_alerts],
        "quarantined": quarantined_ids,
    }


def tick_fleet_alerts(db: Session) -> dict[str, Any]:
    """scheduler 单次调用：Runner 离线 + 设备池清空 + 设备健康巡检。"""
    offline_ids = check_runner_offline_alerts(db)
    empty = check_device_pool_empty_alerts(db)
    health = check_device_health_alerts(db)
    return {
        "runner_offline": offline_ids,
        "device_pool_empty": empty,
        "device_overheating": health["overheating"],
        "device_low_battery": health["low_battery"],
        "device_quarantined": health["quarantined"],
    }
