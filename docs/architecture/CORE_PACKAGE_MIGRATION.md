# `autopilot-core` 共享执行核切包迁移指南

> **目标**：将 `Autopilot-Platform/autopilot_platform/ap/` 中 183 个手工复制维护的执行核文件，收敛为单一版本化无 GUI 轮子包 `autopilot-core`（由 `AutoPilot` 仓通过 `pyproject.core.toml` 构建发布），消除双仓字节同步负担，同时严格排除 PyQt6 / Inspector UI 依赖。
>
> **前置背景**：见 [DUAL_REPO_CONTRACT.md](./DUAL_REPO_CONTRACT.md) §1.4（AUD-P1-005 路线图）。

---

## 一、包含与排除边界

| 类别 | 模块 / 资源 | 说明 |
|------|-------------|------|
| **包含（Core）** | `autopilot.engine`、`autopilot.keywords`、`autopilot.intent`、`autopilot.model`、`autopilot.report`、`autopilot.runtime`、`autopilot.metadata`（含 `keyword_defs/*.xml`）、`autopilot.mobile`、`autopilot.mgmt` | 无 GUI 执行核与关键字元数据；`driver.py` 与 `settings.py` 已做 `ImportError` 无头优雅降级 |
| **包含（Contracts）** | `contracts/jsonschema/*.json`、`contracts/VERSION`、`contracts/runtime_contract.json` | 随 wheel 打包至 `autopilot/contracts/`，供 Runner/Platform 校验契约 |
| **排除（IDE-only）** | `autopilot.ui*`、`autopilot.inspector*`、`autopilot.app*`、`autopilot.authoring*`、`autopilot.diagnostics*`、`autopilot.runner*` | PyQt6 / 桌面 UI / Inspector，严禁进入 headless wheel |

> **同环境命名空间隔离约定（重要）**：`autopilot-core` 与 `AutoPilot` IDE 均提供顶层包 `autopilot/`。生产环境二者天然部署在各自独立 venv/容器中；本地联合开发时，**切勿在同一 venv 同时安装 `autopilot-core` wheel 与 `AutoPilot` editable**——联调环境应仅使用 `pip install -e D:\projectx\AutoPilot`，而 Platform/Runner 独立 venv 仅安装 `autopilot-core` wheel。

---

## 二、剩余 14 个刻意边界分叉文件清单（169/183 已字节一致）

截至当前基线，`autopilot_platform/ap/` 共 183 个 `.py` 文件，其中 **169 个（92.3%）已与 `AutoPilot/autopilot/` 字节完全一致**（已完成 `engine/interrupt.py`、`keywords/data/ftp.py`、`keywords/mobile/wda_client.py`、`metadata/keyword_meta.py`、`mobile/adb.py`、`mobile/ios/monkey/device_logs/{goios,pmd3}_backend.py`、`report/__init__.py`、`runtime/log.py` 9 个文件的完全收敛对齐，并将 `keywords/mobile/driver.py` 的 `_KEEP_WDA_LOCK` 并发修复同步至 Platform 侧），仅剩以下 **14 个**刻意边界分叉文件：

| 分类 | 文件列表 | 切包时处理策略 |
|------|---------|----------------|
| **1. 包根与路径定位（2 个）** | `__init__.py`、`mobile/_paths.py` | 切包后由 `autopilot-core` 统一提供版本号与路径，不再保留 `-vendored` 副本 |
| **2. 无头/UI 边界 stub（3 个）** | `inspector/__init__.py`、`mobile/ios_mirror.py`、`keywords/mobile/driver.py` | IDE 侧 `driver.py` 已做 `ImportError` 无头降级，切包后 `ap/inspector/__init__.py` 与 Platform 侧 stub 可直接退役 |
| **3. Platform `appparse`/`safe_zip` 桥接（4 个）** | `keywords/mobile/session.py`、`mobile/xapk.py`、`mobile/__init__.py`、`runtime/safe_zip.py` | 统一使用 `autopilot-core` 实现，Platform `core/safe_zip.py` 与 `appparse` 反向薄再导出或钩子注入 |
| **4. Platform 专属配置与预设（5 个）** | `runtime/settings.py`、`mgmt/__init__.py`、`mgmt/__main__.py`、`mgmt/target_app.py`、`mobile/ios_bootstrap.py` | 切包分支中将 `target_app.py` 场景预设与 `ios_bootstrap.py` 增量增强按需合回主干后再打正式 wheel |

---

## 三、四步迁移路线

### Step 1：一键构建并冒烟验证 `autopilot-core` Wheel

直接使用仓库内置脚本 [build_core_wheel.py](../../tools/build_core_wheel.py) 完成隔离暂存、wheel 构建、禁止模块审计（严禁含 `autopilot/ui*`、`autopilot/inspector*`、`PyQt6`）及无 Qt 洁净环境导入冒烟：

```powershell
# 构建 wheel 并运行无头冒烟校验（输出至 dist-core/）
python tools/build_core_wheel.py --offline --smoke --outdir dist-core

# 推荐发布方式：推送 core-v* Tag 自动触发 GitHub Actions 发布 GitHub Release（免 PyPI 账号）
git tag core-v0.1.1
git push origin core-v0.1.1

# 发布后在独立 Runner / Platform / CI 虚拟环境直接通过 pip 安装：
pip install https://github.com/zhoujun94511/AutoPilot/releases/download/core-v0.1.1/autopilot_core-0.1.1-py3-none-any.whl
# 或叠加移动端 / 数据 / Playwright 扩展：
pip install "autopilot-core[mobile,data,web_playwright] @ https://github.com/zhoujun94511/AutoPilot/releases/download/core-v0.1.1/autopilot_core-0.1.1-py3-none-any.whl"
```

> **版本约定**：`autopilot-core` 采用语义化版本（如 `0.1.0`），与 `contracts/VERSION` 主次版本联动；Platform Runner 通过显式版本范围钉住兼容窗口（例如 `autopilot-core>=0.1.0,<0.2.0`）。
>
> **按需分层安装与部署注意**：
> - 纯 HTTP/Web 环境仅需 `pip install autopilot-core`（已剥离重量级移动端依赖）；
> - Android/iOS 真机 Runner 需安装 `pip install "autopilot-core[mobile]"`，并在宿主机 `PATH` 安装 `adb`/`go-ios` 或通过 `AUTOPILOT_RESOURCES_DIR` 指向内置资源目录；
> - Playwright Web 引擎安装 `pip install "autopilot-core[web_playwright]"` 后，需额外执行一次 `python -m playwright install chromium`；
> - 运行期读取契约请统一调用 `autopilot.runtime.paths.contracts_dir()`（wheel 态自动定位 `autopilot/contracts/`，源码态回退仓库根 `contracts/`）；
> - 第三方关键字插件务必通过 `register(registry)` 入参注册，避免切包过渡期双 `REGISTRY` 漂移。

---

### Step 2：切换 `Autopilot-Platform` 依赖并落地 `sys.meta_path` 兼容垫片

1. **更新 `Autopilot-Platform/pyproject.toml`**：
   - 在 `[project.optional-dependencies].runner` 中加入 `autopilot-core>=0.1.0,<0.2.0`。
2. **使用 `sys.meta_path` Finder 作为 `autopilot_platform/ap` 兼容垫片**：
   - **切勿使用 PEP 562 `__getattr__`**：Python `importlib` 解析深层导入（如 `from autopilot_platform.ap.engine.executor import Executor`）时**不会**触发模块 `__getattr__`。
   - 正确实现如下，可 100% 透明兼容所有深层 `autopilot_platform.ap.*` 导入且保持 `sys.modules` 单例同一性：
     ```python
     # autopilot_platform/ap/__init__.py
     """Compatibility shim redirecting autopilot_platform.ap.* to installed autopilot-core."""
     from __future__ import annotations

     import importlib
     import importlib.abc
     import importlib.machinery
     import sys

     _PREFIX = f"{__name__}."
     _TARGET_PREFIX = "autopilot."


     class _ApAliasLoader(importlib.abc.Loader):
         def __init__(self, target_name: str) -> None:
             self._target_name = target_name

         def create_module(self, spec):
             mod = importlib.import_module(self._target_name)
             sys.modules[spec.name] = mod
             return mod

         def exec_module(self, module) -> None:
             return None


     class _ApAliasFinder(importlib.abc.MetaPathFinder):
         def find_spec(self, fullname: str, path=None, target=None):
             if not fullname.startswith(_PREFIX):
                 return None
             target_name = _TARGET_PREFIX + fullname[len(_PREFIX):]
             real_spec = importlib.util.find_spec(target_name)
             if real_spec is None:
                 return None
             is_pkg = real_spec.submodule_search_locations is not None
             spec = importlib.machinery.ModuleSpec(
                 fullname,
                 _ApAliasLoader(target_name),
                 is_package=is_pkg,
             )
             if is_pkg:
                 spec.submodule_search_locations = list(
                     real_spec.submodule_search_locations or ()
                 )
             return spec


     if not any(isinstance(f, _ApAliasFinder) for f in sys.meta_path):
         sys.meta_path.insert(0, _ApAliasFinder())
     ```
3. **验证 Platform 测试套件**：
   - 在 `Autopilot-Platform` 仓执行全量 `pytest`，确认 Runner、Intent CLI、HTTP/Web/Mobile 关键字与 Schema 校验全部通过。

---

### Step 3：退役 `tools/check_dual_repo_contract.py` 中的字节同步检查

切包完成并稳定运行 1 个发布周期后，精简双仓门禁 `AutoPilot/tools/check_dual_repo_contract.py`：

1. **移除逐文件字节比对函数**：
   - 退役 `check_http_keyword_sync`、`check_web_keyword_sync`、`check_intent_stack_sync`、`check_keywords_registry_sync`、`check_data_ssh_keyword_sync` 及其他针对 `autopilot_platform/ap/` 拷贝文件的 `_check_pkg_file_sync` 检查。
2. **保留并升级为「版本钉 + ABI / Schema 契约门禁」**：
   - 校验 `Autopilot-Platform/pyproject.toml` 中 `autopilot-core` 依赖声明与 `AutoPilot/pyproject.core.toml` 主次版本兼容。
   - 校验 `contracts/VERSION` 与 `contracts/jsonschema/*.json` 契约加载与必填字段兼容。
   - 在 CI 中运行 `python tools/build_core_wheel.py --smoke`，验证产物不含 `autopilot.ui*` / `autopilot.inspector*` 且无 `PyQt6` 依赖。
   - 保留语义安全探针（`safe_zip` 安全边界、高危关键字 `risk_level=irreversible` 校验）。

---

### Step 4：回滚策略（Rollback Strategy）

1. **发布前冻结基线 Tag**：
   - 切包合并前，在两仓分别打基线标签（如 `pre-core-wheel-ide`、`pre-core-wheel-platform`），保留完整 `autopilot_platform/ap/` 快照及原 `check_dual_repo_contract.py`。
2. **依赖层快速回退（首选）**：
   - 若仅新版本 `autopilot-core` 引入回归，直接在 `Autopilot-Platform` 钉回上一个已验证版本（如 `autopilot-core==0.1.0`）并重新部署 Runner。
3. **架构层彻底回退**：
   - 在 `Autopilot-Platform` revert Step 2 PR（恢复 `autopilot_platform/ap/` 目录并移除 `autopilot-core` 依赖），在 `AutoPilot` revert Step 3 PR，立即恢复双仓字节同构保护。
