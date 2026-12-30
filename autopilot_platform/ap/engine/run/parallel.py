"""同平台多设备并行：支持广播复跑(broadcast)与分片加速(shard) + ThreadPoolExecutor。

- broadcast（默认）：勾选 N 条用例、启用 M 台设备 → 每台各跑 N 条（共 N×M 次，兼容性矩阵）。
- shard：按轮询将 N 条用例分片到 M 台设备（cases[idx::M]），每条用例仅跑一次，墙钟时间缩短约 M 倍。
"""

from __future__ import annotations

import copy
import logging
import threading
import time
import traceback
from concurrent.futures import as_completed, Future, wait, FIRST_COMPLETED

from .config import RunConfig
from ..executor import RunResult, StepResult
from ..suite import run_cases, SuiteResult
from ...model.testcase import TestCase
from ...runtime.job_log import get_job_log_id, reset_job_log_id, set_job_log_id

log = logging.getLogger("autopilot.engine.parallel")

# 停止后等待各设备协作退出并交出结果的最长秒数
STOP_DRAIN_TIMEOUT_SEC = 30.0


def _merge_results(ordered: list[tuple[int, SuiteResult]]) -> list:
    """按设备 slot 序号合并，保持各设备内用例顺序。"""
    ordered.sort(key=lambda x: x[0])
    out = []
    for _idx, suite in ordered:
        out.extend(suite.results)
    return out


def _fail_suite_for_slot(
    slot_idx: int, udid: str, cases: list[TestCase], exc: BaseException,
) -> tuple[int, SuiteResult]:
    """Worker 崩溃时合成可见 FAIL，避免该设备结果静默消失。"""
    msg = f"并行 worker 异常（slot={slot_idx} udid={udid}）：{exc}"
    log.error("%s\n%s", msg, traceback.format_exc())
    results = []
    for tc in cases or [TestCase(name="(worker)")]:
        results.append(RunResult(
            case_name=getattr(tc, "name", "") or "(worker)",
            source_path=getattr(tc, "source_path", "") or "",
            expected_results=tuple(getattr(tc, "expected_results", ())),
            source_trace={k: getattr(tc, k) for k in ("logical_case_id", "automation_case_id", "case_key", "revision_id") if getattr(tc, k, "")},
            platform=(getattr(tc, "platform", "") or "").strip(),
            tag=(getattr(tc, "tag", "") or "").strip(),
            device_udid=udid or "",
            worker_slot=slot_idx,
            results=[StepResult(
                keyword_id="parallel_worker",
                comment="并行设备执行异常",
                status="FAIL",
                message=msg,
            )],
        ))
    return slot_idx, SuiteResult(name=f"slot{slot_idx}", results=results)


def _collect_done(
    futures: dict[Future, int],
    results: list[tuple[int, SuiteResult]],
    seen: set[Future],
    sessions,
    slot_cases: dict[int, list[TestCase]],
) -> None:
    """把已完成且尚未收录的 future 结果并入 results（含异常合成 FAIL）。"""
    for fut in futures:
        if fut in seen or not fut.done() or fut.cancelled():
            continue
        seen.add(fut)
        slot_idx = futures[fut]
        udid = sessions[slot_idx].udid if sessions and slot_idx < len(sessions) else ""
        # noinspection PyBroadException
        try:
            results.append(fut.result())
        except Exception as e:  # noqa: BLE001
            results.append(_fail_suite_for_slot(slot_idx, udid, slot_cases.get(slot_idx, []), e))


class _DaemonPool:
    """每任务一个 daemon 线程的极简线程池。

    与 ThreadPoolExecutor 不同：线程为 daemon，不会在解释器退出时被 join，
    drain 超时后遗留的 straggler 可被安全放弃而不阻塞进程退出。
    """

    def __init__(self, max_workers: int = 0) -> None:
        self._lock = threading.Lock()
        self._threads: list[threading.Thread] = []
        self._futures: list[Future] = []
        self._closed = False

    def submit(self, fn, /, *args, **kwargs) -> Future:
        fut: Future = Future()

        def _run() -> None:
            if not fut.set_running_or_notify_cancel():
                return
            try:
                fut.set_result(fn(*args, **kwargs))
            except BaseException as e:  # noqa: BLE001
                fut.set_exception(e)

        with self._lock:
            if self._closed:
                raise RuntimeError("cannot schedule new futures after shutdown")
            th = threading.Thread(target=_run, name="parallel-device-worker", daemon=True)
            self._threads.append(th)
            self._futures.append(fut)
        th.start()
        return fut

    def shutdown(self, wait: bool = True, *, cancel_futures: bool = False) -> None:
        with self._lock:
            self._closed = True
            threads = list(self._threads)
            futs = list(self._futures)
        if cancel_futures:
            for f in futs:
                f.cancel()
        if wait:
            for th in threads:
                th.join()


def _defer_stragglers(
    futures: dict[Future, int], sessions, slot_cases: dict[int, list[TestCase]],
) -> None:
    """未结束的 worker：告警并让设备租约等它们结束后才释放。"""
    stuck = [f for f in futures if not f.done()]
    if not stuck:
        return
    desc = []
    for f in stuck:
        slot_idx = futures[f]
        udid = sessions[slot_idx].udid if sessions and slot_idx < len(sessions) else ""
        names = [getattr(tc, "name", "") for tc in slot_cases.get(slot_idx, [])]
        desc.append(f"slot={slot_idx} udid={udid} cases={names}")
    log.warning(
        "并行 worker 在 drain 超时后仍未结束，设备租约将延后到其结束才释放：%s", "; ".join(desc))
    from ...runtime.device_runtime import DeviceRuntimeLease  # 延迟：避免循环导入

    lease = DeviceRuntimeLease.current()
    if lease is not None:
        lease.defer_release_until(stuck)


def _drain_after_cancel(
    pool: _DaemonPool,
    futures: dict[Future, int],
    results: list[tuple[int, SuiteResult]],
    seen: set[Future],
    sessions,
    slot_cases: dict[int, list[TestCase]],
    timeout_sec: float = STOP_DRAIN_TIMEOUT_SEC,
) -> None:
    """cancel 后限时等待未完成 future，尽量合并结果再强制 shutdown。"""
    _collect_done(futures, results, seen, sessions, slot_cases)
    pending = [f for f in futures if f not in seen and not f.cancelled()]
    if not pending:
        pool.shutdown(wait=False, cancel_futures=True)
        return
    deadline = time.monotonic() + max(0.0, timeout_sec)
    while pending and time.monotonic() < deadline:
        remain = max(0.01, deadline - time.monotonic())
        done, _not_done = wait(pending, timeout=min(0.5, remain), return_when=FIRST_COMPLETED)
        if not done:
            pending = [f for f in pending if not f.done()]
            continue
        for fut in done:
            if fut in seen:
                continue
            seen.add(fut)
            slot_idx = futures[fut]
            udid = sessions[slot_idx].udid if sessions and slot_idx < len(sessions) else ""
            # noinspection PyBroadException
            try:
                results.append(fut.result())
            except Exception as e:  # noqa: BLE001
                results.append(_fail_suite_for_slot(slot_idx, udid, slot_cases.get(slot_idx, []), e))
        pending = [f for f in futures if f not in seen and not f.cancelled()]
    # 超时仍未完成：强制取消，已收录的结果保留
    pool.shutdown(wait=False, cancel_futures=True)
    _collect_done(futures, results, seen, sessions, slot_cases)
    _defer_stragglers(futures, sessions, slot_cases)


def run_parallel_device(
    testcases: list[TestCase],
    config: RunConfig,
    mode: str = "broadcast",
) -> SuiteResult:
    if not testcases:
        return SuiteResult(name=config.name, duration_ms=0)

    dispatch_mode = (mode or "broadcast").strip().lower()
    if dispatch_mode not in ("broadcast", "shard"):
        raise ValueError(f"不支持的并行分发模式：{mode!r}（仅支持 'broadcast' 或 'shard'）")

    sessions = config.device_sessions
    if not sessions:
        raise RuntimeError("并行执行需要 device_sessions（由 run_suite 或 UI 构建）")

    n = len(sessions)
    if dispatch_mode == "shard":
        slot_cases: dict[int, list[TestCase]] = {
            i: list(testcases[i::n]) for i in range(n)
        }
    else:
        slot_cases = {i: list(testcases) for i in range(n)}
    active_slots = [i for i in range(n) if slot_cases[i]]
    if not active_slots:
        return SuiteResult(name=config.name, duration_ms=0)

    start = time.time()
    lock = threading.Lock()
    step_cb = config.on_step
    case_cb = config.on_case
    context_cb = config.on_context
    isolate = bool(getattr(config, "parallel_fault_isolation", True))
    drain_timeout = float(getattr(config, "parallel_stop_drain_sec", STOP_DRAIN_TIMEOUT_SEC))
    parent_log_id = get_job_log_id()

    def wrap_step(sr, slot: int, device_udid: str):
        if step_cb is None:
            return
        prefix = f"[slot:{slot} udid:{device_udid}] "
        if hasattr(sr, "message") and sr.message:
            sr.message = prefix + str(sr.message)
        with lock:
            step_cb(sr)

    def wrap_case(rr):
        if case_cb is None:
            return
        with lock:
            case_cb(rr)

    def wrap_context(ctx):
        if context_cb is None:
            return
        with lock:
            context_cb(ctx)

    def worker(worker_slot: int, batch: list[TestCase]) -> tuple[int, SuiteResult]:
        prev = set_job_log_id(parent_log_id)
        try:
            sess = sessions[worker_slot]
            # deepcopy base_vars，避免嵌套 dict/list 跨设备串台；再覆盖本 slot 设备注入
            vars_ = {**copy.deepcopy(config.base_vars or {}), **sess.to_ctx_vars()}
            vars_.pop("__parallel_device_udids__", None)
            vars_["__parallel_run__"] = True
            vars_["__worker_count__"] = len(active_slots)
            return worker_slot, run_cases(
                batch,
                name=f"{config.name}/slot{worker_slot}",
                fault_strategy=config.fault_strategy,
                base_vars=vars_,
                maps=config.maps,  # 只读约定：勿在关键字内就地改对象库
                keyword_store=config.keyword_store,
                cancel_event=config.cancel_event,
                pause_event=config.pause_event,
                on_step=(lambda sr, s=sess: wrap_step(sr, s.slot, s.udid)) if step_cb else None,
                on_case=wrap_case if case_cb else None,
                on_context=wrap_context if context_cb else None,
                fault_times=int(getattr(config, "fault_times", 0) or 0),
            )
        finally:
            reset_job_log_id(prev)

    results: list[tuple[int, SuiteResult]] = []
    seen: set[Future] = set()
    pool = _DaemonPool(max_workers=len(active_slots))
    futures: dict[Future, int] = {}
    # noinspection PyBroadException
    try:
        for i in active_slots:
            futures[pool.submit(worker, i, copy.deepcopy(slot_cases[i]))] = i
        aborted = False
        aborted_on_failure = False
        for fut in as_completed(futures):
            if fut in seen:
                continue
            seen.add(fut)
            slot_idx = futures[fut]
            udid = sessions[slot_idx].udid
            # noinspection PyBroadException
            try:
                slot_result = fut.result()
                results.append(slot_result)
                if not isolate and config.cancel_event is not None and not config.cancel_event.is_set():
                    _suite = slot_result[1]
                    cc = _suite.case_counts() if hasattr(_suite, "case_counts") else {}
                    if cc.get("failed", 0) > 0:
                        aborted_on_failure = True
                        config.cancel_event.set()
            except Exception as e:  # noqa: BLE001
                results.append(_fail_suite_for_slot(slot_idx, udid, slot_cases.get(slot_idx, []), e))
                if not isolate and config.cancel_event is not None and not config.cancel_event.is_set():
                    aborted_on_failure = True
                    config.cancel_event.set()
            if config.cancel_event is not None and config.cancel_event.is_set():
                aborted = True
                break
        if aborted:
            _drain_after_cancel(
                pool, futures, results, seen, sessions, slot_cases, drain_timeout)
        else:
            pool.shutdown(wait=True)
            _collect_done(futures, results, seen, sessions, slot_cases)
    except Exception:
        pool.shutdown(wait=False, cancel_futures=True)
        _defer_stragglers(futures, sessions, slot_cases)
        raise

    suite = SuiteResult(name=config.name)
    suite.results = _merge_results(results)
    suite.cancelled = not aborted_on_failure and (aborted or any(s.cancelled for _, s in results))
    suite.duration_ms = int((time.time() - start) * 1000)
    return suite
