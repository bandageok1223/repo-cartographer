"""测试用的临时项目生成器。

设计原则：
1. 不往仓库里提交任何真实 fixture 文件，全部现造现删（tempfile.TemporaryDirectory）。
2. 一切写入都走 `write_bytes`，显式 UTF-8，避免 Windows 默认编码把中文写坏。
3. 生成的项目覆盖契约里列出的主要语言，供 scan / store / cmd / cli 各层复用。
"""

from __future__ import annotations

import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

# ---- 让 `python -m unittest discover tests -v` 直接可用 ----
# 坑：unittest discover 用 top_level_dir 的 basename 前缀批量 import（"tests.test_cmd"），
# 但当用户显式写 `discover tests` 时，某些 Python 版本会先把这个包按顶层名导入，
# 导致测试模块变成 `test_tokens` 而不是 `tests.test_tokens` —— 此时相对导入会炸。
# 这里显式用文件路径把 tests/ 目录挂成 `tests` 包，保证 `from tests import fixtures` 恒成立。
_REPO_ROOT = Path(__file__).resolve().parent.parent
for _p in (str(_REPO_ROOT),):
    if _p not in sys.path:
        sys.path.insert(0, _p)

# 期望被索引的文件集合（相对路径，统一用 "/" 分隔）。
# 注意：这里必须与 build_sample_project 写出的文件保持同步，测试靠它算总数。
SAMPLE_FILES = (
    "app.py",
    "lib/util.py",
    "web/server.ts",
    "web/types.ts",
    "svc/main.go",
    "rs/core.rs",
    "java/App.java",
    "docs/readme.md",
)


class TempProject:
    """一个临时项目目录，可作为上下文管理器使用。

    用法::

        with TempProject() as proj:
            proj.store()                 # 首次建索引
            proj.write("app.py", "...")  # 改内容
            proj.store().build()         # 再建一次 -> 应该走增量
    """

    def __init__(self, files: dict[str, str] | None = None) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="rc-cartographer-")
        self.root = Path(self._tmp.name) / "sample_project"
        self.root.mkdir(parents=True, exist_ok=True)
        # 数据库放临时目录里，绝不落到仓库目录（那是 CLI 层的事）。
        self.db = Path(self._tmp.name) / "index.db"
        if files is None:
            files = default_files()
        for rel, text in files.items():
            self.write(rel, text)
        self._store = None

    # ---- 生命周期 ----

    def __enter__(self) -> "TempProject":
        return self

    def __exit__(self, *exc: object) -> None:
        self.cleanup()

    def cleanup(self) -> None:
        if self._store is not None:
            close = getattr(self._store, "close", None)
            if callable(close):
                try:
                    close()
                except Exception:  # noqa: BLE001 - 清理阶段不该掩盖真正的失败
                    pass
            self._store = None
        # Windows 上 sqlite 连接未释放时目录删不掉（WinError 32）。
        # 真删不掉就把临时目录留在 %TEMP% 里，让清理失败不影响测试结论。
        try:
            self._tmp.cleanup()
        except (PermissionError, OSError):
            pass

    def close_store(self) -> None:
        """显式释放 Store 持有的 sqlite 连接（Windows 上删库前必须调）。"""
        if self._store is not None:
            close = getattr(self._store, "close", None)
            if callable(close):
                try:
                    close()
                except Exception:  # noqa: BLE001
                    pass
            self._store = None

    # ---- 文件操作 ----

    def path(self, rel: str) -> Path:
        """相对路径 -> 绝对 Path（rel 允许用 "/" 分隔）。"""
        return self.root / rel.replace("/", "/")

    def write(self, rel: str, text: str, encoding: str = "utf-8") -> Path:
        """写一个文本文件，自动建父目录。"""
        p = self.path(rel)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(text.encode(encoding))
        return p

    def append(self, rel: str, text: str) -> Path:
        p = self.path(rel)
        p.parent.mkdir(parents=True, exist_ok=True)
        with p.open("a", encoding="utf-8", newline="\n") as fh:
            fh.write(text)
        return p

    def remove(self, rel: str) -> None:
        p = self.path(rel)
        if p.is_dir():
            shutil.rmtree(p)
        elif p.exists():
            p.unlink()

    # ---- Store ----

    def store(self, cls=None):
        """按契约 Store(root, db) 构造（每个 TempProject 复用一个实例）。"""
        if self._store is None:
            if cls is None:
                from repo_cartographer.store import Store as cls  # 延迟导入
            self._store = cls(self.root, self.db)
        return self._store

    def fresh_store(self):
        """丢掉缓存的实例，重新按契约构造一次 Store（验证持久化不可省）。"""
        self._store = None
        return self.store()

    def expected_file_count(self) -> int:
        """应该被索引的代码/文档文件数（不含 SKIP_DIRS 里的噪音）。"""
        return len(SAMPLE_FILES)


def default_files() -> dict[str, str]:
    """多语言小项目：覆盖 py / ts / go / rs / java / doc。"""
    return {
        "app.py": PY_SOURCE,
        "lib/util.py": PY_UTIL_SOURCE,
        "web/server.ts": TS_SOURCE,
        "web/types.ts": TS_TYPES_SOURCE,
        "svc/main.go": GO_SOURCE,
        "rs/core.rs": RS_SOURCE,
        "java/App.java": JAVA_SOURCE,
        "docs/readme.md": DOC_SOURCE,
    }


# ---------------------------------------------------------------- 语言样例
# 每个样例里都放了唯一的符号名，测试直接按名字断言，不猜正则细节。

PY_SOURCE = '''"""示例入口模块（含中文注释，验证编码）。"""

import os
from lib.util import helper


class BootstrapLoader:
    """引导加载器。"""

    def start_server(self) -> None:
        """启动服务，中文 docstring 不能乱码。"""
        os.environ.setdefault("MODE", "dev")
        helper()

    def stop_server(self) -> None:
        self.running = False


def bootstrap_entry(config_path):
    """顶层函数，中文注释。"""
    return BootstrapLoader()


if __name__ == "__main__":
    bootstrap_entry("conf.toml")
'''

PY_UTIL_SOURCE = '''"""工具函数。"""


def helper():
    """最小实现。"""
    return True


def compute_checksum(payload: bytes) -> str:
    return str(len(payload))


class CacheBox:
    def put(self, key, value):
        self._data = {key: value}
'''

TS_SOURCE = '''// 服务端入口
import { Request } from "./types";

export interface ServerOptions {
  port: number;
  host: string;
}

export function createServer(options: ServerOptions): string {
  return `listening on ${options.host}:${options.port}`;
}

export function shutdownServer(req: Request): void {
  // 检查是否还有活跃连接
  req.connection ?? null;
}

export class Router {
  register(path: string): void {
    this.path = path;
  }
}
'''

TS_TYPES_SOURCE = '''// 类型定义
export interface Request {
  id: string;
  connection?: unknown;
}

export type Handler = (req: Request) => void;
'''

GO_SOURCE = '''package main

import "fmt"

func main() {
\tfmt.Println("hi")
}

func handleRequest(id string) error {
\treturn nil
}

type Registry struct {
\tItems []string
}
'''

RS_SOURCE = '''use std::collections::HashMap;

pub fn compute_digest(input: &str) -> u64 {
    input.len() as u64
}

pub struct FrameBuffer {
    pub width: u32,
}

impl FrameBuffer {
    pub fn new(width: u32) -> Self {
        Self { width }
    }
}
'''

JAVA_SOURCE = '''package demo;

public class Application {
    public static void main(String[] args) {
        System.out.println("hi");
    }

    private void renderFrame() {
    }
}
'''

DOC_SOURCE = '''# 示例项目文档

这是一个用于测试的中文文档，包含若干段落以便截断逻辑有足够内容可切。

## 安装

```
pip install repo-cartographer
```

## 用法（中文说明）

运行 `repo-cartographer map` 可以看到仓库结构摘要。
'''


# ---------------------------------------------------------------- 特殊场景造件

def make_chinese_project() -> dict[str, str]:
    """全中文路径 + 全中文内容的项目，用来验证搜索/读取不乱码。"""
    return {
        "中文模块/入口.py": CHINESE_PY,
        "中文模块/工具.py": CHINESE_PY_UTIL,
    }


CHINESE_PY = '''"""中文模块：验证 CJK 搜索与读取。"""


def 计算总量(数值列表):
    """返回总和。"""
    return sum(数值列表)


class 数据管理器:
    """管理中文命名的数据。"""

    def 加载配置(self, 配置路径):
        self.配置 = 配置路径
        return self.配置


def 主函数():
    管理器 = 数据管理器()
    管理器.加载配置("配置/中文配置.json")
    return 计算总量([1, 2, 3])
'''

CHINESE_PY_UTIL = '''"""工具：中文注释。"""


def 格式化输出(内容):
    return f"结果：{内容}"
'''


def make_skip_noise() -> dict[str, str]:
    """只用来塞进 SKIP_DIRS 的噪音文件，不该进索引。"""
    return {
        "node_modules/pkg/index.js": "export function noisyNodeModules() { return 1; }\n",
        ".git/hooks/hook.py": "def noisyGitDir():\n    return 1\n",
        "__pycache__/cached.py": "def noisyPycache():\n    return 1\n",
    }


def long_python_source(n_lines: int, seed: str = "line") -> str:
    """造一个指定行数的 py 文件，用来测预算裁剪与 anchor 附近切片。"""
    out = [f'"""长文件：{seed}。"""', ""]
    body = n_lines - 2
    for i in range(body):
        mod = i % 10
        if mod == 0:
            out.append(f"def {seed}_{i}(值):")
            out.append(f'    """第 {i} 行的函数（中文 docstring）。"""')
            out.append(f'    return "第{i}行"')
        elif mod == 5:
            out.append(f"# 中文注释：第 {i} 行，填充内容以便行数增长。")
        else:
            out.append(f"x_{i} = {i}  # 第 {i} 行")
    return "\n".join(out) + "\n"


def make_long_project(lines: int = 400) -> dict[str, str]:
    """预算测试用：一个足够长的 py 文件 + 若干零碎文件。

    注意：这是「在默认项目上追加」，不是「替换默认项目」。
    早先版本直接返回新 dict，导致继承它的用例（TestCmdRead.LONG=200）
    读默认 fixture 里的 app.py 时全部 not_found —— 那是测试自身的缺陷，
    不是实现的缺陷。
    """
    files = dict(default_files())
    files["big/module_long.py"] = long_python_source(lines)
    for i in range(6):
        files[f"pkg/part_{i}.py"] = (
            f'"""片段 {i}。"""\n\n\n'
            f"def part_function_{i}(arg):\n"
            f'    """片段函数 {i}。"""\n'
            f'    return arg * {i}\n'
        )
    return files


# ---------------------------------------------------------------- 锚点回归用样例
# 符号故意放在文件靠后（第 80 行以后），这样「真的跳到锚点」和「从头读」能区分开。
ANCHOR_PREFIX_LINES = 80

ANCHOR_PY_SOURCE = (
    "# 顶部注释（中文）\n"
    "import os\n"
    "\n"
    + "\n".join(f"padding_{i} = {i}" for i in range(ANCHOR_PREFIX_LINES))
    + "\n"
    "\n"
    "def handle_request(req):\n"
    '    """处理请求，中文 docstring。"""\n'
    "    return req\n"
    "\n"
    "\n"
    "class HandleRequestHolder:\n"
    "    pass\n"
)

ANCHOR_TS_SOURCE = (
    "// 顶部：填充行，确保函数不在第 1 行\n"
    + "\n".join(f"const pad{i} = {i};" for i in range(30))
    + "\n"
    "\n"
    "export function handleRequest(x: number): number {\n"
    "  return x;\n"
    "}\n"
)


def make_anchor_project() -> dict[str, str]:
    return {
        "pkg/handler.py": ANCHOR_PY_SOURCE,
        "web/client.ts": ANCHOR_TS_SOURCE,
    }


# ---------------------------------------------------------------- 依赖解析用样例
def make_import_project() -> dict[str, str]:
    """两个互相 import 的 Python 文件，用来验证 resolve_imports 至少能解析出一条。"""
    return {
        "pkg/__init__.py": "",
        "pkg/core.py": (
            '"""核心模块。"""\n'
            "from pkg.helpers import assist\n"
            "\n"
            "\n"
            "def core_entry():\n"
            "    return assist()\n"
        ),
        "pkg/helpers.py": (
            '"""辅助模块。"""\n'
            "from .core import core_entry\n"
            "\n"
            "\n"
            "def assist():\n"
            "    return helper_impl()\n"
            "\n"
            "\n"
            "def helper_impl():\n"
            "    return 1\n"
        ),
    }


# ---------------------------------------------------------------- 断言小工具

TINY = 1200
NORMAL = 4000
DEEP = 12000
BUDGET_BYTES = {"tiny": TINY, "normal": NORMAL, "deep": DEEP}
ALL_BUDGETS = tuple(BUDGET_BYTES)

# cmd_* 返回里必须出现的成本自证字段（铁律 4）
COST_FIELDS = ("bytes_raw", "tokens_this_reply", "saving_pct")


def body_bytes(result: dict) -> int:
    """按契约判定 body 大小：UTF-8 编码后的字节数，不是字符数。"""
    return len(str(result.get("body", "")).encode("utf-8"))


def cmd_module():
    """给 bench 之类需要注入 cmd 模块的调用点用。"""
    from repo_cartographer import cmd as cmd_mod

    return cmd_mod


def assert_cost_shape(case: unittest.TestCase, result: dict, where: str = "") -> None:
    """每条回复都必须带 cost + 三个自证字段（铁律 4）。"""
    tag = f"[{where}] " if where else ""
    case.assertIn("cost", result, f"{tag}返回缺少 cost 字段（铁律 4 自证）")
    cost = result["cost"]
    case.assertIsInstance(cost, dict, f"{tag}cost 必须是 dict")
    for field in COST_FIELDS:
        case.assertIn(field, cost, f"{tag}cost 缺少 {field}")
    case.assertIsInstance(cost["bytes_raw"], int, f"{tag}cost.bytes_raw 必须是 int")
    case.assertIsInstance(cost["tokens_this_reply"], int, f"{tag}cost.tokens_this_reply 必须是 int")
    # saving_pct 允许 None，表示"这个命令的节省比例不可比"。
    # 实测：deps 报 99.44%（分母=整个文件），但对位基线是 grep -n import（967B），
    # deps 回包 1009B —— 实际比 grep 还贵。dump 的 saving 更是恒等式。
    # 给一个会误导的百分比，不如给 null 并在 saving_pct_note 里说明。
    pct = cost["saving_pct"]
    case.assertTrue(
        pct is None or isinstance(pct, (int, float)),
        f"{tag}cost.saving_pct 必须是数字或 None，实际 {type(pct).__name__}")
    if pct is None:
        case.assertIn(
            "saving_pct_note", cost,
            f"{tag}saving_pct 为 None 时必须给 saving_pct_note 说明原因（铁律 5）")
    case.assertGreaterEqual(cost["bytes_raw"], 0, f"{tag}bytes_raw 不能是负数")
    case.assertGreaterEqual(cost["tokens_this_reply"], 0, f"{tag}tokens_this_reply 不能是负数")


def assert_body_has(result: dict, needle: str) -> None:
    assert needle in result.get("body", ""), f"body 里没找到 {needle!r}"


def run_under_test() -> unittest.TestCase:
    """借一个 TestCase 来用它的断言方法（不改测试类结构）。"""
    return unittest.TestCase()
