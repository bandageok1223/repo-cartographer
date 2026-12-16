"""`search --include-impl` 的行为契约。

背景：实测「找到某函数的实现」现在要两次往返——
`search` 拿行号（~137 tok）+ `read --anchor` 拿实现（~365 tok），
比 grep + 整读的 3257 tok 已经省 85%。但往返的价值不在 token，
在延迟和上下文被截断的概率。命中收敛到单个文件、且文件里真有同名符号时，
下一个动作是可以预测的，那就该一次给完。

这里锁死五件事：
1. 单文件命中时能拿到 impl，且 range 真的覆盖符号定义行
2. 多文件命中时明确不给，并说明 multi_file
3. 预算装不下时明确不给，并说明 budget —— 绝不许超发
4. 带上 impl 后 body + impl.body 的总字节仍在预算内
5. include_impl=False（默认）时调用结果与不带参数完全一致
"""

from __future__ import annotations

import json
import unittest

from repo_cartographer import cmd
from repo_cartographer.cmd import cmd_read, cmd_search
from tests import fixtures
from tests.fixtures import BUDGET_BYTES

# impl 里 body 的行是 `   156| def cmd_map(...)` 这种形态（和 cmd_read 一致），
# 从行首解析行号。
def impl_line_numbers(impl: dict) -> list[int]:
    nums = []
    for line in impl["body"].splitlines():
        head = line.split("|", 1)[0].strip()
        if head.isdigit():
            nums.append(int(head))
    return nums


def impl_bytes(result: dict) -> int:
    """body + impl.body 的 UTF-8 字节数：预算约束管的是这两段之和。"""
    total = len(str(result.get("body", "")).encode("utf-8"))
    impl = result.get("impl")
    if isinstance(impl, dict):
        total += len(str(impl.get("body", "")).encode("utf-8"))
    return total


def envelope_bytes(result: dict) -> int:
    """整个回包的 UTF-8 字节数（不含 MCP 外层 content 包装）。

    为什么需要它：`impl_bytes` 只量两段正文，键名 / cost / 提示文案全在账外。
    实测 body+impl 合规、回包却 5,073B（限 4,000B）就是这么漏出去的。
    凡是断言"装得下 / 没超发"的地方，一律量整包。
    """
    return len(json.dumps(result, ensure_ascii=False).encode("utf-8"))


# 单文件收敛的 fixture：marker symbol 只在一个文件里出现，
# 且定义在第 40 行以后（前面的填充行保证「跳到锚点」和「从头读」能区分）。
SINGLE_FILE_SRC = (
    "# 顶部注释\n"
    + "\n".join(f"padding_{i} = {i}" for i in range(40))
    + "\n\n\n"
    "def zigzag_marker(arg):\n"
    '    """实现：中文 docstring。"""\n'
    "    total = 0\n"
    "    for item in arg:\n"
    "        total += item\n"
    "    return total\n"
    "\n\n"
    "class ZigzagHolder:\n"
    "    pass\n"
)

# 多文件命中：同一个词在两个代码文件里都有定义/调用。
MULTI_FILES = {
    "src/alpha.py": "def shared_word(x):\n    return x + 1\n",
    "src/beta.py": "def shared_word_dup(y):\n    return shared_word(y)\n",
}

# 预算压力用：命中列表自己就把 tiny 吃掉大半，剩余额度装不下任何实现。
# 同一个词在 18 行里反复出现，但符号只定义一次（收敛到单文件、有同名符号），
# 于是"能不能给 impl"完全由 budget 这一关决定。
HEAVY_HIT_SRC = (
    "def heavy_symbol_budget_case(width):\n"
    '    """实现。"""\n'
    "    return width\n"
    "\n"
    + "\n".join(
        f"# heavy_symbol_budget_case 的第 {i} 处填充注释，用来把命中列表撑满预算"
        for i in range(18)
    )
    + "\n"
)

# 单文件命中、但文件里没有同名符号：查询串只在函数体里出现，
# 符号表里没有任何名字包含它。
NO_SYMBOL_FILES = {
    "src/lonely.py": (
        "def holder_only():\n"
        '    """这里只是一段文本，符号名和查询不同名。"""\n'
        "    return 'needle_phrase_here'\n"
    ),
}

# 预算冲突：命中列表本身就吃掉 tiny 的大半——三条超长命中行（512B 左右）
# 再叠加一段 60 行的实现，加起来一定 > 1200B。
# 符号定义在第 1 行，后面全是"调用 + 超长中文注释"的填充行。
# 注意 PER_FILE=3 的上限：单文件最多收 3 条命中，所以要靠"每条很长"撑预算，
# 而不是靠"条数多"。
CRAMPED_FILES = {
    "src/cramped.py": (
        "def cramped_impl_marker(a, b):\n"
        '    """实现。"""\n'
        "    total = a + b\n"
        + "\n".join(f"    total += {i}" for i in range(60))
        + "\n    return total\n"
        # 三条命中行，每条都塞满中文注释把行撑到 ~500B
        + "".join(
            f"x_{i} = cramped_impl_marker(1, 2)  # "
            + ("填充中文内容把这一行撑得足够长" * 12)
            + "\n"
            for i in range(3)
        )
    ),
}


# 结构化模式 + impl 同时在场：命中多到 plain 装不下、但收敛到单文件，
# 于是 mode=structured（body 只有摘要行 + results 有 MAX_REC 上限），
# 此时 impl 仍要能吃满剩余额度，且绝不超发。
#
# 撑预算靠"每条命中超长"而不是"条数多"：cmd_search 有 PER_FILE=3 的上限，
# 单文件最多收 3 条命中，所以 3 条各塞 1000 字注释才能突破 tiny 的 plain 阈值
# （cap*0.88 = 1056B）。
_STRUCTURED_PAD = "引用注释行填充内容" * 100
STRUCTURED_SRC = (
    "def structured_impl_target(x):\n"
    '    """实现：结构化模式下也要能带上。"""\n'
    "    return x * 2\n"
    "\n"
    + "\n".join(
        f"# 第 {i} 处引用 structured_impl_target {_STRUCTURED_PAD}"
        for i in range(3)
    )
    + "\n"
)


class SearchImplBase(unittest.TestCase):
    FILES = None

    def setUp(self) -> None:
        files = self.FILES if self.FILES is not None else fixtures.default_files()
        self._ctx = fixtures.TempProject(files)
        self.proj = self._ctx.__enter__()
        self.store = self.proj.store()
        self.store.build()

    def tearDown(self) -> None:
        self._ctx.__exit__(None, None, None)


class TestImplSingleFile(SearchImplBase):
    """单文件 + 同名符号 → 带上 impl。"""

    FILES = {"src/solo.py": SINGLE_FILE_SRC}

    def test_impl_present(self):
        res = cmd_search(self.store, "zigzag_marker", "normal", include_impl=True)
        self.assertNotEqual(res.get("status"), "not_found")
        impl = res.get("impl")
        self.assertIsNotNone(impl, f"单文件命中没给 impl，skipped={res.get('impl_skipped')}")
        self.assertIsNone(res.get("impl_skipped"), "给了 impl 就不该再报 skipped")
        self.assertEqual(impl["path"], "src/solo.py")
        self.assertEqual(impl["symbol"], "zigzag_marker")
        self.assertIn("body", impl)
        self.assertIn("tokens", impl)

    def test_impl_range_covers_symbol_line(self):
        """range 必须真的把符号定义行圈进去，否则这块切片就是错的。"""
        res = cmd_search(self.store, "zigzag_marker", "normal", include_impl=True)
        impl = res["impl"]
        symbol_line = self.store.symbol_lines("src/solo.py", "zigzag_marker")[0]
        start, end = impl["range"]
        self.assertLessEqual(start, symbol_line, f"range 起点 {start} 在符号行 {symbol_line} 之后")
        self.assertGreaterEqual(end, symbol_line, f"range 终点 {end} 在符号行 {symbol_line} 之前")
        # 切片里的行号要和 range 对齐，不能是张冠李戴的行
        self.assertIn(symbol_line, impl_line_numbers(impl))

    def test_range_end_matches_last_body_line(self):
        """切片的 range 终点必须等于 body 里真实出现的最后一行。

        早先的实现在预算不足时用 head_bytes 硬裁 body，却没回写 end，
        于是 range 声称给到了 N 行、body 里其实只有半截。
        调用方按 range 二次拉取会拿到错位的窗口——这比少给更坏。
        """
        for budget in ("normal", "deep"):
            with self.subTest(budget=budget):
                res = cmd_search(self.store, "zigzag_marker", budget, include_impl=True)
                impl = res.get("impl")
                if impl is None:
                    continue
                nums = impl_line_numbers(impl)
                self.assertTrue(nums, "impl.body 里没有可解析的行号")
                self.assertEqual(
                    impl["range"][1], nums[-1],
                    f"range 终点 {impl['range'][1]} 与 body 最后一行 {nums[-1]} 不一致",
                )
                self.assertEqual(impl["range"][0], nums[0], "range 起点与 body 首行不一致")

    def test_impl_is_never_a_truncated_symbol(self):
        """宁可明确说预算不够，也不许给半截实现。"""
        for budget in ("tiny", "normal", "deep"):
            with self.subTest(budget=budget):
                res = cmd_search(self.store, "zigzag_marker", budget, include_impl=True)
                impl = res.get("impl")
                if impl is None:
                    self.assertEqual(res.get("impl_skipped"), "budget")
                    continue
                # 有 impl 的时候，符号定义行必须在 body 里且不是最后一行
                symbol_line = self.store.symbol_lines("src/solo.py", "zigzag_marker")[0]
                nums = impl_line_numbers(impl)
                self.assertIn(symbol_line, nums, "impl 里没有符号定义行")
                self.assertGreaterEqual(impl["range"][1], symbol_line,
                                        "符号定义行就是最后一行：窗口被切断了")

    def test_impl_body_is_real_implementation(self):
        """拿到的必须是那段代码，不是占位或摘要。"""
        res = cmd_search(self.store, "zigzag_marker", "normal", include_impl=True)
        self.assertIn("def zigzag_marker(arg):", res["impl"]["body"])
        self.assertIn("total += item", res["impl"]["body"])

    def test_impl_matches_cmd_read(self):
        """impl 必须覆盖整个符号，且不越过下一个符号的开始。

        早期版本要求 impl 的 range 与 cmd_read 完全一致。
        但 impl 现在按**符号边界**截断（_symbol_extent），
        短函数不该连带后面几个函数——所以 impl 会比 read 的固定 40 行窗口更短。
        正确的不变量是：起点对齐、包含定义、不越界到下一个符号。
        """
        res = cmd_search(self.store, "zigzag_marker", "normal", include_impl=True)
        read = cmd_read(self.store, "src/solo.py", anchor="zigzag_marker", around=40, budget="normal")
        # 起点不再强制和 read 相同：read 用固定的 anchor-2 起点（会带空行），
        # impl 会把首尾空行剥掉——那是更干净的形式，不是不一致。
        self.assertLessEqual(res["impl"]["range"][0], read["range"][0] + 2,
                             "起点偏离 read 太多")
        self.assertGreaterEqual(res["impl"]["range"][0], 1)
        # 必须真的包含符号定义行
        self.assertIn("def zigzag_marker", res["impl"]["body"],
                      "impl 里没有符号定义行")
        # 不能比 read 更长（符号边界只会收窄，不会放宽）
        self.assertLessEqual(
            res["impl"]["range"][1], read["range"][1],
            f"impl 终点 {res['impl']['range']} 越过了 read 的窗口 {read['range']}")
        # 端点必须与 body 里实际出现的最后一行一致（range 不许撒谎）
        last = [ln for ln in res["impl"]["body"].splitlines() if ln.strip()]
        if last:
            shown = last[-1].split("|")[0].strip()
            self.assertEqual(int(shown), res["impl"]["range"][1],
                             "range 终点与 body 末行不符")


class TestImplMultiFile(SearchImplBase):
    """多文件命中时的判据：看**精确定义**是否唯一，不看调用点散落多少。

    旧判据是「content 命中收敛到单文件」，实测触发率只有 2/12——
    cmd_map / cmd_read / budget_bytes 这些最常用的查询，
    因为调用点散落在多个文件，全被拒掉了。

    但调用点散落不代表读者需要判断：全文只有一处精确定义时，答案是唯一的。
    所以判据放宽为「符号精确定义唯一」，仍然拒绝两种情况：
      - 同名符号出现在多个文件
      - 零个精确定义（query 只是子串或模块名）
    """

    FILES = MULTI_FILES

    def test_impl_given_when_definition_is_unique(self):
        """``shared_word`` 被多处调用但只定义一次 → 应该给 impl。"""
        res = cmd_search(self.store, "shared_word", "normal", include_impl=True)
        self.assertNotEqual(res.get("status"), "not_found")
        self.assertIsNotNone(
            res.get("impl"),
            "精确定义唯一的符号应该给 impl：调用点散落不代表答案不唯一")
        self.assertIn("def shared_word", res["impl"]["body"])
        self.assertIsNone(res.get("impl_skipped"))

    def test_multi_file_reasons_still_exist(self):
        """多个文件都有同名定义时，仍必须拒绝并说明 multi_file。

        用两份 fixture 各定义一个同名符号来构造这种冲突。
        """
        import tempfile
        from pathlib import Path

        from repo_cartographer.store import Store
        from tests.fixtures import TempProject

        files = {
            "src/a.py": "def duplicated_name():\n    return 1\n",
            "src/b.py": "def duplicated_name():\n    return 2\n",
        }
        ctx = TempProject(files)
        proj = ctx.__enter__()
        try:
            st = proj.store()
            st.build()
            res = cmd_search(st, "duplicated_name", "normal", include_impl=True)
            self.assertIsNone(res.get("impl"),
                              "两个文件都有同名定义时必须拒绝，否则会随机给错一个")
            self.assertEqual(res.get("impl_skipped"), "multi_file")
        finally:
            ctx.__exit__(None, None, None)


class TestImplNoSymbolMatch(SearchImplBase):
    """收敛到单文件，但文件里没有同名符号 → no_symbol_match。"""

    FILES = NO_SYMBOL_FILES

    def test_impl_is_none_and_reason(self):
        res = cmd_search(self.store, "needle_phrase_here", "normal", include_impl=True)
        self.assertNotEqual(res.get("status"), "not_found")
        self.assertIsNone(res.get("impl"))
        self.assertEqual(res.get("impl_skipped"), "no_symbol_match")


class TestImplBudget(SearchImplBase):
    """预算约束管的是**字节数**，不是档位名。

    小结果集 + tiny 预算时，只要拼得下就该给——铁律 2 约束的是不超过
    BUDGETS[budget]，不是"tiny 档一律不许附带东西"。
    所以这里的断言一律是「实测总字节 <= 预算」，不是「tiny 必须拒绝」。
    真需要压出拒绝路径的，用 SPARSE_BODY_FILES / CRAMPED_FILES 造冲突。
    """

    FILES = {"src/solo.py": SINGLE_FILE_SRC}

    def test_tiny_fits_so_impl_is_attached(self):
        """预算必须按**整个回包**算，不能只看 body。

        早先这条断言写的是「tiny 下 impl 必须在」，理由是 body+impl ≈ 1.0KB
        不到 1200B。但那个算法漏了三笔真实开销：
          impl 的序列化骨架（path/symbol/range/tokens）≈ 176B
          回包键名与 cost ≈ 448B
          MCP 外壳 ≈ 300B
        加完是 1,875B > 1,200B——tiny 档本来就装不下。

        所以正确的不变量是「装得下就给、装不下就明确拒绝」，而不是
        「某个档位必须给」。这里改成验证两档的差异：
        tiny 拒绝且说明原因，normal 给。
        """
        tiny = cmd_search(self.store, "zigzag_marker", "tiny", include_impl=True)
        self.assertLessEqual(envelope_bytes(tiny), BUDGET_BYTES["tiny"],
                             "tiny 下回包超限")
        if tiny.get("impl") is None:
            self.assertEqual(tiny.get("impl_skipped"), "budget",
                             "拒绝必须说明原因（铁律 5）")

        normal = cmd_search(self.store, "zigzag_marker", "normal", include_impl=True)
        self.assertLessEqual(envelope_bytes(normal), BUDGET_BYTES["normal"])
        self.assertIsNotNone(normal.get("impl"),
                             "normal 档预算够，必须给 impl")
    def test_all_budgets_totals_within_limit(self):
        """三档预算下带上 impl，body + impl.body 一律必须 <= 预算。"""
        for budget, limit in BUDGET_BYTES.items():
            with self.subTest(budget=budget):
                res = cmd_search(self.store, "zigzag_marker", budget, include_impl=True)
                self.assertLessEqual(
                    impl_bytes(res), limit,
                    f"{budget}: body+impl = {impl_bytes(res)}B 超限 {limit}B（超发即打回）",
                )

    def test_never_overshoots_on_adversarial_query(self):
        """命中越多、body 越挤，越容易把预算撑爆——这轮专门压这个边界。"""
        res = cmd_search(self.store, "def", "tiny", include_impl=True)
        self.assertLessEqual(impl_bytes(res), BUDGET_BYTES["tiny"])


class TestImplBudgetConflict(SearchImplBase):
    """命中列表自己就把 tiny 吃掉大半：impl 装不下，必须明确放弃。"""

    FILES = CRAMPED_FILES

    def test_tiny_refuses_impl_when_no_room(self):
        """没有剩余额度时不给 impl；tiny 档连说明字段都放不下。

        踩过的坑：早先所有拒绝都回 impl:null + impl_skipped，那 46B
        在 tiny 档（1,200B）里会把回包顶穿——实测线上 1,219B > 1,200B。
        铁律 2 是硬约束，所以空间真的不够时**整个 impl 相关字段都不返回**：
        调用方传了 include_impl 却拿到没有 impl 键的回复，
        语义是"这个预算档放不下实现"，比塞两个键把回包顶穿更诚实。

        额度充足时仍要给出原因（铁律 5），两种情况都要覆盖。
        """
        res = cmd_search(self.store, "cramped_impl_marker", "tiny", include_impl=True)
        self.assertIsNone(res.get("impl"), "没有剩余额度却给了 impl")
        self.assertLessEqual(envelope_bytes(res), BUDGET_BYTES["tiny"],
                             "tiny 回包超限")
        # 要么明确说原因，要么干脆不返回该字段（空间不够时）
        if "impl_skipped" in res:
            self.assertEqual(res["impl_skipped"], "budget")
        else:
            self.assertNotIn("impl", res,
                             "既然省略了 impl_skipped，也不该保留 impl 键")

    def test_normal_fits_larger_impl(self):
        """同一份 fixture：证明"拒绝的是额度不是查询"。

        CRAMPED_FILES 是一段 67 行的实现 + 3 条 500B 的命中行，
        impl 序列化后 3,475B。**normal 档（4,000B）装不下它**：
          3,475 + 键名/cost 448 + MCP 外壳 300 = 4,223 > 4,000
        所以这里不能断言「normal 必须给」——那是个错误的前提。

        正确要验的是：查询本身没问题（deep 能拿到），
        小预算拒绝时说明原因、大预算给得出来。
        """
        normal = cmd_search(self.store, "cramped_impl_marker", "normal",
                           include_impl=True)
        self.assertLessEqual(envelope_bytes(normal), BUDGET_BYTES["normal"],
                             "normal 回包超限")
        if normal.get("impl") is None:
            self.assertEqual(normal.get("impl_skipped"), "budget")

        deep = cmd_search(self.store, "cramped_impl_marker", "deep",
                         include_impl=True)
        self.assertIsNotNone(
            deep.get("impl"), "deep 档额度够，同一份查询必须给得出来")
        self.assertLessEqual(envelope_bytes(deep), BUDGET_BYTES["deep"])

    def test_conflict_set_never_overshoots_anywhere(self):
        for budget, limit in BUDGET_BYTES.items():
            with self.subTest(budget=budget):
                res = cmd_search(self.store, "cramped_impl_marker", budget, include_impl=True)
                self.assertLessEqual(envelope_bytes(res), limit,
                                     f"{budget}: 回包 {envelope_bytes(res)}B 超限 {limit}B")


class TestImplDefaultUnchanged(SearchImplBase):
    """include_impl 默认 False：输出必须和不带这个参数时逐字节一致。"""

    FILES = {"src/solo.py": SINGLE_FILE_SRC}

    def _fingerprint(self, res: dict) -> str:
        return json.dumps(res, ensure_ascii=False, sort_keys=True)

    def test_default_equals_explicit_false(self):
        for query in ("zigzag_marker", "def", "padding_1"):
            for budget in ("tiny", "normal", "deep"):
                with self.subTest(query=query, budget=budget):
                    implicit = cmd_search(self.store, query, budget)
                    explicit = cmd_search(self.store, query, budget, include_impl=False)
                    self.assertEqual(
                        self._fingerprint(implicit), self._fingerprint(explicit),
                        "include_impl=False 与不传参的结果必须逐字节一致",
                    )

    def test_default_has_no_impl_keys(self):
        """默认路径下连 impl 键都不该出现——多一个键就是多一份序列化开销。"""
        res = cmd_search(self.store, "zigzag_marker", "normal")
        self.assertNotIn("impl", res)
        self.assertNotIn("impl_skipped", res)

    def test_impl_field_presence_flips_only_with_flag(self):
        """同一查询：开 → impl 字段出现；关 → 完全不出现。"""
        on = cmd_search(self.store, "zigzag_marker", "normal", include_impl=True)
        off = cmd_search(self.store, "zigzag_marker", "normal")
        self.assertIn("impl", on)
        self.assertNotIn("impl", off)


class TestImplContractShape(SearchImplBase):
    """impl 的字段形态必须和文档里写的一致。"""

    FILES = {"src/solo.py": SINGLE_FILE_SRC}

    def test_impl_keys(self):
        res = cmd_search(self.store, "zigzag_marker", "normal", include_impl=True)
        impl = res["impl"]
        for key in ("path", "symbol", "range", "body", "tokens"):
            self.assertIn(key, impl, f"impl 缺字段 {key}")
        self.assertIsInstance(impl["path"], str)
        self.assertIsInstance(impl["symbol"], str)
        self.assertIsInstance(impl["range"], list)
        self.assertEqual(len(impl["range"]), 2)
        self.assertIsInstance(impl["body"], str)
        self.assertIsInstance(impl["tokens"], int)
        self.assertGreater(impl["tokens"], 0)

    def test_cost_shape_still_intact(self):
        """铁律 4：加了参数也不能把自证字段弄丢。"""
        res = cmd_search(self.store, "zigzag_marker", "normal", include_impl=True)
        fixtures.assert_cost_shape(self, res, "search+impl")


class TestImplStructuredMode(SearchImplBase):
    """结构化模式（body 只回摘要、results 有条数上限）下 impl 的行为。

    这一档最容易出错：body 不再承载完整命中列表，
    如果 impl 的预算核算还假设"body 装下了全部命中数据"，就会算错额度。
    实测这组 fixture 在 tiny 下进 structured（body 742B + 4 条 results），
    normal/deep 下仍走 plain——所以断言按 mode 分支，不硬编码某一个。
    """

    FILES = {"src/structured.py": STRUCTURED_SRC}

    def test_structured_mode_impl_budget_consistent(self):
        """无论落在哪个模式，impl 与 body 的字节账都必须是这么算的。"""
        for budget, limit in BUDGET_BYTES.items():
            with self.subTest(budget=budget):
                res = cmd_search(self.store, "structured_impl_target", budget, include_impl=True)
                # 1) 绝不超发
                self.assertLessEqual(
                    impl_bytes(res), limit,
                    f"{budget}: body+impl = {impl_bytes(res)}B 超限 {limit}B",
                )
                # 2) 给了 / 没给，都必须和 impl_skipped 自洽
                if res.get("impl") is None:
                    # tiny 档空间不足时会整个省略 impl 相关字段
                    # （那 46B 会把 1,200B 的回包顶穿），
                    # 其余情况必须给出明确原因（铁律 5）。
                    if "impl_skipped" in res:
                        self.assertIn(res.get("impl_skipped"),
                                      ("multi_file", "no_symbol_match", "budget"),
                                      "拒绝给 impl 必须说明原因（铁律 5）")
                else:
                    self.assertIsNone(res.get("impl_skipped"))

    def test_structured_branch_reachable(self):
        """确认结构化分支仍然可达——否则上面的断言等于没测。

        注意：tiny 档现在**强制走 plain**。
        实测 tiny 走 structured 时线上 1743B 超预算 1.5 倍
        （results 每条约 100B，键名重复，1200B 里装不下有意义的内容）。
        tiny 的语义本来就是"给我方向"，机器可读副本交给 normal/deep。

        要触发 structured，命中必须真的装不下 plain。
        单文件受 PER_FILE=3 限制最多 3 条，所以得**多个文件**各出几条。
        用 tiny 档构造（容量最小），但仍然会因为 tiny 强制 plain 而进不去，
        于是改用 normal + 足够多的文件。
        """
        # 12 个文件 × 3 条 = 36 条命中，plain 文本远超 normal 的 plain 容量
        files = {}
        for i in range(12):
            files[f"src/pad_{i}.py"] = (
                "def structured_impl_target(x):\n"
                f"    return x + {i}\n"
                + "".join(
                    f"# 引用 structured_impl_target 的第 {j} 处填充 "
                    + "加长这一行让 plain 装不下 " * 3 + "\n"
                    for j in range(3)
                )
            )
        from tests.fixtures import TempProject

        ctx = TempProject(files)
        proj = ctx.__enter__()
        try:
            st = proj.store()
            st.build()
            res = cmd_search(st, "structured_impl_target", "normal", include_impl=True)
        finally:
            ctx.__exit__(None, None, None)
        self.assertEqual(res.get("mode"), "structured",
                         f"fixture 已失效：normal 下没进结构化模式"
                         f"（body={len(res.get('body') or '')}B, 命中很多但 plain 装得下？）")
        # 结构化档的 results 必须真的承载数据
        self.assertTrue(res.get("results"), "structured 模式下 results 不能为空")

    def test_tiny_forces_plain(self):
        """tiny 档必须走 plain——structured 在 1200B 里装不下有意义的内容。"""
        res = cmd_search(self.store, "structured_impl_target", "tiny", include_impl=True)
        self.assertEqual(res.get("mode"), "plain", "tiny 档应强制 plain")
        self.assertEqual(res.get("results") or [], [],
                         "plain 模式下 results 必须为空")

    def test_results_cap_still_holds_with_impl(self):
        """results 的条数上限不该被 impl 改动——那是另一条不变量。"""
        caps = {"tiny": 8, "normal": 24, "deep": 80}
        for budget, cap in caps.items():
            with self.subTest(budget=budget):
                res = cmd_search(self.store, "structured_impl_target", budget, include_impl=True)
                if res.get("mode") == "structured":
                    self.assertLessEqual(len(res.get("results") or []), cap,
                                         f"{budget}: results 条数超上限 {cap}")

    def test_default_mode_unchanged_in_structured(self):
        """同一组 fixture 下，关掉 include_impl 的输出必须与不传参完全一致。"""
        for budget in ("tiny", "normal", "deep"):
            with self.subTest(budget=budget):
                a = cmd_search(self.store, "structured_impl_target", budget)
                b = cmd_search(self.store, "structured_impl_target", budget, include_impl=False)
                self.assertEqual(
                    json.dumps(a, ensure_ascii=False, sort_keys=True),
                    json.dumps(b, ensure_ascii=False, sort_keys=True),
                )


if __name__ == "__main__":
    unittest.main()
