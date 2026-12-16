"""read 的两个边界 bug 回归。

1. **行号锚点不能用**：cli/mcp 文档都写"anchor 接受符号名或行号"，
   但实现只认符号名。传 `3` 会被拿去 symbols 表查，返回 anchor_not_found。
   这在按 next_range 续拉时是致命的——next_range[0] 就是行号。

2. **超宽行死循环**：某行本身比预算宽（minified JS、base64 资源）时，
   next_range 每次从这行开始，每次装不下，永远拿不到后半截，
   调用方还看不出是 bug。
"""
from __future__ import annotations

import unittest

from repo_cartographer import cmd
from tests import fixtures

WIDE = "const a = 1;" * 2000          # 约 24,000 字节，超过 deep 的 12000
WIDE_FILE = (
    "// line 1\n"
    "// line 2\n"
    f"{WIDE}\n"
    "// line 4\n"
    "// line 5\n"
)

NORMAL_FILE = "\n".join(f"// 第 {i} 行" for i in range(1, 61)) + "\n"


class TestLineAnchor(unittest.TestCase):
    """anchor 传行号必须能用。"""

    def setUp(self) -> None:
        self._ctx = fixtures.TempProject({
            "src/normal.ts": NORMAL_FILE,
            "src/tail.ts": "function pick(x) {\n    return x;\n}\n",
        })
        self.proj = self._ctx.__enter__()
        self.store = self.proj.store()
        self.store.build()

    def tearDown(self) -> None:
        self._ctx.__exit__(None, None, None)

    def test_numeric_anchor_is_line_not_symbol(self):
        """anchor="30" 应定位到第 30 行，而不是报 anchor_not_found。"""
        res = cmd.cmd_read(self.store, "src/normal.ts", anchor="30", around=5,
                           budget="normal")
        self.assertEqual(res.get("status"), "ok",
                         "行号锚点被当成符号名查了")
        self.assertEqual(res.get("anchor_match"), "line")
        lo, hi = res["range"]
        self.assertLessEqual(lo, 30, "返回的窗口必须包含第 30 行")
        self.assertGreaterEqual(hi, 30)

    def test_line_anchor_body_contains_requested_line(self):
        """body 里必须真的有那一行。"""
        res = cmd.cmd_read(self.store, "src/normal.ts", anchor="30", around=5,
                           budget="normal")
        nums = [int(l.split("|")[0]) for l in res["body"].splitlines()
                if "|" in l and l.split("|")[0].strip().isdigit()]
        self.assertIn(30, nums, f"第 30 行不在 body 里，实际给了 {nums}")

    def test_out_of_range_line_anchor(self):
        """行号越界要明确失败，不能静默返回别的东西。"""
        res = cmd.cmd_read(self.store, "src/normal.ts", anchor="99999", around=5,
                           budget="normal")
        # 越界时不走行号分支，会退化成符号查找 → anchor_not_found
        self.assertIn(res.get("status"), ("anchor_not_found", "not_found"),
                      "越界行号必须有明确失败状态")

    def test_next_range_roundtrip(self):
        """按 next_range 续拉，能真的拿到后续内容（不会卡在同一处）。"""
        first = cmd.cmd_read(self.store, "src/normal.ts", anchor="1", around=5,
                             budget="tiny")
        nxt = first.get("next_range")
        self.assertIsNotNone(nxt, "tiny 预算下应该还有下一段")
        second = cmd.cmd_read(self.store, "src/normal.ts", anchor=str(nxt[0]),
                              around=5, budget="tiny")
        self.assertEqual(second.get("status"), "ok",
                         f"按 next_range[0]={nxt[0]} 续拉失败——行号锚点不能用")
        self.assertGreater(second["range"][0], first["range"][0],
                           "续拉拿到了重叠内容，说明没前进")


class TestWideLine(unittest.TestCase):
    """超宽行不能造成死循环。"""

    def setUp(self) -> None:
        self._ctx = fixtures.TempProject({"src/big.js": WIDE_FILE})
        self.proj = self._ctx.__enter__()
        self.store = self.proj.store()
        self.store.build()

    def tearDown(self) -> None:
        self._ctx.__exit__(None, None, None)

    def test_wide_line_stops_next_range(self):
        """下一行超宽时，next_range 必须是 None 并给出说明。"""
        res = cmd.cmd_read(self.store, "src/big.js", None, 10, "deep")
        self.assertTrue(res["truncated"])
        self.assertIsNone(
            res.get("next_range"),
            "超宽行的 next_range 不是 None，调用方会陷入死循环")
        self.assertIn("wide_line", res, "超宽行必须显式说明，不能让人猜")
        self.assertEqual(res["wide_line"]["line"], 3)
        self.assertGreater(res["wide_line"]["bytes"], 12000)

    def test_wide_line_has_actionable_note(self):
        """说明里要给出可执行的替代方案，不能只说'失败了'。"""
        res = cmd.cmd_read(self.store, "src/big.js", None, 10, "deep")
        note = (res.get("wide_line") or {}).get("note", "")
        self.assertTrue(note, "wide_line 必须有 note")
        self.assertTrue(
            any(k in note for k in ("grep", "sed", "--budget")),
            f"note 要给替代方案，实际是 {note!r}")

    def test_range_matches_body_last_line(self):
        """range 终点必须和 body 实际末行一致（不能谎报）。"""
        res = cmd.cmd_read(self.store, "src/big.js", None, 10, "deep")
        nums = [int(l.split("|")[0]) for l in res["body"].splitlines()
                if "|" in l and l.split("|")[0].strip().isdigit()]
        if nums:
            self.assertEqual(nums[-1], res["range"][1],
                             "range 终点与 body 末行不符")


if __name__ == "__main__":
    unittest.main()
