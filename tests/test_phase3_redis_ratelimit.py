"""Phase 3: Redis backplane, API rate limit middleware, remote pub/sub hooks, and Helm chart."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
import yaml

pytest.importorskip("fastapi")
pytest.importorskip("sqlalchemy")

from fastapi.testclient import TestClient

from autopilot_platform.platform.app import create_app
from autopilot_platform.platform.core.db import reset_engine
from autopilot_platform.platform.core.redis_backplane import (
    RedisBackplane,
    get_backplane,
    reset_backplane,
)
from autopilot_platform.platform.services.remote import device_log_bus
from autopilot_platform.platform.services.remote.hub import DeviceRemoteSocketHub

REPO_ROOT = Path(__file__).resolve().parents[1]
HELM_DIR = REPO_ROOT / "deploy" / "helm" / "autopilot-platform"


class _FakePipeline:
    def __init__(self, client: "_FakeRedis") -> None:
        self._client = client
        self._ops: list[tuple[str, tuple[Any, ...]]] = []

    def zremrangebyscore(self, key: str, min_score: Any, max_score: float) -> "_FakePipeline":
        self._ops.append(("zremrangebyscore", (key, min_score, max_score)))
        return self

    def zadd(self, key: str, mapping: dict[str, float]) -> "_FakePipeline":
        self._ops.append(("zadd", (key, mapping)))
        return self

    def zcard(self, key: str) -> "_FakePipeline":
        self._ops.append(("zcard", (key,)))
        return self

    def expire(self, key: str, ttl: int) -> "_FakePipeline":
        self._ops.append(("expire", (key, ttl)))
        return self

    def execute(self) -> list[Any]:
        results: list[Any] = []
        for op, args in self._ops:
            self._client.recorded_ops.append((op, args))
            if op == "zremrangebyscore":
                key, _min_s, max_s = args
                zset = self._client.zsets.setdefault(key, {})
                removed = [m for m, score in zset.items() if score <= float(max_s)]
                for m in removed:
                    zset.pop(m, None)
                results.append(len(removed))
            elif op == "zadd":
                key, mapping = args
                zset = self._client.zsets.setdefault(key, {})
                zset.update(mapping)
                results.append(len(mapping))
            elif op == "zcard":
                (key,) = args
                results.append(len(self._client.zsets.get(key, {})))
            elif op == "expire":
                key, ttl = args
                self._client.expirations[key] = ttl
                results.append(True)
        return results


class _FakeRedis:
    def __init__(self) -> None:
        self.zsets: dict[str, dict[str, float]] = {}
        self.expirations: dict[str, int] = {}
        self.published: list[tuple[str, str]] = []
        self.recorded_ops: list[tuple[str, tuple[Any, ...]]] = []

    def pipeline(self) -> _FakePipeline:
        return _FakePipeline(self)

    def zrem(self, key: str, member: str) -> int:
        zset = self.zsets.get(key, {})
        return 1 if zset.pop(member, None) is not None else 0

    def zrange(self, key: str, start: int, end: int, *, withscores: bool = False) -> list[Any]:
        items = sorted(self.zsets.get(key, {}).items(), key=lambda kv: kv[1])
        sliced = items[start : (end + 1 if end >= 0 else None)]
        return list(sliced) if withscores else [m for m, _ in sliced]

    def publish(self, channel: str, message: str) -> int:
        self.published.append((channel, message))
        return 1


@pytest.fixture()
def app_client(tmp_path, monkeypatch):
    monkeypatch.setenv("MC_ADMIN_USER", "admin")
    monkeypatch.setenv("MC_ADMIN_PASSWORD", "admin")
    monkeypatch.setenv("MC_SCHEDULE_ENABLED", "0")
    monkeypatch.setenv("MC_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("MC_ARTIFACTS_DIR", str(tmp_path / "artifacts"))
    monkeypatch.setenv("MC_RUNTIME_CONFIG", str(tmp_path / "runtime.json"))
    monkeypatch.delenv("MC_REDIS_URL", raising=False)
    monkeypatch.delenv("MC_API_RATE_LIMIT_PER_MIN", raising=False)
    reset_backplane()
    reset_engine()
    app = create_app(database_url=f"sqlite:///{(tmp_path / 'db.sqlite').as_posix()}")
    with TestClient(app) as client:
        yield client
    reset_backplane()
    reset_engine()


def test_in_memory_sliding_window_allow_deny_retry_after(monkeypatch):
    monkeypatch.delenv("MC_REDIS_URL", raising=False)
    reset_backplane()
    bp = get_backplane()
    assert bp.is_redis_enabled() is False
    assert bp.publish_json("ap:test", {"ok": True}) is False

    allowed1, rem1, retry1 = bp.sliding_window_allow("actor-1", limit=2, window_s=60)
    assert (allowed1, rem1, retry1) == (True, 1, 0)

    allowed2, rem2, retry2 = bp.sliding_window_allow("actor-1", limit=2, window_s=60)
    assert (allowed2, rem2, retry2) == (True, 0, 0)

    allowed3, rem3, retry3 = bp.sliding_window_allow("actor-1", limit=2, window_s=60)
    assert allowed3 is False
    assert rem3 == 0
    assert 1 <= retry3 <= 60

    # Independent actor key is unaffected
    other_allowed, other_rem, other_retry = bp.sliding_window_allow(
        "actor-2", limit=2, window_s=60
    )
    assert (other_allowed, other_rem, other_retry) == (True, 1, 0)
    reset_backplane()


def test_mocked_redis_pipeline_sliding_window_and_publish_json():
    fake = _FakeRedis()
    bp = RedisBackplane(client=fake)
    assert bp.is_redis_enabled() is True

    ok1, rem1, retry1 = bp.sliding_window_allow("tenant-a", limit=2, window_s=30)
    assert (ok1, rem1, retry1) == (True, 1, 0)

    ok2, rem2, retry2 = bp.sliding_window_allow("tenant-a", limit=2, window_s=30)
    assert (ok2, rem2, retry2) == (True, 0, 0)

    ok3, rem3, retry3 = bp.sliding_window_allow("tenant-a", limit=2, window_s=30)
    assert ok3 is False
    assert rem3 == 0
    assert 1 <= retry3 <= 30

    op_names = [name for name, _ in fake.recorded_ops]
    assert "zremrangebyscore" in op_names
    assert "zadd" in op_names
    assert "zcard" in op_names
    assert "expire" in op_names

    assert bp.publish_json("ap:events", {"kind": "ping", "n": 1}) is True
    assert len(fake.published) == 1
    ch, raw = fake.published[0]
    assert ch == "ap:events"
    assert json.loads(raw) == {"kind": "ping", "n": 1}


def test_remote_log_bus_and_hub_publish_when_redis_enabled():
    fake = _FakeRedis()
    reset_backplane(RedisBackplane(client=fake))
    try:
        sid = "sess-redis-pub-1"
        assert device_log_bus.append(sid, ["line-1", "line-2"]) == 2
        device_log_bus.drop(sid)

        hub = DeviceRemoteSocketHub()
        hub.notify_and_close_session(sid, {"type": "closed"}, reason="operator_closed")

        channels = [ch for ch, _ in fake.published]
        assert f"ap:remote:logs:{sid}" in channels
        assert f"ap:remote:hub:{sid}" in channels

        log_events = [
            json.loads(msg) for ch, msg in fake.published if ch == f"ap:remote:logs:{sid}"
        ]
        assert [ev["type"] for ev in log_events] == ["lines", "drop"]
        assert log_events[0]["lines"] == ["line-1", "line-2"]

        hub_events = [
            json.loads(msg) for ch, msg in fake.published if ch == f"ap:remote:hub:{sid}"
        ]
        assert hub_events == [
            {"type": "close", "session_id": sid, "reason": "operator_closed"}
        ]
    finally:
        reset_backplane()


def test_rate_limit_middleware_disabled_by_default(app_client: TestClient):
    for _ in range(5):
        res = app_client.get("/api/v1/public/bootstrap")
        assert res.status_code == 200
        assert "x-ratelimit-limit" not in res.headers


def test_rate_limit_middleware_enforces_429_and_bypasses_healthz(
    app_client: TestClient, monkeypatch
):
    monkeypatch.setenv("MC_API_RATE_LIMIT_PER_MIN", "2")
    reset_backplane()

    r1 = app_client.get("/api/v1/public/bootstrap")
    assert r1.status_code == 200
    assert r1.headers.get("x-ratelimit-limit") == "2"
    assert r1.headers.get("x-ratelimit-remaining") == "1"

    r2 = app_client.get("/api/v1/public/bootstrap")
    assert r2.status_code == 200
    assert r2.headers.get("x-ratelimit-limit") == "2"
    assert r2.headers.get("x-ratelimit-remaining") == "0"

    r3 = app_client.get("/api/v1/public/bootstrap")
    assert r3.status_code == 429
    assert r3.headers.get("x-ratelimit-limit") == "2"
    assert r3.headers.get("x-ratelimit-remaining") == "0"
    assert int(r3.headers.get("retry-after", "0")) >= 1
    body = r3.json()
    assert body["code"] == "rate_limit_exceeded"

    # Distinct Bearer token uses an independent bucket
    r_tok = app_client.get(
        "/api/v1/public/bootstrap",
        headers={"Authorization": "Bearer distinct-actor-token-1"},
    )
    assert r_tok.status_code == 200
    assert r_tok.headers.get("x-ratelimit-remaining") == "1"

    # /healthz, /health, /readyz, and OPTIONS bypass rate limiting even when exhausted
    for path in ("/healthz", "/health", "/readyz"):
        hz = app_client.get(path)
        assert hz.status_code == 200
        assert "x-ratelimit-limit" not in hz.headers

    opt = app_client.options("/api/v1/public/bootstrap")
    assert opt.status_code != 429


def test_rate_limit_middleware_blocks_forged_random_bearer_tokens_by_ip(
    app_client: TestClient, monkeypatch
):
    monkeypatch.setenv("MC_API_RATE_LIMIT_PER_MIN", "2")
    reset_backplane()

    r1 = app_client.get(
        "/api/v1/public/bootstrap",
        headers={"Authorization": "Bearer forged-random-token-1"},
    )
    assert r1.status_code == 200
    r2 = app_client.get(
        "/api/v1/public/bootstrap",
        headers={"Authorization": "Bearer forged-random-token-2"},
    )
    assert r2.status_code == 200
    # 3rd request with yet another random Bearer token from the same IP must be 429
    r3 = app_client.get(
        "/api/v1/public/bootstrap",
        headers={"Authorization": "Bearer forged-random-token-3"},
    )
    assert r3.status_code == 429
    assert r3.json()["code"] == "rate_limit_exceeded"


def test_rate_limit_middleware_offloads_redis_to_thread(
    app_client: TestClient, monkeypatch
):
    import asyncio

    monkeypatch.setenv("MC_API_RATE_LIMIT_PER_MIN", "5")
    fake = _FakeRedis()
    reset_backplane(RedisBackplane(client=fake))

    offloaded: list[str] = []
    real_to_thread = asyncio.to_thread

    async def _spy_to_thread(func, *args, **kwargs):
        offloaded.append(getattr(func, "__name__", str(func)))
        return await real_to_thread(func, *args, **kwargs)

    monkeypatch.setattr(asyncio, "to_thread", _spy_to_thread)
    res = app_client.get("/api/v1/public/bootstrap")
    assert res.status_code == 200
    assert "sliding_window_allow" in offloaded


def test_helm_chart_yaml_and_templates_valid():
    chart_yaml = HELM_DIR / "Chart.yaml"
    values_yaml = HELM_DIR / "values.yaml"
    assert chart_yaml.is_file()
    assert values_yaml.is_file()

    chart = yaml.safe_load(chart_yaml.read_text(encoding="utf-8"))
    assert chart["apiVersion"] == "v2"
    assert chart["name"] == "autopilot-platform"
    assert chart["version"]

    values = yaml.safe_load(values_yaml.read_text(encoding="utf-8"))
    assert values["replicaCount"] >= 1
    assert values["podSecurityContext"]["runAsNonRoot"] is True
    assert values["probes"]["liveness"]["path"] == "/healthz"
    assert values["probes"]["readiness"]["path"] == "/readyz"
    assert "nginx.ingress.kubernetes.io/proxy-http-version" in values["ingress"]["annotations"]

    expected_templates = (
        "_helpers.tpl",
        "deployment.yaml",
        "service.yaml",
        "hpa.yaml",
        "pdb.yaml",
        "ingress.yaml",
    )
    templates_dir = HELM_DIR / "templates"
    for name in expected_templates:
        tpl = templates_dir / name
        assert tpl.is_file(), f"Missing Helm template: {tpl}"
        assert tpl.read_text(encoding="utf-8").strip()
