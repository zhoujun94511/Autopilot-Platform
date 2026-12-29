"""Runner 主循环。"""

from __future__ import annotations

import json
import os
import signal
import socket
import tempfile
import threading
import time
import uuid
from dataclasses import dataclass, replace as dc_replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

import httpx
from pydantic import ValidationError

from autopilot_platform.core.constants import (
    DEFAULT_API_TOKEN, JOB_CLAIM_GENERATION_CAPABILITY, JOB_LEASE_HEARTBEAT_CAPABILITY, JobStatus,
)
from autopilot_platform.core.schemas import HeartbeatIn, JobResultIn, RunnerRegister

from .client import PlatformClient
from .devices import list_local_devices, probe_host_capabilities
from .device_policy import load_device_policy, sync_exclude_udids, update_device_policy
from .execute import DEVICE_OFFLINE_ERROR, execute_job
from .instance_lock import RunnerInstanceBusyError, RunnerInstanceLock
from .job_slots import JobSlotTracker
from .pending_results import result_directory, stage_result

_HTTP_ERRS = (
    OSError,
    RuntimeError,
    json.JSONDecodeError,
    TypeError,
    AttributeError,
    httpx.HTTPError,
)
_PERMANENT_EVIDENCE_REJECTION = frozenset({400, 403, 404, 409, 413, 422})
_EVIDENCE_RETRY_INTERVAL = 30.0


def _normalize_claim_time(claim_time: Any) -> str:
    return claim_time.isoformat() if hasattr(claim_time, "isoformat") else str(claim_time or "")


def _same_claim_generation(left: Any, right: Any) -> bool:
    s_left = _normalize_claim_time(left)
    s_right = _normalize_claim_time(right)
    if s_left == s_right:
        return True
    if not s_left or not s_right:
        return False
    try:
        dt_left = datetime.fromisoformat(s_left.replace("Z", "+00:00"))
        dt_right = datetime.fromisoformat(s_right.replace("Z", "+00:00"))
        if dt_left.tzinfo is not None:
            dt_left = dt_left.astimezone(timezone.utc)
        if dt_right.tzinfo is not None:
            dt_right = dt_right.astimezone(timezone.utc)
        return dt_left == dt_right
    except ValueError:
        return False


@dataclass(frozen=True)
class ReportDelivery:
    documents_uploaded: bool = False
    evidence_pending: bool = False


def _http_status_code(exc: httpx.HTTPStatusError) -> int | None:
    resp = exc.response
    if isinstance(resp, httpx.Response):
        return resp.status_code
    return None


def _package_version() -> str:
    try:
        from importlib.metadata import PackageNotFoundError, version
    except ImportError:
        return "0.1.0"
    try:
        return version("autopilot_platform")
    except PackageNotFoundError:
        return "0.1.0"


def default_runner_id() -> str:
    host = socket.gethostname() or "host"
    return f"{host}-{uuid.getnode():x}"


def _upload_report_bundle(
    client: PlatformClient,
    job_id: str,
    runner_id: str,
    report_path: str,
    *,
    attempts: int = 3,
    claimed_at=None,
) -> ReportDelivery:
    """Track the report documents and evidence independently."""
    if not report_path or not os.path.isfile(report_path):
        return ReportDelivery()
    report_dir = os.path.dirname(os.path.abspath(report_path))
    claim = {"claimed_at": claimed_at} if claimed_at else {}

    def _retry(label: str, fn) -> bool:
        last: BaseException | None = None
        for i in range(max(1, int(attempts))):
            try:
                fn()
                return True
            except httpx.HTTPStatusError as exc:
                last = exc
                code = _http_status_code(exc)
                print(
                    f"[runner] {label} upload failed attempt={i + 1}: {exc}",
                    flush=True,
                )
                if code in _PERMANENT_EVIDENCE_REJECTION:
                    break
                if i + 1 < attempts:
                    time.sleep(0.35 * (i + 1))
            except _HTTP_ERRS as exc:
                last = exc
                print(
                    f"[runner] {label} upload failed attempt={i + 1}: {exc}",
                    flush=True,
                )
                if i + 1 < attempts:
                    time.sleep(0.35 * (i + 1))
        if last is not None:
            print(f"[runner] {label} upload gave up: {last}", flush=True)
        return False

    t_up = time.monotonic()
    html_ok = _retry("report", lambda: client.upload_report(job_id, runner_id, report_path, **claim))
    if html_ok:
        print(
            f"[runner] upload report job={job_id} ({time.monotonic() - t_up:.2f}s)",
            flush=True,
        )
    result_json = os.path.join(report_dir, "result.json")
    json_ok = True
    if os.path.isfile(result_json):
        json_ok = _retry(
            "result.json",
            lambda: client.upload_result_json(job_id, runner_id, result_json, **claim),
        )
        if json_ok:
            print(f"[runner] upload result.json job={job_id}", flush=True)
    evidence_zip = os.path.join(report_dir, "evidence.zip")
    evidence_pending = False
    if os.path.isfile(evidence_zip):
        if _retry(
            "evidence.zip",
            lambda: client.upload_evidence_zip(job_id, runner_id, evidence_zip, **claim),
        ):
            print(f"[runner] upload evidence.zip job={job_id}", flush=True)
        else:
            evidence_pending = True
    return ReportDelivery(html_ok and json_ok, evidence_pending)


class RunnerAgent:
    def __init__(
        self,
        server: str,
        token: str = DEFAULT_API_TOKEN,
        *,
        runner_id: Optional[str] = None,
        poll_interval: float = 3.0,
        hostname: Optional[str] = None,
    ) -> None:
        self.server = server
        self.token = token
        self.runner_id = runner_id or default_runner_id()
        self.poll_interval = max(0.5, float(poll_interval))
        self.hostname = hostname or socket.gethostname()
        self._slots = JobSlotTracker()
        self._result_directory = result_directory(server, self.runner_id)
        self._next_evidence_retry = 0.0
        self._stop_requested = threading.Event()
        stop_file = os.environ.get("MC_RUNNER_STOP_FILE")
        self._stop_file = Path(stop_file) if stop_file else None
        self._cancel: dict[str, threading.Event] = {}
        self.remote_cancelled_ids: set[str] = set()
        self._claim_revoked_ids: set[str] = set()
        self._job_claim_generations: dict[str, str] = {}
        self._job_udids: dict[str, list[str]] = {}
        self._offline_jobs: set[str] = set()
        self._job_threads: dict[str, threading.Thread] = {}
        self._hb_guard = threading.Lock()
        self._state_lock = threading.RLock()
        self._hb_stop = threading.Event()
        self._hb_thread: Optional[threading.Thread] = None
        self._hb_client = None
        self._remote_guard = threading.Lock()
        self._remote_stop = threading.Event()
        self._remote_thread: Optional[threading.Thread] = None
        # Platform 暂不可达时仍沿用最近一次持久化 allowlist。
        self._device_policy = load_device_policy(self.runner_id)

    def _heartbeat_once(self, client: PlatformClient) -> list[Any]:
        with self._state_lock:
            policy = sync_exclude_udids(self.runner_id, self._device_policy)
            self._device_policy = policy
        inventory = list_local_devices()
        devices = policy.filter(inventory)
        caps, host_backends = probe_host_capabilities()
        active_jobs = self._slots.job_ids()
        with self._state_lock:
            claim_generations = self._job_claim_generations.copy()
        active_claims = {
            job_id: norm
            for job_id in active_jobs
            if job_id in claim_generations
            and (norm := _normalize_claim_time(claim_generations[job_id]))
        }
        body = HeartbeatIn(
            runner_id=self.runner_id,
            devices=devices,
            inventory=inventory,
            policy_revision=policy.revision,
            capabilities=[*caps, JOB_CLAIM_GENERATION_CAPABILITY, JOB_LEASE_HEARTBEAT_CAPABILITY],
            host_backends=host_backends,
            active_job_ids=active_jobs,
            active_job_claims=active_claims,
        )
        try:
            response = client.heartbeat(body)
            self._device_policy = update_device_policy(
                self.runner_id, self._device_policy, response
            )
            return inventory
        except httpx.HTTPStatusError as exc:
            # 兜底：Platform 仍返回 404（旧版）时补注册再心跳一次
            if _http_status_code(exc) == 404:
                self.register(client)
                response = client.heartbeat(body)
                self._device_policy = update_device_policy(
                    self.runner_id, self._device_policy, response
                )
                return inventory
            raise

    def _sync_remote_sessions(self, client: PlatformClient) -> None:
        """拉取 pending 远控会话并在本机拉起 scrcpy/WebRTC 或 iOS MJPEG。"""
        try:
            from typing import cast

            from .remote import get_hub
            from .remote.hub import RemotePlatformClient
            from .remote.prewarm import drain_prewarm_hints, ensure_adb_daemon

            ensure_adb_daemon()
            get_hub().sync(cast(RemotePlatformClient, client), runner_id=self.runner_id)
            try:
                hints = client.list_prewarm_hints(self.runner_id)
                drain_prewarm_hints(hints)
            except (*_HTTP_ERRS,) as exc:
                print(f"[runner] prewarm-hints: {exc}", flush=True)
        except Exception as exc:  # noqa: BLE001
            print(f"[runner] remote-sync: {exc}", flush=True)

    def _ensure_remote_sync(self) -> None:
        """空闲 claim 可阻塞 ~25s；独立线程 + 独立 httpx 客户端避免远控拉令被饿死。"""
        with self._remote_guard:
            if self._remote_thread is not None and self._remote_thread.is_alive():
                return
            self._remote_stop.clear()
            interval = min(0.5, max(0.25, float(self.poll_interval) / 6))

            def _loop() -> None:
                with PlatformClient(self.server, self.token) as rem_client:
                    while True:
                        try:
                            self._sync_remote_sessions(rem_client)
                        except (*_HTTP_ERRS,) as exc:
                            print(f"[runner] remote-sync-loop: {exc}", flush=True)
                        if self._remote_stop.wait(interval):
                            break

            self._remote_thread = threading.Thread(
                target=_loop, name=f"runner-remote-{self.runner_id}", daemon=True
            )
            self._remote_thread.start()

    def stop_remote_sync(self) -> None:
        with self._remote_guard:
            self._remote_stop.set()
            t = self._remote_thread
            self._remote_thread = None
        if t is not None and t.is_alive():
            t.join(timeout=2.0)

    def _signal_missing_devices(self, inventory: list[Any] | None = None) -> None:
        devices = list_local_devices() if inventory is None else inventory
        present = {d.udid for d in devices}
        with self._state_lock:
            items = [
                (jid, ev, list(self._job_udids.get(jid, [])))
                for jid, ev in self._cancel.items()
            ]
        for jid, ev, udids in items:
            if ev.is_set():
                continue
            missing = [uid for uid in udids if uid not in present]
            if not missing:
                continue
            with self._state_lock:
                self._offline_jobs.add(jid)
            ev.set()
            print(f"[runner] job {jid} device offline: {','.join(missing)}", flush=True)

    def _poll_cancel(self, client: PlatformClient) -> None:
        with self._state_lock:
            items = [
                (jid, ev, self._job_claim_generations.get(jid))
                for jid, ev in self._cancel.items()
            ]
        if not items:
            return
        for jid, ev, claimed_at in items:
            if ev is None or ev.is_set():
                continue
            try:
                job = client.get_job(jid)
            except (*_HTTP_ERRS,) as exc:
                print(f"[runner] cancel-poll: {exc}", flush=True)
                continue
            with self._state_lock:
                if self._cancel.get(jid) is not ev:
                    continue
            st = job.status
            val = getattr(st, "value", st)
            if val == JobStatus.CANCELLED.value:
                with self._state_lock:
                    self.remote_cancelled_ids.add(jid)
                ev.set()
                print(f"[runner] job {jid} cancelled remotely; signaling stop", flush=True)
            elif claimed_at and (
                job.runner_id != self.runner_id
                or not _same_claim_generation(job.claimed_at, claimed_at)
                or val not in (JobStatus.CLAIMED.value, JobStatus.RUNNING.value)
            ):
                with self._state_lock:
                    self._claim_revoked_ids.add(jid)
                ev.set()
                print(f"[runner] job {jid} claim is no longer active; signaling stop", flush=True)

    def _ensure_exec_heartbeat(self) -> None:
        with self._hb_guard:
            if self._hb_thread is not None and self._hb_thread.is_alive():
                return
            # 心跳线程使用独立的 PlatformClient（底层 httpx.Client 非线程安全）
            hb_client = PlatformClient(self.server, self.token)
            self._hb_client = hb_client
            self._hb_stop.clear()

            def _loop() -> None:
                try:
                    while not self._hb_stop.wait(self.poll_interval):
                        try:
                            inventory = self._heartbeat_once(hb_client)
                            self._signal_missing_devices(inventory)
                            self._sync_remote_sessions(hb_client)
                            self._poll_cancel(hb_client)
                        except ValidationError:
                            raise
                        except (*_HTTP_ERRS,) as exc:
                            print(f"[runner] exec-heartbeat: {exc}", flush=True)
                finally:
                    try:
                        hb_client.close()
                    except (OSError, RuntimeError):
                        pass

            self._hb_thread = threading.Thread(
                target=_loop, name=f"runner-hb-{self.runner_id}", daemon=True
            )
            self._hb_thread.start()

    def _maybe_stop_exec_heartbeat(self) -> None:
        with self._hb_guard:
            if self._slots.has_any():
                return
            self._hb_stop.set()
            t = self._hb_thread
            self._hb_thread = None
            self._hb_client = None
        if t is not None and t.is_alive():
            t.join(timeout=2.0)

    def _reap_job_threads(self) -> None:
        done = [jid for jid, th in list(self._job_threads.items()) if not th.is_alive()]
        for jid in done:
            th = self._job_threads.pop(jid, None)
            if th is not None:
                th.join(timeout=0.1)

    def _submit_result(
        self, client: PlatformClient, job_id: str, result: Any, *, claimed_at=None,
        cleanup_report: str = "", evidence_report: str = "",
    ) -> None:
        body = result.to_dict() if hasattr(result, "to_dict") else result.model_dump(mode="json")
        claim_time: str | None = (
            claimed_at.isoformat()
            if claimed_at is not None and hasattr(claimed_at, "isoformat")
            else (str(claimed_at) if claimed_at else None)
        )
        try:
            pending = stage_result(self._result_directory, job_id, claim_time or "", {
                "job_id": job_id,
                "claimed_at": claim_time,
                "result": body,
                "cleanup_report": cleanup_report,
                "evidence_report": evidence_report,
            })
        except OSError as exc:
            print(f"[runner] could not persist result for {job_id}: {exc}", flush=True)
            client.complete(job_id, self.runner_id, result, **({"claimed_at": claimed_at} if claimed_at else {}))
            if not evidence_report:
                self._cleanup_uploaded_report(cleanup_report)
            return
        self._deliver_result(client, pending, result, job_id, claim_time, cleanup_report, evidence_report)

    @staticmethod
    def _cleanup_uploaded_report(report_path: str) -> None:
        if report_path:
            import shutil

            parent = Path(report_path).resolve().parent
            if parent.parent == Path(tempfile.gettempdir()).resolve() and parent.name.startswith("mc-report-"):
                shutil.rmtree(parent, ignore_errors=True)

    def _deliver_result(
        self, client: PlatformClient, path: Path, result, job_id: str,
        claimed_at: str | None, cleanup_report: str, evidence_report: str,
    ) -> None:
        claim = {"claimed_at": claimed_at} if claimed_at else {}
        try:
            client.complete(job_id, self.runner_id, result, **claim)
        except httpx.HTTPStatusError as exc:
            if _http_status_code(exc) not in (400, 403, 404, 409, 422):
                print(f"[runner] result pending for {job_id}: {exc}", flush=True)
                return
            # Preserve rejected results for diagnostics without retrying a stale claim.
            path.replace(path.with_suffix(".rejected"))
            print(f"[runner] result rejected for {job_id}: {exc}", flush=True)
            return
        except (httpx.RequestError, OSError) as exc:
            print(f"[runner] result pending for {job_id}: {exc}", flush=True)
            return
        if evidence_report:
            path.replace(path.with_suffix(".evidence"))
        else:
            path.unlink(missing_ok=True)
            self._cleanup_uploaded_report(cleanup_report)

    def _retry_pending_results(self, client: PlatformClient) -> None:
        active = set(self._slots.job_ids())
        for path in self._result_directory.glob("*.json"):
            try:
                pending = json.loads(path.read_text(encoding="utf-8"))
                job_id = str(pending["job_id"])
                result = JobResultIn.model_validate(pending["result"])
                claimed_at = pending.get("claimed_at")
                cleanup_report = str(pending.get("cleanup_report") or "")
                evidence_report = str(pending.get("evidence_report") or "")
            except (OSError, ValueError, KeyError, TypeError) as exc:
                print(f"[runner] invalid pending result {path.name}: {exc}", flush=True)
                continue
            if job_id not in active:
                self._deliver_result(client, path, result, job_id, claimed_at, cleanup_report, evidence_report)

    def _retry_pending_evidence(self, client: PlatformClient, *, force: bool = False) -> None:
        now = time.monotonic()
        if not force and now < self._next_evidence_retry:
            return
        self._next_evidence_retry = now + _EVIDENCE_RETRY_INTERVAL
        active = set(self._slots.job_ids())
        for path in self._result_directory.glob("*.evidence"):
            try:
                pending = json.loads(path.read_text(encoding="utf-8"))
                job_id = str(pending["job_id"])
                report_path = Path(pending["evidence_report"])
                evidence_path = report_path.with_name("evidence.zip")
                claimed_at = pending.get("claimed_at")
                if job_id in active:
                    continue
                if not evidence_path.is_file():
                    raise FileNotFoundError(evidence_path)
            except (OSError, KeyError, TypeError, ValueError) as exc:
                path.replace(path.with_suffix(".evidence.rejected"))
                print(f"[runner] local evidence record retained: {exc}", flush=True)
                continue
            try:
                claim = {"claimed_at": claimed_at} if claimed_at else {}
                client.upload_evidence_zip(job_id, self.runner_id, str(evidence_path), **claim)
            except httpx.HTTPStatusError as exc:
                if _http_status_code(exc) in _PERMANENT_EVIDENCE_REJECTION:
                    path.replace(path.with_suffix(".evidence.rejected"))
                print(f"[runner] evidence retained for {job_id}: {exc}", flush=True)
            except (httpx.RequestError, OSError) as exc:
                print(f"[runner] evidence retry pending for {job_id}: {exc}", flush=True)
            else:
                path.unlink(missing_ok=True)
                self._cleanup_uploaded_report(str(pending.get("cleanup_report") or ""))
                print(f"[runner] replayed evidence for {job_id}", flush=True)

    def _fail_claimed(self, client: PlatformClient, job_id: str, error: str, *, claimed_at=None) -> None:
        try:
            self._submit_result(
                client,
                job_id,
                JobResultIn(
                    status=JobStatus.FAILED,
                    error=error,
                    log=f"[mc] {error}\n",
                ),
                claimed_at=claimed_at,
            )
        except (*_HTTP_ERRS,) as exc:
            print(f"[runner] complete failed for {job_id}: {exc}", flush=True)

    def _nack_claimed(self, client: PlatformClient, job_id: str, reason: str, *, claimed_at=None) -> None:
        try:
            claim = {"claimed_at": claimed_at} if claimed_at else {}
            client.nack(job_id, self.runner_id, reason=reason, **claim)
        except (*_HTTP_ERRS,) as exc:
            print(f"[runner] nack failed for {job_id}: {exc}", flush=True)

    def _interrupted_by_runner_shutdown(self, job_id: str) -> bool:
        with self._state_lock:
            return (
                self._stop_requested.is_set()
                and job_id not in self.remote_cancelled_ids
                and job_id not in self._claim_revoked_ids
                and job_id not in self._offline_jobs
            )

    def _run_claimed_job(self, job, cancel_ev: threading.Event) -> None:
        claimed_at = getattr(job, "claimed_at", None)
        claim = {"claimed_at": claimed_at} if claimed_at else {}
        with PlatformClient(self.server, self.token) as client:
            try:
                if self._interrupted_by_runner_shutdown(job.id):
                    self._nack_claimed(
                        client, job.id, "runner shutting down", claimed_at=claimed_at
                    )
                    return
                try:
                    client.mark_running(job.id, self.runner_id, **claim)
                except (*_HTTP_ERRS, PermissionError) as exc:
                    if self._interrupted_by_runner_shutdown(job.id):
                        self._nack_claimed(
                            client, job.id, "runner shutting down", claimed_at=claimed_at
                        )
                        return
                    print(f"[runner] skip job {job.id}: {exc}", flush=True)
                    self._fail_claimed(client, job.id, f"标记运行失败：{exc}", claimed_at=claimed_at)
                    return
                t_exec = time.monotonic()
                try:
                    result = execute_job(job, client, cancel_event=cancel_ev)
                except Exception as exc:  # noqa: BLE001 — 防止执行线程未交卷崩溃导致任务卡死
                    if self._interrupted_by_runner_shutdown(job.id):
                        self._nack_claimed(
                            client, job.id, "runner shutting down", claimed_at=claimed_at
                        )
                        return
                    print(f"[runner] execute job={job.id} crashed: {exc}", flush=True)
                    self._fail_claimed(
                        client, job.id, f"执行器异常：{exc}", claimed_at=claimed_at
                    )
                    return
                print(
                    f"[runner] execute job={job.id} status={result.status} "
                    f"({time.monotonic() - t_exec:.2f}s)",
                    flush=True,
                )
                status_val = (
                    result.status.value if hasattr(result.status, "value") else str(result.status)
                )
                report_path = (
                    (result.report.report_path if result.report else "") or ""
                )
                if (
                    status_val != JobStatus.SUCCEEDED.value
                    and cancel_ev.is_set()
                    and self._interrupted_by_runner_shutdown(job.id)
                ):
                    self._cleanup_uploaded_report(report_path)
                    print(
                        f"[runner] job={job.id} interrupted by runner shutdown; nacking back to queue",
                        flush=True,
                    )
                    self._nack_claimed(
                        client, job.id, "runner shutting down", claimed_at=claimed_at
                    )
                    return
                if job.id in self._offline_jobs and status_val != JobStatus.SUCCEEDED.value:
                    result = result.with_error(DEVICE_OFFLINE_ERROR)
                elif cancel_ev.is_set() and not (result.error or "").strip():
                    result = result.with_error("任务执行中被取消")
                if (result.error or "").startswith("device_offline:"):
                    self._submit_result(client, job.id, dc_replace(result, report=None), claimed_at=claimed_at)
                    return
                delivery = ReportDelivery()
                try:
                    if report_path:
                        delivery = _upload_report_bundle(
                            client, job.id, self.runner_id, report_path, **claim
                        )
                except (*_HTTP_ERRS,) as exc:
                    print(
                        f"[runner] report upload failed; local files retained: {exc}",
                        flush=True,
                    )
                if delivery.evidence_pending:
                    note = "证据包未能上传到平台（本地文件已保留）"
                    result = dc_replace(result, log=(result.log or "") + f"\n[runner] {note}\n")
                if report_path and os.path.isfile(report_path) and not delivery.documents_uploaded:
                    note = "报告或 result.json 未能上传到平台（本地文件已保留）"
                    err = (result.error or "").strip()
                    merged = f"{err}; {note}" if err else note
                    st = result.status
                    st_val = st.value if hasattr(st, "value") else str(st)
                    new_status = result.status
                    if st_val != JobStatus.FAILED.value:
                        from autopilot_platform.runner.contract import JobStatus as RunnerJobStatus

                        new_status = RunnerJobStatus.FAILED
                    result = dc_replace(
                        result,
                        status=new_status,
                        error=merged,
                        log=(result.log or "") + f"\n[runner] {note}\n",
                    )
                self._submit_result(
                    client, job.id, result, claimed_at=claimed_at,
                    cleanup_report=report_path if delivery.documents_uploaded else "",
                    evidence_report=report_path if delivery.evidence_pending else "",
                )
            finally:
                with self._state_lock:
                    self._cancel.pop(job.id, None)
                    self.remote_cancelled_ids.discard(job.id)
                    self._claim_revoked_ids.discard(job.id)
                    self._job_claim_generations.pop(job.id, None)
                    self._job_udids.pop(job.id, None)
                    self._offline_jobs.discard(job.id)
                self._slots.release(job.id)
                self._maybe_stop_exec_heartbeat()

    def run_once(self, client: PlatformClient) -> bool:
        if self._stop_requested.is_set():
            return False
        self._retry_pending_results(client)
        self._retry_pending_evidence(client)
        self._heartbeat_once(client)
        self._ensure_remote_sync()
        self._sync_remote_sessions(client)
        self._reap_job_threads()

        if self._stop_requested.is_set():
            return False
        t_claim = time.monotonic()
        wait_sec = 0 if self._slots.has_any() else min(25, max(0, int(self.poll_interval * 8)))
        if self._stop_file is not None:
            wait_sec = min(wait_sec, 2)
        job = client.claim(self.runner_id, wait_sec=wait_sec)
        if job is None:
            return self._slots.has_any()
        if self._stop_requested.is_set():
            self._nack_claimed(
                client, job.id, "runner shutting down", claimed_at=getattr(job, "claimed_at", None)
            )
            return False
        print(
            f"[runner] claim job={job.id} name={job.name!r} "
            f"({time.monotonic() - t_claim:.2f}s)",
            flush=True,
        )
        reason = self._slots.try_reserve(job.id, list(getattr(job, "device_udids", None) or []))
        if reason:
            print(f"[runner] reject job={job.id}: {reason}", flush=True)
            self._nack_claimed(client, job.id, f"本机设备槽位冲突：{reason}", claimed_at=getattr(job, "claimed_at", None))
            return True
        cancel_ev = threading.Event()
        with self._state_lock:
            if self._stop_requested.is_set():
                self._slots.release(job.id)
                self._nack_claimed(
                    client,
                    job.id,
                    "runner shutting down",
                    claimed_at=getattr(job, "claimed_at", None),
                )
                return False
            if claim_time := getattr(job, "claimed_at", None):
                norm_claim = _normalize_claim_time(claim_time)
                if norm_claim:
                    self._job_claim_generations[job.id] = norm_claim
            self._cancel[job.id] = cancel_ev
            self._job_udids[job.id] = [
                str(u).strip() for u in (getattr(job, "device_udids", None) or []) if str(u).strip()
            ]
        self._ensure_exec_heartbeat()
        th = threading.Thread(
            target=self._run_claimed_job,
            args=(job, cancel_ev),
            name=f"runner-job-{str(job.id)[:8]}",
            daemon=True,
        )
        self._job_threads[job.id] = th
        th.start()
        return True

    def request_stop(self) -> None:
        self._stop_requested.set()
        with self._state_lock:
            for cancel in self._cancel.copy().values():
                cancel.set()

    def _watch_stop_file(self, path: Path) -> None:
        while not self._stop_requested.is_set():
            if path.exists():
                self.request_stop()
                return
            self._stop_requested.wait(0.2)

    def drain(self, client: PlatformClient) -> None:
        self.request_stop()
        for thread in tuple(self._job_threads.values()):
            thread.join()
        self._reap_job_threads()
        self._maybe_stop_exec_heartbeat()
        self._retry_pending_results(client)
        self._retry_pending_evidence(client, force=True)

    def register(self, client: PlatformClient) -> None:
        caps, host_backends = probe_host_capabilities()
        ver = _package_version()
        print(
            f"[runner] register capabilities={caps} host_backends={host_backends} version={ver}",
            flush=True,
        )
        client.register(
            RunnerRegister(
                runner_id=self.runner_id,
                hostname=self.hostname,
                version=ver,
                capabilities=[*caps, JOB_CLAIM_GENERATION_CAPABILITY, JOB_LEASE_HEARTBEAT_CAPABILITY],
                host_backends=host_backends,
                registration_source="platform",
            )
        )
        if "android-remote" in caps:
            threading.Thread(
                target=self._prewarm_webrtc_background,
                name="runner-webrtc-prewarm",
                daemon=True,
            ).start()

    @staticmethod
    def _prewarm_webrtc_background() -> None:
        try:
            from .remote.prewarm import prewarm_webrtc_stack

            prewarm_webrtc_stack()
        except Exception as exc:  # noqa: BLE001
            print(f"[runner] webrtc prewarm skipped: {exc}", flush=True)


def run_forever(
    server: str,
    token: str = DEFAULT_API_TOKEN,
    *,
    runner_id: Optional[str] = None,
    poll_interval: float = 3.0,
    lock_dir: Optional[str] = None,
) -> None:
    agent = RunnerAgent(
        server, token, runner_id=runner_id, poll_interval=poll_interval
    )
    try:
        lock = RunnerInstanceLock(agent.runner_id, lock_dir=lock_dir)
        lock.acquire()
    except RunnerInstanceBusyError as exc:
        print(f"[runner] abort: {exc}", flush=True)
        raise SystemExit(2) from exc
    prev_handlers: dict[int, Any] = {}
    if threading.current_thread() is threading.main_thread():
        def _handle_stop_signal(_signum: int, _frame: Any) -> None:
            agent.request_stop()

        for sig_name in ("SIGINT", "SIGTERM"):
            sig = getattr(signal, sig_name, None)
            if sig is not None:
                try:
                    prev_handlers[sig] = signal.getsignal(sig)
                    signal.signal(sig, _handle_stop_signal)
                except (OSError, ValueError):
                    pass
    try:
        with PlatformClient(server, token) as client:
            if agent._stop_file is not None:
                if agent._stop_file.exists():
                    return
                threading.Thread(
                    target=agent._watch_stop_file,
                    args=(agent._stop_file,),
                    name=f"runner-stop-{agent.runner_id}",
                    daemon=True,
                ).start()
            agent.register(client)
            print(f"[runner] id={agent.runner_id} server={server}", flush=True)
            try:
                while not agent._stop_requested.is_set():
                    try:
                        if not agent.run_once(client):
                            agent._stop_requested.wait(min(0.5, agent.poll_interval))
                    except Exception as exc:
                        print(f"[runner] error: {exc}", flush=True)
                        agent._stop_requested.wait(agent.poll_interval)
            except KeyboardInterrupt:
                pass
            finally:
                agent.drain(client)
                print("[runner] stopped", flush=True)
    finally:
        for sig, prev in prev_handlers.items():
            try:
                signal.signal(sig, prev)
            except (OSError, ValueError):
                pass
        agent._stop_requested.set()
        agent.stop_remote_sync()
        lock.release()
