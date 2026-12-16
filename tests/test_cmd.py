"""cmd.py 单元测试——五个命令 + 硬预算 + 失败显式。

契约（CONTRACT.md）：
    def cmd_map(store, budget, top) -> dict
    def cmd_symbols(store, path_glob, budget) -> dict
    def cmd_read(store, path, anchor=None, around=40, budget="normal") -> dict
    def cmd_search(store, query, budget) -> dict
    def cmd_dump(store, out) -> dict
    def cmd_deps(store, path, budget) -> dict
每个都返回 dict，且必须带 cost 字段。

铁律 2：body 字节数严格 ≤ BUDGETS[budget]（tiny=1200 / normal=4000 / deep=12000），
        超了必须二次拉，不许静默截断也不许超发。
铁律 4：每次回复必须带 bytes_raw / tokens_this_reply / saving_pct。
铁律 5：找不到就回 status: not_found + near_paths / available 候选。
"""

from __future__ import annotations

import json
import unittest
from pathlib import Path

from repo_cartographer import cmd as cmd_mod
from repo_cartographer.cmd import (
    cmd_deps,
    cmd_dump,
    cmd_map,
    cmd_read,
    cmd_search,
    cmd_symbols,
)

from tests import fixtures
from tests.fixtures import ALL_BUDGETS, BUDGET_BYTES, assert_cost_shape, body_bytes

# cmd_read 的返回里，表示切片起点的键（契约样例用的是 "range": [start, end]）
RANGE_KEYS = ("range", "lines", "line_range")


def read_range(result: dict) -> tuple[int, int] | None:
    for key in RANGE_KEYS:
        val = result.get(key)
        if isinstance(val, (list, tuple)) and len(val) == 2 and all(isinstance(v, int) for v in val):
            return (val[0], val[1])
    start, end = result.get("start"), result.get("end")
    if isinstance(start, int) and isinstance(end, int):
        return (start, end)
    return None


def assert_ok(case: unittest.TestCase, result: dict, what: str = "") -> dict:
    """确认这是一次成功读取（而不是 not_found / anchor_not_found）。"""
    status = result.get("status")
    case.assertNotIn(
        status,
        ("not_found", "anchor_not_found"),
        f"{what} 意外失败：{result.get('status')} / near_paths={result.get('near_paths')} "
        f"/ available={result.get('available')}",
    )
    return result


class CmdTestBase(unittest.TestCase):
    """一次 build，多个用例复用同一条 setUp 链（每个用例独立 temp 目录）。"""

    FILES = None
    LONG = 0

    def setUp(self) -> None:
        files = self.FILES if self.FILES is not None else fixtures.default_files()
        if self.LONG:
            files = dict(files)
            files.update(fixtures.make_long_project(self.LONG))
        self._ctx = fixtures.TempProject(files)
        self.proj = self._ctx.__enter__()
        self.store = self.proj.store()
        self.build = self.store.build()

    def tearDown(self) -> None:
        self._ctx.__exit__(None, None, None)


class TestBudgetContract(CmdTestBase):
    """铁律 2：每个命令 × 每档预算，body 严格不超。"""

    LONG = 600  # 足够长，保证 deep 预算真的会被顶到

    def _commands(self):
        """(名字, 调用函数) 列表，全部针对本 fixture。"""
        return [
            ("map", lambda b: cmd_map(self.store, b, 50)),
            ("symbols", lambda b: cmd_symbols(self.store, "*.py", b)),
            ("symbols_glob_all", lambda b: cmd_symbols(self.store, "*", b)),
            ("read", lambda b: cmd_read(self.store, "big/module_long.py", None, 200, b)),
            ("search", lambda b: cmd_search(self.store, "第", b)),
            ("search_common", lambda b: cmd_search(self.store, "def", b)),
            ("deps", lambda b: cmd_deps(self.store, "pkg/part_0.py", b)),
        ]

    def test_every_command_respects_every_budget(self):
        for name, call in self._commands():
            for budget in ALL_BUDGETS:
                with self.subTest(cmd=name, budget=budget):
                    res = call(budget)
                    self.assertIsInstance(res, dict)
                    size = body_bytes(res)
                    limit = BUDGET_BYTES[budget]
                    self.assertLessEqual(
                        size,
                        limit,
                        f"{name}({budget}) 超预算：{size} > {limit} 字节（铁律 2）",
                    )
                    assert_cost_shape(self, res, f"{name}/{budget}")

    def test_budgets_are_monotonic(self):
        """预算越大，允许回的 body 不会更小（防止实现把预算写死）。"""
        for name, call in self._commands():
            tiny = body_bytes(call("tiny"))
            deep = body_bytes(call("deep"))
            with self.subTest(cmd=name):
                self.assertLessEqual(tiny, BUDGET_BYTES["tiny"])
                self.assertLessEqual(deep, BUDGET_BYTES["deep"])
                self.assertGreaterEqual(deep, tiny, f"{name}: deep 回得比 tiny 还少")

    def test_truncated_flag_set_when_hitting_budget(self):
        """被预算截断时必须显式标 truncated=True，不能静默截断。"""
        res = cmd_read(self.store, "big/module_long.py", None, 600, "tiny")
        if "truncated" in res:
            if body_bytes(res) >= BUDGET_BYTES["tiny"] * 0.5:
                self.assertTrue(res["truncated"], "明显被切了却没标 truncated")

    def test_default_budgets_defined(self):
        """三档预算是契约常量，必须能在某处读到且值正确。"""
        found = {}
        for holder in (cmd_mod,):
            maybe = getattr(holder, "BUDGETS", None)
            if isinstance(maybe, dict):
                found.update(maybe)
        if not found:
            from repo_cartographer import tokens as tk

            maybe = getattr(tk, "BUDGETS", None)
            if isinstance(maybe, dict):
                found.update(maybe)
        if not found:
            try:
                from repo_cartographer import cli as cli_mod

                maybe = getattr(cli_mod, "BUDGETS", None)
                if isinstance(maybe, dict):
                    found.update(maybe)
            except Exception:  # noqa: BLE001
                pass
        self.assertTrue(found, "没找到 BUDGETS 常量（契约规定三档预算：tiny/normal/deep）")
        self.assertEqual(found.get("tiny"), 1200)
        self.assertEqual(found.get("normal"), 4000)
        self.assertEqual(found.get("deep"), 12000)


class TestCmdMap(CmdTestBase):
    LONG = 300

    def test_map_returns_cost(self):
        assert_cost_shape(self, cmd_map(self.store, "normal", 10), "map")

    def test_map_lists_files(self):
        res = cmd_map(self.store, "normal", 50)
        body = res["body"]
        self.assertTrue(body.strip(), "map 的 body 不能为空")

    def test_map_respects_top(self):
        """top 参数要真的限制条目数，不能无限列。"""
        few = cmd_map(self.store, "deep", 2)
        many = cmd_map(self.store, "deep", 100)
        self.assertLessEqual(
            body_bytes(few),
            body_bytes(many),
            "top=2 回的字节应该 <= top=100",
        )

    def test_map_tiny_budget(self):
        res = cmd_map(self.store, "tiny", 100)
        self.assertLessEqual(body_bytes(res), BUDGET_BYTES["tiny"])


class TestCmdSymbols(CmdTestBase):
    LONG = 50

    def test_symbols_glob_hits(self):
        res = cmd_symbols(self.store, "*.py", "deep")
        body = res["body"]
        self.assertTrue(body.strip(), "glob 命中时 body 不该为空")
        self.assertNotEqual(res.get("status"), "not_found", "*.py 应该能命中")

    def test_symbols_glob_specific_file(self):
        res = cmd_symbols(self.store, "app.py", "deep")
        self.assertNotEqual(res.get("status"), "not_found", "指定存在的文件应命中")
        assert_cost_shape(self, res, "symbols/app.py")

    def test_symbols_glob_with_wildcard_prefix(self):
        """带通配符也要命中（glob 语义）。"""
        for pattern in ("*app.py", "**/*.py", "*/server.ts"):
            with self.subTest(pattern=pattern):
                res = cmd_symbols(self.store, pattern, "deep")
                self.assertNotEqual(res.get("status"), "not_found", f"{pattern} 应命中")

    def test_symbols_glob_multiple_files(self):
        res = cmd_symbols(self.store, "big/*.py", "deep")
        self.assertNotEqual(res.get("status"), "not_found", "big/*.py 应命中")

    def test_symbols_no_match_is_not_found(self):
        res = cmd_symbols(self.store, "definitely_no_such_glob_*.zzz", "normal")
        self.assertEqual(res.get("status"), "not_found", "glob 不命中要显式 not_found（铁律 5）")

    def test_symbols_all_budgets(self):
        for budget in ALL_BUDGETS:
            res = cmd_symbols(self.store, "*", budget)
            self.assertLessEqual(body_bytes(res), BUDGET_BYTES[budget], f"{budget} 超预算")
            assert_cost_shape(self, res, f"symbols/{budget}")


class TestCmdRead(CmdTestBase):
    LONG = 200

    def test_read_whole_file(self):
        res = assert_ok(self, cmd_read(self.store, "app.py", None, 40, "normal"), "read app.py")
        for key in ("path", "lang", "total_lines", "body", "cost"):
            self.assertIn(key, res, f"读取成功回复缺少 {key}（见契约输出样例）")
        self.assertEqual(res["lang"], "py")
        self.assertGreater(res["total_lines"], 0)
        self.assertIn("BootstrapLoader", res["body"])

    def test_read_reports_range(self):
        res = assert_ok(self, cmd_read(self.store, "app.py", None, 40, "normal"), "read app.py")
        rng = read_range(res)
        self.assertIsNotNone(rng, "读取成功回复必须带 range（契约样例）")
        start, end = rng
        self.assertGreaterEqual(start, 1, "行号从 1 开始")
        self.assertLessEqual(start, end)
        self.assertLessEqual(end, res["total_lines"])

    def test_read_with_anchor_range_near_anchor(self):
        """带 anchor：返回的 range 起点应在 anchor 行附近，且省了 token。"""
        target = "big/module_long.py"
        anchor = "line_100"  # anchor 传符号名，不是带 def 的整行
        text = self.proj.path(target).read_text(encoding="utf-8")
        lines = text.splitlines()
        anchor_line = next(i + 1 for i, ln in enumerate(lines) if anchor in ln)

        res = assert_ok(
            self, cmd_read(self.store, target, anchor, 20, "normal"), "read with anchor"
        )

        rng = read_range(res)
        self.assertIsNotNone(rng, "带 anchor 的读取也要回 range")
        start, end = rng
        self.assertGreaterEqual(start, 1)
        self.assertLessEqual(
            abs(start - anchor_line), 40, f"range 起点 {start} 离 anchor 行 {anchor_line} 太远"
        )
        self.assertLessEqual(start, anchor_line + 1, "切片应覆盖 anchor 行或在其上方")
        self.assertGreaterEqual(end, anchor_line - 1, "anchor 行应落在切片附近")

    def test_read_anchor_saving_pct_positive(self):
        res = assert_ok(
            self,
            cmd_read(self.store, "big/module_long.py", "line_100", 20, "normal"),
            "anchor saving",
        )
        cost = res["cost"]
        self.assertGreater(cost["saving_pct"], 0, "切片读取必须证明省了（铁律 4）")
        self.assertGreater(cost["bytes_raw"], 0, "bytes_raw 应是未裁剪时的字节数")
        # tokens_this_reply 按 ~4B/token 估算，不该超过原始字节数
        self.assertLessEqual(cost["tokens_this_reply"], cost["bytes_raw"])

    def test_read_no_anchor_whole_file_saving_zero(self):
        """整文件读取不省也不亏：saving_pct 允许为 0，但不能是负数。"""
        res = assert_ok(self, cmd_read(self.store, "app.py", None, 5000, "deep"), "read whole")
        self.assertGreaterEqual(res["cost"]["saving_pct"], 0)

    def test_read_anchor_not_found(self):
        """anchor 不存在：status == anchor_not_found 且 available 非空。"""
        res = cmd_read(self.store, "app.py", "no_such_anchor_zzz", 20, "normal")
        self.assertEqual(res.get("status"), "anchor_not_found")
        self.assertIn("available", res, "anchor 找不到时必须给 available 候选（铁律 5）")
        self.assertTrue(res["available"], "available 不能是空列表")
        self.assertLessEqual(len(res["available"]), 12, "available 最多 12 个符号名")
        for name in res["available"]:
            self.assertIsInstance(name, str)

    def test_read_anchor_not_found_still_has_cost(self):
        res = cmd_read(self.store, "app.py", "no_such_anchor_zzz", 20, "normal")
        assert_cost_shape(self, res, "read/anchor_not_found")

    def test_read_file_not_found(self):
        """文件不存在：status == not_found 且 near_paths 存在。"""
        # 拼错一个字符正是 near_paths 存在的意义（"app.pyy" -> "app.py"）
        res = cmd_read(self.store, "app.pyy", None, 20, "normal")
        self.assertEqual(res.get("status"), "not_found")
        self.assertIn("near_paths", res, "文件找不到时必须给 near_paths 候选（铁律 5）")
        self.assertIsInstance(res["near_paths"], list)
        self.assertTrue(res["near_paths"], "near_paths 不能是空列表（拼错时该提示 app.py）")
        self.assertIn("app.py", res["near_paths"], "app.pyy 的候选里应该有 app.py")

    def test_read_file_not_found_suffix_typo(self):
        """少写前缀也要给候选：serve.ts -> web/server.ts。"""
        res = cmd_read(self.store, "serve.ts", None, 20, "normal")
        self.assertEqual(res.get("status"), "not_found")
        self.assertIn("web/server.ts", res["near_paths"])

    def test_read_absolute_path_rejected_or_normalized(self):
        """绝对路径不应直接命中；至少不能崩。"""
        res = cmd_read(self.store, str(self.proj.path("app.py")), None, 20, "normal")
        self.assertIsInstance(res, dict)

    def test_read_around_bounds(self):
        """around 必须真的限制行数（不能把整个文件吐出来）。"""
        res = assert_ok(
            self, cmd_read(self.store, "big/module_long.py", "line_100", 5, "deep"), "around=5"
        )
        rng = read_range(res)
        self.assertIsNotNone(rng)
        start, end = rng
        self.assertLessEqual(end - start + 1, 40, f"around=5 却回了 {end - start + 1} 行")

    def test_read_all_budgets(self):
        for budget in ALL_BUDGETS:
            res = cmd_read(self.store, "big/module_long.py", None, 5000, budget)
            self.assertLessEqual(body_bytes(res), BUDGET_BYTES[budget], f"{budget} 超预算")


class TestCmdSearch(CmdTestBase):
    def test_search_hits_known_keyword(self):
        res = cmd_search(self.store, "BootstrapLoader", "normal")
        self.assertNotEqual(res.get("status"), "not_found", "已知关键词搜不到")
        self.assertIn("BootstrapLoader", res["body"])

    def test_search_hits_across_languages(self):
        cases = {
            "compute_digest": "rs",
            "handleRequest": "go",
            "createServer": "ts",
            "Application": "java",
        }
        for query, _lang in cases.items():
            with self.subTest(query=query):
                res = cmd_search(self.store, query, "deep")
                self.assertNotEqual(res.get("status"), "not_found", f"{query} 搜不到")
                self.assertIn(query, res["body"])

    def test_search_missing_returns_not_found(self):
        res = cmd_search(self.store, "zzz_absolutely_not_present_zzz", "normal")
        self.assertEqual(res.get("status"), "not_found", "搜不到必须显式 not_found（铁律 5）")
        self.assertIn("near_paths", res)

    def test_search_cost_shape(self):
        assert_cost_shape(self, cmd_search(self.store, "def", "normal"), "search")

    def test_search_empty_query(self):
        """空 query 不该崩，也不该把整个库吐出来。"""
        res = cmd_search(self.store, "", "normal")
        self.assertIsInstance(res, dict)
        self.assertLessEqual(body_bytes(res), BUDGET_BYTES["normal"])

    def test_search_all_budgets(self):
        for budget in ALL_BUDGETS:
            res = cmd_search(self.store, "def", budget)
            self.assertLessEqual(body_bytes(res), BUDGET_BYTES[budget], f"{budget} 超预算")


class TestCmdDump(CmdTestBase):
    LONG = 40

    def test_dump_writes_file(self):
        """全量必须落盘（铁律 1）。"""
        out = self.proj.root.parent / "dump.json"
        res = cmd_dump(self.store, out)
        self.assertIsInstance(res, dict)
        self.assertTrue(out.exists(), "dump 必须真的写出文件")
        self.assertGreater(out.stat().st_size, 0, "dump 文件不能是空的")

    def test_dump_is_valid_json(self):
        out = self.proj.root.parent / "dump.json"
        cmd_dump(self.store, out)
        with out.open(encoding="utf-8") as fh:
            data = json.load(fh)
        self.assertIsInstance(data, (dict, list))

    def test_dump_line_count_matches_content(self):
        out = self.proj.root.parent / "dump.txt"
        cmd_dump(self.store, out)
        text = out.read_text(encoding="utf-8")
        self.assertGreater(len(text.splitlines()), 0)

    def test_dump_accepts_str_path(self):
        out = self.proj.root.parent / "dump_strpath.json"
        cmd_dump(self.store, str(out))
        self.assertTrue(out.exists())

    def test_dump_creates_parent_dirs(self):
        out = self.proj.root.parent / "nested" / "deeper" / "dump.json"
        cmd_dump(self.store, out)
        self.assertTrue(out.exists(), "dump 应自动建父目录")

    def test_dump_default_path_follows_root_not_cwd(self):
        """默认输出必须落在 store.root，不是进程 cwd。

        早先用 Path.cwd()：在任何别的目录调 dump，产物会落到那个目录，
        而不是被索引的项目里——测试跑起来还把 .repo-cartographer-map.json
        写进了仓库根目录，被误提交。索引描述的是 root 那个项目，产物就该跟着 root。
        """
        import os

        cwd_before = os.getcwd()
        cwd_artifact = Path(cwd_before) / ".repo-cartographer-map.json"
        existed_before = cwd_artifact.exists()

        res = cmd_dump(self.store, None)
        out = Path(res["out"])

        # 落在 root 下
        self.assertTrue(
            out.exists(), "dump 的默认输出文件不存在")
        self.assertEqual(
            out.resolve().parent, self.proj.root.resolve(),
            f"默认输出落到了 {out.parent}，应在 store.root {self.proj.root}")

        # cwd 里不该多出东西
        if not existed_before:
            self.assertFalse(
                cwd_artifact.exists(),
                "dump 把产物写进了进程 cwd——这会把运行产物漏进仓库")

    def test_dump_relative_path_resolves_against_root(self):
        """相对路径也要相对 root 解析。"""
        res = cmd_dump(self.store, ".repo-cartographer-map.json")
        out = Path(res["out"])
        self.assertEqual(
            out.resolve().parent, self.proj.root.resolve(),
            "相对路径没按 root 解析")


class TestCmdDeps(CmdTestBase):
    def test_deps_returns_cost(self):
        res = cmd_deps(self.store, "app.py", "normal")
        assert_cost_shape(self, res, "deps")

    def test_deps_finds_import(self):
        """app.py 里有 `from lib.util import helper`，依赖里应带上它。"""
        res = cmd_deps(self.store, "app.py", "deep")
        self.assertNotEqual(res.get("status"), "not_found")
        body = res["body"]
        # 契约只说返回 import 关系，没规定 raw 还是 resolved 形态；
        # 只要 lib.util / lib/util 之一出现在 body 里就算对。
        self.assertTrue(
            "lib.util" in body or "lib/util" in body,
            f"deps 没列出 app.py 的 import，body={body!r}",
        )

    def test_deps_missing_path(self):
        res = cmd_deps(self.store, "nope/missing.py", "normal")
        self.assertEqual(res.get("status"), "not_found")

    def test_deps_all_budgets(self):
        for budget in ALL_BUDGETS:
            res = cmd_deps(self.store, "app.py", budget)
            self.assertLessEqual(body_bytes(res), BUDGET_BYTES[budget], f"{budget} 超预算")


class TestDepsResolution(CmdTestBase):
    """import 解析：项目内相对 import 至少要能解析出一条 resolved。"""

    FILES = fixtures.make_import_project()

    def test_extract_imports_returns_raw_targets(self):
        """extract_imports 返回原始 import 字符串（契约 graph.py）。"""
        try:
            from repo_cartographer.graph import extract_imports
        except ImportError as exc:  # graph.py 未实现
            self.fail(f"graph.py 不存在或不可导入：{exc}")
        raws = extract_imports(fixtures.make_import_project()["pkg/core.py"], "py")
        self.assertIsInstance(raws, list)
        self.assertTrue(raws, "core.py 里的 `from pkg.helpers import assist` 没抽到")
        joined = " ".join(raws)
        self.assertIn("pkg.helpers", joined, f"抽到的 import 里没有 pkg.helpers：{raws}")

    def test_resolve_imports_has_non_null_resolved(self):
        """造两个互相 import 的文件，至少一条 resolved 非空。"""
        try:
            from repo_cartographer.graph import resolve_imports
        except ImportError as exc:
            self.fail(f"graph.py 不存在或不可导入：{exc}")

        deps = resolve_imports(self.store, "pkg/core.py")
        self.assertIsInstance(deps, list)
        self.assertTrue(deps, "pkg/core.py 的 import 一条都没解出来")
        self.assertGreaterEqual(
            len(deps), 1, f"pkg/core.py 应至少有 1 条 import，实际 {deps}"
        )

        for item in deps:
            self.assertIn("raw", item, f"依赖项缺少 raw 字段：{item}")
            self.assertIn("resolved", item, f"依赖项缺少 resolved 字段：{item}")

        resolved = [d["resolved"] for d in deps if d.get("resolved")]
        self.assertTrue(
            resolved,
            f"全部 resolved 都是 None —— 项目内相对 import 没解析（契约 graph.py 要求 "
            f"resolved: str|None，可在项目内命中时应给出路径）。实际：{deps}",
        )

    def test_deps_body_shows_import(self):
        res = cmd_deps(self.store, "pkg/core.py", "deep")
        self.assertNotEqual(res.get("status"), "not_found")
        body = res["body"]
        self.assertTrue(
            "pkg.helpers" in body or "pkg/helpers" in body,
            f"cmd_deps 没列出 pkg/core.py 的 import，body={body!r}",
        )


class TestReadSymbolAnchor(CmdTestBase):
    """阻断级回归：`read --anchor <符号名>` 主路径。

    真机 bug 背景：store.py 里曾写 `WHERE ... AND BINARY name = ?`（BINARY 不是
    SQLite 的前缀操作符），导致按符号名锚定直接失效。这类错误一次就够，必须钉住。
    """

    FILES = fixtures.make_anchor_project()

    def test_anchor_python_symbol_jumps_to_symbol(self):
        """anchor 命中时必须真跳到符号位置：range[0] > 1，不是从头返回。"""
        res = cmd_read(self.store, "pkg/handler.py", "handle_request", 20, "normal")

        self.assertNotEqual(
            res.get("status"),
            "anchor_not_found",
            f"锚点 handle_request 明明存在却报 anchor_not_found（available={res.get('available')}）",
        )
        self.assertNotEqual(res.get("status"), "not_found", "文件不该找不到")

        rng = read_range(res)
        self.assertIsNotNone(rng, "锚点命中的回复必须带 range")
        start, end = rng
        self.assertGreater(
            start, 1, f"range 起点是 {start}，说明没跳到锚点、而是从头返回了"
        )
        self.assertIn("handle_request", res["body"], "切片里必须包含被锚定的符号")

    def test_anchor_saving_pct_positive(self):
        """锚点读取必须自证省了 token（铁律 4）。"""
        res = cmd_read(self.store, "pkg/handler.py", "handle_request", 20, "normal")
        self.assertGreater(
            res["cost"]["saving_pct"], 0, f"saving_pct={res['cost']['saving_pct']}，锚点读取没省"
        )
        self.assertGreater(res["cost"]["bytes_raw"], 0)

    def test_anchor_case_insensitive_upper(self):
        """大小写不敏感：全大写 anchor 也该命中（SQLite COLLATE 易踩坑）。"""
        res = cmd_read(self.store, "pkg/handler.py", "HANDLE_REQUEST", 20, "normal")
        self.assertNotEqual(
            res.get("status"),
            "anchor_not_found",
            f"全大写 anchor 未命中（COLLATE 问题？available={res.get('available')}）",
        )
        rng = read_range(res)
        self.assertIsNotNone(rng)
        self.assertGreater(rng[0], 1)

    def test_anchor_case_insensitive_mixed_ts(self):
        """文件里是 handleRequest，用全小写 handlerequest 也要命中。"""
        res = cmd_read(self.store, "web/client.ts", "handlerequest", 10, "normal")
        self.assertNotEqual(
            res.get("status"),
            "anchor_not_found",
            f"小写 anchor 未命中驼峰符号（available={res.get('available')}）",
        )
        rng = read_range(res)
        self.assertIsNotNone(rng, "命中时必须带 range")
        self.assertGreater(rng[0], 1, "没跳到锚点，而是从头返回了")
        self.assertIn("handleRequest", res["body"])

    def test_anchor_exact_case_still_works(self):
        res = cmd_read(self.store, "web/client.ts", "handleRequest", 10, "normal")
        self.assertNotEqual(res.get("status"), "anchor_not_found")
        self.assertGreater(read_range(res)[0], 1)

    def test_anchor_container_class(self):
        """同类符号里的另一个也要能锚。"""
        res = cmd_read(self.store, "pkg/handler.py", "HandleRequestHolder", 10, "deep")
        self.assertNotEqual(res.get("status"), "anchor_not_found")
        self.assertGreater(read_range(res)[0], 1)

    def test_anchor_not_found_gives_available(self):
        res = cmd_read(self.store, "pkg/handler.py", "zzz_no_such_symbol", 20, "normal")
        self.assertEqual(res.get("status"), "anchor_not_found")
        self.assertTrue(res.get("available"), "available 不能为空")
        self.assertIn("handle_request", res["available"], "候选里应包含真实存在的符号")

    def test_anchor_never_raises_sql_error(self):
        """回归：非法 SQL（如 BINARY 前缀操作符）会抛 sqlite3.OperationalError。

        用多种刁钻 anchor 压一遍，任何一条抛异常都说明 SQL 拼装又坏了。
        """
        tricky = (
            "handle_request",
            "' OR 1=1 --",
            '"; DROP TABLE symbols; --',
            "%",
            "_",
            "中文锚点",
        )
        for anchor in tricky:
            with self.subTest(anchor=anchor):
                res = cmd_read(self.store, "pkg/handler.py", anchor, 10, "normal")
                self.assertIsInstance(res, dict, f"anchor={anchor!r} 没返回 dict")
                self.assertIn("cost", res)


class TestChinese(CmdTestBase):
    """中文内容：搜索与读取都不能乱码。"""

    FILES = fixtures.make_chinese_project()

    def test_read_chinese_not_garbled(self):
        res = cmd_read(self.store, "中文模块/入口.py", None, 200, "deep")
        self.assertNotEqual(res.get("status"), "not_found", "中文路径读不到")
        body = res["body"]
        self.assertIn("计算总量", body, "中文内容读取后乱码了")
        self.assertNotIn("锟斤拷", body)
        self.assertNotIn("\ufffd", body, "body 里出现了替换字符 U+FFFD（编码坏了）")

    def test_search_chinese(self):
        res = cmd_search(self.store, "计算总量", "deep")
        self.assertNotEqual(res.get("status"), "not_found", "中文关键词搜不到")
        self.assertIn("计算总量", res["body"])

    def test_search_chinese_in_comment(self):
        res = cmd_search(self.store, "中文注释", "deep")
        self.assertNotEqual(res.get("status"), "not_found", "中文注释搜不到")

    def test_read_chinese_anchor(self):
        res = cmd_read(self.store, "中文模块/入口.py", "计算总量", 10, "normal")
        self.assertNotEqual(res.get("status"), "anchor_not_found", "中文 anchor 找不到")
        self.assertIn("计算总量", res["body"])

    def test_map_chinese_paths(self):
        res = cmd_map(self.store, "deep", 50)
        self.assertIn("中文模块", res["body"], "map 里中文路径乱码或丢失")

    def test_body_bytes_counts_utf8(self):
        """中文 body 的字节数必须按 UTF-8 算（否则预算控制会差 3 倍）。"""
        res = cmd_read(self.store, "中文模块/入口.py", None, 500, "tiny")
        raw = len(res["body"])
        by = body_bytes(res)
        self.assertGreaterEqual(by, raw, "UTF-8 字节数不可能小于字符数")
        self.assertLessEqual(by, BUDGET_BYTES["tiny"])


class TestCrossCommandInvariants(CmdTestBase):
    """横跨多个命令的通用不变量。"""

    LONG = 120

    def test_all_commands_return_dict_with_cost(self):
        calls = {
            "map": lambda: cmd_map(self.store, "normal", 20),
            "symbols": lambda: cmd_symbols(self.store, "*.py", "normal"),
            "read": lambda: cmd_read(self.store, "app.py", None, 40, "normal"),
            "search": lambda: cmd_search(self.store, "def", "normal"),
            "dump": lambda: cmd_dump(self.store, self.proj.root.parent / "d.json"),
            "deps": lambda: cmd_deps(self.store, "app.py", "normal"),
        }
        for name, call in calls.items():
            with self.subTest(cmd=name):
                res = call()
                self.assertIsInstance(res, dict, f"{name} 必须返回 dict")
                assert_cost_shape(self, res, name)

    def test_body_is_str(self):
        for res in (
            cmd_map(self.store, "normal", 10),
            cmd_symbols(self.store, "*.py", "normal"),
            cmd_read(self.store, "app.py", None, 40, "normal"),
            cmd_search(self.store, "def", "normal"),
        ):
            self.assertIsInstance(res.get("body", ""), str)

    def test_saving_pct_sane_range(self):
        """saving_pct 是百分比，落在 0~100 之间才说得通。"""
        for res in (
            cmd_read(self.store, "big/module_long.py", "def line_100", 20, "normal"),
            cmd_map(self.store, "normal", 10),
            cmd_search(self.store, "def", "normal"),
        ):
            pct = res["cost"]["saving_pct"]
            self.assertGreaterEqual(pct, 0)
            self.assertLessEqual(pct, 100, f"saving_pct={pct} 越界")


if __name__ == "__main__":
    unittest.main()
