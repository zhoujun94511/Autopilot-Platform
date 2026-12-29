#!/usr/bin/env python3
"""Autopilot-Platform 静态代码检查与架构走查（参照 Peregrine static_audit 设计）。

检查仓库根下的 Platform 服务端（FastAPI + SQLAlchemy + Alembic）、执行核切片 ap/、无头 Runner、前端 Vue 3 / TypeScript 与公开契约：
- 语法与死代码：Python AST 语法、return/raise/break/continue 后的不可达代码、错误相对导入；有 node 时检查 JS 脚本语法
- 双仓软耦合禁区：禁止直接静态 import autopilot（IDE 包）或 managementconsole（废弃旧包）
- 包结构收敛契约（PLATFORM_PACKAGE_LAYOUT.md）：platform/ 根目录冻结，禁止平铺新增业务 .py；services/__init__.py 禁止回退为聚合 facade
- 分层边界：ap/、runner/、appparse/ 禁止导入 autopilot_platform.platform 服务端包或 PyQt6；ap/driver.py 禁止引入 ControlSink；ap/runtime/safe_zip.py 须仅再导出 core.safe_zip
- FastAPI 安全与连接池防线：WebSocket 路由禁止声明 Depends(get_session) 长持连接；未鉴权 public_router / @app 路由必须显式登记白名单
- Alembic 迁移卫生：唯一 revision、单 head（无分叉迁移头）、禁止 PostgreSQL 不兼容的 BOOLEAN DEFAULT 0/1 DDL
- 安全防线：禁止业务代码裸调 ZipFile.extractall、禁止 subprocess shell=True、禁止 adb kill-server、Unix 进程组调用须有 Windows 分支、疑似硬编码密钥扫描
- 前端安全与约定：.vue <iframe> 须声明 sandbox、禁止裸调 window.alert/confirm/prompt、v-html 仅限已登记清洗组件
- 公开契约与版本钉：RUNTIME_PIN == ap.__version__、runtime_contract.json canonical semver、前后端 /api/v1 路由契约与 RBAC capability 绑定一致性

默认不把已知存量观察项当成 --strict 失败：超长文件、受保护符号导入、未使用局部变量、外层遮蔽、宽泛 except。
这些仍会打印出来，便于提交前查阅。

Usage:
  .venv/Scripts/python.exe tools/static_audit.py
  .venv/Scripts/python.exe tools/static_audit.py --strict
  .venv/Scripts/python.exe tools/static_audit.py --include-tests --show-broad-except
  .venv/Scripts/python.exe tools/static_audit.py --json
"""

from __future__ import annotations

import argparse
import ast
import importlib.util
import json
import re
import shutil
import subprocess
import sys
from collections import defaultdict
from pathlib import Path

DEFAULT_ROOT = Path(__file__).resolve().parents[1]
SKIP_DIR_NAMES = {
    ".git",
    ".venv",
    "venv",
    "__pycache__",
    "node_modules",
    ".local",
    ".run",
    "build",
    "dist",
    "archive",
    "data",
    ".agents",
    ".cursor",
    ".idea",
    ".pytest_cache",
    ".ruff_cache",
}
SKIP_REL_PREFIXES = (
    "resources/",
    "autopilot_platform/frontend/dist/",
    "autopilot_platform/frontend/node_modules/",
)

LINE_WARN_THRESHOLD = 800
LINE_LONG_THRESHOLD = 1000

# PLATFORM_PACKAGE_LAYOUT.md §1：platform/ 根目录冻结白名单
ALLOWED_PLATFORM_ROOT_FILES = frozenset(
    {
        "__init__.py",
        "__main__.py",
        "app.py",
        "auth.py",
        "cli_create_job.py",
        "routes.py",
    }
)
ALLOWED_PLATFORM_SUBPACKAGES = frozenset(
    {
        "ai",
        "api",
        "artifacts",
        "authz",
        "core",
        "design",
        "identity",
        "mcp_readonly",
        "ops",
        "rag",
        "services",
        "tenancy",
    }
)

# 独立部署切片：严禁反向依赖 FastAPI/SQLAlchemy 服务端包 autopilot_platform.platform 或 PyQt6
STANDALONE_SUBPACKAGES = frozenset({"ap", "runner", "appparse"})

# 显式登记的无需 router 级 require_auth 的公开 HTTP 接口（public_router 与 app 顶层公开端点）
ALLOWED_PUBLIC_HTTP_ROUTES = frozenset(
    {
        ("POST", "/auth/login"),
        ("POST", "/auth/refresh"),
        ("POST", "/auth/logout"),
        ("GET", "/auth/oidc/status"),
        ("GET", "/auth/oidc/start"),
        ("GET", "/auth/oidc/callback"),
        ("GET", "/auth/saml/status"),
        ("GET", "/auth/saml/metadata"),
        ("GET", "/auth/saml/login"),
        ("POST", "/auth/saml/acs"),
        ("POST", "/auth/ide-handoff/consume"),
        ("GET", "/auth/me"),  # 函数签名自身带 Depends(require_auth)
        ("GET", "/public/bootstrap"),
        ("GET", "/invites/{token}"),
        ("POST", "/invites/{token}/register"),
        ("GET", "/health"),
        ("GET", "/healthz"),
        ("GET", "/readyz"),
        ("GET", "/health/turn"),
        ("GET", "/metrics"),  # 内部按配置/令牌保护
        ("GET", "/favicon.ico"),
        ("GET", "/"),
        ("GET", "/{full_path:path}"),
    }
)

# 前端允许使用 v-html 的已审计清洗组件（均经过 sanitizeChatHtml / renderChatBody 白名单过滤）
ALLOWED_V_HTML_FILES = frozenset(
    {
        "autopilot_platform/frontend/src/components/design/DesignChatMessages.vue",
    }
)

HOST_UNIX_MARKERS = (
    'os.name == "nt"',
    "os.name == 'nt'",
    'os.name != "nt"',
    "os.name != 'nt'",
    "sys.platform",
    "platform.system()",
    "IS_WINDOWS",
    "def _posix_",
    'hasattr(os, "killpg")',
    "hasattr(os, 'killpg')",
    'hasattr(os, "getpgid")',
    "hasattr(os, 'getpgid')",
)

_REDUNDANT_PAREN_RE = re.compile(r"^\s*(?:if|elif|while)\s+\([^()]*\)\s*:\s*$")
_CANONICAL_SEMVER_RE = re.compile(r"^\d+\.\d+\.\d+$")
_ADB_KILL_SERVER_RE = re.compile(r"""['"]kill-server['"]|\badb(?:\.exe)?\s+kill-server\b""")
_PG_BAD_BOOL_DEFAULT_RE = re.compile(r"\bBOOLEAN\b[^;\n]*\bDEFAULT\s+[01]\b", re.IGNORECASE)
_IFRAME_TAG_RE = re.compile(r"<iframe\b[^>]*>", re.IGNORECASE | re.DOTALL)
_RAW_BROWSER_DIALOG_RE = re.compile(r"\bwindow\.(?:alert|confirm|prompt)\s*\(")
_SECRET_RES = (
    re.compile(r"BEGIN (?:RSA |OPENSSH |EC )?PRIVATE KEY"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    re.compile(r"\bghp_[A-Za-z0-9]{20,}\b"),
    re.compile(r"\bglpat-[A-Za-z0-9_-]{20,}\b"),
    re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{10,}\b"),
    re.compile(r"\bsk-ant-api03-[A-Za-z0-9_-]{20,}\b"),
)

_STRICT_FAIL_CATEGORIES = frozenset(
    {
        "SYNTAX",
        "JS_SYNTAX",
        "UNREACHABLE",
        "BAD_RELATIVE_IMPORT",
        "CROSS_REPO_IMPORT",
        "PLATFORM_PACKAGE_ROOT",
        "LAYER_BOUNDARY",
        "UNSAFE_ZIP_EXTRACT",
        "SUBPROCESS_SHELL",
        "ADB_KILL_SERVER",
        "HOST_UNIX",
        "FASTAPI_WS_DB_HOLD",
        "FASTAPI_PUBLIC_ROUTE",
        "ALEMBIC_MIGRATION",
        "CONTRACT_AND_PIN",
        "FRONTEND_SECURITY",
        "SECRET",
    }
)
_INFO_SUMMARY_CATEGORIES = frozenset({"BROAD_EXCEPT"})


def relpath(path: Path, root: Path) -> str:
    return str(path.relative_to(root)).replace("\\", "/")


def skip_path(path: Path, root: Path) -> bool:
    try:
        rel = path.relative_to(root)
        parts = rel.parts
        rel_str = str(rel).replace("\\", "/")
    except ValueError:
        parts = path.parts
        rel_str = str(path).replace("\\", "/")
    if any(part in SKIP_DIR_NAMES for part in parts):
        return True
    return any(rel_str.startswith(prefix) for prefix in SKIP_REL_PREFIXES)


def iter_files(root: Path, bases: list[Path], suffixes: set[str]) -> list[Path]:
    files: list[Path] = []
    for base in bases:
        if not base.exists():
            continue
        if base.is_file():
            if base.suffix in suffixes and not skip_path(base, root):
                files.append(base)
            continue
        for path in sorted(base.rglob("*")):
            if path.is_file() and path.suffix in suffixes and not skip_path(path, root):
                files.append(path)
    return files


def read_text(path: Path) -> str:
    return path.read_text(encoding="utf-8", errors="ignore")


def repo_python_files(root: Path, include_tests: bool) -> list[Path]:
    bases = [
        root / "autopilot_platform",
        root / "tools",
        root / "alembic",
    ]
    for top_script in ("start_dev.py",):
        candidate = root / top_script
        if candidate.is_file():
            bases.append(candidate)
    if include_tests:
        bases.append(root / "tests")
    files = iter_files(root, bases, {".py"})
    if include_tests:
        return files
    return [p for p in files if not relpath(p, root).startswith("tests/") and "/tests/" not in relpath(p, root)]


def alembic_version_files(root: Path) -> list[Path]:
    return iter_files(root, [root / "alembic" / "versions"], {".py"})


def frontend_source_files(root: Path) -> list[Path]:
    return iter_files(root, [root / "autopilot_platform" / "frontend" / "src"], {".vue", ".ts", ".js"})


def scan_line_limits(root: Path) -> list[tuple[str, int, str]]:
    findings: list[tuple[str, int, str]] = []
    files = repo_python_files(root, include_tests=False) + frontend_source_files(root)
    for path in files:
        rel = relpath(path, root)
        if rel.startswith("alembic/versions/"):
            continue
        line_count = len(read_text(path).splitlines())
        if line_count > LINE_LONG_THRESHOLD:
            findings.append(("LINE_LIMIT_LONG", line_count, f"{rel}: {line_count} 行 (> {LINE_LONG_THRESHOLD})"))
        elif line_count >= LINE_WARN_THRESHOLD:
            findings.append(("LINE_LIMIT_WARN", line_count, f"{rel}: {line_count} 行 (>= {LINE_WARN_THRESHOLD})"))
    return findings


def _check_relative_import(path: Path, root: Path, node: ast.ImportFrom) -> str | None:
    if node.level <= 0:
        return None
    try:
        rel_parts = path.relative_to(root).parts
    except ValueError:
        return None
    pkg_parts = list(rel_parts[:-1])
    up = node.level - 1
    if up >= len(pkg_parts):
        target_desc = f"{'.' * node.level}{node.module or ''}"
        return f"相对导入 '{target_desc}' 越过顶层包边界"
    base_parts = pkg_parts[: len(pkg_parts) - up]
    if node.module:
        mod_parts = base_parts + node.module.split(".")
        mod_file = root.joinpath(*mod_parts).with_suffix(".py")
        mod_dir = root.joinpath(*mod_parts)
        if not mod_file.is_file() and not mod_dir.is_dir():
            return f"相对导入 '{'.' * node.level}{node.module}' 目标模块不存在"
        return None
    base_dir = root.joinpath(*base_parts)
    init_py = base_dir / "__init__.py"
    init_src = read_text(init_py) if init_py.is_file() else ""
    for alias in node.names:
        if alias.name == "*":
            continue
        if (base_dir / f"{alias.name}.py").is_file() or (base_dir / alias.name).is_dir():
            continue
        if init_src and re.search(rf"\b{re.escape(alias.name)}\b", init_src):
            continue
        return f"相对导入 'from {'.' * node.level} import {alias.name}' 目标不存在"
    return None


def _resolved_import_module(rel: str, node: ast.ImportFrom) -> str:
    if node.level <= 0:
        return node.module or ""
    parts = rel.split("/")[:-1]
    up = node.level - 1
    if up >= len(parts):
        return node.module or ""
    base = parts[: len(parts) - up]
    if node.module:
        base = base + node.module.split(".")
    return ".".join(base)


def _is_forbidden_cross_repo_module(mod: str) -> bool:
    return mod in {"autopilot", "managementconsole"} or mod.startswith(("autopilot.", "managementconsole."))


def _is_platform_server_or_qt(mod: str) -> bool:
    return mod in {"autopilot_platform.platform", "PyQt6"} or mod.startswith(
        ("autopilot_platform.platform.", "PyQt6.")
    )


def scan_py_file(path: Path, root: Path) -> list[tuple[str, int, str]]:
    rel = relpath(path, root)
    is_test_file = rel.startswith("tests/") or "/tests/" in rel
    is_prod_pkg = rel.startswith("autopilot_platform/")
    rel_parts = rel.split("/")
    in_standalone_slice = is_prod_pkg and len(rel_parts) >= 2 and rel_parts[1] in STANDALONE_SUBPACKAGES
    in_core_pkg = is_prod_pkg and len(rel_parts) >= 2 and rel_parts[1] == "core"

    src = read_text(path)
    lines = src.splitlines()
    findings: list[tuple[str, int, str]] = []

    try:
        tree = ast.parse(src, filename=rel)
    except SyntaxError as exc:
        return [("SYNTAX", exc.lineno or 1, f"{rel}:{exc.lineno or 1} {exc.msg}")]

    # core/ 仅允许在 try ... except ImportError 内按需软探测 platform（如 webhook_security 读 runtime_config）
    try_protected_nodes: set[int] = set()
    if in_core_pkg:
        for node in ast.walk(tree):
            if isinstance(node, ast.Try):
                catches_import_err = any(
                    h.type is None
                    or (isinstance(h.type, ast.Name) and h.type.id in {"ImportError", "ModuleNotFoundError", "Exception"})
                    for h in node.handlers
                )
                if catches_import_err:
                    for sub in ast.walk(node):
                        if isinstance(sub, (ast.Import, ast.ImportFrom)):
                            try_protected_nodes.add(id(sub))

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if not is_test_file and rel != "tools/static_audit.py" and _is_forbidden_cross_repo_module(alias.name):
                    findings.append(
                        ("CROSS_REPO_IMPORT", node.lineno, f"{rel}:{node.lineno} 禁止直接导入跨仓/旧包 '{alias.name}'")
                    )
                if in_standalone_slice and _is_platform_server_or_qt(alias.name):
                    findings.append(
                        ("LAYER_BOUNDARY", node.lineno, f"{rel}:{node.lineno} 独立执行切片禁止导入服务端/Qt 包 '{alias.name}'")
                    )
                if in_core_pkg and id(node) not in try_protected_nodes and _is_platform_server_or_qt(alias.name):
                    findings.append(
                        ("LAYER_BOUNDARY", node.lineno, f"{rel}:{node.lineno} core/ 顶层禁止硬导入服务端包 '{alias.name}'")
                    )
        elif isinstance(node, ast.ImportFrom):
            if is_prod_pkg and node.level > 0:
                bad_rel = _check_relative_import(path, root, node)
                if bad_rel:
                    findings.append(("BAD_RELATIVE_IMPORT", node.lineno, f"{rel}:{node.lineno} {bad_rel}"))

            resolved_mod = _resolved_import_module(rel, node)
            raw_mod = node.module or ""
            if not is_test_file and rel != "tools/static_audit.py":
                if _is_forbidden_cross_repo_module(raw_mod) or _is_forbidden_cross_repo_module(resolved_mod):
                    findings.append(
                        ("CROSS_REPO_IMPORT", node.lineno, f"{rel}:{node.lineno} 禁止直接导入跨仓/旧包 '{raw_mod or resolved_mod}'")
                    )
            if in_standalone_slice:
                if _is_platform_server_or_qt(raw_mod) or _is_platform_server_or_qt(resolved_mod):
                    findings.append(
                        ("LAYER_BOUNDARY", node.lineno, f"{rel}:{node.lineno} 独立执行切片禁止导入服务端/Qt 包 '{resolved_mod or raw_mod}'")
                    )
                for alias in node.names:
                    candidate = f"{resolved_mod}.{alias.name}" if resolved_mod else alias.name
                    if _is_platform_server_or_qt(candidate):
                        findings.append(
                            ("LAYER_BOUNDARY", node.lineno, f"{rel}:{node.lineno} 独立执行切片禁止导入服务端/Qt 包 '{candidate}'")
                        )
            if in_core_pkg and id(node) not in try_protected_nodes:
                if _is_platform_server_or_qt(raw_mod) or _is_platform_server_or_qt(resolved_mod):
                    findings.append(
                        ("LAYER_BOUNDARY", node.lineno, f"{rel}:{node.lineno} core/ 顶层禁止硬导入服务端包 '{resolved_mod or raw_mod}'")
                    )

            if node.module:
                for alias in node.names:
                    if alias.name.startswith("_") and not alias.name.startswith("__"):
                        cat = "TEST_PROTECTED_IMPORT" if is_test_file else "PROTECTED_IMPORT"
                        findings.append(
                            (cat, node.lineno, f"{rel}:{node.lineno} 从 '{node.module}' 导入了受保护名 '{alias.name}'")
                        )

        elif isinstance(node, ast.Call) and not is_test_file and rel != "tools/static_audit.py":
            if (
                isinstance(node.func, ast.Attribute)
                and node.func.attr == "extractall"
                and rel not in {"autopilot_platform/core/safe_zip.py", "autopilot_platform/ap/runtime/safe_zip.py"}
            ):
                findings.append(
                    ("UNSAFE_ZIP_EXTRACT", node.lineno, f"{rel}:{node.lineno} 禁止裸调 extractall()，须使用 safe_extractall()")
                )
            for kw in node.keywords:
                if kw.arg == "shell" and isinstance(kw.value, ast.Constant) and kw.value.value is True:
                    findings.append(
                        ("SUBPROCESS_SHELL", node.lineno, f"{rel}:{node.lineno} 禁止使用 shell=True 启动子进程")
                    )

    if not is_test_file and rel not in {"tools/static_audit.py", "autopilot_platform/ap/mobile/adb.py"}:
        for lineno, line in enumerate(lines, 1):
            stripped = line.strip()
            if stripped.startswith("#"):
                continue
            if _ADB_KILL_SERVER_RE.search(line):
                findings.append(
                    ("ADB_KILL_SERVER", lineno, f"{rel}:{lineno} 禁止调用 adb kill-server（会中断同机其它设备会话）")
                )

    def check_stmts(stmts: list[ast.stmt]) -> None:
        terminated = False
        for stmt in stmts:
            if terminated:
                findings.append(("UNREACHABLE", stmt.lineno, f"{rel}:{stmt.lineno} 不可达 {type(stmt).__name__}"))
                break
            if isinstance(stmt, (ast.Return, ast.Raise, ast.Break, ast.Continue)):
                terminated = True
        for stmt in stmts:
            for field in ("body", "orelse", "finalbody"):
                child_stmts = getattr(stmt, field, None)
                if isinstance(child_stmts, list) and child_stmts and isinstance(child_stmts[0], ast.stmt):
                    check_stmts(child_stmts)
            if isinstance(stmt, ast.Try):
                for handler in stmt.handlers:
                    check_stmts(handler.body)

    check_stmts(tree.body)

    for lineno, line in enumerate(lines, 1):
        if _REDUNDANT_PAREN_RE.match(line) and " and " not in line and " or " not in line:
            findings.append(("REDUNDANT_PAREN", lineno, f"{rel}:{lineno} {line.strip()}"))

    def check_function(fn: ast.FunctionDef | ast.AsyncFunctionDef, outer_names: set[str]) -> None:
        local_stores: dict[str, int] = {}
        declared_nonlocal_or_global: set[str] = set()
        param_names: set[str] = {a.arg for a in fn.args.args + fn.args.kwonlyargs + fn.args.posonlyargs}
        if fn.args.vararg:
            param_names.add(fn.args.vararg.arg)
        if fn.args.kwarg:
            param_names.add(fn.args.kwarg.arg)

        def collect_direct_nodes(stmt_list: list[ast.stmt]) -> None:
            for stmt in stmt_list:
                if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    check_function(stmt, outer_names | param_names | set(local_stores.keys()))
                    continue
                if isinstance(stmt, ast.ClassDef):
                    continue
                if isinstance(stmt, (ast.Nonlocal, ast.Global)):
                    declared_nonlocal_or_global.update(stmt.names)
                    continue

                stack: list[ast.AST] = [stmt]
                while stack:
                    cur = stack.pop()
                    if isinstance(cur, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and cur is not stmt:
                        if isinstance(cur, (ast.FunctionDef, ast.AsyncFunctionDef)):
                            check_function(cur, outer_names | param_names | set(local_stores.keys()))
                        continue
                    if isinstance(cur, (ast.Nonlocal, ast.Global)):
                        declared_nonlocal_or_global.update(cur.names)
                    elif isinstance(cur, ast.Name) and isinstance(cur.ctx, ast.Store):
                        if not cur.id.startswith("_"):
                            local_stores.setdefault(cur.id, cur.lineno)
                    elif isinstance(cur, ast.ExceptHandler) and cur.name:
                        if cur.name in outer_names:
                            findings.append(
                                ("SHADOW_OUTER", cur.lineno, f"{rel}:{cur.lineno} except '{cur.name}' 遮蔽了外层名字")
                            )
                        local_stores.setdefault(cur.name, cur.lineno)
                    stack.extend(ast.iter_child_nodes(cur))

        collect_direct_nodes(fn.body)

        all_loads_in_subtree = {
            load_node.id
            for load_node in ast.walk(fn)
            if isinstance(load_node, ast.Name) and isinstance(load_node.ctx, ast.Load)
        }
        for name, var_line in local_stores.items():
            if name in declared_nonlocal_or_global:
                continue
            if name not in all_loads_in_subtree and name not in param_names:
                findings.append(("UNUSED_LOCAL", var_line, f"{rel}:{var_line} {fn.name}() 未使用局部变量 '{name}'"))

        if outer_names:
            for name, var_line in local_stores.items():
                if name in outer_names and name not in param_names and name not in declared_nonlocal_or_global:
                    findings.append(
                        ("SHADOW_OUTER", var_line, f"{rel}:{var_line} {fn.name}() 中的 '{name}' 遮蔽了外层作用域")
                    )

    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            check_function(node, set())
        elif isinstance(node, ast.ClassDef):
            for item in node.body:
                if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    check_function(item, set())

    for node in ast.walk(tree):
        if isinstance(node, ast.ExceptHandler):
            if node.type is None or (isinstance(node.type, ast.Name) and node.type.id == "Exception"):
                findings.append(("BROAD_EXCEPT", node.lineno, f"{rel}:{node.lineno} 宽泛 except"))

    return findings


def scan_platform_package_layout(root: Path) -> list[tuple[str, int, str]]:
    """校验 PLATFORM_PACKAGE_LAYOUT.md 冻结约定与 ap 切片契约。"""
    findings: list[tuple[str, int, str]] = []
    plat_dir = root / "autopilot_platform" / "platform"
    if plat_dir.is_dir():
        for entry in sorted(plat_dir.iterdir()):
            if entry.name in SKIP_DIR_NAMES:
                continue
            if entry.is_file() and entry.suffix == ".py" and entry.name not in ALLOWED_PLATFORM_ROOT_FILES:
                findings.append(
                    (
                        "PLATFORM_PACKAGE_ROOT",
                        1,
                        f"{relpath(entry, root)} 违反 PLATFORM_PACKAGE_LAYOUT.md：禁止在 platform/ 根目录平铺新业务模块",
                    )
                )
            elif entry.is_dir() and entry.name not in ALLOWED_PLATFORM_SUBPACKAGES:
                findings.append(
                    (
                        "PLATFORM_PACKAGE_ROOT",
                        1,
                        f"{relpath(entry, root)} 未登记在 PLATFORM_PACKAGE_LAYOUT.md 领域包清单中",
                    )
                )

    svc_init = plat_dir / "services" / "__init__.py"
    if svc_init.is_file():
        try:
            svc_tree = ast.parse(read_text(svc_init), filename=relpath(svc_init, root))
            for node in svc_tree.body:
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                    findings.append(
                        (
                            "PLATFORM_PACKAGE_ROOT",
                            node.lineno,
                            f"{relpath(svc_init, root)}:{node.lineno} services/__init__.py 禁止承载业务实现或聚合 facade",
                        )
                    )
        except SyntaxError:
            pass

    # DUAL_REPO_CONTRACT.md §3.1 & §2.3.3：ap/ 特殊切片边界
    ap_driver = root / "autopilot_platform" / "ap" / "keywords" / "mobile" / "driver.py"
    if ap_driver.is_file():
        drv_src = read_text(ap_driver)
        for forbidden_sink in ("WdaControlSink", "AppiumControlSink"):
            if forbidden_sink in drv_src:
                findings.append(
                    (
                        "LAYER_BOUNDARY",
                        1,
                        f"{relpath(ap_driver, root)} 禁止引入 IDE 专属 {forbidden_sink}（须保持 mirror_control_sink stub）",
                    )
                )

    ap_safe_zip = root / "autopilot_platform" / "ap" / "runtime" / "safe_zip.py"
    if ap_safe_zip.is_file():
        sz_src = read_text(ap_safe_zip)
        if "autopilot_platform.core.safe_zip" not in sz_src:
            findings.append(
                (
                    "LAYER_BOUNDARY",
                    1,
                    f"{relpath(ap_safe_zip, root)} 必须仅从 autopilot_platform.core.safe_zip 再导出（AUD-2026-19）",
                )
            )
        try:
            sz_tree = ast.parse(sz_src, filename=relpath(ap_safe_zip, root))
            for node in sz_tree.body:
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                    findings.append(
                        (
                            "LAYER_BOUNDARY",
                            node.lineno,
                            f"{relpath(ap_safe_zip, root)}:{node.lineno} 禁止复制实现，须仅再导出 core.safe_zip",
                        )
                    )
        except SyntaxError:
            pass

    return findings


def scan_fastapi_routes(root: Path) -> list[tuple[str, int, str]]:
    """检查 FastAPI WebSocket 连接池占死风险与未登记公开 HTTP 接口。"""
    findings: list[tuple[str, int, str]] = []
    api_dir = root / "autopilot_platform" / "platform" / "api"
    app_py = root / "autopilot_platform" / "platform" / "app.py"
    targets = iter_files(root, [api_dir], {".py"})
    if app_py.is_file():
        targets.append(app_py)

    # 检查 api/__init__.py 是否被误挂未鉴权子路由到 auth_router
    api_init = api_dir / "__init__.py"
    if api_init.is_file():
        init_src = read_text(api_init)
        allowed_unauth_mounts = {
            "auth.public_router",
            "public.public_router",
            "invites.public_router",
            "device_remote_ws.router",
        }
        for m in re.finditer(r"auth_router\.include_router\(\s*([A-Za-z0-9_.]+)", init_src):
            mounted = m.group(1)
            if mounted not in allowed_unauth_mounts:
                findings.append(
                    (
                        "FASTAPI_PUBLIC_ROUTE",
                        1,
                        f"autopilot_platform/platform/api/__init__.py 将 '{mounted}' 挂载到了无统一鉴权的 auth_router",
                    )
                )

    for path in targets:
        rel = relpath(path, root)
        try:
            tree = ast.parse(read_text(path), filename=rel)
        except SyntaxError:
            continue

        for node in ast.walk(tree):
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            args_unparsed = ast.unparse(node.args)
            for dec in node.decorator_list:
                if not isinstance(dec, ast.Call) or not isinstance(dec.func, ast.Attribute):
                    continue
                owner = ast.unparse(dec.func.value)
                method = dec.func.attr.lower()
                if method == "websocket":
                    if "get_session" in args_unparsed:
                        findings.append(
                            (
                                "FASTAPI_WS_DB_HOLD",
                                node.lineno,
                                f"{rel}:{node.lineno} WebSocket '{node.name}' 禁止声明 Depends(get_session) 长持数据库连接",
                            )
                        )
                elif owner in {"public_router", "app"} and method in {"get", "post", "put", "patch", "delete"}:
                    route_path = ""
                    if dec.args and isinstance(dec.args[0], ast.Constant) and isinstance(dec.args[0].value, str):
                        route_path = dec.args[0].value
                    has_auth_dep = any(
                        tok in args_unparsed
                        for tok in ("require_auth", "require_admin", "require_user_manager")
                    )
                    if not has_auth_dep and (method.upper(), route_path) not in ALLOWED_PUBLIC_HTTP_ROUTES:
                        findings.append(
                            (
                                "FASTAPI_PUBLIC_ROUTE",
                                node.lineno,
                                f"{rel}:{node.lineno} 未鉴权公开接口 {method.upper()} {route_path!r} 未在安全白名单登记",
                            )
                        )
    return findings


def scan_alembic_migrations(root: Path) -> list[tuple[str, int, str]]:
    findings: list[tuple[str, int, str]] = []
    files = alembic_version_files(root)
    if not files:
        return findings

    revisions: dict[str, str] = {}
    down_refs: set[str] = set()

    for path in files:
        rel = relpath(path, root)
        src = read_text(path)
        for lineno, line in enumerate(src.splitlines(), 1):
            if _PG_BAD_BOOL_DEFAULT_RE.search(line):
                findings.append(
                    (
                        "ALEMBIC_MIGRATION",
                        lineno,
                        f"{rel}:{lineno} 检测到 PostgreSQL 不兼容的 BOOLEAN DEFAULT 0/1（请使用 sa.false()/sa.true() 或 FALSE/TRUE）",
                    )
                )
        try:
            tree = ast.parse(src, filename=rel)
        except SyntaxError:
            continue
        rev_val: str | None = None
        down_val: object = None
        for node in tree.body:
            if isinstance(node, ast.Assign):
                for tgt in node.targets:
                    if isinstance(tgt, ast.Name) and tgt.id == "revision":
                        try:
                            rev_val = ast.literal_eval(node.value)
                        except Exception:  # noqa: BLE001
                            pass
                    elif isinstance(tgt, ast.Name) and tgt.id == "down_revision":
                        try:
                            down_val = ast.literal_eval(node.value)
                        except Exception:  # noqa: BLE001
                            pass
            elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name) and node.value is not None:
                if node.target.id == "revision":
                    try:
                        rev_val = ast.literal_eval(node.value)
                    except Exception:  # noqa: BLE001
                        pass
                elif node.target.id == "down_revision":
                    try:
                        down_val = ast.literal_eval(node.value)
                    except Exception:  # noqa: BLE001
                        pass

        if not rev_val or not isinstance(rev_val, str):
            findings.append(("ALEMBIC_MIGRATION", 1, f"{rel} 缺少有效的 revision 字符串声明"))
            continue
        if rev_val in revisions:
            findings.append(("ALEMBIC_MIGRATION", 1, f"{rel} revision '{rev_val}' 与 {revisions[rev_val]} 重复"))
        else:
            revisions[rev_val] = rel

        if isinstance(down_val, str) and down_val:
            down_refs.add(down_val)
        elif isinstance(down_val, (tuple, list)):
            for item in down_val:
                if isinstance(item, str) and item:
                    down_refs.add(item)

    for down in sorted(down_refs):
        if down not in revisions:
            findings.append(("ALEMBIC_MIGRATION", 1, f"Alembic down_revision '{down}' 指向不存在的迁移版本"))

    heads = sorted(set(revisions.keys()) - down_refs)
    if len(heads) != 1:
        findings.append(
            ("ALEMBIC_MIGRATION", 1, f"Alembic 迁移头数量异常（期望单 head=1，当前 {len(heads)}: {heads}）")
        )
    return findings


def scan_host_unix(root: Path) -> list[tuple[str, int, str]]:
    findings: list[tuple[str, int, str]] = []
    for path in repo_python_files(root, include_tests=False):
        rel = relpath(path, root)
        if rel == "tools/static_audit.py":
            continue
        lines = read_text(path).splitlines()
        for index, line in enumerate(lines):
            stripped = line.strip()
            if stripped.startswith("#"):
                continue
            if "os.killpg(" not in line and "os.getpgid(" not in line:
                continue
            start = max(0, index - 20)
            end = min(len(lines), index + 8)
            window = "\n".join(lines[start:end])
            if any(marker in window for marker in HOST_UNIX_MARKERS):
                continue
            findings.append(("HOST_UNIX", index + 1, f"{rel}:{index + 1} Unix 进程组调用附近没有 Windows 分支"))
    return findings


def scan_frontend_security(root: Path) -> list[tuple[str, int, str]]:
    findings: list[tuple[str, int, str]] = []
    for path in frontend_source_files(root):
        rel = relpath(path, root)
        if "/__tests__/" in rel or rel.endswith((".spec.ts", ".test.ts")):
            continue
        src = read_text(path)
        lines = src.splitlines()

        for lineno, line in enumerate(lines, 1):
            stripped = line.strip()
            if stripped.startswith("//") or stripped.startswith("*"):
                continue
            if _RAW_BROWSER_DIALOG_RE.search(line):
                findings.append(
                    ("FRONTEND_SECURITY", lineno, f"{rel}:{lineno} 禁止调用原生 window.alert/confirm/prompt，请使用统一通知/确认组件")
                )
            if path.suffix == ".vue" and "v-html" in line and rel not in ALLOWED_V_HTML_FILES:
                findings.append(
                    ("FRONTEND_SECURITY", lineno, f"{rel}:{lineno} 未经登记的 v-html 使用（须接入白名单清洗器并登记审计）")
                )

        if path.suffix == ".vue":
            for match in _IFRAME_TAG_RE.finditer(src):
                tag = match.group(0)
                lineno = src.count("\n", 0, match.start()) + 1
                if not re.search(r"\bsandbox\s*=", tag, re.IGNORECASE):
                    findings.append(
                        ("FRONTEND_SECURITY", lineno, f"{rel}:{lineno} <iframe> 缺少 sandbox 属性隔离")
                    )
    return findings


def _load_tool_module(name: str, script_path: Path):
    spec = importlib.util.spec_from_file_location(name, script_path)
    if spec is None or spec.loader is None:
        return None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


def scan_contracts_and_pin(root: Path) -> list[tuple[str, int, str]]:
    findings: list[tuple[str, int, str]] = []
    pin_path = root / "contracts" / "RUNTIME_PIN"
    ver_path = root / "contracts" / "VERSION"
    rc_path = root / "contracts" / "runtime_contract.json"
    ap_init = root / "autopilot_platform" / "ap" / "__init__.py"

    pin = read_text(pin_path).strip().splitlines()[0].strip() if pin_path.is_file() else ""
    if not pin:
        findings.append(("CONTRACT_AND_PIN", 1, "缺少 contracts/RUNTIME_PIN"))

    if not ver_path.is_file():
        findings.append(("CONTRACT_AND_PIN", 1, "缺少 contracts/VERSION"))
    else:
        ver_str = read_text(ver_path).strip()
        if not _CANONICAL_SEMVER_RE.fullmatch(ver_str):
            findings.append(("CONTRACT_AND_PIN", 1, f"contracts/VERSION 须为 canonical semver（当前: {ver_str!r}）"))

    if ap_init.is_file() and pin:
        m = re.search(r"""__version__\s*=\s*['"]([^'"]+)['"]""", read_text(ap_init))
        ap_ver = m.group(1).strip() if m else ""
        if ap_ver != pin:
            findings.append(
                ("CONTRACT_AND_PIN", 1, f"contracts/RUNTIME_PIN ({pin!r}) 与 ap.__version__ ({ap_ver!r}) 不一致")
            )

    if not rc_path.is_file():
        findings.append(("CONTRACT_AND_PIN", 1, "缺少 contracts/runtime_contract.json"))
    else:
        try:
            rc = json.loads(read_text(rc_path))
            rv = str(rc.get("runtime_version") or "").strip()
            if not _CANONICAL_SEMVER_RE.fullmatch(rv):
                findings.append(
                    ("CONTRACT_AND_PIN", 1, f"contracts/runtime_contract.json runtime_version 须为不带 -vendored 的 semver（当前: {rv!r}）")
                )
        except json.JSONDecodeError as exc:
            findings.append(("CONTRACT_AND_PIN", 1, f"contracts/runtime_contract.json JSON 非法: {exc}"))

    for sp in iter_files(root, [root / "contracts" / "jsonschema"], {".json"}):
        try:
            json.loads(read_text(sp))
        except json.JSONDecodeError as exc:
            findings.append(("CONTRACT_AND_PIN", 1, f"{relpath(sp, root)} JSON Schema 非法: {exc}"))

    # 联动前后端 /api/v1 路由契约检查（当运行在主仓或完整镜像目录时）
    api_contract_script = root / "tools" / "check_api_contract.py"
    if api_contract_script.is_file() and root.resolve() == DEFAULT_ROOT.resolve():
        mod = _load_tool_module("_ap_plat_api_contract", api_contract_script)
        if mod is not None and hasattr(mod, "run_audit"):
            try:
                report = mod.run_audit()
                for item in report.get("missing_in_backend", []):
                    findings.append(
                        (
                            "CONTRACT_AND_PIN",
                            1,
                            f"前端调用后端不存在的路由: {item['method']} {item['frontend_path']} ({item['file']})",
                        )
                    )
                for item in report.get("method_mismatch", []):
                    findings.append(
                        (
                            "CONTRACT_AND_PIN",
                            1,
                            f"前后端 HTTP 方法不匹配: {item['method']} {item['path']} 后端仅支持 {item['backend_methods']} ({item['file']})",
                        )
                    )
            except Exception as exc:  # noqa: BLE001
                findings.append(("CONTRACT_AND_PIN", 1, f"check_api_contract 执行异常: {exc}"))

    # 联动 RBAC capability_registry ↔ OpenAPI JSON 对账
    cap_audit_script = root / "tools" / "audit_capability_routes.py"
    if cap_audit_script.is_file() and root.resolve() == DEFAULT_ROOT.resolve():
        mod = _load_tool_module("_ap_plat_cap_audit", cap_audit_script)
        if mod is not None and hasattr(mod, "audit"):
            for openapi_rel in ("docs/openapi.v1.json", "contracts/openapi/openapi.v1.json"):
                oa_path = root / openapi_rel
                if oa_path.is_file():
                    for err in mod.audit(oa_path):
                        findings.append(("CONTRACT_AND_PIN", 1, f"{openapi_rel}: {err}"))

    return findings


def scan_secrets(root: Path) -> list[tuple[str, int, str]]:
    findings: list[tuple[str, int, str]] = []
    bases = [
        root / "autopilot_platform",
        root / "tools",
        root / "alembic",
        root / "contracts",
        root / "docs",
        root / "README.md",
    ]
    files = iter_files(root, bases, {".py", ".ts", ".vue", ".js", ".xml", ".json", ".yml", ".yaml", ".md", ".toml"})
    for path in files:
        rel = relpath(path, root)
        if "/tests/" in rel or "/__tests__/" in rel or "/fixtures/" in rel or rel == "tools/static_audit.py":
            continue
        for lineno, line in enumerate(read_text(path).splitlines(), 1):
            for pattern in _SECRET_RES:
                if pattern.search(line):
                    findings.append(("SECRET", lineno, f"{rel}:{lineno} 疑似写入了密钥或令牌"))
                    break
    return findings


def scan_js(root: Path) -> list[tuple[str, int, str]]:
    findings: list[tuple[str, int, str]] = []
    node = shutil.which("node")
    files = iter_files(root, [root / "autopilot_platform" / "frontend", root / "scripts"], {".js", ".mjs"})
    if not files:
        return findings
    if not node:
        findings.append(("JS_SKIPPED", 1, "本机没有 node，跳过 JS 脚本语法检查"))
        return findings
    for path in files:
        completed = subprocess.run(
            [node, "--check", str(path)],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )
        if completed.returncode != 0:
            detail = (completed.stdout or "syntax error").strip().splitlines()[-1]
            findings.append(("JS_SYNTAX", 1, f"{relpath(path, root)} {detail}"))
    return findings


def collect_findings(root: Path, *, include_tests: bool = False) -> tuple[dict[str, list[str]], dict[str, int]]:
    by_cat: dict[str, list[str]] = defaultdict(list)

    def add(items: list[tuple[str, int, str]]) -> None:
        for cat, _line, msg in items:
            by_cat[cat].append(msg)

    add(scan_line_limits(root))
    py_files = repo_python_files(root, include_tests=include_tests)
    for py_file in py_files:
        add(scan_py_file(py_file, root))
    add(scan_platform_package_layout(root))
    add(scan_fastapi_routes(root))
    add(scan_alembic_migrations(root))
    add(scan_host_unix(root))
    add(scan_frontend_security(root))
    add(scan_contracts_and_pin(root))
    add(scan_secrets(root))
    add(scan_js(root))

    counts = {
        "python": len(py_files),
        "alembic": len(alembic_version_files(root)),
        "frontend": len(frontend_source_files(root)),
    }
    return by_cat, counts


def main(argv: list[str] | None = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")

    parser = argparse.ArgumentParser(description="Autopilot-Platform 静态代码检查与架构走查")
    parser.add_argument("--root", type=Path, default=DEFAULT_ROOT, help="仓库根目录")
    parser.add_argument("--include-tests", action="store_true", help="同时扫描 tests/ 下的 Python 文件")
    parser.add_argument("--show-broad-except", action="store_true", help="列出宽泛 except 的具体位置")
    parser.add_argument("--strict", action="store_true", help="出现高严重度（STRICT）问题时以退出码 1 失败")
    parser.add_argument("--json", action="store_true", help="以 JSON 格式输出审计报告")
    args = parser.parse_args(argv)

    root = args.root.resolve()
    by_cat, counts = collect_findings(root, include_tests=args.include_tests)

    strict_hits = sum(len(by_cat.get(cat, [])) for cat in _STRICT_FAIL_CATEGORIES)
    total = sum(len(items) for items in by_cat.values())

    if args.json:
        payload = {
            "repo": "Autopilot-Platform",
            "root": str(root),
            "counts": counts,
            "strict_hits": strict_hits,
            "total_hits": total,
            "strict_categories": sorted(_STRICT_FAIL_CATEGORIES),
            "findings": {k: by_cat[k] for k in sorted(by_cat.keys())},
        }
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return 1 if (args.strict and strict_hits > 0) else 0

    if not by_cat:
        print("未发现问题。")
    for cat in sorted(by_cat.keys()):
        items = by_cat[cat]
        if cat in _INFO_SUMMARY_CATEGORIES and not args.show_broad_except:
            print(f"\n=== {cat} ({len(items)}，加 --show-broad-except 列出) ===")
            continue
        tag = " [STRICT]" if cat in _STRICT_FAIL_CATEGORIES else ""
        print(f"\n=== {cat}{tag} ({len(items)}) ===")
        for item in items[:50]:
            print(" ", item)
        if len(items) > 50:
            print(f"  ... 另有 {len(items) - 50} 条")

    print(
        "\n扫描 Python {python} 个、Alembic {alembic} 个、前端 Vue/TS {frontend} 个 | STRICT {strict} | 合计 {total}".format(
            python=counts["python"],
            alembic=counts["alembic"],
            frontend=counts["frontend"],
            strict=strict_hits,
            total=total,
        )
    )
    return 1 if (args.strict and strict_hits > 0) else 0


if __name__ == "__main__":
    sys.exit(main())
