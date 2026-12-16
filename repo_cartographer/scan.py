"""文件遍历、语言识别、符号抽取。

契约（CONTRACT.md）：
    SKIP_DIRS: set[str]
    CODE_EXT: set[str]        # 带点，如 ".py"
    DOC_EXT: set[str]
    def lang_of(suffix: str) -> str          # 接受 ".py" 或 "py"，返回 "py"/"doc"/"other"
    def extract_symbols(text: str, lang: str) -> list[dict]   # [{"name":str,"line":int}]
    def walk(root: Path, max_files: int) -> list[Path]

支持语言: py ts tsx js jsx mjs cjs go rs java kt c h hpp cpp cc cs rb php
          swift dart lua gd sh ps1 sql vue svelte

设计取舍：符号抽取走正则而不是 AST —— 零依赖、够快、跨语言一致。
宁可多抽（多给几个候选名）也不要漏抽，读侧有 anchor 兜底。
"""

from __future__ import annotations

import os
import re
from pathlib import Path

__all__ = [
    "SKIP_DIRS",
    "CODE_EXT",
    "DOC_EXT",
    "SUPPORTED_LANGS",
    "lang_of",
    "extract_symbols",
    "walk",
    "is_artifact",
    "MAX_FILE_BYTES",
    "is_binary",
]

# 单个文件超过这个大小就不读内容（防止误扫进大二进制/日志）
MAX_FILE_BYTES = 2 * 1024 * 1024

# 目录级跳过：依赖缓存、构建产物、VCS、IDE、虚拟环境
SKIP_DIRS = {
    ".git",
    ".hg",
    ".svn",
    ".bzr",
    "__pycache__",
    ".mypy_cache",
    ".pytest_cache",
    ".ruff_cache",
    ".tox",
    ".nox",
    ".venv",
    "venv",
    "env",
    ".env",
    "node_modules",
    "bower_components",
    ".next",
    ".nuxt",
    "dist",
    "build",
    "out",
    "target",
    "bin",
    "obj",
    ".gradle",
    ".idea",
    ".vscode",
    ".vs",
    "coverage",
    "htmlcov",
    ".cache",
    ".parcel-cache",
    ".turbo",
    ".yarn",
    ".pnpm-store",
    "vendor",
    ".terraform",
    ".dart_tool",
    ".godot",
    ".import",
    ".repo-cartographer",
}

# 代码扩展名（带点），key 是扩展名，value 是语言名
CODE_EXT = {
    ".py",
    ".pyi",
    ".ts",
    ".tsx",
    ".js",
    ".jsx",
    ".mjs",
    ".cjs",
    ".go",
    ".rs",
    ".java",
    ".kt",
    ".kts",
    ".c",
    ".h",
    ".hpp",
    ".hh",
    ".cpp",
    ".cc",
    ".cxx",
    ".cs",
    ".rb",
    ".php",
    ".swift",
    ".dart",
    ".lua",
    ".gd",
    ".sh",
    ".bash",
    ".zsh",
    ".ps1",
    ".sql",
    ".vue",
    ".svelte",
}

# 文档扩展名
DOC_EXT = {
    ".md",
    ".markdown",
    ".rst",
    ".txt",
    ".adoc",
    ".asciidoc",
    ".org",
    ".mdx",
    ".json",
    ".yaml",
    ".yml",
    ".toml",
    ".ini",
    ".cfg",
    ".conf",
}

# 扩展名 -> 语言名（lang_of 返回这个映射里的值）
_EXT_LANG = {
    ".py": "py",
    ".pyi": "py",
    ".ts": "ts",
    ".tsx": "tsx",
    ".js": "js",
    ".jsx": "jsx",
    ".mjs": "mjs",
    ".cjs": "cjs",
    ".go": "go",
    ".rs": "rs",
    ".java": "java",
    ".kt": "kt",
    ".kts": "kt",
    ".c": "c",
    ".h": "c",
    ".hpp": "cpp",
    ".hh": "cpp",
    ".cpp": "cpp",
    ".cc": "cpp",
    ".cxx": "cpp",
    ".cs": "cs",
    ".rb": "rb",
    ".php": "php",
    ".swift": "swift",
    ".dart": "dart",
    ".lua": "lua",
    ".gd": "gd",
    ".sh": "sh",
    ".bash": "sh",
    ".zsh": "sh",
    ".ps1": "ps1",
    ".sql": "sql",
    ".vue": "vue",
    ".svelte": "svelte",
}

SUPPORTED_LANGS = sorted(set(_EXT_LANG.values()))

# ---------------------------------------------------------------------------
# 符号正则表
# ---------------------------------------------------------------------------
# 每条规则：(语言集合, 正则, 名字分组号)。语言集合为 None 表示通用。
# 正则一律用 ^ 锚定行首（配合 re.MULTILINE），避免把行内调用当定义。

_PY = r"py"
_JSISH = {"js", "jsx", "ts", "tsx", "mjs", "cjs", "vue", "svelte"}
_CISH = {"c", "cpp", "cs", "java", "kt", "swift", "dart", "php", "rs", "go", "gd"}

_RULES: list[tuple[frozenset[str] | None, re.Pattern[str], int]] = [
    # --- Python ---
    # 先抽方法（缩进 + def），再抽模块级 def；同一行只认一条规则，所以顺序要紧
    (
        frozenset({_PY}),
        re.compile(r"^[ \t]+(?:async\s+)?def\s+(?P<n>[A-Za-z_]\w*)"),
        1,
    ),
    (
        frozenset({_PY}),
        re.compile(r"^(?:async\s+)?def\s+(?P<n>[A-Za-z_]\w*)"),
        1,
    ),
    (frozenset({_PY}), re.compile(r"^class\s+(?P<n>[A-Za-z_]\w*)"), 1),
    # --- JS / TS 家族 ---
    (
        frozenset(_JSISH),
        re.compile(r"^(?:export\s+)?(?:default\s+)?(?:async\s+)?function\s*\*?\s*(?P<n>[A-Za-z_$][\w$]*)"),
        1,
    ),
    (
        frozenset(_JSISH),
        re.compile(r"^(?:export\s+)?(?:default\s+)?(?:abstract\s+)?class\s+(?P<n>[A-Za-z_$][\w$]*)"),
        1,
    ),
    (
        frozenset(_JSISH),
        re.compile(r"^(?:export\s+)?(?:const|let|var)\s+(?P<n>[A-Za-z_$][\w$]*)\s*(?::[^=]+)?=\s*(?:async\s*)?(?:\([^)]*\)|[A-Za-z_$][\w$]*)\s*(?::[^=]+)?=>"),
        1,
    ),
    (
        frozenset(_JSISH),
        # 赋值式函数：`Foo.prototype.bar = function bar(...)`、
        # `app.init = function init() {`、`exports.x = async function(...)`。
        #
        # 这条是补的洞。实测（express，165 文件）：
        # lib/application.js 有 631 行，原规则只抽出 2 个符号
        # （logerror、tryRender 那两个内部函数）——因为 express 的
        # 20 多个方法全是 `app.init = function init() {` 这种写法，
        # 既不是 `function init()`，也不是箭头函数，一条规则都没命中。
        #
        # 取名字时优先取 `function` 后面的具名（更准），没有就用等号左边的。
        # 左边带点号只取最后一段：`app.init` -> `init`。
        re.compile(
            r"^(?:export\s+)?"
            r"(?:[A-Za-z_$][\w$]*\.)*(?P<n>[A-Za-z_$][\w$]*)"
            r"\s*=\s*(?:async\s+)?function\b(?:\s+[A-Za-z_$][\w$]*)?\s*\("
        ),
        1,
    ),
    (
        frozenset(_JSISH),
        re.compile(r"^(?:export\s+)?(?:type|interface|enum|namespace|declare)\s+(?P<n>[A-Za-z_$][\w$]*)"),
        1,
    ),
    (
        frozenset(_JSISH),
        re.compile(r"^(?:export\s+)?(?:const|let)\s+(?P<n>[A-Za-z_$][\w$]*)\s*(?::[^=]+)?=\s*(?:React\.)?(?:memo|forwardRef|createContext)\b"),
        1,
    ),
    # 这里原有一条「缩进的 `name(args) {` 就算方法定义」的规则，已删除。
    #
    # 它是错的：那个形态在 JS 里**几乎只出现在控制流语句**。
    # 实测（express，165 文件）用 `^\s+name(args)\s*\{$` 去匹配 lib/*.js，
    # 命中的行是：
    #     if (router === null) {
    #     if (env === 'production') {
    #     for (var i = 0; i < name.length; i++) {
    #     switch (setting) {
    # 一个真方法都没有 —— JS 的类方法写作 `name(args) {` 时也在 class 体内，
    # 但更常见的写法是 `Foo.prototype.x = function`（见上面那条赋值式规则）
    # 和 `x = () => …`。
    #
    # 保留它的代价是实打实的：搜 router 时 impl 会给到
    # test/app.router.js:411 的 `router(req, res, function (err) {`。
    # 试过用负向断言（参数里不含 function/=>）补救，express 的符号数
    # 从 1771 掉到 173 —— 把真方法也一起杀了。
    # 删掉之后 1771 里留下的是赋值式规则抽出来的真方法。
    # --- Go（必须排在 C 家族之前：`func (r *T) Name(...)` 会被 C 家族误读）---
    (frozenset({"go"}), re.compile(r"^func\s+\([^)]*\)\s*(?P<n>[A-Za-z_]\w*)"), 1),
    (frozenset({"go"}), re.compile(r"^func\s+(?P<n>[A-Za-z_]\w*)"), 1),
    (frozenset({"go"}), re.compile(r"^type\s+(?P<n>[A-Za-z_]\w*)\s+(?:struct|interface)"), 1),
    # --- Rust（同理：`pub fn` 先于 C 家族，避免把参数当名字）---
    (frozenset({"rs"}), re.compile(r"^\s*(?:pub(?:\([^)]*\))?\s+)?(?:async\s+)?(?:const\s+)?(?:unsafe\s+)?(?:extern\s+\"[^\"]*\"\s+)?fn\s+(?P<n>[A-Za-z_]\w*)"), 1),
    (frozenset({"rs"}), re.compile(r"^\s*(?:pub(?:\([^)]*\))?\s+)?(?:struct|enum|trait|impl|mod|macro_rules!)\s+(?:<[^>]*>\s*)?(?P<n>[A-Za-z_]\w*)"), 1),
    # --- Java / Kotlin / C# 类声明 ---
    (
        frozenset({"java", "kt", "cs", "swift", "dart", "php"}),
        re.compile(
            r"^[ \t]*(?:(?:public|private|protected|internal|static|final|abstract|sealed|open|data|partial|export)\s+)*"
            r"(?:class|interface|enum|record|object|struct|protocol|extension|trait)\s+(?P<n>[A-Za-z_]\w*)"
        ),
        1,
    ),
    # --- 类 C 家族：普通函数/方法（放最后，让上面更具体的规则先命中）---
    (
        frozenset(_CISH),
        re.compile(
            r"^[ \t]*(?:(?:public|private|protected|internal|static|final|override|virtual|async|inline|const|extern|unsafe|synchronized|abstract|open|suspend|mutating|pub|export)\s+)*"
            r"(?:fun|fn|func|function|task|def|method)?\s*"
            r"(?:(?:[\w:<>\[\],.?*&]+\s+)+)?"
            r"(?P<n>[A-Za-z_]\w*)\s*\([^;]*$"
        ),
        1,
    ),
    # --- Ruby ---
    (frozenset({"rb"}), re.compile(r"^\s*def\s+(?:self\.)?(?P<n>[A-Za-z_]\w*[?!=]?)"), 1),
    (frozenset({"rb"}), re.compile(r"^\s*(?:class|module)\s+(?P<n>[A-Za-z_][\w:]*)"), 1),
    # --- PHP ---
    (frozenset({"php"}), re.compile(r"^\s*(?:(?:public|private|protected|static|final|abstract)\s+)*function\s+(?P<n>[A-Za-z_]\w*)"), 1),
    (frozenset({"php"}), re.compile(r"^\s*(?:final\s+|abstract\s+)?(?:class|interface|trait|enum)\s+(?P<n>[A-Za-z_]\w*)"), 1),
    # --- Swift ---
    (frozenset({"swift"}), re.compile(r"^[ \t]*(?:@\w+\s+)*(?:(?:public|private|internal|fileprivate|open|static|final|override|mutating|nonmutating)\s+)*func\s+(?P<n>[A-Za-z_]\w*)"), 1),
    # --- Dart ---
    (frozenset({"dart"}), re.compile(r"^[ \t]*(?:(?:static|abstract|external|Future<[^>]*>|void|int|String|double|bool|dynamic|List<[^>]*>)\s+)+(?P<n>[A-Za-z_]\w*)\s*\("), 1),
    # --- Lua ---
    (frozenset({"lua"}), re.compile(r"^[ \t]*(?:local\s+)?function\s+(?P<n>[A-Za-z_][\w.:]*)"), 1),
    # --- GDScript ---
    (frozenset({"gd"}), re.compile(r"^[ \t]*(?:@\w+\s*)*(?:static\s+)?func\s+(?P<n>[A-Za-z_]\w*)"), 1),
    (frozenset({"gd"}), re.compile(r"^[ \t]*class_name\s+(?P<n>[A-Za-z_]\w*)"), 1),
    (frozenset({"gd"}), re.compile(r"^[ \t]*signal\s+(?P<n>[A-Za-z_]\w*)"), 1),
    # --- Shell / PowerShell ---
    (frozenset({"sh"}), re.compile(r"^[ \t]*(?:function\s+)?(?P<n>[A-Za-z_][\w-]*)\s*\(\s*\)"), 1),
    (frozenset({"sh"}), re.compile(r"^[ \t]*(?:async\s+)?function\s+(?P<n>[A-Za-z_][\w.:-]*)"), 1),
    (frozenset({"ps1"}), re.compile(r"^[ \t]*(?:function|filter|workflow)\s+(?P<n>[A-Za-z_][\w-]*)"), 1),
    # --- SQL ---
    (
        frozenset({"sql"}),
        re.compile(
            r"^[ \t]*create\s+(?:or\s+replace\s+)?(?:table|view|index|function|procedure|trigger|schema|type)\s+(?:if\s+not\s+exists\s+)?(?P<n>[\w.\"`\[]+)",
            re.IGNORECASE,
        ),
        1,
    ),
]

# 文档标题：markdown 的 # / ## / ###
_MD_HEADING = re.compile(r"^(#{1,4})\s+(?P<n>.+?)\s*#*$")


def _norm_suffix(suffix: str) -> str:
    """把 "py" / ".py" / "PY" / "path/x.py" 统一成小写带点扩展名。"""
    s = (suffix or "").strip().lower()
    if not s:
        return ""
    # 允许传整条路径
    s = os.path.basename(s.replace("\\", "/"))
    if "." in s and not s.startswith("."):
        s = s[s.rindex(".") :]
    if not s.startswith("."):
        s = "." + s
    return s


def lang_of(suffix: str) -> str:
    """接受 ".py" 或 "py"，返回 "py"/"doc"/"other" 之类的语言名。

    - 代码扩展名 → 具体语言名（py/ts/go/...）
    - 文档/配置扩展名 → "doc"
    - 其余 → "other"
    """
    ext = _norm_suffix(suffix)
    if not ext:
        return "other"
    if ext in _EXT_LANG:
        return _EXT_LANG[ext]
    if ext in DOC_EXT:
        return "doc"
    return "other"


def is_binary(chunk: bytes) -> bool:
    """粗判二进制：出现 NUL 字节即认为不是文本。"""
    return b"\x00" in chunk


def _python_docstring_lines(text: str) -> set[int]:
    """返回 Python 源码里被文档字符串覆盖的行号集合（1 基）。

    只做一件事：找出**独占行的三引号字符串块**，把它们整段标出来。
    不追求完整的 Python 解析——错误的方向是多标（少抽几个符号），
    而不是少标（把文档里的字当成符号）。

    覆盖的形态：
        \"\"\"...\"\"\"               独占一行开/关
        r\"\"\"...\"\"\" / f\"\"\"...\"\"\"   带前缀
        多行连写                     逐行判断

    刻意不处理的形态（保持简单，宁漏不误）：
        x = \"\"\"...\"\"\"            赋值型，首行有代码，不算文档字符串
        一行内 self-closing           \"\"\"abc\"\"\" 在同一行，不覆盖任何后续行
    """
    lines = text.splitlines()
    out: set[int] = set()
    i = 0
    n = len(lines)

    # 字符串起始引号允许带 r/b/f/u 前缀，且前面只能是空白
    opener = re.compile(r'^[ \t]*(?:[rRbBuUfF]{0,3})("""|\'\'\')')

    while i < n:
        m = opener.match(lines[i])
        if not m:
            i += 1
            continue
        quote = m.group(1)
        # 起始行本身也算在块内（它内含代码的话，下一轮的正则也命中不了定义）
        start = i + 1
        rest_of_first = lines[i][m.end():]
        if quote in rest_of_first:
            # 单行闭合，不覆盖后续行
            i += 1
            continue
        j = i + 1
        closed = -1
        while j < n:
            if quote in lines[j]:
                closed = j
                break
            j += 1
        if closed < 0:
            # 没闭合（文件被截断），从起始行标到末尾
            for k in range(start, n + 1):
                out.add(k)
            break
        for k in range(start, closed + 2):  # +2：标到闭合行的下一行（1 基）
            if k <= n:
                out.add(k)
        i = closed + 1

    return out


def extract_symbols(text: str, lang: str) -> list[dict]:
    """从源码文本中抽符号，返回 [{"name": str, "line": int}]（行号从 1 开始）。

    - 按行扫描，命中第一条规则即认为该行是定义行（不重复计数）。
    - 文档类（lang == "doc"）抽 markdown 标题。
    - 结果按行号升序，去重（同名同行只留一条）。
    """
    if not text:
        return []
    symbols: list[dict] = []
    seen: set[tuple[str, int]] = set()

    if lang == "doc":
        # `doc` 这一档混了两种完全不同的东西：Markdown 和 YAML/TOML/INI。
        # 只有 Markdown 的 `# 标题` 是"符号"；YAML 的 `# 注释` 不是——
        # 但两者都以 `#` 开头，于是 YAML 注释被当成 Markdown 标题抽了出来。
        #
        # 实测（express）：.github/workflows/codeql.yml 抽出 12 个"符号"，
        # 全是英文句子，比如
        #     'in the scenario where we already had a run going for that PR'
        # 搜 `use` 时这些句子排在真符号前面，把 `app.use` 挤出结果。
        #
        # 判据：只看真正的 Markdown 文件。标题还必须是短句（不含句号结尾的
        # 完整句子、不以小写开头的好几行文字），避免把注释正文当标题。
        # 这里拿不到文件扩展名（调用方只传了 text 和 lang），
        # 所以按**内容形态**判断是不是 Markdown：
        # Markdown 的标题行占整行、以 `# ` 开头、且前面没有缩进。
        # YAML 注释多半缩进在键下面，或本身就是完整句子。
        _md_like = sum(
            1 for ln in text.splitlines()
            if _MD_HEADING.match(ln) and not ln[:1].isspace()
        )
        _yaml_like = sum(
            1 for ln in text.splitlines()
            if re.match(r"^\s+[\w\-.]+\s*:", ln) or re.match(r"^[\w\-.]+:\s*$", ln)
        )
        # YAML 特征比 Markdown 标题多 → 这是配置文件，注释不是符号
        if _yaml_like > _md_like:
            return symbols
        for i, line in enumerate(text.splitlines(), 1):
            m = _MD_HEADING.match(line)
            if not m:
                continue
            name = m.group("n").strip()
            # 标题不会是"一整段英文句子"：带句号结尾、或超过 80 字符的，
            # 基本都是注释正文被误读。
            if not name or len(name) > 80 or name.endswith("."):
                continue
            if (name, i) not in seen:
                seen.add((name, i))
                symbols.append({"name": name, "line": i})
        return symbols

    # Python：模块/类/函数的文档字符串里经常逐行抄着接口契约，例如
    #     def build(self, max_files=...) -> dict
    # 这类行**没有缩进**（因为它在三引号内），普通正则照样会命中，
    # 于是 anchor 命中到文档字符串而不是真正的实现体。
    # 先算出 docstring 覆盖的行区间，扫描时整段跳过。
    doc_lines: set[int] = _python_docstring_lines(text) if lang in ("py", "python") else set()

    # 只挑该语言相关的规则；语言未知时全上（宽进严出）
    rules = [r for r in _RULES if r[0] is None or lang in r[0]]
    if not rules:
        rules = list(_RULES)

    for i, line in enumerate(text.splitlines(), 1):
        if i in doc_lines:
            continue
        # 明显不是定义行的快速跳过，省正则开销
        stripped = line.strip()
        if not stripped or stripped.startswith(("#", "//", "/*", "*", "<!--")):
            continue
        for _langs, pattern, group in rules:
            m = pattern.match(line)
            if not m:
                continue
            name = (m.group(group) or "").strip()
            if not name:
                continue
            if name in {
                "if",
                "for",
                "while",
                "switch",
                "catch",
                "return",
                "else",
                "do",
                "try",
                "with",
                "sizeof",
                "typeof",
                "new",
                "delete",
                "await",
                "yield",
                "print",
                "super",
                "this",
            }:
                break
            key = (name, i)
            if key not in seen:
                seen.add(key)
                symbols.append({"name": name, "line": i})
            break  # 一行只认一条规则
    return symbols


def _ext_ok(ext: str) -> bool:
    return ext in _EXT_LANG or ext in DOC_EXT


# 本工具自己的产物 + 数据库/SQLite 附属文件：绝不能进索引。
# 否则索引会把自己（.db / .db-wal / .db-shm / selftest.json）也算进仓库体积，
# 统计数字直接虚高 —— 而且用户看到「索引里有自己的 WAL」会觉得工具是垃圾。
_SELF_PREFIXES = (".repo-cartographer",)
_ARTIFACT_EXTS = {
    ".db",
    ".db-wal",
    ".db-shm",
    ".db-journal",
    ".sqlite",
    ".sqlite3",
    ".sqlite-wal",
    ".sqlite-shm",
    ".pyc",
    ".pyo",
    ".log",
    ".lock",
}


def is_artifact(name: str) -> bool:
    """判断文件名是否是工具产物 / 数据库附属文件 / 缓存。"""
    low = name.lower()
    if low.startswith(_SELF_PREFIXES):
        return True
    if low in {"thumbs.db", "desktop.ini", ".ds_store"}:
        return True
    for ext in _ARTIFACT_EXTS:
        if low.endswith(ext):
            return True
    return False


def walk(root: Path, max_files: int = 20000) -> list[Path]:
    """遍历 root，返回待索引文件列表（跳过 SKIP_DIRS 与不认识的扩展名）。

    - 结果按路径排序，保证多次运行顺序稳定（增量比对友好）。
    - 命中 max_files 上限即停止继续深挖。
    - 不跟随符号链接目录，避免环。
    - 跳过本工具自己的产物（*.db / *.db-wal / .repo-cartographer* 等）。
    """
    root = Path(root)
    out: list[Path] = []
    if max_files <= 0:
        return out
    # os.walk + 原地裁剪 dirnames，比 Path.rglob 快且能剪枝
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        dirnames[:] = sorted(d for d in dirnames if d not in SKIP_DIRS)
        for fn in sorted(filenames):
            if is_artifact(fn):
                continue
            ext = os.path.splitext(fn)[1].lower()
            if not _ext_ok(ext):
                continue
            out.append(Path(dirpath) / fn)
            if len(out) >= max_files:
                return out
    return out
