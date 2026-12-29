"""中期能力测试：设备健康遥测与自动隔离、runtime_config mtime 失效、AI 用量 DB 持久化与 USD 成本。"""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from autopilot_platform.core.schemas import DeviceInfo, HeartbeatIn, RunnerRegister
from autopilot_platform.platform.ai import ai_usage
from autopilot_platform.platform.core import db as db_mod
from autopilot_platform.platform.core.models import (
    AiUsageDailyRow,
    Base,
    DeviceRow,
    RunnerRow,
    utcnow,
)
from autopilot_platform.platform.ops import runtime_config
from autopilot_platform.platform.services.execution.runners.registry import (
    heartbeat,
    register_runner,
)
from autopilot_platform.platform.services.observability import fleet_alerts
from autopilot_platform.runner import local_devices


def _make_memory_session_factory() -> sessionmaker[Session]:
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
        future=True,
    )
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine, autoflush=False, autocommit=False, future=True)


def test_android_health_parsing_cache_and_to_dict(monkeypatch):
    local_devices.reset_android_props_cache()
    calls = {"n": 0}
    sample = (
        "Current Battery Service state:\n"
        "  AC powered: false\n"
        "  USB powered: true\n"
        "  level: 78\n"
        "  scale: 100\n"
        "  temperature: 365\n"
    )

    def _fake_adb(args: list[str], timeout: int = 30) -> str:
        _ = timeout
        if args == ["devices"]:
            return "List of devices attached\nSER-01\tdevice\n"
        if "dumpsys" in args and "battery" in args:
            calls["n"] += 1
            return sample
        if "getprop" in args:
            return "Pixel"
        return ""

    monkeypatch.setattr(local_devices, "_adb_bin", lambda: "adb")
    monkeypatch.setattr(local_devices, "_run_adb", _fake_adb)

    h1 = local_devices._android_health("SER-01")
    assert h1 == {"battery_level": 78, "battery_temp_c": 36.5}
    # 60s TTL 命中缓存，不重复调用 adb
    h2 = local_devices._android_health("SER-01")
    assert h2 == h1
    assert calls["n"] == 1

    devices = local_devices.list_android_devices()
    assert len(devices) == 1
    d = devices[0]
    assert d.health == {"battery_level": 78, "battery_temp_c": 36.5}
    as_dict = d.to_dict()
    assert as_dict["udid"] == "SER-01"
    assert as_dict["health"] == {"battery_level": 78, "battery_temp_c": 36.5}


def test_android_health_failure_does_not_break_listing(monkeypatch):
    local_devices.reset_android_props_cache()

    def _fake_adb(args: list[str], timeout: int = 30) -> str:
        _ = timeout
        if args == ["devices"]:
            return "List of devices attached\nSER-ERR\tdevice\n"
        if "dumpsys" in args:
            raise RuntimeError("adb battery probe failed")
        return ""

    monkeypatch.setattr(local_devices, "_adb_bin", lambda: "adb")
    monkeypatch.setattr(local_devices, "_run_adb", _fake_adb)

    devices = local_devices.list_android_devices()
    assert len(devices) == 1
    assert devices[0].udid == "SER-ERR"
    assert devices[0].health == {}


def test_heartbeat_persists_device_health_json():
    sf = _make_memory_session_factory()
    with sf() as db:
        register_runner(
            db,
            RunnerRegister(runner_id="r-health", hostname="host-h"),
        )
        dev = DeviceInfo(
            udid="dev-01",
            platform="android",
            name="Pixel 9",
            state="ready",
            health={"battery_level": 64, "battery_temp_c": 37.2, "storage_free_mb": 4096},
        )
        heartbeat(
            db,
            HeartbeatIn(
                runner_id="r-health",
                inventory=[dev],
                devices=[dev],
            ),
        )
        row = db.scalar(select(DeviceRow).where(DeviceRow.udid == "dev-01"))
        assert row is not None
        assert json.loads(row.health_json) == {
            "battery_level": 64,
            "battery_temp_c": 37.2,
            "storage_free_mb": 4096,
        }


def test_fleet_alerts_overheating_low_battery_and_auto_quarantine(monkeypatch):
    fleet_alerts.reset_fleet_alert_state()
    monkeypatch.setenv("MC_DEVICE_ALERT_TEMP_C", "42.0")
    monkeypatch.setenv("MC_DEVICE_ALERT_BATTERY_PCT", "15")
    monkeypatch.setenv("MC_DEVICE_AUTO_QUARANTINE", "1")
    monkeypatch.setattr(fleet_alerts, "alert_webhook_url", lambda: "http://127.0.0.1:9/alert")
    monkeypatch.setattr(fleet_alerts, "alert_runner_offline_cooldown_sec", lambda: 60)

    sent: list[tuple[str, str, dict]] = []

    def _capture(event: str, *, summary: str, detail=None):
        sent.append((event, summary, dict(detail or {})))

    monkeypatch.setattr("autopilot_platform.platform.ops.notify.notify_alert", _capture)

    sf = _make_memory_session_factory()
    now = utcnow()
    with sf() as db:
        runner = RunnerRow(
            runner_id="r-fleet",
            hostname="host-fleet",
            last_heartbeat_at=now,
        )
        db.add(runner)
        idle_hot = DeviceRow(
            id="d-idle-hot",
            runner_id="r-fleet",
            udid="udid-idle-hot",
            platform="android",
            state="ready",
            health_json=json.dumps({"battery_level": 80, "battery_temp_c": 45.5}),
            busy_job_id=None,
            admin_disabled=False,
        )
        busy_low = DeviceRow(
            id="d-busy-low",
            runner_id="r-fleet",
            udid="udid-busy-low",
            platform="android",
            state="busy",
            health_json=json.dumps({"battery_level": 8, "battery_temp_c": 35.0}),
            busy_job_id="job-running-1",
            admin_disabled=False,
        )
        healthy = DeviceRow(
            id="d-ok",
            runner_id="r-fleet",
            udid="udid-ok",
            platform="android",
            state="ready",
            health_json=json.dumps({"battery_level": 90, "battery_temp_c": 32.0}),
            busy_job_id=None,
            admin_disabled=False,
        )
        db.add_all([idle_hot, busy_low, healthy])
        db.commit()

        result = fleet_alerts.check_device_health_alerts(db)
        assert result["overheating"] == ["udid-idle-hot"]
        assert result["low_battery"] == ["udid-busy-low"]
        # 空闲高温设备被自动隔离；正在执行任务的低电量设备不被中断隔离
        assert result["quarantined"] == ["udid-idle-hot"]

        db.refresh(idle_hot)
        db.refresh(busy_low)
        db.refresh(healthy)
        assert idle_hot.admin_disabled is True
        assert "overheating" in idle_hot.health_note
        assert busy_low.admin_disabled is False
        assert healthy.admin_disabled is False

    events = [e for e, _, _ in sent]
    assert "devices.overheating" in events
    assert "devices.low_battery" in events


def test_runtime_config_mtime_reload_across_workers(tmp_path: Path, monkeypatch):
    cfg_path = tmp_path / "mc_runtime_config.json"
    monkeypatch.setenv("MC_RUNTIME_CONFIG", str(cfg_path))
    monkeypatch.setenv("MC_RUNTIME_CONFIG_CHECK_INTERVAL_SEC", "2.0")

    clock = {"t": 1000.0}
    monkeypatch.setattr(runtime_config.time, "monotonic", lambda: clock["t"])

    cfg_path.write_text(json.dumps({"MC_JOB_STALE_SEC": "300"}), encoding="utf-8")
    runtime_config.reload_runtime_config()
    assert runtime_config.cfg_str("MC_JOB_STALE_SEC", "60") == "300"

    # 模拟另一 Worker 写入新配置并更新 mtime
    cfg_path.write_text(json.dumps({"MC_JOB_STALE_SEC": "900"}), encoding="utf-8")
    st = os.stat(cfg_path)
    os.utime(cfg_path, ns=(st.st_atime_ns, st.st_mtime_ns + 5_000_000_000))

    # 2s 检查窗口内沿用缓存
    clock["t"] = 1001.0
    assert runtime_config.cfg_str("MC_JOB_STALE_SEC", "60") == "300"

    # 超过 2s 后检测到 mtime 变化自动重载
    clock["t"] = 1002.5
    assert runtime_config.cfg_str("MC_JOB_STALE_SEC", "60") == "900"


def test_ai_usage_cost_estimation_and_override(monkeypatch):
    monkeypatch.delenv("AP_AI_MODEL_PRICING_JSON", raising=False)
    # gpt-4o: input=2.50, output=10.00, cached=1.25 per 1M
    cost = ai_usage.estimate_cost_usd(
        "gpt-4o",
        {
            "prompt_tokens": 1_000_000,
            "cached_tokens": 500_000,
            "completion_tokens": 100_000,
        },
    )
    # 500k*2.50 + 500k*1.25 + 100k*10.00 = 1.25 + 0.625 + 1.00 = 2.875
    assert cost == pytest.approx(2.875, abs=1e-6)

    # 前缀最长匹配：gpt-4o-mini-2024-07-18 命中 gpt-4o-mini 而非 gpt-4o
    mini_cost = ai_usage.estimate_cost_usd(
        "gpt-4o-mini-2024-07-18",
        {"prompt_tokens": 1_000_000, "completion_tokens": 0},
    )
    assert mini_cost == pytest.approx(0.15, abs=1e-6)

    # 未知模型返回 0.0
    assert ai_usage.estimate_cost_usd("unknown-model-xyz", {"prompt_tokens": 1000}) == 0.0

    # 环境变量覆盖定价
    monkeypatch.setenv(
        "AP_AI_MODEL_PRICING_JSON",
        json.dumps({"custom-llm": {"input": 4.0, "output": 8.0, "cached": 1.0}}),
    )
    custom_cost = ai_usage.estimate_cost_usd(
        "custom-llm",
        {"prompt_tokens": 500_000, "completion_tokens": 250_000},
    )
    assert custom_cost == pytest.approx(4.0, abs=1e-6)


def test_ai_usage_db_persistence_across_worker_cache_resets(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("MC_ARTIFACTS_DIR", str(tmp_path / "artifacts"))
    monkeypatch.delenv("AP_AI_MODEL_PRICING_JSON", raising=False)
    monkeypatch.setenv("AP_AI_DAILY_TOKEN_BUDGET", "2500")
    monkeypatch.setenv("AP_AI_ENFORCE_TOKEN_BUDGET", "1")

    sf = _make_memory_session_factory()
    monkeypatch.setattr(db_mod, "_SessionLocal", sf)
    ai_usage.reset_for_tests()

    # Worker 1 记录一次调用
    rec1 = ai_usage.record_usage(
        {"prompt_tokens": 1000, "completion_tokens": 500, "total_tokens": 1500},
        source="chat",
        model="gpt-4o",
        provider="openai",
        project_id="proj-1",
        org_id="org-1",
    )
    assert rec1["cost_usd"] > 0

    # 模拟 Worker 2：清空进程内存与本地 JSONL，仅共享 DB
    for p in (tmp_path / "ai_usage").glob("*.jsonl"):
        p.unlink()
    ai_usage.reset_for_tests()

    # Worker 2 记录第二次调用
    rec2 = ai_usage.record_usage(
        {"prompt_tokens": 1000, "completion_tokens": 500, "total_tokens": 1500},
        source="chat",
        model="gpt-4o",
        provider="openai",
        project_id="proj-1",
        org_id="org-1",
    )
    assert rec2["cost_usd"] == pytest.approx(rec1["cost_usd"], abs=1e-8)

    # 再清空进程缓存模拟 Worker 3 读取汇总与检查预算
    for p in (tmp_path / "ai_usage").glob("*.jsonl"):
        p.unlink()
    ai_usage.reset_for_tests()

    summary = ai_usage.today_summary(project_id="proj-1")
    assert summary["total_tokens"] == 3000
    assert summary["calls"] == 2
    assert summary["project_total_tokens"] == 3000
    assert summary["cost_usd"] == pytest.approx(rec1["cost_usd"] * 2, abs=1e-5)
    assert summary["org_count"] == 1

    # DB 中应有 global / project / org 三个 bucket
    with sf() as db:
        rows = list(db.scalars(select(AiUsageDailyRow)).all())
        scopes = {(r.scope_type, r.scope_id) for r in rows}
        assert ("global", "") in scopes
        assert ("project", "proj-1") in scopes
        assert ("org", "org-1") in scopes

    # 跨 Worker 预算拦截生效（3000 >= 2500）
    with pytest.raises(RuntimeError, match="预算"):
        ai_usage.check_budget_before_call(project_id="proj-1", org_id="org-1")
