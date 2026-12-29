"""跨平台路径约定：存盘用 POSIX 分隔符，读盘时再落到本机 sep。

用例 / picture:: / YAML 里的相对路径应可在 Win / Linux / macOS 间共用。
禁止只按某一平台的 ``\\`` 或盘符习惯写死解析逻辑。
"""

from __future__ import annotations

import contextlib
import os
import tempfile
import threading
from pathlib import Path
from typing import Iterator


def contracts_dir() -> Path:
    """定位契约目录：wheel 安装态优先包内 ``autopilot/contracts``，源码态回退仓库根 ``contracts``。"""
    pkg_contracts = Path(__file__).resolve().parent.parent / "contracts"
    if pkg_contracts.is_dir():
        return pkg_contracts
    return Path(__file__).resolve().parent.parent.parent / "contracts"

_SKIP_WALK_DIRS = {
    ".git",
    ".svn",
    "__pycache__",
    ".venv",
    "venv",
    "node_modules",
    ".idea",
    ".pytest_cache",
    ".ruff_cache",
    "reports",
}

_PORTABLE_FORBIDDEN_CHARS = set('<>:"/\\|?*')
_WINDOWS_RESERVED_NAMES = {
    "CON", "PRN", "AUX", "NUL",
    *(f"COM{i}" for i in range(1, 10)),
    *(f"LPT{i}" for i in range(1, 10)),
}


def portable_name_error(name: str) -> str:
    """Return a cross-platform filename error, or ``""`` when valid.

    Project/resource names are stored in user projects that may be opened on
    Windows, macOS, or Linux.  The common subset therefore rejects Windows
    device names and characters as well as both path separators, even when
    the current host would accept them.
    """
    value = str(name or "").strip()
    if not value:
        return "名称不能为空"
    if value in {".", ".."}:
        return "名称不能是 . 或 .."
    if any(ord(ch) < 32 for ch in value):
        return "名称不能包含控制字符"
    bad = sorted({ch for ch in value if ch in _PORTABLE_FORBIDDEN_CHARS})
    if bad:
        return f"名称不能包含：{' '.join(bad)}"
    if value.endswith((".", " ")):
        return "名称不能以空格或句点结尾"
    stem = value.split(".", 1)[0].upper()
    if stem in _WINDOWS_RESERVED_NAMES:
        return f"名称不能使用系统保留名：{stem}"
    return ""


def validate_portable_name(name: str) -> str:
    """Validate and return a trimmed name usable on all desktop targets."""
    value = str(name or "").strip()
    error = portable_name_error(value)
    if error:
        raise ValueError(error)
    return value


def to_posix(path: str) -> str:
    """序列化用：统一为正斜杠（相对路径可跨平台共享）。"""
    return (path or "").replace("\\", "/")


def to_native(path: str) -> str:
    """文件系统用：同时接受 ``/`` 与 ``\\``，再规范为本机分隔符。

    这样在 Linux/macOS 上也能打开 Windows 侧写入的 ``images\\\\a.png`` 相对路径；
    Windows 上同样接受 ``images/a.png``。
    """
    s = (path or "").strip().replace("\\", "/")
    if not s:
        return ""
    if os.sep != "/":
        s = s.replace("/", os.sep)
    return os.path.normpath(s)


def join_project(project_dir: str, rel_or_abs: str) -> str:
    """相对路径拼到工程根；已是绝对路径则直接规范化返回。"""
    p = to_native(rel_or_abs)
    if not p:
        return to_native(project_dir) if project_dir else ""
    if os.path.isabs(p):
        return p
    base = to_native(project_dir or "")
    return os.path.normpath(os.path.join(base, p)) if base else p


def safe_path_under_project(project_dir: str, rel: str) -> str:
    """将相对路径严格解析到工程根下；拒绝 ``..`` 与越界（Runner 文件访问 containment）。

    与 ``resolve_project_file`` 不同：不接受工程外绝对路径，也不做跨机重定位。
    供 HTTP schema/env、套件 entry 等「必须在工程内」的场景使用。
    """
    rel_n = to_posix((rel or "").strip()).lstrip("/")
    native = to_native(rel or "")
    if os.path.isabs(native):
        raise ValueError(f"absolute paths not allowed under project: {rel!r}")
    if not rel_n or ".." in rel_n.split("/"):
        raise ValueError(f"invalid project-relative path: {rel!r}")
    root_abs = os.path.abspath(to_native(project_dir or ""))
    if not root_abs or not os.path.isdir(root_abs):
        raise ValueError(f"project root not found: {project_dir!r}")
    path = os.path.normpath(os.path.join(root_abs, to_native(rel_n)))
    path_nc = os.path.normcase(path)
    root_nc = os.path.normcase(root_abs)
    if path_nc != root_nc and not path_nc.startswith(root_nc + os.sep):
        raise ValueError(f"path escapes project: {rel!r}")
    return path


_RUNNER_STAGING_PREFIXES = ("mc-art-", "mc-app-", "autopilot_")


def _is_under_root(target_nc: str, root_path: str) -> bool:
    root_real = os.path.realpath(to_native(root_path))
    root_nc = os.path.normcase(root_real)
    return target_nc == root_nc or target_nc.startswith(root_nc + os.sep)


def _is_temp_staging_dir(path_str: str) -> bool:
    if not path_str:
        return False
    temp_real = os.path.realpath(tempfile.gettempdir())
    temp_nc = os.path.normcase(temp_real)
    cand_real = os.path.realpath(to_native(path_str))
    cand_nc = os.path.normcase(cand_real)
    if not cand_nc.startswith(temp_nc + os.sep):
        return False
    rel = cand_real[len(temp_real) :].lstrip(os.sep)
    first = rel.split(os.sep, 1)[0]
    return first.startswith(_RUNNER_STAGING_PREFIXES)


def _runner_allowed_roots(sandbox_root: str, project_dir: str = "") -> list[str]:
    roots: list[str] = [sandbox_root]
    extra = (os.environ.get("MC_RUNNER_ALLOWED_ROOTS") or "").strip()
    if extra:
        for item in extra.split(os.pathsep):
            item = item.strip()
            if item:
                roots.append(item)
    if project_dir and _is_temp_staging_dir(project_dir):
        roots.append(project_dir)
    return roots


def assert_contained_path(
    resolved_path: str,
    *,
    raw_path: str = "",
    project_dir: str = "",
) -> str:
    """校验运行期解析出的目标路径未越过沙箱根或工程根（防 ../ 与符号链接逃逸）。"""
    target_real = os.path.realpath(to_native(resolved_path))
    target_nc = os.path.normcase(target_real)

    sandbox_root = (os.environ.get("MC_RUNNER_PROJECT_ROOT") or "").strip()
    if sandbox_root:
        allowed_roots = _runner_allowed_roots(sandbox_root, project_dir=project_dir)
        in_allowed = any(_is_under_root(target_nc, root) for root in allowed_roots)
        if not in_allowed and not project_dir and _is_temp_staging_dir(target_real):
            in_allowed = True
        if not in_allowed:
            raise ValueError(f"路径越出 Runner 工程沙箱: {raw_path or resolved_path!r}")

    raw_native = to_native(raw_path or "")
    if project_dir and (not raw_native or not os.path.isabs(raw_native)):
        proj_real = os.path.realpath(to_native(project_dir))
        proj_nc = os.path.normcase(proj_real)
        if target_nc != proj_nc and not target_nc.startswith(proj_nc + os.sep):
            raise ValueError(f"相对路径越出工程根目录: {raw_path or resolved_path!r}")
    return resolved_path


def _is_truthy(raw: str | None) -> bool:
    return str(raw or "").strip().lower() in ("1", "true", "yes", "on")


_RUNNER_SANDBOX_LOCK = threading.Lock()
_RUNNER_SANDBOX_DEPTH = 0


def is_runner_sandbox_active() -> bool:
    """返回当前进程是否处于 Runner 强制路径沙箱作用域内。"""
    return _RUNNER_SANDBOX_DEPTH > 0


@contextlib.contextmanager
def runner_sandbox_scope() -> Iterator[None]:
    """在 Runner 执行任务期间强制开启工程目录路径约束（支持并发任务与多线程工作池）。"""
    global _RUNNER_SANDBOX_DEPTH
    with _RUNNER_SANDBOX_LOCK:
        _RUNNER_SANDBOX_DEPTH += 1
    try:
        yield
    finally:
        with _RUNNER_SANDBOX_LOCK:
            _RUNNER_SANDBOX_DEPTH = max(0, _RUNNER_SANDBOX_DEPTH - 1)


def resolve_keyword_file(
    path: str,
    project_dir: str = "",
    *,
    allow_outside_when_local: bool = True,
) -> str:
    """解析关键字文件路径并强制沙箱边界校验。

    - 相对路径基于 ``project_dir`` 解析（若为空则基于 ``os.getcwd()``），禁止 ``..`` 逃逸。
    - Runner 沙箱模式（``runner_sandbox_scope()`` 或设置了 ``MC_RUNNER_PROJECT_ROOT`` 或
      ``MC_DISABLE_LOCAL_PROJECT_DIR`` 为真值）始终强制 containment 校验，禁止访问工程外任意绝对路径。
    - 本机 IDE/CLI 模式（未启用 Runner 沙箱）且 ``allow_outside_when_local=True``（默认）时，
      允许用户显式选择的工程外绝对路径。
    """
    p = to_native(path)
    if not p:
        return ""
    proj = to_native(project_dir or "")
    if os.path.isabs(p):
        resolved = p
    elif proj:
        resolved = join_project(proj, p)
    else:
        resolved = os.path.normpath(os.path.join(os.getcwd(), p))

    sandbox_root = (os.environ.get("MC_RUNNER_PROJECT_ROOT") or "").strip()
    disable_local = _is_truthy(os.environ.get("MC_DISABLE_LOCAL_PROJECT_DIR"))
    if (
        allow_outside_when_local
        and os.path.isabs(p)
        and not is_runner_sandbox_active()
        and not sandbox_root
        and not disable_local
    ):
        return resolved

    assert_contained_path(resolved, raw_path=p, project_dir=proj)
    if proj and os.path.isabs(p):
        assert_contained_path(resolved, raw_path="", project_dir=proj)
    return resolved


def project_relative_or_abs(project_dir: str, abs_path: str) -> str:
    """若 abs_path 落在工程内，返回 POSIX 相对路径；否则返回原绝对路径。"""
    proj = to_native(project_dir or "")
    full = to_native(abs_path)
    if not proj or not full or not os.path.isdir(proj):
        return full
    try:
        rel = os.path.relpath(full, proj)
    except ValueError:
        return full
    if rel.startswith("..") or os.path.isabs(rel):
        return full
    return to_posix(rel)


def resolve_project_file(project_dir: str, raw_path: str) -> str:
    """把用例里的文件路径落到本机可读路径（远程制品关键）。

    优先级：
    1. 相对路径 → 拼到 ``project_dir``；
    2. 绝对路径且存在 → 原样（本机 IDE 直接跑）；
    3. 绝对路径不存在（跨机）→ 用尾段相对路径 / 常见 apps/ 目录 / 工程内同名文件重定位。
    """
    p = to_native((raw_path or "").strip().strip('"'))
    if not p:
        return ""
    proj = to_native(project_dir or "")

    if not os.path.isabs(p):
        return join_project(proj, p) if proj else p

    if os.path.exists(p):
        return p

    if not proj or not os.path.isdir(proj):
        return p

    base_name = os.path.basename(p)
    for cand in (
        os.path.join(proj, base_name),
        os.path.join(proj, "apps", base_name),
        os.path.join(proj, "app", base_name),
        os.path.join(proj, "packages", base_name),
        os.path.join(proj, "package", base_name),
        os.path.join(proj, "ipa", base_name),
        os.path.join(proj, "apk", base_name),
    ):
        if os.path.exists(cand):
            return os.path.normpath(cand)

    parts = p.replace("\\", "/").split("/")
    for i in range(len(parts) - 1):
        rel = "/".join(parts[i:])
        if not rel or rel.endswith(":"):
            continue
        cand = join_project(proj, rel)
        if os.path.exists(cand):
            return cand

    hits: list[str] = []
    for root, dirs, files in os.walk(proj):
        dirs[:] = [d for d in dirs if d not in _SKIP_WALK_DIRS]
        if base_name in files:
            hits.append(os.path.join(root, base_name))
            if len(hits) > 1:
                break
    if len(hits) == 1:
        return os.path.normpath(hits[0])
    return p
