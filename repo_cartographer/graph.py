"""import 依赖图的解析层。

职责分界线很清楚：
- `extract_imports`：只从源码文本里抠出**原始** import 目标字符串，不解释。
- `resolve_imports`：把这些字符串映射到**索引里真实存在的文件**，解析不了就给 None。

为什么 resolve 要老实返回 None 而不是瞎猜：
一条错误的依赖关系在 agent 流水线里会变成「改这里不会影响别处」的错误结论，
比没有依赖信息危险得多。所以只认确定能对上的，其余标 None。
"""
from __future__ import annotations

import posixpath
import re

__all__ = ["extract_imports", "resolve_imports", "unresolved_count"]

# ---------------------------------------------------------------------------
# 各语言的原始 import 抽取
# ---------------------------------------------------------------------------
# 每条正则只负责抓出「目标那一串」，不做任何路径推断。
_SPECS: dict[str, list[re.Pattern[str]]] = {
    "py": [
        re.compile(r"^\s*import\s+([\w.]+(?:\s*,\s*[\w.]+)*)"),
        re.compile(r"^\s*from\s+(\.+[\w.]*|[\w.]+)\s+import\b"),
    ],
    "js": [
        re.compile(r"""\bimport\s+(?:[^'"]*?\s+from\s+)?['"]([^'"]+)['"]"""),
        re.compile(r"""\brequire\s*\(\s*['"]([^'"]+)['"]\s*\)"""),
        re.compile(r"""\bexport\s+[^'"]*?\s+from\s+['"]([^'"]+)['"]"""),
        re.compile(r"""\bimport\s*\(\s*['"]([^'"]+)['"]\s*\)"""),
    ],
    "go": [
        re.compile(r'^\s*import\s+(?:[\w.]+\s+)?"([^"]+)"'),
        re.compile(r'^\s*"([\w./-]+)"\s*$'),
    ],
    "rs": [
        re.compile(r"^\s*(?:pub\s+)?(?:use|mod)\s+([\w:{}*,\s]+);"),
        re.compile(r"^\s*extern\s+crate\s+(\w+);"),
    ],
    "java": [
        re.compile(r"^\s*import\s+(?:static\s+)?([\w.]+)\s*;"),
    ],
    "c": [
        re.compile(r'^\s*#include\s+[<"]([^>"]+)[>"]'),
    ],
    "cs": [
        re.compile(r"^\s*using\s+(?:static\s+)?([\w.]+)\s*;"),
    ],
    "rb": [
        re.compile(r"""^\s*require(?:_relative)?\s+['"]([^'"]+)['"]"""),
    ],
    "php": [
        re.compile(r"\b(?:require|include)(?:_once)?\s*[('\"]([^'\"()]+)"),
        re.compile(r"^\s*use\s+([\w\\]+)"),
    ],
    "swift": [
        re.compile(r"^\s*import\s+(\w+)"),
    ],
    "dart": [
        re.compile(r"""^\s*import\s+['"]([^'"]+)['"]"""),
    ],
    "lua": [
        re.compile(r"""\brequire\s*\(?\s*['"]([^'"]+)['"]"""),
    ],
    "gd": [
        re.compile(r'^\s*(?:preload|load)\s*\(\s*"([^"]+)"'),
        re.compile(r'^extends\s+"([^"]+)"'),
    ],
}

# 语言别名归一：ts/jsx 等一律走 js 规则
_LANG_ALIAS = {"ts": "js", "tsx": "js", "jsx": "js", "mjs": "js", "cjs": "js",
               "kt": "java", "h": "c", "hpp": "c", "cpp": "c", "cc": "c"}

# 解析时依次尝试的源码后缀
_PY_EXTS = (".py", ".pyi")
_CODE_EXTS = (".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs", ".vue", ".svelte")


def _specs_for(lang: str) -> list[re.Pattern[str]]:
    return _SPECS.get(_LANG_ALIAS.get(lang, lang), [])


def extract_imports(text: str, lang: str) -> list[str]:
    """从源码文本抽原始 import 目标，去重并保持首次出现顺序。

    `lang` 接受索引里的语言标识（"py" / "ts" / "go" …）。
    返回的是**原文**，例如 `from .util import x` 返回 `".util"`，
    相对导入的前导点会保留，供 resolve_imports 判断层级。
    """
    if not text:
        return []
    pats = _specs_for(lang)
    if not pats:
        return []

    out: list[str] = []
    seen: set[str] = set()

    def add(raw: str) -> None:
        raw = (raw or "").strip().strip("'\"`")
        if not raw or raw in seen:
            return
        seen.add(raw)
        out.append(raw)

    for line in text.splitlines():
        stripped = line.strip()
        # 跳过纯注释行，避免把注释里出现的 import 当依赖
        if stripped.startswith(("#", "//", "/*", "*")):
            continue
        for pat in pats:
            m = pat.search(line)
            if not m:
                continue
            body = m.group(1)
            # Python 的 `import a, b` 拆开
            if _LANG_ALIAS.get(lang, lang) == "py" and "," in body:
                for part in body.split(","):
                    add(part)
            else:
                add(body)
            break
    return out


# ---------------------------------------------------------------------------
# 解析：原始目标 -> 索引里的真实路径
# ---------------------------------------------------------------------------
class _Resolver:
    def __init__(self, store) -> None:
        self.store = store
        rows = store.conn.execute("SELECT path, lang FROM files").fetchall()
        self.paths: list[str] = [r["path"] for r in rows]
        self.path_set: set[str] = set(self.paths)
        self.lang_of: dict[str, str] = {r["path"]: r["lang"] for r in rows}
        # 后缀 -> 路径列表，用于「只给模块名」时的宽松查找
        self._by_stem: dict[str, list[str]] = {}
        for p in self.paths:
            stem = posixpath.splitext(posixpath.basename(p))[0]
            self._by_stem.setdefault(stem, []).append(p)

    # -- Python ------------------------------------------------------------
    def resolve_py(self, raw: str, from_path: str) -> str | None:
        base_dir = posixpath.dirname(from_path)

        # 相对导入：点号数量决定上跳层数
        if raw.startswith("."):
            dots = len(raw) - len(raw.lstrip("."))
            rest = raw.lstrip(".").replace(".", "/")
            anchor = base_dir
            for _ in range(max(0, dots - 1)):
                anchor = posixpath.dirname(anchor)
            candidates = []
            if rest:
                candidates.append(posixpath.join(anchor, rest) if anchor else rest)
            else:
                candidates.append(anchor or ".")
            return self._first_existing(candidates, _PY_EXTS, with_init=True)

        # 绝对导入：先当成项目内路径试（最常见的 src-layout / 平铺布局）
        mod = raw.replace(".", "/")
        tries = [mod]
        # 文件的父目录可能就是包的根，例如 from lib.util import x 在 app.py 时
        if base_dir:
            tries.append(posixpath.join(base_dir, mod))
        return self._first_existing(tries, _PY_EXTS, with_init=True)

    # -- JS/TS -------------------------------------------------------------
    def resolve_js(self, raw: str, from_path: str) -> str | None:
        base_dir = posixpath.dirname(from_path)
        # 裸包名（react / lodash）不在项目内，交给 node_modules，标 None
        is_relative = raw.startswith((".", "/"))
        target = posixpath.normpath(posixpath.join(base_dir, raw)) if raw.startswith(".") else raw.lstrip("/")
        if not is_relative and "/" not in raw:
            return None

        cands: list[str] = [target]
        stem, ext = posixpath.splitext(target)
        if ext in _CODE_EXTS or ext == ".json":
            pass
        else:
            for e in _CODE_EXTS:
                cands.append(target + e)
            for e in _CODE_EXTS:
                cands.append(posixpath.join(target, "index" + e))
        found = self._first_existing_direct(cands)
        if found:
            return found
        # .js 里 import './foo' 实际指 foo.ts，反过来也要能对上
        if ext == ".js":
            return self._first_existing_direct([stem + e for e in (".ts", ".tsx")])
        return None

    # -- Go ----------------------------------------------------------------
    def resolve_go(self, raw: str, from_path: str) -> str | None:
        # import 的是包路径，落到「同目录下同名包」只能是启发式：
        # 用路径末段去匹配目录名，命中唯一才认。
        tail = raw.rstrip("/").rsplit("/", 1)[-1]
        hits = [
            p for p in self.paths
            if self.lang_of.get(p) == "go" and posixpath.basename(posixpath.dirname(p)) == tail
        ]
        return hits[0] if len(hits) == 1 else None

    # -- Rust --------------------------------------------------------------
    def resolve_rs(self, raw: str, from_path: str) -> str | None:
        tail = raw.split("::")[0].strip()
        if tail in ("crate", "self", "super", "std", "core", "alloc"):
            return None
        base_dir = posixpath.dirname(from_path)
        for cand in (f"{tail}.rs", f"{tail}/mod.rs",
                     posixpath.join(base_dir, f"{tail}.rs"),
                     posixpath.join(posixpath.dirname(base_dir), f"{tail}.rs")):
            cand = posixpath.normpath(cand)
            if cand in self.path_set:
                return cand
        return None

    # -- Java/C#：按全限定名最后一段找文件名 -------------------------------
    def resolve_qualified(self, raw: str, _from: str) -> str | None:
        tail = re.split(r"[.\\]", raw)[-1]
        hits = [p for p in self.paths if posixpath.splitext(posixpath.basename(p))[0] == tail]
        return hits[0] if len(hits) == 1 else None

    # -- C/C++：头文件按文件名找 -------------------------------------------
    def resolve_c(self, raw: str, from_path: str) -> str | None:
        base_dir = posixpath.dirname(from_path)
        for cand in (posixpath.join(base_dir, raw), raw):
            cand = posixpath.normpath(cand)
            if cand in self.path_set:
                return cand
        hits = [p for p in self.paths if posixpath.basename(p) == posixpath.basename(raw)]
        return hits[0] if len(hits) == 1 else None

    # -- 通用工具 ----------------------------------------------------------
    def _first_existing_direct(self, cands: list[str]) -> str | None:
        for c in cands:
            c = posixpath.normpath(c)
            if c in self.path_set:
                return c
        return None

    def _first_existing(self, cands: list[str], exts: tuple[str, ...],
                        with_init: bool = False) -> str | None:
        for c in cands:
            c = posixpath.normpath(c).lstrip("/")
            for e in (("",) + exts):
                probe = c + e if e else c
                if probe in self.path_set:
                    return probe
            if with_init:
                probe = posixpath.join(c, "__init__.py")
                if probe in self.path_set:
                    return probe
        return None


def resolve_imports(store, path: str) -> list[dict]:
    """返回 `[{"raw": 原始目标, "resolved": 索引里的路径或 None}]`。

    `resolved` 为 None 表示「解析不了」，不是「不存在依赖」——这两件事必须分开，
    否则调用方会把无解析结果当成「没有依赖」。
    """
    row = store.get_file(path)
    if row is None:
        return []

    lang = str(row["lang"])
    text = None
    try:
        from .cmd import _read_text_file  # 延迟导入，避免循环依赖

        text = _read_text_file(store, path)
    except Exception:
        text = None

    # 优先从磁盘现读（索引可能落后于工作区），失败再退回索引里存的 import 记录
    raws = extract_imports(text, lang) if text else []
    if not raws:
        raws = [r["raw"] for r in store.conn.execute(
            "SELECT raw FROM imports WHERE path = ? ORDER BY raw", (path,))]

    res = _Resolver(store)
    norm = _LANG_ALIAS.get(lang, lang)

    out: list[dict] = []
    for raw in raws:
        resolved: str | None = None
        if norm == "py":
            resolved = res.resolve_py(raw, path)
        elif norm == "js":
            resolved = res.resolve_js(raw, path)
        elif norm == "go":
            resolved = res.resolve_go(raw, path)
        elif norm == "rs":
            resolved = res.resolve_rs(raw, path)
        elif norm in ("java", "cs"):
            resolved = res.resolve_qualified(raw, path)
        elif norm == "c":
            resolved = res.resolve_c(raw, path)
        elif norm in ("rb", "php", "swift", "dart", "lua", "gd"):
            # 这些语言的 import 语义差异太大，退化成「按模块名找唯一文件」
            tail = re.split(r"[/.\\]", raw)[-1]
            hits = res._by_stem.get(tail, [])
            resolved = hits[0] if len(hits) == 1 else None

        # 自己 import 自己没意义，丢掉
        if resolved == path:
            resolved = None
        out.append({"raw": raw, "resolved": resolved})
    return out


def unresolved_count(records: list[dict]) -> int:
    """None 的数量，用来在输出里如实告诉调用方解析覆盖率。"""
    return sum(1 for r in records if not r.get("resolved"))
