"""通用 HTTP Mock Server（中性替代，不依赖任何私有桩平台）。

进程内启一个轻量 HTTP 服务：按路径登记桩响应（状态码/报文/头），并记录收到的请求体，
供 mock 类关键字登记桩、回读请求报文。与原厂私有 Mock/RSF 平台无关。
"""

from __future__ import annotations

import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Optional


MAX_CONTENT_LENGTH = 50 * 1024 * 1024


# do_GET 等为 BaseHTTPRequestHandler 约定大写方法名；srv.stubs/received 为运行期动态挂载
# noinspection PyPep8Naming,PyUnresolvedReferences
class _Handler(BaseHTTPRequestHandler):
    # noinspection PyShadowingBuiltins
    def log_message(self, *_a) -> None:  # 静默
        pass

    def _serve(self) -> None:
        srv = self.server
        path = self.path.split("?")[0]
        raw_len = (self.headers.get("Content-Length") or "").strip()
        if raw_len:
            try:
                length = int(raw_len)
            except ValueError:
                self.send_response(400)
                self.end_headers()
                self.wfile.write(b"invalid Content-Length")
                return
            if length < 0:
                self.send_response(400)
                self.end_headers()
                self.wfile.write(b"negative Content-Length")
                return
            if length > MAX_CONTENT_LENGTH:
                self.send_response(413)
                self.end_headers()
                self.wfile.write(b"payload too large")
                return
        else:
            length = 0
        body = self.rfile.read(length) if length else b""
        lock = getattr(srv, "lock", None)
        if lock is not None:
            with lock:
                srv.received[path] = body.decode("utf-8", "replace")   # 记录请求报文
                stub = dict(srv.stubs[path]) if path in srv.stubs else None
        else:
            srv.received[path] = body.decode("utf-8", "replace")   # 记录请求报文
            stub = srv.stubs.get(path)
        if stub is None:
            self.send_response(404)
            self.end_headers()
            self.wfile.write(b"no stub registered")
            return
        self.send_response(int(stub.get("status", 200)))
        for k, v in (stub.get("headers") or {}).items():
            self.send_header(k, str(v))
        self.end_headers()
        self.wfile.write((stub.get("body") or "").encode("utf-8"))

    def do_GET(self):     # noqa: N802
        self._serve()

    def do_POST(self):    # noqa: N802
        self._serve()

    def do_PUT(self):     # noqa: N802
        self._serve()

    def do_DELETE(self):  # noqa: N802
        self._serve()


class MockServer:
    """按路径登记桩响应 + 记录收到请求的进程内 mock 服务。"""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._srv: Optional[ThreadingHTTPServer] = None
        self._thread: Optional[threading.Thread] = None
        self.stubs: dict[str, dict] = {}
        self.received: dict[str, str] = {}
        self._mode: str = "normal"        # 桩服务模式(normal/exception/timeout…)，供 set/getMockMode

    @property
    def mode(self) -> str:
        with self._lock:
            return self._mode

    @mode.setter
    def mode(self, value: str) -> None:
        with self._lock:
            self._mode = str(value or "normal")

    def get_received(self, path: str, default: str = "") -> str:
        with self._lock:
            return self.received.get(path, default)

    def start(self) -> "MockServer":
        with self._lock:
            if self._srv is not None:
                return self
            # noinspection PyTypeChecker
            self._srv = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
            self._srv.lock = self._lock       # type: ignore[attr-defined]
            self._srv.stubs = self.stubs      # type: ignore[attr-defined]
            self._srv.received = self.received   # type: ignore[attr-defined]
            self._thread = threading.Thread(target=self._srv.serve_forever, daemon=True)
            self._thread.start()
            return self

    @property
    def running(self) -> bool:
        return self._srv is not None

    @property
    def port(self) -> Optional[int]:
        return self._srv.server_address[1] if self._srv else None

    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.port}" if self._srv else ""

    def set_stub(self, path: str, status: int = 200, body: str = "",
                 headers: Optional[dict] = None) -> str:
        if not path.startswith("/"):
            path = "/" + path
        with self._lock:
            self.stubs[path] = {"status": status, "body": body, "headers": headers or {}}
            return self.base_url() + path

    def clear(self) -> None:
        with self._lock:
            self.stubs.clear()
            self.received.clear()

    def stop(self) -> None:
        with self._lock:
            srv = self._srv
            th = self._thread
            self._srv = None
            self._thread = None
        if srv is not None:
            srv.shutdown()
            srv.server_close()
        if th is not None and th.is_alive():
            th.join(timeout=2.0)


_GLOBAL: Optional[MockServer] = None
_GLOBAL_LOCK = threading.Lock()


def _is_parallel_ctx(ctx: Any) -> bool:
    if not hasattr(ctx, "get_var"):
        return False
    if ctx.get_var("__parallel_run__", False):
        return True
    try:
        worker_count = int(ctx.get_var("__worker_count__", 1) or 1)
    except (TypeError, ValueError):
        worker_count = 1
    return worker_count > 1


def get_mock_server(ctx: Any = None) -> MockServer:
    """返回 mock 服务实例。

    - 若 ctx 已绑定专属 mock_server，或处于多设备并行模式（__parallel_run__ / __worker_count__ > 1），
      返回每 ctx 隔离实例；
    - 否则返回全局 mock 服务单例（单设备/无设备串行跨用例共享）。
    """
    if ctx is not None:
        own = getattr(ctx, "mock_server", None)
        if isinstance(own, MockServer):
            if not own.running:
                own.start()
            return own
        if _is_parallel_ctx(ctx):
            srv = MockServer().start()
            setattr(ctx, "mock_server", srv)
            return srv
    global _GLOBAL
    with _GLOBAL_LOCK:
        if _GLOBAL is None:
            _GLOBAL = MockServer().start()
        elif not _GLOBAL.running:
            _GLOBAL.start()
        return _GLOBAL


def reset_mock_server(*, stop: bool = False) -> None:
    """清空全局 mock 桩数据；stop=True 时同步停止并释放单例。"""
    global _GLOBAL
    with _GLOBAL_LOCK:
        srv = _GLOBAL
        if srv is None:
            return
        srv.clear()
        if stop:
            srv.stop()
            _GLOBAL = None
