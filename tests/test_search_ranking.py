"""搜索结果质量回归。

背景：实测中搜索 `est_tokens` 时，`tests/test_tokens.py` 独占 12 条命中，
把真正的实现在预算内挤掉了——用户看到 11 条断言和 1 条定义，
却看不到那个定义。这不是"结果多"，是**排序错了**。

两条约束：
1. 单文件命中数有上限，结果必须在文件之间分摊
2. 实现文件排在测试文件之前
"""
from __future__ import annotations

import unittest

from repo_cartographer import cmd
from tests import fixtures


def hit_paths(res: dict) -> list[str]:
    """从任意输出模式里取出命中路径，保持顺序。

    两种模式都要能验证排序契约：
      - plain 模式：results 为空，数据在 body 的 `path:line:内容` 行里
      - structured 模式：results 承载数据
    测试不该关心当前是哪种模式，只关心顺序对不对。
    """
    rows = res.get("results") or []
    if rows:
        return [r["path"] for r in rows]
    out = []
    for line in (res.get("body") or "").splitlines():
        if not line or line.count(":") < 2:
            continue
        out.append(line.split(":", 1)[0])
    return out


class SearchRankingTest(unittest.TestCase):
    def setUp(self) -> None:
        # 实现文件里定义一次，测试文件里大量调用
        files = {
            "src/target.py": (
                "def compute(x):\n"
                '    """核心实现。"""\n'
                "    return x * 2\n"
            ),
            "tests/test_target.py": (
                "from src.target import compute\n"
                "\n"
                "def test_a():\n"
                "    assert compute(1) == 2\n"
                "\n"
                "def test_b():\n"
                "    assert compute(2) == 4\n"
                "\n"
                "def test_c():\n"
                "    assert compute(3) == 6\n"
                "\n"
                "def test_d():\n"
                "    assert compute(4) == 8\n"
                "\n"
                "def test_e():\n"
                "    assert compute(5) == 10\n"
            ),
            "README.md": "# 说明\n\n调用 compute 即可。\n",
        }
        self._ctx = fixtures.TempProject(files)
        self.proj = self._ctx.__enter__()
        self.store = self.proj.store()
        self.store.build()

    def tearDown(self) -> None:
        self._ctx.__exit__(None, None, None)

    def test_implementation_ranks_before_tests(self):
        """实现文件的命中必须排在测试文件之前。"""
        res = cmd.cmd_search(self.store, "compute", "normal")
        paths = hit_paths(res)
        self.assertIn("src/target.py", paths, f"实现文件根本没出现: {paths}")
        impl_at = paths.index("src/target.py")
        test_at = paths.index("tests/test_target.py") if "tests/test_target.py" in paths else 10**6
        self.assertLess(
            impl_at, test_at,
            f"实现被测试挤到后面了: impl@{impl_at} vs test@{test_at}",
        )

    def test_per_file_cap(self):
        """单文件命中数不能无限膨胀到吃满预算。"""
        res = cmd.cmd_search(self.store, "compute", "normal")
        per_file: dict[str, int] = {}
        for p in hit_paths(res):
            per_file[p] = per_file.get(p, 0) + 1
        worst = max(per_file.values()) if per_file else 0
        self.assertLessEqual(
            worst, 5,
            f"单个文件占了 {worst} 条命中，会挤掉其他文件",
        )

    def test_budget_still_respected(self):
        """排序改了，预算约束不能破。"""
        for budget, limit in (("tiny", 1200), ("normal", 4000)):
            res = cmd.cmd_search(self.store, "compute", budget)
            n = len(res.get("body", "").encode("utf-8"))
            self.assertLessEqual(n, limit, f"{budget} 下 body {n}B 超限 {limit}B")


if __name__ == "__main__":
    unittest.main()
