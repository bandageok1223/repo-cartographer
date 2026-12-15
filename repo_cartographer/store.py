"""SQLite 存储 + 增量索引。

契约（CONTRACT.md）：
    class Store:
        def __init__(self, root: Path, db: Path)
        def build(self, max_files: int = 20000, force: bool = False) -> dict
        def stats(self) -> dict

增量语义（铁律 2 的落地）：
  * 每个文件先算 sha1，与 files.sha 比对；
  * sha 相同 → **不读文件内容、不重抽符号**，计入 skipped；
  * sha 不同或新文件 → 重抽符号，计入 indexed；
  * 库里存在但磁盘已删 → 从 files / symbols / fts 三张表清掉，计入 removed；
  * 只有 indexed > 0 或 removed > 0 时才重建 FTS（FTS 没有增量 upsert 的便利）。

一个坑必须说明：sqlite3 的 LIKE/GLOB 对 ASCII 大小写不敏感，而 anchors 要的是
精确命中，所以查符号一律 `"name" = ? COLLATE BINARY`（显式声明二进制比较，
不改索引可用性）。另一个坑是 `name` 是 FTS5 的保留列名，写 SQL 时该加引号，
不加会在 `DELETE FROM fts` 之后被 FTS5 的解析器劫持成语法错误。
"""

from __future__ import annotations

import hashlib
import os
import re
import sqlite3
import time
from pathlib import Path

from .scan import MAX_FILE_BYTES, is_binary, lang_of, walk
from .scan import extract_symbols

__all__ = ["Store", "SCHEMA_VERSION", "extract_imports"]

SCHEMA_VERSION = 1

_SCHEMA = """
PRAGMA journal_mode=WAL;
PRAGMA synchronous=NORMAL;

CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT
);

CREATE TABLE IF NOT EXISTS files (
    path    TEXT PRIMARY KEY,      -- 统一 '/' 分隔的相对路径
    sha     TEXT NOT NULL,         -- sha1 十六进制
    lang    TEXT NOT NULL,
    bytes   INTEGER NOT NULL,
    lines   INTEGER NOT NULL,
    symbols INTEGER NOT NULL DEFAULT 0,
    mtime   REAL NOT NULL DEFAULT 0,
    indexed REAL NOT NULL DEFAULT 0 -- 最近一次抽取的 unix 时间
);

CREATE TABLE IF NOT EXISTS symbols (
    path TEXT NOT NULL,
    name TEXT NOT NULL,
    line INTEGER NOT NULL,
    PRIMARY KEY (path, name, line)
);

CREATE INDEX IF NOT EXISTS idx_symbols_name ON symbols(name);
CREATE INDEX IF NOT EXISTS idx_symbols_path ON symbols(path);

CREATE TABLE IF NOT EXISTS imports (
    path TEXT NOT NULL,
    raw  TEXT NOT NULL,
    PRIMARY KEY (path, raw)
);
"""

# 独立重建的 FTS5 全文表；rowid 自增，用 path 列关联回 files
_FTS_SCHEMA = """
CREATE VIRTUAL TABLE IF NOT EXISTS fts USING fts5(
    path UNINDEXED,
    body,
    tokenize = 'unicode61'
);
"""

# ---------------------------------------------------------------------------
# import 抽取（graph.py 未就位时的内置实现）
# ---------------------------------------------------------------------------
# 目标：拿到"原始 import 目标字符串"，不做解析。解析在 graph.resolve_imports。
_IMPORT_SPECS: dict[str, list[re.Pattern[str]]] = {
    "py": [
        re.compile(r"^\s*import\s+([\w.]+(?:\s*,\s*[\w.]+)*)"),
        re.compile(r"^\s*from\s+(\.+[\w.]*|[\w.]+)\s+import\b"),
        # `from . import a, b` —— 点号后面没有模块名，被上面那条漏掉了
        re.compile(r"^\s*from\s+(\.+)\s+import\b"),
    ],
}


def extract_imports(text: str, lang: str) -> list[str]:
    """从源码文本里抽 import 目标（去重、保持首次出现顺序）。

    覆盖：Python / JS-TS 家族 / Go / Rust / Java-Kotlin / C# / C-C++ / Ruby /
    PHP / Swift / Dart / Lua / GDScript。只抽字符串，不解析。

    本函数同时也是 graph.extract_imports 缺失时的兜底实现，
    保证 imports 表永远不会有数据缺口。
    """
    if not text:
        return []
    out: list[str] = []
    seen: set[str] = set()

    def add(x: str) -> None:
        x = (x or "").strip().strip("'\"`")
        if x and x not in seen:
            seen.add(x)
            out.append(x)

    if lang == "py":
        for line in text.splitlines():
            for pat in _IMPORT_SPECS["py"]:
                m = pat.match(line)
                if not m:
                    continue
                body = m.group(1).strip()
                # `import a, b` 拆开；`from x import y` / `from . import y` 只取 x（模块层）
                for part in body.split(","):
                    part = part.strip().split(" as ")[0].strip()
                    if part:
                        add(part)
                break

    elif lang in {"js", "jsx", "ts", "tsx", "mjs", "cjs", "vue", "svelte"}:
        pats = [
            re.compile(r"""(?:^|\s)import\s+(?:[\w*{},\s$]+\s+from\s+)?["']([^"']+)["']"""),
            re.compile(r"""\brequire\(\s*["']([^"']+)["']\s*\)"""),
            re.compile(r"""\bimport\(\s*["']([^"']+)["']\s*\)"""),
            re.compile(r"""\bexport\s+(?:\*|\{[^}]*\})\s+from\s+["']([^"']+)["']"""),
        ]
        for line in text.splitlines():
            for pat in pats:
                for m in pat.finditer(line):
                    add(m.group(1))

    elif lang == "go":
        in_block = False
        for line in text.splitlines():
            s = line.strip()
            if s.startswith("import ("):
                in_block = True
                continue
            if in_block:
                if s.startswith(")"):
                    in_block = False
                    continue
                m = re.search(r'"([^"]+)"', s)
                if m:
                    add(m.group(1))
            elif s.startswith("import "):
                m = re.search(r'"([^"]+)"', s)
                if m:
                    add(m.group(1))

    elif lang == "rs":
        for line in text.splitlines():
            m = re.match(r"^\s*(?:pub\s+)?(?:use|mod)\s+([\w:]+)", line)
            if m:
                add(m.group(1))

    elif lang in {"java", "kt", "cs", "swift", "dart", "scala"}:
        for line in text.splitlines():
            m = re.match(r"^\s*import\s+(?:static\s+)?([\w.]+)", line)
            if m:
                add(m.group(1))

    elif lang == "c":
        for line in text.splitlines():
            m = re.match(r'^\s*#\s*include\s*[<"]([^>"]+)[>"]', line)
            if m:
                add(m.group(1))

    elif lang == "rb":
        for line in text.splitlines():
            m = re.match(r"^\s*require(?:_relative)?\s+['\"]([^'\"]+)['\"]", line)
            if m:
                add(m.group(1))

    elif lang == "php":
        for line in text.splitlines():
            m = re.match(r"^\s*(?:use|require(?:_once)?|include(?:_once)?)\b[^'\"`]*['\"]([^'\"]+)['\"]", line)
            if m:
                add(m.group(1))
            else:
                m = re.match(r"^\s*use\s+([\w\\]+)", line)
                if m:
                    add(m.group(1).replace("\\", "/"))

    elif lang == "lua":
        for line in text.splitlines():
            m = re.match(r"""^\s*(?:local\s+)?[\w.]*require\s*\(?\s*['"]([^'"]+)['"]""", line)
            if m:
                add(m.group(1))

    elif lang == "gd":
        for line in text.splitlines():
            m = re.match(r"""^\s*(?:preload|load)\s*\(\s*['"]([^'"]+)['"]""", line)
            if m:
                add(m.group(1))
    return out


def _sha1(data: bytes) -> str:
    return hashlib.sha1(data).hexdigest()


def _rel(root: Path, p: Path) -> str:
    """统一成 '/' 分隔的相对路径（Windows 上 Path.relative_to 会给 '\\'）。"""
    try:
        rel = p.relative_to(root)
    except ValueError:
        rel = Path(os.path.relpath(str(p), str(root)))
    return str(rel).replace("\\", "/")


def _count_lines(text: str) -> int:
    if not text:
        return 0
    n = text.count("\n")
    return n if text.endswith("\n") else n + 1


class Store:
    """代码库的本地索引库。

    构造时不建库文件（懒连接），build() 才真正落地 SQLite，
    这样 `Store(root, db)` 可以随便探路径而不产生垃圾文件。
    """

    def __init__(self, root: Path, db: Path):
        self.root = Path(root).resolve()
        self.db_path = Path(db)
        self._conn: sqlite3.Connection | None = None
        self._fts_ready = False

    # ------------------------------------------------------------------ 连接
    def _connect(self) -> sqlite3.Connection:
        if self._conn is not None:
            return self._conn
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self.db_path), timeout=30.0)
        conn.row_factory = sqlite3.Row
        conn.executescript(_SCHEMA)
        try:
            conn.executescript(_FTS_SCHEMA)
            self._fts_ready = True
        except sqlite3.OperationalError:
            # 极少数 Python 构建没带 FTS5；降级为纯 LIKE 搜索，功能不丢
            self._fts_ready = False
        conn.execute(
            "INSERT OR REPLACE INTO meta(key, value) VALUES('schema_version', ?)",
            (str(SCHEMA_VERSION),),
        )
        conn.commit()
        self._conn = conn
        return conn

    @property
    def conn(self) -> sqlite3.Connection:
        return self._connect()

    def close(self) -> None:
        if self._conn is not None:
            self._conn.close()
            self._conn = None

    def __enter__(self) -> "Store":
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    # ------------------------------------------------------------------ 索引
    def _read_text(self, p: Path) -> tuple[str, bytes, str] | None:
        """读文件，返回 (text, raw, sha)；二进制或过大返回 None。"""
        try:
            size = p.stat().st_size
        except OSError:
            return None
        if size > MAX_FILE_BYTES:
            return None
        try:
            raw = p.read_bytes()
        except OSError:
            return None
        if is_binary(raw[:4096]):
            return None
        text = raw.decode("utf-8", "replace")
        return text, raw, _sha1(raw)

    def build(self, max_files: int = 20000, force: bool = False) -> dict:
        """增量建立 / 更新索引。

        返回 {"files","symbols","bytes","indexed","skipped","elapsed_ms","db_bytes"}
        额外附 "removed" / "elapsed_ms" / "db" 供调试，不改变契约字段语义。
        """
        t0 = time.perf_counter()
        conn = self._connect()

        # 1) 磁盘侧：路径 -> 文件对象
        disk_paths = walk(self.root, max_files)

        # 2) 库侧：path -> (sha, bytes)
        old: dict[str, tuple[str, int]] = {
            r["path"]: (r["sha"], r["bytes"]) for r in conn.execute("SELECT path, sha, bytes FROM files")
        }

        indexed = 0          # 本次真正重抽符号的文件数
        skipped = 0          # sha 未变、直接跳过
        removed = 0          # 库里残留但磁盘已删
        total_bytes = 0
        total_symbols = 0
        seen: set[str] = set()

        now = time.time()

        for p in disk_paths:
            rel = _rel(self.root, p)
            seen.add(rel)
            info = self._read_text(p)
            if info is None:
                # 读不动 / 二进制 / 超大：从库里清掉，避免留脏记录
                if rel in old:
                    self._drop_file(conn, rel)
                    removed += 1
                continue
            text, raw, sha = info
            nbytes = len(raw)
            total_bytes += nbytes
            lang = lang_of(p.suffix)

            prev = old.get(rel)
            if prev is not None and prev[0] == sha and not force:
                # === 增量快路径：sha 相同，连符号表都不碰 ===
                skipped += 1
                row = conn.execute("SELECT symbols FROM files WHERE path = ?", (rel,)).fetchone()
                total_symbols += int(row["symbols"]) if row else 0
                continue

            # === 需要重抽：新文件或内容变了 ===
            lines = _count_lines(text)
            if prev is not None:
                conn.execute("DELETE FROM symbols WHERE path = ?", (rel,))
                conn.execute("DELETE FROM imports WHERE path = ?", (rel,))
            syms = extract_symbols(text, lang)
            conn.executemany(
                "INSERT OR REPLACE INTO symbols(path, name, line) VALUES(?,?,?)",
                [(rel, s["name"], int(s["line"])) for s in syms],
            )
            imps = self._imports_safe(text, lang)
            if imps:
                conn.executemany(
                    "INSERT OR REPLACE INTO imports(path, raw) VALUES(?,?)",
                    [(rel, str(x)) for x in imps],
                )
            conn.execute(
                "INSERT OR REPLACE INTO files(path, sha, lang, bytes, lines, symbols, mtime, indexed) "
                "VALUES(?,?,?,?,?,?,?,?)",
                (rel, sha, lang, nbytes, lines, len(syms), p.stat().st_mtime, now),
            )
            indexed += 1
            total_symbols += len(syms)

        # 3) 清理磁盘上已消失的文件
        for rel in set(old) - seen:
            self._drop_file(conn, rel)
            removed += 1

        # 4) 只有变更过才重建 FTS，全量扫描很便宜但没必要每次做
        if indexed or removed:
            self._rebuild_fts(conn)

        conn.commit()

        db_bytes = 0
        for suffix in ("", "-wal", "-shm"):
            fp = Path(str(self.db_path) + suffix)
            try:
                if fp.exists():
                    db_bytes += fp.stat().st_size
            except OSError:
                pass

        elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
        return {
            "files": len(seen),
            "symbols": total_symbols,
            "bytes": total_bytes,
            "indexed": indexed,
            "skipped": skipped,
            "removed": removed,
            "elapsed_ms": elapsed_ms,
            "db_bytes": db_bytes,
            "db": str(self.db_path),
        }

    # ------------------------------------------------------------------ 内部
    @staticmethod
    def _imports_safe(text: str, lang: str) -> list[str]:
        """import 抽取：用已读进内存的 text，不二次读盘。

        graph.py 还没落地时退化到本模块自带的 extract_imports。
        这样 imports 表永远不会有数据缺口 —— 上层 deps 不会"跑了个空"。
        """
        if lang == "doc" or not text:
            return []
        try:
            from . import graph  # 有真实现就用它

            fn = getattr(graph, "extract_imports", None)
            if callable(fn):
                got = list(fn(text, lang))
                if got:
                    return got
        except Exception:
            pass
        try:
            return extract_imports(text, lang)
        except Exception:
            return []

    @staticmethod
    def _drop_file(conn: sqlite3.Connection, rel: str) -> None:
        """三张表一起清：files / symbols / imports（FTS 随全量重建处理）。"""
        conn.execute("DELETE FROM files WHERE path = ?", (rel,))
        conn.execute("DELETE FROM symbols WHERE path = ?", (rel,))
        conn.execute("DELETE FROM imports WHERE path = ?", (rel,))

    def _rebuild_fts(self, conn: sqlite3.Connection) -> None:
        if not self._fts_ready:
            return
        conn.execute("DELETE FROM fts")
        rows = conn.execute("SELECT path, bytes FROM files ORDER BY path").fetchall()
        batch: list[tuple[str, str]] = []
        for r in rows:
            rel = r["path"]
            p = self.root / rel
            try:
                if p.stat().st_size > MAX_FILE_BYTES:
                    continue
                raw = p.read_bytes()
            except OSError:
                continue
            if is_binary(raw[:4096]):
                continue
            batch.append((rel, raw.decode("utf-8", "replace")))
        conn.executemany("INSERT INTO fts(path, body) VALUES(?,?)", batch)

    # ------------------------------------------------------------------ 查询
    def stats(self) -> dict:
        """库的统计信息，不扫磁盘。"""
        conn = self._connect()
        files = conn.execute("SELECT COUNT(*) c FROM files").fetchone()["c"]
        symbols = conn.execute("SELECT COUNT(*) c FROM symbols").fetchone()["c"]
        total_bytes = conn.execute("SELECT COALESCE(SUM(bytes),0) s FROM files").fetchone()["s"]
        langs = {
            r["lang"]: r["c"]
            for r in conn.execute("SELECT lang, COUNT(*) c FROM files GROUP BY lang ORDER BY c DESC")
        }
        db_bytes = 0
        for suffix in ("", "-wal", "-shm"):
            fp = Path(str(self.db_path) + suffix)
            try:
                if fp.exists():
                    db_bytes += fp.stat().st_size
            except OSError:
                pass
        return {
            "root": str(self.root),
            "db": str(self.db_path),
            "files": files,
            "symbols": symbols,
            "bytes": total_bytes,
            "db_bytes": db_bytes,
            "langs": langs,
            "fts": self._fts_ready,
        }

    # 下面几个是给 graph.py / cmd.py 用的便捷访问器 -------------------------
    def get_file(self, path: str) -> sqlite3.Row | None:
        return self.conn.execute("SELECT * FROM files WHERE path = ?", (path,)).fetchone()

    def preview(self, path: str, start: int, count: int) -> list[str]:
        """取文件某几行的原始文本（1 基行号），供 anchor_not_found 的候选提供上下文。

        只读这么多行、不缓存整文件 —— not_found 是异常路径，不该有重开销。
        """
        want_lo = max(1, int(start))
        want_hi = want_lo + max(0, int(count)) - 1
        out: list[str] = []
        try:
            with open(self.root / path, "r", encoding="utf-8", errors="replace") as fh:
                for i, line in enumerate(fh, 1):
                    if i < want_lo:
                        continue
                    if i > want_hi:
                        break
                    out.append(line.rstrip("\r\n"))
        except OSError:
            return []
        return out

    def file_shas(self) -> dict[str, str]:
        return {r["path"]: r["sha"] for r in self.conn.execute("SELECT path, sha FROM files")}

    def symbol_lines(self, path: str, name: str) -> list[int]:
        """精确（大小写敏感）查某个文件里名字完全等于 name 的行号。"""
        rows = self.conn.execute(
            "SELECT line FROM symbols WHERE path = ? AND \"name\" = ? ORDER BY line",
            (path, name),
        ).fetchall()
        return [int(r["line"]) for r in rows]

    def symbols_of(self, path: str) -> list[tuple[str, int]]:
        rows = self.conn.execute(
            "SELECT name, line FROM symbols WHERE path = ? ORDER BY line, name", (path,)
        ).fetchall()
        return [(r["name"], int(r["line"])) for r in rows]
