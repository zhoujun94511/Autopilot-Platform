"""执行上下文：变量池 + 参数值解析 + 运行期资源（对象库、driver 等）。

负责把 step 里的原始参数文本解析成实际值：
  - 变量引用      ${var} 或 $var$
  - 数据池列绑定  COLUMN(列名,默认值)   —— MVP 暂取默认值
  - 对象库引用    map::文件::元素        —— 解析为 Locator
  - 直接定位      xpath::.. / id::.. ..  —— 解析为 Locator
  - 字面量        原样返回
"""

from __future__ import annotations

import re
from typing import Any, Optional

from ..model.mapfile import Locator, MapFile, map_file_stem


_VAR_BRACE = re.compile(r"\$\{([^}]+)}")
_VAR_DOLLAR = re.compile(r"\$([A-Za-z_][A-Za-z0-9_]*)\$")
# 整串恰为单个变量引用（用于保留对象类型，如 header/cookie 对象、列表）
_WHOLE_BRACE = re.compile(r"^\$\{([^}]+)}$")
_WHOLE_DOLLAR = re.compile(r"^\$([A-Za-z_][A-Za-z0-9_]*)\$$")
_COLUMN = re.compile(r"^COLUMN\(([^,]*),?(.*)\)$", re.IGNORECASE)

# 直接定位前缀（不走对象库），见 file-format-spec §5
_DIRECT_LOCATOR_PREFIXES = {
    "id": "ID",
    "name": "NAME",
    "xpath": "XPATH",
    "css": "CSS",
    "predicate": "PREDICATE",
    "classname": "CLASS",
    "class-chain": "CLASS_CHAIN",
    "linktext": "TEXT",
    "commonid": "ID",
}


def _looks_like_fallback_segment(seg: str) -> bool:
    s = seg.strip()
    if not s:
        return False
    if "${" in s or _VAR_DOLLAR.search(s) or _COLUMN.match(s):
        return True
    if s.startswith("map::"):
        return True
    head, sep, _ = s.partition("::")
    return bool(sep and head in _DIRECT_LOCATOR_PREFIXES)


class ExecutionContext:
    def __init__(self) -> None:
        self.variables: dict[str, Any] = {}
        self.maps: dict[str, MapFile] = {}   # 文件名(去后缀) -> MapFile
        self.driver: Any = None              # 运行期注入（selenium/appium）
        self.data_row: dict[str, Any] = {}   # 数据驱动当前行（COLUMN 解析来源）
        self.logs: list[str] = []
        # HTTP 会话（keywords.http.session.HttpSessionState | None）
        self.http_session: Any = None
        # 最近一次 HTTP 响应摘要（供 assert 关键字）
        self.last_http: dict[str, Any] = {}
        # 运行期注入（web/ssh 等子系统管理器）
        self.web: Any = None
        self.ssh: Any = None
        self.ssh_factory: Any = None

    def load_dataconfig(self, cfg: Any) -> None:
        """把 DataConfig（或 dict）的键值载入变量池作为基线变量。"""
        items = cfg.as_dict().items() if hasattr(cfg, "as_dict") else dict(cfg).items()
        for k, v in items:
            self.variables.setdefault(k, v)

    # ---- 变量 ----
    def set_var(self, name: str, value: Any) -> None:
        self.variables[name] = value

    def get_var(self, name: str, default: Any = "") -> Any:
        return self.variables.get(name, default)

    def expand_vars(self, text: str) -> str:
        """把字符串里的 ${x} / $x$ 替换为变量值。"""

        def brace(m: re.Match) -> str:
            return str(self.variables.get(m.group(1), m.group(0)))

        def dollar(m: re.Match) -> str:
            return str(self.variables.get(m.group(1), m.group(0)))

        text = _VAR_BRACE.sub(brace, text)
        text = _VAR_DOLLAR.sub(dollar, text)
        return text

    # ---- 对象库 ----
    def register_map(self, mapfile: MapFile) -> None:
        # 工程树和旧用例可按文件名引用，显式声明的对象库名称优先。
        file_name = map_file_stem(mapfile.source_path)
        if file_name:
            self.maps.setdefault(file_name, mapfile)
        self.maps[mapfile.name] = mapfile

    def resolve_locator(self, ref: str) -> Optional[Locator]:
        """把 map::文件::元素 或 xpath::.. 解析为 Locator。非定位串返回 None。"""
        parts = ref.split("::")
        if len(parts) >= 3 and parts[0] == "map":
            map_name = parts[1]
            if map_name.endswith(".map"):
                map_name = map_name[:-4]
            el_name = parts[2]
            mf = self.maps.get(map_name)
            if mf is None:
                raise KeyError(f"对象库未加载: {map_name}")
            el = mf.find(el_name)
            # 按当前设备平台选定位符(对标 Appium @AndroidFindBy/@iOSXCUITFindBy)：
            # 平台从移动会话管理器 duck-typed 读取(context 不依赖 mobile 模块)，无会话则用通用。
            mgr = getattr(self, "appium", None)
            plat = getattr(mgr, "platform", "")
            backend = getattr(mgr, "backend", "")
            loc = el.locator_for_target(plat, backend) if el is not None else None
            if el is None or loc is None:
                raise KeyError(f"对象库元素未找到: {map_name}::{el_name}")
            return loc
        direct = ref.split("::", 1)
        if len(direct) == 2 and direct[0] in _DIRECT_LOCATOR_PREFIXES:
            return Locator(type=_DIRECT_LOCATOR_PREFIXES[direct[0]], value=direct[1])
        return None

    # ---- 参数值解析 ----
    def resolve(self, raw: Optional[str]) -> Any:
        """解析一个参数原始文本为实际值（变量展开 + 列绑定 + 对象库）。"""
        if raw is None:
            return None
        stripped = raw.strip()
        # 容错值列表 a||b||c：仅当片段像变量/列绑定/定位符回退表达式时才按 || 拆分，
        # 避免误伤 SQL/JS/JSON/SSH 中的逻辑或/拼接运算符。
        if "||" in stripped:
            segs = stripped.split("||")
            if any(_looks_like_fallback_segment(seg) for seg in segs):
                last: Any = None
                for part in segs:
                    last = self.resolve(part.strip())
                    if last is not None and str(last).strip() != "":
                        return last
                return last
        # 整串恰为单个变量引用 → 保留对象类型（header/cookie 对象、dict、list 等）
        whole = _WHOLE_BRACE.match(stripped) or _WHOLE_DOLLAR.match(stripped)
        if whole and whole.group(1) in self.variables:
            return self.variables[whole.group(1)]
        # 数据池列绑定：优先取当前数据行的该列值，无则用默认值
        m = _COLUMN.match(stripped)
        if m:
            col = m.group(1).strip()
            default = m.group(2)
            if col in self.data_row:
                return self.data_row[col]
            return self.expand_vars(default)
        # 先展开变量再解析对象库 / 直接定位，使 xpath:://btn[@text='${name}'] 等生效
        expanded = self.expand_vars(raw)
        if "::" in expanded:
            loc = self.resolve_locator(expanded)
            if loc is not None:
                return loc
        return expanded

    def log(self, msg: str) -> None:
        self.logs.append(msg)
