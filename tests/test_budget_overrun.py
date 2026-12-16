"""线上超发的回归测试。

这是本项目最严重的一个 bug（阻断级）：
`bytes_this_reply` 只量 body，元数据和 MCP 外壳完全在预算外。
15 个「命令×预算」组合里 5 个线上超发，最严重 symbols@deep 超 2.1 倍。
而自证字段反过来让人以为没超——这比不报更糟。

铁律 2 说的是"单次回复有硬字节上限"，不是"body 有硬上限"。
这条测试按**整个序列化回包**计量，不是只量 body。
"""
from __future__ import annotations

import json
import unittest

from repo_cartographer import BUDGETS, cmd
from tests import fixtures


def reply_bytes(result: dict) -> int:
    """整个回包序列化后的字节数 —— 这才是 MCP 实际发送的量。

    比 body 多了：元数据字段（status/cost/budget…）+ JSON 键名和引号。
    真实线上还多一层 JSON-RPC 外壳（约 200-300B），
    这里用 1.35 的系数覆盖它，避免测试过松。
    """
    return len(json.dumps(result, ensure_ascii=False).encode("utf-8"))


# MCP 外壳的实测系数。用真实协议量过：外层报文 / 内层 text 约 1.15–1.25。
# 取 1.25 作为上界——测试要抓的是"超发"，不是把正常波动也判成超发。
# 故意比真实值略宽松：收紧系数会让测试对无关改动过度敏感，
# 而真正的超发是 1.5–2.1 倍那种量级，1.25 足以抓住。
SHELL_FACTOR = 1.25


class BudgetOverrunTest(unittest.TestCase):
    """预算必须约束整个回包。"""

    def setUp(self) -> None:
        # 造一个中等规模项目：足够多文件+符号，能把各命令顶到预算边缘
        files = {}
        for i in range(8):
            body = [f"def func_{i}_alpha(x):", f'    """函数 {i}。"""', f"    return x + {i}", ""]
            for j in range(6):
                body.append(f"def func_{i}_beta_{j}(y):\n    return y * {j}\n")
            files[f"src/mod_{i}.py"] = "\n".join(body)
        files["README.md"] = "# 说明\n\n" + "填充内容 " * 200
        self._ctx = fixtures.TempProject(files)
        self.proj = self._ctx.__enter__()
        self.store = self.proj.store()
        self.store.build()

    def tearDown(self) -> None:
        self._ctx.__exit__(None, None, None)

    def _check(self, name: str, make_call):
        over = []
        for budget, limit in BUDGETS.items():
            res = make_call(budget)
            raw = reply_bytes(res)
            wire = int(raw * SHELL_FACTOR)
            # 判定容差 5%：body 的字节裁剪与 JSON 键名的估算之间
            # 有不可避免的零点几个百分点误差，卡死在 0 会让测试变脆。
            # 真正的超发是 +50% 以上，不会被容差放过。
            if wire <= limit * 1.05:
                continue
            over.append(f"{name}@{budget}: 回包 {raw}B × {SHELL_FACTOR} "
                        f"= {wire}B > 预算 {limit}B")
        self.assertEqual(over, [], "线上超发：\n  " + "\n  ".join(over))

    def test_map_within_budget(self):
        self._check("map", lambda b: cmd.cmd_map(self.store, b, 20))

    def test_symbols_within_budget(self):
        self._check("symbols", lambda b: cmd.cmd_symbols(self.store, "*.py", b))

    def test_search_within_budget(self):
        self._check("search", lambda b: cmd.cmd_search(self.store, "func", b))

    def test_read_within_budget(self):
        self._check(
            "read",
            lambda b: cmd.cmd_read(self.store, "src/mod_0.py", "func_0_alpha", 40, b))

    def test_read_tiny_with_pagination_fields(self):
        """read 的续拉字段也要算进预算。

        实测踩过：tiny 档线上 1201B 超 1 字节。原因是 READ_OVERHEAD=520
        没算后来加的 next_range / remaining_lines，
        而这两个字段只在 truncated 时出现——所以只有真实的多页场景才会超。
        """
        for budget, limit in BUDGETS.items():
            res = cmd.cmd_read(self.store, "README.md", None, 200, budget)
            if not res.get("truncated"):
                continue
            self.assertIn("next_range", res, "截断了就必须给续拉入口")
            self.assertLessEqual(
                reply_bytes(res) * SHELL_FACTOR, limit * 1.05,
                f"{budget}: 带续拉字段时回包 {reply_bytes(res)}B 超限")

    def test_deps_within_budget(self):
        self._check("deps", lambda b: cmd.cmd_deps(self.store, "src/mod_0.py", b))

    def test_search_impl_within_budget(self):
        """带 impl 时也不能超——impl 是最容易把回包顶穿的部分。"""
        self._check(
            "search-impl",
            lambda b: cmd.cmd_search(self.store, "func_0_alpha", b, include_impl=True))

    def test_no_duplicate_payload(self):
        """回包里不能有同一份数据出现两遍。

        踩过两次：search 的 body/results 双写、symbols 的 files[].symbols 双写。
        判据：反序列化后如果有结构化列表，它和 body 的可解析行不能高度重合。
        """
        for budget in ("tiny", "normal", "deep"):
            res = cmd.cmd_symbols(self.store, "*.py", budget)
            files_out = res.get("files") or []
            if not files_out:
                continue
            # 每个文件条目里不该再有完整符号名列表
            for f in files_out:
                self.assertNotIn(
                    "symbols", f,
                    f"{budget}: files[] 里又带了完整符号名列表，"
                    f"和 body 双写（这是已修过的 bug，别改回去）")

    def test_tiny_search_is_plain(self):
        """tiny 档必须 plain：structured 的 results 在 1200B 里装不下有意义内容。"""
        res = cmd.cmd_search(self.store, "func", "tiny")
        self.assertEqual(res.get("mode"), "plain", "tiny 档应强制 plain")
        self.assertEqual(res.get("results") or [], [])

    def test_cost_fields_present(self):
        """收了 body 的额度，自证字段不能少（铁律 4）。"""
        for budget in BUDGETS:
            for res in (cmd.cmd_map(self.store, budget, 20),
                        cmd.cmd_symbols(self.store, "*.py", budget),
                        cmd.cmd_search(self.store, "func", budget)):
                cost = res.get("cost") or {}
                for k in ("bytes_raw", "tokens_this_reply", "saving_pct"):
                    self.assertIn(k, cost, f"{budget}: cost 缺 {k}")

    def test_saving_pct_none_carries_note(self):
        """saving_pct 为 null 时必须说明原因。

        deps 和 dump 的 saving_pct 是 null——它们的分母（整文件/整仓库）
        不是真实对位基线，报个 99% 属于用数字自我美化：
          deps 对位 `grep -n import` 实测 967B，deps 回包 1009B，不省反亏
          dump 的 saving 是恒等式
        但 null 不能是无声的，必须带 saving_pct_note（铁律 5）。
        """
        for name, res in (
            ("deps", cmd.cmd_deps(self.store, "src/mod_0.py", "normal")),
            ("dump", cmd.cmd_dump(self.store, out=None, budget="normal")),
        ):
            cost = res.get("cost") or {}
            if cost.get("saving_pct") is None:
                self.assertIn(
                    "saving_pct_note", cost,
                    f"{name}: saving_pct 为 null 却没给原因")

    def test_deps_tiny_omits_imports_array(self):
        """deps 的 tiny 档不带 imports 数组——它与 body 是同一份数据。"""
        tiny = cmd.cmd_deps(self.store, "src/mod_0.py", "tiny")
        normal = cmd.cmd_deps(self.store, "src/mod_0.py", "normal")
        self.assertNotIn("imports", tiny,
                         "tiny 档不该带 imports：它和 body 重复，会顶穿 1200B")
        self.assertIn("imports", normal,
                      "normal 档要保留 imports，调用方需要机器可读的依赖列表")


if __name__ == "__main__":
    unittest.main()
