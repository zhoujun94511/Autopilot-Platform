"""静态代码走查门禁 tools/static_audit.py 单元测试与全仓严格校验。"""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]


def _load_static_audit():
    script = REPO_ROOT / "tools" / "static_audit.py"
    spec = importlib.util.spec_from_file_location("_plat_static_audit_test", script)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _seed_minimal_valid_platform_repo(root: Path) -> None:
    (root / "autopilot_platform" / "platform" / "api").mkdir(parents=True)
    (root / "autopilot_platform" / "platform" / "services").mkdir(parents=True)
    (root / "autopilot_platform" / "ap" / "keywords" / "mobile").mkdir(parents=True)
    (root / "autopilot_platform" / "ap" / "runtime").mkdir(parents=True)
    (root / "autopilot_platform" / "runner").mkdir(parents=True)
    (root / "autopilot_platform" / "core").mkdir(parents=True)
    (root / "autopilot_platform" / "frontend" / "src" / "components").mkdir(parents=True)
    (root / "alembic" / "versions").mkdir(parents=True)
    (root / "contracts" / "jsonschema").mkdir(parents=True)

    (root / "autopilot_platform" / "__init__.py").write_text("", encoding="utf-8")
    (root / "autopilot_platform" / "platform" / "__init__.py").write_text("", encoding="utf-8")
    (root / "autopilot_platform" / "platform" / "services" / "__init__.py").write_text("", encoding="utf-8")
    (root / "autopilot_platform" / "ap" / "__init__.py").write_text('__version__ = "0.2.0-vendored"\n', encoding="utf-8")
    (root / "autopilot_platform" / "ap" / "keywords" / "mobile" / "driver.py").write_text(
        "def mirror_control_sink():\n    return None\n",
        encoding="utf-8",
    )
    (root / "autopilot_platform" / "ap" / "runtime" / "safe_zip.py").write_text(
        "from autopilot_platform.core.safe_zip import safe_extractall\n__all__ = ['safe_extractall']\n",
        encoding="utf-8",
    )
    (root / "alembic" / "versions" / "0001_init.py").write_text(
        'revision = "0001"\ndown_revision = None\n',
        encoding="utf-8",
    )
    (root / "contracts" / "RUNTIME_PIN").write_text("0.2.0-vendored\n", encoding="utf-8")
    (root / "contracts" / "VERSION").write_text("0.2.0\n", encoding="utf-8")
    (root / "contracts" / "runtime_contract.json").write_text(
        json.dumps({"runtime_version": "0.2.0", "capabilities": ["result_json_v1"]}),
        encoding="utf-8",
    )
    (root / "contracts" / "jsonschema" / "result.v1.json").write_text('{"type": "object"}\n', encoding="utf-8")


def test_live_platform_repo_passes_strict_static_audit() -> None:
    import os
    import subprocess
    import sys

    proc = subprocess.run(
        [
            sys.executable,
            str(REPO_ROOT / "tools" / "static_audit.py"),
            "--root",
            str(REPO_ROOT),
            "--strict",
            "--json",
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        env={**os.environ, "PYTHONUTF8": "1"},
        check=False,
    )
    report = json.loads(proc.stdout)
    assert proc.returncode == 0, f"STRICT hits found: {report['findings']}"
    assert report["strict_hits"] == 0
    assert report["counts"]["python"] > 450
    assert report["counts"]["alembic"] >= 13
    assert report["counts"]["frontend"] > 200


def test_platform_static_audit_catches_architecture_security_db_and_frontend_violations(tmp_path: Path) -> None:
    mod = _load_static_audit()
    _seed_minimal_valid_platform_repo(tmp_path)

    # 1. 基线干净工程 0 STRICT
    by_cat, _ = mod.collect_findings(tmp_path)
    strict_hits = sum(len(by_cat.get(c, [])) for c in mod._STRICT_FAIL_CATEGORIES)
    assert strict_hits == 0, f"Expected clean baseline, got: {dict(by_cat)}"

    # 2. platform/ 根目录违规新增业务文件
    (tmp_path / "autopilot_platform" / "platform" / "rogue_service.py").write_text("X = 1\n", encoding="utf-8")

    # 3. runner 反向导入 platform 服务端包 + 跨仓导入 autopilot + extractall + shell=True + kill-server + killpg + 不可达 + 密钥
    aws_key = "AKIA" + "ABCDEF1234567890"
    (tmp_path / "autopilot_platform" / "runner" / "bad_runner.py").write_text(
        "import os\n"
        "import subprocess\n"
        "import zipfile\n"
        "import autopilot\n"
        "from autopilot_platform.platform.core import db\n"
        "from ....outside import nope\n"
        f"TOKEN = '{aws_key}'\n"
        "def bad(zf: zipfile.ZipFile, pid: int) -> None:\n"
        "    zf.extractall('/tmp/x')\n"
        "    subprocess.Popen('id', shell=True)\n"
        "    subprocess.run(['adb', 'kill-server'])\n"
        "    os.killpg(pid, 15)\n"
        "    raise RuntimeError('stop')\n"
        "    after = 2\n",
        encoding="utf-8",
    )

    # 4. FastAPI WebSocket 持锁 Depends(get_session) + 未登记公开接口
    (tmp_path / "autopilot_platform" / "platform" / "api" / "bad_api.py").write_text(
        "from fastapi import APIRouter, Depends, WebSocket\n"
        "router = APIRouter()\n"
        "public_router = APIRouter()\n"
        "def get_session(): pass\n"
        "@router.websocket('/bad-ws')\n"
        "async def ws_ep(ws: WebSocket, db=Depends(get_session)):\n"
        "    pass\n"
        "@public_router.post('/public/unlisted-danger')\n"
        "def danger_ep():\n"
        "    return {}\n",
        encoding="utf-8",
    )

    # 5. Alembic 双 head 分叉 + PG 不兼容 BOOLEAN DEFAULT 0
    (tmp_path / "alembic" / "versions" / "0002a_branch.py").write_text(
        'revision = "0002a"\ndown_revision = "0001"\nSQL = "ALTER TABLE t ADD COLUMN flag BOOLEAN NOT NULL DEFAULT 0"\n',
        encoding="utf-8",
    )
    (tmp_path / "alembic" / "versions" / "0002b_branch.py").write_text(
        'revision = "0002b"\ndown_revision = "0001"\n',
        encoding="utf-8",
    )

    # 6. 前端无 sandbox iframe + v-html + window.alert
    (tmp_path / "autopilot_platform" / "frontend" / "src" / "components" / "BadView.vue").write_text(
        "<script setup lang='ts'>\nwindow.alert('hi');\n</script>\n"
        "<template>\n  <iframe :src='u' />\n  <div v-html='rawHtml'></div>\n</template>\n",
        encoding="utf-8",
    )

    # 7. RUNTIME_PIN 漂移
    (tmp_path / "contracts" / "RUNTIME_PIN").write_text("9.9.9-vendored\n", encoding="utf-8")

    by_cat, _ = mod.collect_findings(tmp_path)
    expected_cats = {
        "PLATFORM_PACKAGE_ROOT",
        "CROSS_REPO_IMPORT",
        "LAYER_BOUNDARY",
        "BAD_RELATIVE_IMPORT",
        "UNSAFE_ZIP_EXTRACT",
        "SUBPROCESS_SHELL",
        "ADB_KILL_SERVER",
        "HOST_UNIX",
        "UNREACHABLE",
        "SECRET",
        "FASTAPI_WS_DB_HOLD",
        "FASTAPI_PUBLIC_ROUTE",
        "ALEMBIC_MIGRATION",
        "FRONTEND_SECURITY",
        "CONTRACT_AND_PIN",
    }
    missing = expected_cats - set(by_cat.keys())
    assert not missing, f"Missed expected categories: {missing}; got {list(by_cat.keys())}"
    assert mod.main(["--root", str(tmp_path), "--strict"]) == 1
