"""Runner 任务级文件沙箱。

执行核保持与已发布的 ``autopilot-core`` 一致，这里在运行期为路径解析与文件类关键字
挂接守卫：任务执行期间，宿主机文件访问限定在该任务的工程根内。
未进入 ``job_sandbox`` 的线程调用保持原有行为。
"""

from __future__ import annotations

import contextlib
import functools
import importlib
import inspect
import os
import re
import sys
import threading
import time
from pathlib import Path
from typing import Any, Callable, Iterator

from autopilot_platform.ap.runtime import paths as core_paths
from autopilot_platform.ap.runtime.job_log import get_job_log_id

_CORE_PKG = "autopilot_platform.ap"
_join_project = core_paths.join_project
_to_native = core_paths.to_native


class _Scope:
    __slots__ = ("root", "app_build", "job_id")

    def __init__(self, root: str, app_build: str, job_id: str) -> None:
        self.root = root
        self.app_build = app_build
        self.job_id = job_id


_LOCK = threading.Lock()
_INSTALL_LOCK = threading.Lock()
_SCOPES: list[_Scope] = []
_TLS = threading.local()
# 并发任务中无法确定归属的线程：拒绝一切文件访问
_UNBOUND = _Scope("", "", "")
_installed = False


def _current() -> _Scope | None:
    bound = getattr(_TLS, "scope", None)
    if bound is not None:
        return bound
    if not _SCOPES:
        return None
    job_id = get_job_log_id()
    with _LOCK:
        scopes = list(_SCOPES)
    if not scopes:
        return None
    if job_id:
        for scope in reversed(scopes):
            if scope.job_id == job_id:
                return scope
        return _UNBOUND
    return scopes[0] if len(scopes) == 1 else _UNBOUND


def _bind(func: Callable[..., Any], scope: _Scope) -> Callable[..., Any]:
    @functools.wraps(func)
    def _wrapped(*args: Any, **kwargs: Any) -> Any:
        prev = getattr(_TLS, "scope", None)
        _TLS.scope = scope
        try:
            return func(*args, **kwargs)
        finally:
            _TLS.scope = prev

    return _wrapped


def _norm(path: str) -> str:
    return os.path.normcase(os.path.realpath(_to_native(path)))


def _roots(scope: _Scope) -> list[str]:
    if not scope.root:
        return []
    extra = (os.environ.get("MC_RUNNER_ALLOWED_ROOTS") or "").strip()
    return [scope.root, *(item.strip() for item in extra.split(os.pathsep) if item.strip())]


def _inside(scope: _Scope, path: str) -> bool:
    target = _norm(path)
    for root in _roots(scope):
        base = _norm(root)
        if target == base or target.startswith(base + os.sep):
            return True
    return False


def _check(scope: _Scope, path: str, raw: str = "") -> str:
    if not _inside(scope, path):
        raise ValueError(f"路径越出 Runner 工程沙箱: {raw or path!r}")
    return path


def _scoped(scope: _Scope, path: Any) -> str:
    raw = str(path or "")
    p = _to_native(raw)
    if scope.root and not os.path.isabs(p):
        p = _join_project(scope.root, p)
    return _check(scope, p, raw)


class _PinnedVariables(dict):
    """固定工程根等受信变量，用例无法改写或删除。"""

    def __init__(self, pinned: dict[str, Any], initial: dict[str, Any]) -> None:
        super().__init__(initial)
        self._pinned = dict(pinned)
        self._restore()

    def _restore(self) -> None:
        for key, value in self._pinned.items():
            if value is None:
                dict.pop(self, key, None)
            else:
                dict.__setitem__(self, key, value)

    def __setitem__(self, key, value) -> None:
        if key not in self._pinned:
            dict.__setitem__(self, key, value)

    def __delitem__(self, key) -> None:
        if key not in self._pinned:
            dict.__delitem__(self, key)

    def __ior__(self, other):
        self.update(other)
        return self

    def update(self, *args, **kwargs) -> None:
        try:
            dict.update(self, *args, **kwargs)
        finally:
            self._restore()

    def setdefault(self, key, default=None):
        if key in self._pinned:
            return dict.get(self, key)
        return dict.setdefault(self, key, default)

    def pop(self, key, *default):
        if key in self._pinned:
            return dict.get(self, key, *default)
        return dict.pop(self, key, *default)

    def popitem(self):
        for key in reversed(list(self)):
            if key not in self._pinned:
                return key, dict.pop(self, key)
        raise KeyError("popitem(): dictionary is empty")

    def clear(self) -> None:
        dict.clear(self)
        self._restore()

    def copy(self) -> dict:
        return dict(self)

    def __reduce__(self):
        return (dict, (dict(self),))


def _rebind(owner: Any, name: str, make: Callable[[Callable[..., Any]], Callable[..., Any]]) -> None:
    """替换 owner.name，并同步已通过 from-import 持有原函数的执行核模块。"""
    original = getattr(owner, name)
    wrapper = functools.wraps(original)(make(original))
    setattr(owner, name, wrapper)
    for mod_name, mod in list(sys.modules.items()):
        if mod is None or mod is owner:
            continue
        if not (mod_name.startswith(_CORE_PKG + ".") or mod_name.startswith("autopilot.")):
            continue
        if vars(mod).get(name) is original:
            setattr(mod, name, wrapper)


def _guard_keyword(keyword_id: str, adjust: Callable[[_Scope, Any, dict[str, Any]], None]) -> None:
    from autopilot_platform.ap.keywords.registry import REGISTRY

    kwdef = REGISTRY.get(keyword_id)
    if kwdef is None:
        return
    original = kwdef.func
    signature = inspect.signature(original)

    @functools.wraps(original)
    def _wrapped(ctx, *args, **kwargs):
        scope = _current()
        if scope is None:
            return original(ctx, *args, **kwargs)
        bound = signature.bind(ctx, *args, **kwargs)
        bound.apply_defaults()
        params: dict[str, Any] = {}
        for pname, value in list(bound.arguments.items())[1:]:
            if signature.parameters[pname].kind is inspect.Parameter.VAR_KEYWORD:
                params.update(value)
            else:
                params[pname] = value
        adjust(scope, ctx, params)
        return original(ctx, **params)

    kwdef.func = _wrapped


def _relocate(proj: str, p: str) -> str:
    if not proj or not os.path.isdir(proj):
        return ""
    base_name = os.path.basename(p)
    for sub in ("", "apps", "app", "packages", "package", "ipa", "apk"):
        cand = os.path.join(proj, sub, base_name)
        if os.path.exists(cand):
            return os.path.normpath(cand)
    parts = p.replace("\\", "/").split("/")
    for i in range(len(parts) - 1):
        rel = "/".join(parts[i:])
        if not rel or rel.endswith(":"):
            continue
        cand = _join_project(proj, rel)
        if os.path.exists(cand):
            return cand
    hits: list[str] = []
    for root, dirs, files in os.walk(proj):
        dirs[:] = [d for d in dirs if d not in core_paths._SKIP_WALK_DIRS]
        if base_name in files:
            hits.append(os.path.join(root, base_name))
            if len(hits) > 1:
                break
    return os.path.normpath(hits[0]) if len(hits) == 1 else ""


def _install_path_guards() -> None:
    def assert_contained(original):
        def wrapper(resolved_path: str, *, raw_path: str = "", project_dir: str = "") -> str:
            scope = _current()
            if scope is not None:
                _check(scope, resolved_path, raw_path)
            return original(resolved_path, raw_path=raw_path, project_dir=project_dir)
        return wrapper

    def safe_under(original):
        def wrapper(project_dir: str, rel: str) -> str:
            path = original(project_dir, rel)
            scope = _current()
            if scope is not None:
                _check(scope, path, rel)
            return path
        return wrapper

    def resolve_keyword(original):
        def wrapper(path: str, project_dir: str = "", *, allow_outside_when_local: bool = True) -> str:
            scope = _current()
            if scope is None:
                return original(path, project_dir, allow_outside_when_local=allow_outside_when_local)
            proj = _to_native(project_dir or "")
            if scope.root and (not proj or not _inside(scope, proj)):
                proj = scope.root
            resolved = original(path, proj, allow_outside_when_local=False)
            if resolved:
                _check(scope, resolved, path)
            return resolved
        return wrapper

    def resolve_project(original):
        def wrapper(project_dir: str, raw_path: str) -> str:
            scope = _current()
            if scope is None:
                return original(project_dir, raw_path)
            p = _to_native((raw_path or "").strip().strip('"'))
            if not p:
                return ""
            if not os.path.isabs(p):
                return _scoped(scope, p)
            if scope.app_build and _norm(p) == _norm(scope.app_build):
                return scope.app_build
            if _inside(scope, p):
                return p
            found = _relocate(scope.root, p)
            if found and _inside(scope, found):
                return found
            if scope.root and not os.path.exists(p):
                return _scoped(scope, os.path.join(scope.root, os.path.basename(p)))
            raise ValueError(f"路径越出 Runner 工程沙箱: {raw_path!r}")
        return wrapper

    _rebind(core_paths, "assert_contained_path", assert_contained)
    _rebind(core_paths, "safe_path_under_project", safe_under)
    _rebind(core_paths, "resolve_keyword_file", resolve_keyword)
    _rebind(core_paths, "resolve_project_file", resolve_project)


def _install_engine_guards() -> None:
    from autopilot_platform.ap.engine import suite
    from autopilot_platform.ap.engine.executor import Executor
    from autopilot_platform.ap.keywords.context import ExecutionContext

    original_init = ExecutionContext.__init__

    @functools.wraps(original_init)
    def context_init(self, *args, **kwargs):
        original_init(self, *args, **kwargs)
        scope = _current()
        if scope is not None:
            self.variables = _PinnedVariables(
                {
                    "__project_path__": scope.root or None,
                    "__app_build_path__": scope.app_build or None,
                },
                self.variables,
            )

    ExecutionContext.__init__ = context_init

    original_call = Executor._call_keyword

    @functools.wraps(original_call)
    def call_keyword(self, func, kwargs):
        scope = _current()
        if scope is not None and self.step_timeout_ms and self.step_timeout_ms > 0:
            func = _bind(func, scope)
        return original_call(self, func, kwargs)

    Executor._call_keyword = call_keyword

    def merge_dataconfig(original):
        def wrapper(project_dir: str, dataconfig: str, base: dict) -> dict:
            scope = _current()
            name = (dataconfig or "").strip()
            if scope is None or not name or not project_dir:
                return original(project_dir, dataconfig, base)
            for cand in (
                os.path.join(project_dir, name),
                os.path.join(project_dir, "config", name),
                os.path.join(project_dir, "config", os.path.basename(name)),
            ):
                cand = os.path.abspath(cand)
                if _inside(scope, cand) and os.path.isfile(cand):
                    return original(project_dir, cand, base)
            return base
        return wrapper

    _rebind(suite, "_merge_dataconfig_vars", merge_dataconfig)


def _install_keyword_guards() -> None:
    def mod(name: str):
        return importlib.import_module(f"{_CORE_PKG}.keywords.{name}")

    ssh, ftp, database = mod("data.ssh"), mod("data.ftp"), mod("data.database")
    session, image_match = mod("mobile.session"), mod("image_match")

    def transfer(original):
        def wrapper(ctx, position: str, filename: str) -> str:
            scope = _current()
            if scope is None:
                return original(ctx, position, filename)
            pos = str(position or "").strip()
            fn = _to_native(filename)
            if pos in ("", "工程", "本地"):
                return _scoped(scope, fn)
            return _scoped(scope, os.path.normpath(os.path.join(_to_native(pos), fn)))
        return wrapper

    def ssh_open(original):
        def wrapper(ctx, ip, port, user, passwd, *, allow_unknown_host, known_hosts, **extra):
            scope = _current()
            if scope is not None and (known_hosts or "").strip():
                known_hosts = _scoped(scope, str(Path(known_hosts.strip()).expanduser()))
            # extra：透传 timeout 等后续新增的关键字参数，避免沙箱包装拦截新参数
            return original(ctx, ip, port, user, passwd,
                            allow_unknown_host=allow_unknown_host, known_hosts=known_hosts, **extra)
        return wrapper

    _rebind(ssh, "_resolve_transfer_path", transfer)
    _rebind(ftp, "_resolve_ftp_local_path", transfer)
    _rebind(ssh, "_open_client", ssh_open)

    original_sql_init = database._SqlAlchemyConn.__init__

    @functools.wraps(original_sql_init)
    def sql_init(self, url: str, username: str = "", password: str = "") -> None:
        scope = _current()
        if scope is not None and str(url or "").strip().lower().startswith("sqlite"):
            from sqlalchemy.engine import make_url

            parsed = make_url(url)
            db_file = str(parsed.database or "")
            if db_file.startswith("file:") or "uri" in parsed.query:
                raise ValueError("Runner 沙箱内不支持 SQLite URI 连接")
            if db_file and db_file != ":memory:":
                url = parsed.set(database=_scoped(scope, db_file)).render_as_string(hide_password=False)
        original_sql_init(self, url, username, password)

    database._SqlAlchemyConn.__init__ = sql_init

    def screen_record(original):
        def wrapper(ctx, file_name: str = "", select_if_timestamp: str = "是") -> str:
            scope = _current()
            if scope is None:
                return original(ctx, file_name, select_if_timestamp)
            raw = str(file_name or "").strip()
            if raw and os.path.isabs(raw):
                _check(scope, raw)
            else:
                evidence = os.path.join(scope.root, "reports", "evidence")
                _check(scope, os.path.join(evidence, raw or "screen_record"), raw)
            return _check(scope, original(ctx, file_name, select_if_timestamp), raw)
        return wrapper

    def find_template(original):
        def wrapper(screenshot_png, template_path, *args, **kwargs):
            scope = _current()
            if scope is not None:
                template_path = _scoped(scope, template_path)
            return original(screenshot_png, template_path, *args, **kwargs)
        return wrapper

    _rebind(session, "_screen_record_path", screen_record)
    _rebind(image_match, "find_template", find_template)

    def snapshot(scope: _Scope, ctx, params: dict[str, Any]) -> None:
        name = str(params.get("fileName") or "")
        if not name:
            udid = str(ctx.get_var("__device_udid__") or "").strip()
            slot = ctx.get_var("__worker_slot__")
            tag = ""
            if udid:
                tag = "_" + re.sub(r"[^\w.-]+", "", udid)[-8:]
            elif slot not in (None, ""):
                tag = f"_slot{slot}"
            name = f"snapshot{tag}"
        base, ext = os.path.splitext(name)
        ext = ext or ".png"
        if session._truthy(params.get("select_if_timestamp", "是")):
            base = f"{base}_{time.strftime('%Y%m%d%H%M%S')}"
        path = os.path.abspath(_scoped(scope, base + ext))
        os.makedirs(os.path.dirname(path), exist_ok=True)
        params["fileName"] = path
        params["select_if_timestamp"] = "否"

    def push(scope: _Scope, _ctx, params: dict[str, Any]) -> None:
        if str(params.get("path") or "").strip():
            params["path"] = _scoped(scope, params["path"])

    def compare(scope: _Scope, _ctx, params: dict[str, Any]) -> None:
        for key in ("imgPath1", "imgPath2"):
            if str(params.get(key) or "").strip():
                params[key] = _scoped(scope, params[key])

    def download(scope: _Scope, _ctx, params: dict[str, Any]) -> None:
        url = str(params.get("url") or "")
        filename = url.split("?")[0].rstrip("/").rsplit("/", 1)[-1] or "download"
        raw = str(params.get("file_path") or "")
        if params.get("file_selector") == "工程":
            base = _scoped(scope, raw)
        elif not _to_native(raw):
            return
        else:
            base = _scoped(scope, raw)
            params["file_path"] = base
        _check(scope, os.path.join(base, filename), filename)

    _guard_keyword("mobile_app_snapshot", snapshot)
    _guard_keyword("mobile_pull_file_to_mobile", push)
    _guard_keyword("compare_ImageXY", compare)
    _guard_keyword("http_get_download", download)


def install_sandbox_guards() -> None:
    global _installed
    if _installed:
        return
    with _INSTALL_LOCK:
        if _installed:
            return
        importlib.import_module(f"{_CORE_PKG}.engine")
        importlib.import_module(f"{_CORE_PKG}.keywords")
        _install_path_guards()
        _install_engine_guards()
        _install_keyword_guards()
        _installed = True


@contextlib.contextmanager
def job_sandbox(project_dir: str, *, app_build_path: str = "") -> Iterator[None]:
    """在 Runner 执行任务期间把文件访问限制在 ``project_dir`` 内。"""
    install_sandbox_guards()
    scope = _Scope(
        os.path.abspath(_to_native(project_dir)) if project_dir else "",
        os.path.abspath(_to_native(app_build_path)) if app_build_path else "",
        get_job_log_id(),
    )
    prev = getattr(_TLS, "scope", None)
    with _LOCK:
        _SCOPES.append(scope)
    _TLS.scope = scope
    try:
        with core_paths.runner_sandbox_scope():
            yield
    finally:
        _TLS.scope = prev
        with _LOCK:
            _SCOPES.remove(scope)
