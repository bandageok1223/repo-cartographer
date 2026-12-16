"""deps --reverse 的行为契约。

这个功能回答的是「改 A 会炸哪些地方」——影响面分析的刚需。
正向 deps（我 import 了谁）之前就有，反向一直是靠 grep 拼出来的。
"""
from __future__ import annotations

import json
import unittest

from repo_cartographer import BUDGETS, cmd
from tests import fixtures

# 依赖链条：leaf <- mid <- top
CHAIN = {
    "src/leaf.py": "def leaf_fn():\n    return 1\n",
    "src/mid.py": "from src.leaf import leaf_fn\n\ndef mid_fn():\n    return leaf_fn()\n",
    "src/top.py": "from src.mid import mid_fn\n\ndef top_fn():\n    return mid_fn()\n",
    "src/orphan.py": "def lonely():\n    return 0\n",
}


def envelope(result: dict) -> int:
    """整个回包序列化后的字节数（MCP 会原样再发一遍）。"""
    return len(json.dumps(result, ensure_ascii=False).encode("utf-8")) * 1.25


class ReverseTest(unittest.TestCase):
    def setUp(self) -> None:
        self._ctx = fixtures.TempProject(CHAIN)
        self.proj = self._ctx.__enter__()
        self.store = self.proj.store()
        self.store.build()

    def tearDown(self) -> None:
        self._ctx.__exit__(None, None, None)

    def test_direct_dependents(self):
        """depth=1：直接 import 我的文件。"""
        res = cmd.cmd_deps(self.store, "src/leaf.py", "normal", reverse=True)
        self.assertEqual(res.get("status"), "ok")
        paths = [d["path"] for d in res.get("dependents") or []]
        self.assertIn("src/mid.py", paths, f"没找到直接依赖者，实际 {paths}")
        self.assertNotIn("src/top.py", paths,
                         "depth=1 不该包含间接依赖者")

    def test_depth_two_finds_transitive(self):
        """depth=2：能追到间接依赖者。"""
        one = cmd.cmd_deps(self.store, "src/leaf.py", "normal", reverse=True)
        two = cmd.cmd_deps(self.store, "src/leaf.py", "normal", reverse=True, depth=2)
        self.assertGreater(
            two.get("count", 0), one.get("count", 0),
            f"depth=2 应比 depth=1 找到更多，实际 {one.get('count')} vs {two.get('count')}")
        paths = [d["path"] for d in two.get("dependents") or []]
        self.assertIn("src/top.py", paths, "没追到两层外的依赖者")

    def test_layers_are_reported(self):
        """每层各几个，要能看出来——影响面分析关心"直接"还是"间接"。"""
        res = cmd.cmd_deps(self.store, "src/leaf.py", "normal", reverse=True, depth=2)
        self.assertEqual(len(res.get("layers") or []), 2, "应该有两层")

    def test_orphan_returns_zero_not_notfound(self):
        """没人依赖是**正常状态**，不是 not_found。

        文件存在但没有任何 import 者，和文件根本不存在是两件事。
        混为一谈会让调用方以为路径写错了。
        """
        res = cmd.cmd_deps(self.store, "src/orphan.py", "normal", reverse=True)
        self.assertEqual(res.get("status"), "ok", "没人依赖不该报 not_found")
        self.assertEqual(res.get("count"), 0)
        self.assertIn("没有", res.get("body") or "", "body 里要说清楚")

    def test_missing_file_still_not_found(self):
        """文件真的不存在时，要 not_found + 候选。"""
        res = cmd.cmd_deps(self.store, "src/no_such_xyz.py", "normal", reverse=True)
        self.assertEqual(res.get("status"), "not_found")
        self.assertTrue(res.get("near_paths"), "必须给候选（铁律 5）")

    def test_budget_respected_all_tiers(self):
        """三档预算，整个回包都不能超限。"""
        for budget, limit in BUDGETS.items():
            res = cmd.cmd_deps(self.store, "src/leaf.py", budget,
                               reverse=True, depth=2)
            self.assertLessEqual(
                envelope(res), limit,
                f"{budget}: 回包 {envelope(res):.0f}B 超限 {limit}B")

    def test_saving_pct_is_null_with_note(self):
        """reverse 的 saving_pct 必须是 null——对位基线是 grep 反查，不是整读仓库。"""
        res = cmd.cmd_deps(self.store, "src/leaf.py", "normal", reverse=True)
        cost = res.get("cost") or {}
        self.assertIsNone(cost.get("saving_pct"),
                          "reverse 报百分比会自我美化")
        self.assertIn("saving_pct_note", cost,
                      "null 必须说明原因（铁律 5）")

    def test_cycle_does_not_hang(self):
        """互相 import 不能死循环。"""
        ctx = fixtures.TempProject({
            "src/a.py": "from src.b import b_fn\n\ndef a_fn():\n    return 1\n",
            "src/b.py": "from src.a import a_fn\n\ndef b_fn():\n    return 2\n",
        })
        proj = ctx.__enter__()
        try:
            st = proj.store()
            st.build()
            res = cmd.cmd_deps(st, "src/a.py", "normal", reverse=True, depth=5)
            self.assertEqual(res.get("status"), "ok",
                             "遇到环就崩了")
            self.assertLessEqual(res.get("count", 0), 2,
                                 "环里只有两个文件，不该数出更多")
        finally:
            ctx.__exit__(None, None, None)

    def test_depth_clamped(self):
        """depth 传离谱值不能炸。"""
        for d in (0, -1, 999, "3"):
            res = cmd.cmd_deps(self.store, "src/leaf.py", "normal",
                               reverse=True, depth=d)
            self.assertEqual(res.get("status"), "ok", f"depth={d!r} 崩了")
            self.assertLessEqual(res.get("depth", 0), 5, "depth 要封顶")


if __name__ == "__main__":
    unittest.main()
