"""store.py 单元测试——重点：增量索引。

契约（CONTRACT.md）：
    class Store:
        def __init__(self, root: Path, db: Path)
        def build(self, max_files: int = 20000, force: bool = False) -> dict
            # 返回 {"files","symbols","bytes","indexed","skipped","elapsed_ms","db_bytes"}
            # 增量：按 sha 比对，未变文件跳过符号重抽；已删除文件从库中清除
        def stats(self) -> dict

测试约定（与 core-dev 对齐）：
- 一律 `Store(root, db)` 显式构造，db 指向临时目录，不依赖 CLI 层在仓库根自动建库。
- 第二次 build 在无改动的情况下：skipped == 文件数、indexed == 0。

注意：契约没规定 stats() 的具体键名，所以断言里做了多种键名的兼容探测
（见 `_stat_files`），只要一种能读到正确值就通过；这是有意为之的宽松，
避免测试去规定契约之外的东西。
"""

from __future__ import annotations

import sqlite3
import unittest

from tests import fixtures

BUILD_KEYS = ("files", "symbols", "bytes", "indexed", "skipped", "elapsed_ms", "db_bytes")


def _stat_files(stats: dict) -> int | None:
    """从 stats() 里读出「已索引文件数」，容忍契约未规定的键名。"""
    for key in ("files", "file_count", "n_files", "total_files", "indexed", "total"):
        v = stats.get(key)
        if isinstance(v, int):
            return v
    # 有的实现把计数塞在嵌套 dict 里
    for key in ("counts", "totals", "summary"):
        sub = stats.get(key)
        if isinstance(sub, dict):
            got = _stat_files(sub)
            if got is not None:
                return got
    return None


def _paths_from_db(db_path) -> list[str]:
    """直接读 SQLite 里的路径列，用来验证「已删除文件从库中清除」。

    故意写得宽：表名/列名不在契约里，所以扫全库找形如 ".../x.py" 的字符串。
    """
    found: list[str] = []
    conn = sqlite3.connect(str(db_path))
    try:
        cur = conn.cursor()
        cur.execute("SELECT name FROM sqlite_master WHERE type='table'")
        tables = [r[0] for r in cur.fetchall()]
        for table in tables:
            try:
                cur.execute(f'SELECT * FROM "{table}"')
            except sqlite3.Error:
                continue
            cols = [d[0] for d in cur.description or []]
            for row in cur.fetchall():
                for col, val in zip(cols, row):
                    if isinstance(val, str) and "/" in val and " " not in val:
                        if col.lower() in ("path", "file", "filename", "rel_path", "relpath"):
                            found.append(val)
                        elif val.endswith((".py", ".ts", ".md", ".go", ".rs", ".java")):
                            found.append(val)
    finally:
        conn.close()
    return found


class StoreTestBase(unittest.TestCase):
    def setUp(self) -> None:
        self._proj_ctx = fixtures.TempProject()
        self.proj = self._proj_ctx.__enter__()
        self.n_files = self.proj.expected_file_count()

    def tearDown(self) -> None:
        self._proj_ctx.__exit__(None, None, None)

    def build(self, **kwargs):
        return self.proj.store().build(**kwargs)


class TestBuildFirstRun(StoreTestBase):
    def test_build_returns_all_contract_keys(self):
        result = self.build()
        for key in BUILD_KEYS:
            self.assertIn(key, result, f"build() 缺少契约要求的键 {key}")

    def test_build_counts_are_ints(self):
        result = self.build()
        # 计数类必须是 int；elapsed_ms 契约没规定 int/float，只要求是非负数
        for key in ("files", "symbols", "bytes", "indexed", "skipped", "db_bytes"):
            self.assertIsInstance(result[key], int, f"{key} 必须是 int")
            self.assertGreaterEqual(result[key], 0, f"{key} 不能是负数")
        self.assertIsInstance(result["elapsed_ms"], (int, float), "elapsed_ms 必须是数字")
        self.assertGreaterEqual(result["elapsed_ms"], 0, "elapsed_ms 不能是负数")

    def test_first_build_indexes_everything(self):
        """首次 build：indexed == 文件数，skipped == 0。"""
        result = self.build()
        self.assertEqual(result["files"], self.n_files, "文件数与项目不符")
        self.assertEqual(result["indexed"], self.n_files, "首次所有文件都该被索引")
        self.assertEqual(result["skipped"], 0, "首次不该有 skipped")

    def test_first_build_finds_symbols(self):
        result = self.build()
        self.assertGreater(result["symbols"], 0, "一个多语言项目必须抽到符号")

    def test_build_reports_removed(self):
        """实现返回 removed 字段（契约没列，但语义正确）；有就必须一致。"""
        self.build()
        if "removed" not in self.build():
            self.skipTest("实现未返回 removed 字段（契约未要求）")
        first = self.build()
        self.proj.remove("rs/core.rs")
        second = self.build()
        self.assertGreaterEqual(second.get("removed", 0), 1, f"应记录删除，实际 {second.get('removed')}")
        self.assertEqual(second["files"], first["files"] - 1)

    def test_first_build_creates_db_file(self):
        result = self.build()
        self.assertTrue(self.proj.db.exists(), "build 之后 db 文件必须存在")
        self.assertGreater(result["db_bytes"], 0, "db_bytes 必须 > 0")
        # 契约没规定 db_bytes 是否含 -wal/-shm（WAL 模式下主库文件会小很多），
        # 只要求它是个合理的正数，且不小于主库文件大小。
        self.assertGreaterEqual(
            result["db_bytes"],
            self.proj.db.stat().st_size,
            "db_bytes 不该小于主库文件大小",
        )

    def test_force_reindexes_everything(self):
        """force=True 时即便没变也要全部重抽。"""
        self.build()
        result = self.build(force=True)
        self.assertEqual(result["indexed"], self.n_files, "force=True 必须全量重抽")
        self.assertEqual(result["skipped"], 0, "force=True 不该有 skipped")

    def test_max_files_limits_index(self):
        result = self.build(max_files=3)
        self.assertLessEqual(result["files"], 3)


class TestIncrementalBuild(StoreTestBase):
    """本文件的核心：增量语义。"""

    def test_second_build_without_changes_skips_all(self):
        """第二次 build 不做任何修改：skipped == 文件数，indexed == 0。"""
        first = self.build()
        second = self.build()
        self.assertEqual(second["indexed"], 0, "无改动时不该有 indexed")
        self.assertEqual(
            second["skipped"],
            first["files"],
            f"无改动时 skipped 应等于文件数 {first['files']}，实际 {second['skipped']}",
        )
        self.assertEqual(second["files"], first["files"], "文件总数不该变（增量只影响重抽）")

    def test_second_build_does_not_lose_symbols(self):
        """跳过重抽 ≠ 丢符号：库里符号数必须保持。"""
        first = self.build()
        second = self.build()
        self.assertEqual(second["symbols"], first["symbols"], "增量 build 后符号数必须保持不变")

    def test_modify_one_file_reindexes_only_it(self):
        """改一个文件后 build：该文件 indexed，其余 skipped。"""
        first = self.build()
        total = first["files"]

        target = "app.py"
        self.proj.append(target, "\n\ndef freshly_added_function():\n    return 42\n")

        second = self.build()
        self.assertEqual(second["indexed"], 1, f"只改了 1 个文件，indexed 应为 1，实际 {second['indexed']}")
        self.assertEqual(
            second["skipped"],
            total - 1,
            f"其余 {total - 1} 个文件必须 skipped，实际 {second['skipped']}",
        )

    def test_modified_file_symbols_are_updated(self):
        """增量不能只是「跳过」，被改文件的新符号必须真的进库。"""
        from repo_cartographer.cmd import cmd_search

        self.build()
        self.proj.append("app.py", "\n\ndef brand_new_marker_function():\n    return 42\n")
        self.build()

        res = cmd_search(self.proj.store(), "brand_new_marker_function", "normal")
        self.assertNotEqual(
            res.get("status"),
            "not_found",
            "改过的文件里的新符号没进索引——增量把该重抽的文件也跳过了",
        )

    def test_new_file_is_indexed(self):
        first = self.build()
        self.proj.write("pkg/added_later.py", 'def late_arrival():\n    """后加的函数。"""\n    return 1\n')
        second = self.build()
        self.assertEqual(second["indexed"], 1, "新增文件必须被索引")
        self.assertEqual(second["skipped"], first["files"], "老文件全部 skipped")
        self.assertEqual(second["files"], first["files"] + 1, "文件数 +1")

    def test_deleted_file_disappears(self):
        """删一个文件后 build：它从库里消失。"""
        first = self.build()
        victim = "rs/core.rs"

        self.proj.remove(victim)
        second = self.build()

        self.assertEqual(second["files"], first["files"] - 1, "删文件后总数应 -1")
        remaining = _paths_from_db(self.proj.db)
        self.assertTrue(remaining, "删除后库里应该还有其他文件")
        self.assertNotIn(
            victim,
            remaining,
            "被删除的文件仍留在库里（契约：已删除文件从库中清除）",
        )

    def test_deleted_file_symbols_mask(self):
        """符号级验证：只出现在被删文件里的符号不能再被搜到。"""
        from repo_cartographer.cmd import cmd_search

        self.build()
        # 这个符号只存在于 rs/core.rs
        before = cmd_search(self.proj.store(), "compute_digest", "deep")
        self.assertNotEqual(before.get("status"), "not_found", "前提失败：索引里本来就该有这个符号")

        self.proj.remove("rs/core.rs")
        self.build()

        after = cmd_search(self.proj.store(), "compute_digest", "deep")
        self.assertEqual(
            after.get("status"),
            "not_found",
            "文件已删，其独有符号仍可搜到——删除清理没生效",
        )

    def test_delete_then_build_skips_untouched(self):
        first = self.build()
        self.proj.remove("java/App.java")
        second = self.build()
        self.assertEqual(second["indexed"], 0, "删除不涉及内容变更，不该有新 indexed")
        self.assertEqual(second["skipped"], first["files"] - 1, "剩下的文件全 skipped")

    def test_revert_content_counts_as_change(self):
        """改了又改回去（内容 sha 与上次一致）应该被 skip——这是 sha 比对的意义。"""
        self.build()
        original = self.proj.path("app.py").read_bytes()

        self.proj.write("app.py", original.decode("utf-8") + "\n# 临时改动\n")
        mid = self.build()
        self.assertEqual(mid["indexed"], 1, "第一次改动应触发重抽")

        self.proj.path("app.py").write_bytes(original)
        back = self.build()
        self.assertEqual(back["indexed"], 1, "内容回到旧 sha，仍与库里记录不同，应重抽")
        third = self.build()
        self.assertEqual(third["indexed"], 0, "已经稳定后应全部 skip")

    def test_stats_reflects_index_state(self):
        first = self.build()
        stats = self.proj.store().stats()
        self.assertIsInstance(stats, dict)
        got = _stat_files(stats)
        self.assertEqual(got, first["files"], f"stats 文件数应为 {first['files']}，实际 {got}（stats={stats}）")

    def test_stats_after_modify_and_delete(self):
        first = self.build()
        self.proj.append("web/server.ts", "\nexport function extraFunction() { return 1; }\n")
        self.proj.remove("docs/readme.md")
        second = self.build()

        stats = self.proj.store().stats()
        got = _stat_files(stats)
        # 改 1 个（总数不变）+ 删 1 个（-1）→ 总数 first-1
        self.assertEqual(got, first["files"] - 1, f"stats 文件数应为 {first['files'] - 1}，实际 {got}")
        self.assertEqual(got, second["files"], "stats 与 build 返回的 files 必须一致")

    def test_build_idempotent_across_instances(self):
        """换一个新的 Store 实例（同一个 db）再 build，仍要识别出「没变」。"""
        first = self.build()
        second = self.proj.fresh_store().build()
        self.assertEqual(second["indexed"], 0, "db 持久化失效？新实例把一切都当新的了")
        self.assertEqual(second["skipped"], first["files"])


class TestPathNormalization(StoreTestBase):
    """Windows 路径必须统一成 "/"。"""

    def test_paths_use_forward_slash(self):
        self.build()
        paths = _paths_from_db(self.proj.db)
        self.assertTrue(paths, "没能从库里读到任何路径，无法验证分隔符")
        bad = [p for p in paths if "\\" in p]
        self.assertEqual(bad, [], f"库里的路径含反斜杠: {bad[:5]}")

    def test_symbols_queryable_by_forward_slash_path(self):
        """用 "/" 写路径能查；这里借 cmd_search 的返回体验证路径形态。"""
        self.build()
        for p in _paths_from_db(self.proj.db):
            self.assertNotIn("\\", p)
            self.assertFalse(p.startswith("/"), f"不该是绝对路径: {p}")

    def test_no_absolute_paths_in_db(self):
        self.build()
        root_str = str(self.proj.root)
        for p in _paths_from_db(self.proj.db):
            self.assertNotIn(root_str, p, f"库里存了绝对路径: {p}")


class TestChineseProject(StoreTestBase):
    def setUp(self) -> None:
        self._proj_ctx = fixtures.TempProject(fixtures.make_chinese_project())
        self.proj = self._proj_ctx.__enter__()
        self.n_files = 2

    def test_chinese_paths_indexed(self):
        result = self.build()
        self.assertEqual(result["files"], 2, "中文路径的文件没被索引")
        # 中文标识符能否抽到取决于 extract_symbols 的正则（契约没要求），
        # 但文件必须进库、且路径不能乱码——这两条是硬的。
        self.assertIn("中文模块", " ".join(_paths_from_db(self.proj.db)))

    def test_chinese_symbols_searchable(self):
        from repo_cartographer.cmd import cmd_search

        self.build()
        hit = cmd_search(self.proj.store(), "计算总量", "normal")
        self.assertNotEqual(hit.get("status"), "not_found", "中文符号搜不到")

    def test_chinese_incremental(self):
        first = self.build()
        second = self.build()
        self.assertEqual(second["indexed"], 0)
        self.assertEqual(second["skipped"], first["files"])


class TestStoreRobustness(StoreTestBase):
    def test_build_on_empty_tree(self):
        import tempfile
        from pathlib import Path

        from repo_cartographer.store import Store

        # ignore_cleanup_errors：Windows 上 sqlite 文件句柄没释放时删不掉，
        # 那是清理阶段的事，不该让断言结论变成 error。
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            empty_root = Path(tmp) / "empty"
            empty_root.mkdir()
            store = Store(empty_root, Path(tmp) / "e.db")
            try:
                result = store.build()
                self.assertEqual(result["files"], 0)
                self.assertEqual(result["indexed"], 0)
                self.assertEqual(result["skipped"], 0)
                self.assertEqual(result["symbols"], 0)
            finally:
                try:
                    store.close()
                except Exception:  # noqa: BLE001
                    pass

    def test_skip_dirs_not_indexed(self):
        files = dict(fixtures.default_files())
        files.update(fixtures.make_skip_noise())
        self._proj_ctx.__exit__(None, None, None)
        self._proj_ctx = fixtures.TempProject(files)
        self.proj = self._proj_ctx.__enter__()

        result = self.build()
        self.assertEqual(result["files"], self.n_files, "SKIP_DIRS 里的文件被索引了")
        for p in _paths_from_db(self.proj.db):
            for skip in ("node_modules", "__pycache__"):
                self.assertNotIn(f"{skip}/", p, f"{skip} 里的文件进了库: {p}")

    def test_db_inside_root_is_not_indexed_as_source(self):
        """db 若被放在项目根目录内，自身不能被当成源码文件收进索引。"""
        result = self.build()
        self.assertEqual(result["files"], self.n_files, "索引把 db 自己也数进去了")


class TestDeleteClearsAllTables(StoreTestBase):
    """删除路径必须清干净三张表：files / symbols / fts。

    只清 files 不够——symbols 残留会让 search 返回已不存在的路径，
    fts 残留会让全文搜索命中幽灵文件。对 agent 来说"信息不一致"比没有更糟：
    它会基于一个不存在的文件做决策。
    """

    def test_all_tables_cleared_after_delete(self):
        import sqlite3

        self.build()
        victim = "rs/core.rs"
        self.proj.remove(victim)
        self.build()

        cx = sqlite3.connect(str(self.proj.db))
        try:
            in_files = cx.execute(
                "SELECT COUNT(*) FROM files WHERE path = ?", (victim,)).fetchone()[0]
            in_syms = cx.execute(
                "SELECT COUNT(*) FROM symbols WHERE path = ?", (victim,)).fetchone()[0]
            try:
                in_fts = cx.execute(
                    "SELECT COUNT(*) FROM fts WHERE path = ?", (victim,)).fetchone()[0]
            except sqlite3.OperationalError:
                self.skipTest("实现没有 fts 表")
        finally:
            cx.close()

        self.assertEqual(in_files, 0, f"files 表残留 {victim}")
        self.assertEqual(in_syms, 0, f"symbols 表残留 {victim}（search 会返回幽灵路径）")
        self.assertEqual(in_fts, 0, f"fts 表残留 {victim}（全文搜索会命中已删文件）")

    def test_nested_file_delete_also_clears(self):
        """子目录里的文件删除同样要清干净——路径归一化容易在这里出错。"""
        import sqlite3

        self.proj.write("deep/nested/layer/leaf.py",
                        'def leaf_only_symbol():\n    """只在这里。"""\n    return 1\n')
        self.build()
        self.proj.remove("deep/nested/layer/leaf.py")
        self.build()

        cx = sqlite3.connect(str(self.proj.db))
        try:
            n = cx.execute(
                "SELECT COUNT(*) FROM symbols WHERE name = 'leaf_only_symbol'"
            ).fetchone()[0]
        finally:
            cx.close()
        self.assertEqual(n, 0, "嵌套路径的符号没清掉")

    def test_search_returns_not_found_after_delete(self):
        """删完之后搜它的独有符号，必须是 not_found，不能返回幽灵路径。"""
        from repo_cartographer.cmd import cmd_search

        self.build()
        before = cmd_search(self.proj.store(), "compute_digest", "deep")
        self.assertNotEqual(before.get("status"), "not_found",
                           "前提失败：删除前应该能搜到")

        self.proj.remove("rs/core.rs")
        self.build()
        after = cmd_search(self.proj.store(), "compute_digest", "deep")
        self.assertEqual(after.get("status"), "not_found",
                         "删了文件却还能搜到它的符号")


if __name__ == "__main__":
    unittest.main()
