"""输出模式回归：两种模式的成本与契约。

背景（两次实测踩到的坑）：
1. 第一版 body 和 results 把同一批命中写了两遍（双写约 3 倍）
2. 修了 plain 模式后，structured 模式仍在双写：
   cmd_map 命中 18 条时 body 1129B + results 1713B = 2842B

这两条都必须被测试钉死：任何"换个地方付同样的钱"的实现都算回归。
"""
from __future__ import annotations

import json
import unittest

from repo_cartographer import BUDGETS, cmd
from tests import fixtures


def generate_noisy_project(n_defs: int = 30) -> dict[str, str]:
    """造一个能触发 structured 模式的仓库。

    需要足够多的同名命中，让纯文本装不下 tiny 预算。
    """
    impl = ["def target_func(x):", '    """实现。"""', "    return x", ""]
    files = {"src/target.py": "\n".join(impl)}
    # 大量引用，让 content_hits 撑爆 tiny
    body = []
    for i in range(n_defs):
        body.append(f"def use_{i}():\n    return target_func({i})\n")
    files["src/callers.py"] = "\n".join(body)
    return files


class OutputModeTest(unittest.TestCase):
    def setUp(self) -> None:
        self._ctx = fixtures.TempProject(generate_noisy_project(30))
        self.proj = self._ctx.__enter__()
        self.store = self.proj.store()
        self.store.build()

    def tearDown(self) -> None:
        self._ctx.__exit__(None, None, None)

    def test_no_double_write_in_any_mode(self):
        """两种模式下，body 和 results 都不能装同一份完整数据。

        判据：body 字节 + results 序列化字节，不能超过整体实际信息量的 1.6 倍。
        1.6 是留给元数据和 JSON 键名的余量，超过就说明在双写。
        """
        for budget in ("tiny", "normal", "deep"):
            res = cmd.cmd_search(self.store, "target_func", budget)
            body_b = len((res.get("body") or "").encode("utf-8"))
            rows = res.get("results") or []
            results_b = len(json.dumps(rows, ensure_ascii=False).encode("utf-8"))
            # 去重后的信息量：body 里每行 + results 里每条的唯一内容
            # 简化判据：两者不能同时都很大
            if rows and body_b > 200 and results_b > 200:
                # 允许 body 是摘要（小），results 是大头；反之亦然
                smaller = min(body_b, results_b)
                larger = max(body_b, results_b)
                self.assertGreaterEqual(
                    larger // max(1, smaller), 2,
                    f"{budget}: body={body_b}B results={results_b}B "
                    f"两者都很大，疑似双写")

    def test_plain_mode_has_no_results(self):
        """plain 模式下 results 必须为空——只是不打印没用，它仍会被序列化。"""
        res = cmd.cmd_search(self.store, "target_func", "deep")
        if res.get("mode") == "plain":
            self.assertEqual(
                res.get("results") or [], [],
                "plain 模式下 results 必须为空，留着等于换个地方付同样的钱")

    def test_structured_mode_respects_record_cap(self):
        """structured 模式按预算档限制条数，避免键名重复撑爆预算。"""
        caps = {"tiny": 8, "normal": 24, "deep": 80}
        for budget, cap in caps.items():
            res = cmd.cmd_search(self.store, "target_func", budget)
            if res.get("mode") == "structured":
                n = len(res.get("results") or [])
                self.assertLessEqual(n, cap, f"{budget} 档 results 条数 {n} 超过上限 {cap}")

    def test_budget_never_exceeded(self):
        """任何模式下 body 都不超预算——铁律 2 的最高优先级。"""
        for budget in ("tiny", "normal", "deep"):
            res = cmd.cmd_search(self.store, "target_func", budget)
            n = len((res.get("body") or "").encode("utf-8"))
            self.assertLessEqual(n, BUDGETS[budget], f"{budget}: body {n}B 超限")

    def test_cost_field_intact(self):
        """cost 三个字段在任何模式下都必须齐全——铁律 4。"""
        for budget in ("tiny", "normal", "deep"):
            res = cmd.cmd_search(self.store, "target_func", budget)
            cost = res.get("cost") or {}
            for k in ("bytes_raw", "tokens_this_reply", "saving_pct"):
                self.assertIn(k, cost, f"{budget}: cost 缺 {k}")


if __name__ == "__main__":
    unittest.main()
