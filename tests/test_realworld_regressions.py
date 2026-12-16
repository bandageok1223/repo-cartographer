"""真实仓库测出来的三个问题的回归。

这些都不是靠读代码能发现的——是拿 flask / express / zod 真跑出来的。
"""
from __future__ import annotations

import unittest

from repo_cartographer import cmd
from tests import fixtures

# 模拟 express 那种 `Foo.prototype.bar = function bar() {}` 写法
EXPRESS_STYLE = (
    "var proto = module.exports = {};\n"
    "\n"
    "/*!\n"
    " * 一段 JSDoc\n"
    " */\n"
    "app.route = function route(path) {\n"
    "  return this.router.route(path);\n"
    "};\n"
    "\n"
    "app.use = function use(fn) {\n"
    "  return this;\n"
    "};\n"
)

# 模拟 router(req, res, function (err) { ... }) 这种调用
CALL_STYLE = (
    "function outer(req, res) {\n"
    "  router(req, res, function (err) {\n"
    "    res.send('x');\n"
    "  });\n"
    "}\n"
)

DUP_SYMBOL_A = "def shared_name(x):\n    return x + 1\n"
DUP_SYMBOL_B = "def shared_name(x):\n    return x * 2\n"


class TestJsAssignmentFunctions(unittest.TestCase):
    """赋值式函数定义要被抽出来。

    实测：express 的 lib/application.js 有 631 行，原规则只抽到 2 个符号，
    因为 20 多个方法全是 `app.init = function init() {` 这种写法。
    """

    def setUp(self) -> None:
        self._ctx = fixtures.TempProject({"lib/app.js": EXPRESS_STYLE})
        self.proj = self._ctx.__enter__()
        self.store = self.proj.store()
        self.store.build()

    def tearDown(self) -> None:
        self._ctx.__exit__(None, None, None)

    def test_assignment_style_extracted(self):
        names = [n for n, _ in self.store.symbols_of("lib/app.js")]
        self.assertIn("route", names, f"没抽出 app.route，实际 {names}")
        self.assertIn("use", names)

    def test_only_tail_of_dotted_name_used(self):
        """`app.route` 取 `route`，不取 `app`。"""
        names = [n for n, _ in self.store.symbols_of("lib/app.js")]
        self.assertNotIn("app", names, "点号左边不该被当成符号名")

    def test_impl_starts_before_javadoc(self):
        """实现切片要从注释开头起，不能以 `*/` 开头。

        实测：app.route 的定义在 256 行，line-2 正好是 254 的 `*/`，
        于是 body 第一行是 `*/`，看着像代码坏了。
        """
        res = cmd.cmd_search(self.store, "route", "deep", include_impl=True)
        impl = res.get("impl")
        self.assertIsNotNone(impl, f"没给 impl: {res.get('impl_skipped')}")
        first = impl["body"].splitlines()[0].strip()
        self.assertFalse(
            first.startswith("*/"),
            f"切片从注释结尾开始了：{first!r}")
        self.assertIn("function route", impl["body"])


class TestCallNotMistakenForDefinition(unittest.TestCase):
    """函数调用不能被当成方法定义。"""

    def test_callback_call_not_a_symbol(self):
        ctx = fixtures.TempProject({"lib/call.js": CALL_STYLE})
        proj = ctx.__enter__()
        try:
            st = proj.store()
            st.build()
            names = [n for n, _ in st.symbols_of("lib/call.js")]
            self.assertNotIn(
                "router", names,
                "`router(req, res, function (err) {` 是调用，不是定义")
        finally:
            ctx.__exit__(None, None, None)


class TestMultiFileGivesCandidates(unittest.TestCase):
    """多文件同名定义时，要给出候选路径。"""

    def setUp(self) -> None:
        self._ctx = fixtures.TempProject({
            "src/a.py": DUP_SYMBOL_A,
            "src/b.py": DUP_SYMBOL_B,
        })
        self.proj = self._ctx.__enter__()
        self.store = self.proj.store()
        self.store.build()

    def tearDown(self) -> None:
        self._ctx.__exit__(None, None, None)

    def test_candidates_listed(self):
        res = cmd.cmd_search(self.store, "shared_name", "normal", include_impl=True)
        self.assertEqual(res.get("impl_skipped"), "multi_file",
                         "两处定义就该拒，别替用户猜")
        cands = res.get("impl_candidates") or []
        paths = [c["path"] for c in cands]
        self.assertIn("src/a.py", paths)
        self.assertIn("src/b.py", paths)
        for c in cands:
            self.assertIn("line", c)


class TestNearPathsPrefersMatchingDirectory(unittest.TestCase):
    """路径候选要优先同目录的。

    实测（flask）：查 src/flask/ap.py 时，建议是 docs/api.rst、docs/appcontext.rst…
    只因为 basename 都以 "ap" 开头，而真正该给的是 src/flask/app.py。
    """

    FILES = {
        "src/flask/app.py": "x = 1\n",
        "src/flask/wrappers.py": "y = 2\n",
        "docs/api.rst": "doc\n",
        "docs/appcontext.rst": "doc\n",
        "docs/apps.rst": "doc\n",
    }

    def setUp(self) -> None:
        self._ctx = fixtures.TempProject(self.FILES)
        self.proj = self._ctx.__enter__()
        self.store = self.proj.store()
        self.store.build()

    def tearDown(self) -> None:
        self._ctx.__exit__(None, None, None)

    def test_same_dir_ranked_first(self):
        res = cmd.cmd_read(self.store, "src/flask/ap.py", budget="tiny")
        self.assertEqual(res.get("status"), "not_found")
        near = res.get("near_paths") or []
        self.assertTrue(near, "必须给候选")
        self.assertEqual(
            near[0], "src/flask/app.py",
            f"同目录的 app.py 该排第一，实际 {near}")


class TestSearchNotFoundGivesSomething(unittest.TestCase):
    """搜不到时不能只回一个空 available。"""

    def setUp(self) -> None:
        self._ctx = fixtures.TempProject({
            "src/render.py": "def render_template(x):\n    return x\n",
        })
        self.proj = self._ctx.__enter__()
        self.store = self.proj.store()
        self.store.build()

    def tearDown(self) -> None:
        self._ctx.__exit__(None, None, None)

    def test_typo_suggests_real_symbol(self):
        res = cmd.cmd_search(self.store, "render_templete")  # 少个 l
        self.assertEqual(res.get("status"), "not_found")
        avail = res.get("available") or []
        self.assertIn("render_template", avail,
                      f"拼错的词该提示正确拼写，实际 {avail}")

    def test_cost_reflects_reply(self):
        """not_found 的回复也有字节，cost 不能报 0。"""
        res = cmd.cmd_search(self.store, "render_templete")
        cost = res.get("cost") or {}
        self.assertGreater(cost.get("bytes_this_reply", 0), 0,
                           "not_found 回包也是真实字节，不能报 0")
        self.assertGreater(cost.get("tokens_this_reply", 0), 0)


if __name__ == "__main__":
    unittest.main()
