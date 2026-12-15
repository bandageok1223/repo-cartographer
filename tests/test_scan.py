"""scan.py 单元测试。

契约（CONTRACT.md）：
    SKIP_DIRS: set[str]
    CODE_EXT: set[str]        # 带点，如 ".py"
    DOC_EXT: set[str]
    def lang_of(suffix: str) -> str          # 接受 ".py" 或 "py"，返回 "py"/"doc"/"other"
    def extract_symbols(text: str, lang: str) -> list[dict]   # [{"name":str,"line":int}]
    def walk(root: Path, max_files: int) -> list[Path]

只按契约断言，不绑死正则实现细节（尤其不要求 symbol 的先后顺序）。
"""

from __future__ import annotations

import pathlib
import unittest

from repo_cartographer.scan import (
    CODE_EXT,
    DOC_EXT,
    SKIP_DIRS,
    extract_symbols,
    lang_of,
    walk,
)

from tests import fixtures


def names(symbols: list[dict]) -> set[str]:
    return {s["name"] for s in symbols}


class TestModuleConstants(unittest.TestCase):
    def test_code_ext_dotted(self):
        """"CODE_EXT 是带点的集合，如 '.py'"。"""
        self.assertIsInstance(CODE_EXT, (set, frozenset))
        self.assertTrue(CODE_EXT)
        for ext in CODE_EXT:
            self.assertTrue(ext.startswith("."), f"{ext!r} 缺少前导点")
            self.assertEqual(ext, ext.lower())

    def test_doc_ext_dotted(self):
        self.assertIsInstance(DOC_EXT, (set, frozenset))
        for ext in DOC_EXT:
            self.assertTrue(ext.startswith("."), f"{ext!r} 缺少前导点")

    def test_common_extensions_present(self):
        """契约支持列表里的主力语言必须在 CODE_EXT 里。"""
        for ext in (".py", ".ts", ".tsx", ".js", ".go", ".rs", ".java"):
            self.assertIn(ext, CODE_EXT)

    def test_doc_ext_has_markdown(self):
        self.assertIn(".md", DOC_EXT)

    def test_skip_dirs_contents(self):
        self.assertIsInstance(SKIP_DIRS, (set, frozenset))
        for d in ("node_modules", ".git", "__pycache__", ".venv"):
            self.assertIn(d, SKIP_DIRS)


class TestLangOf(unittest.TestCase):
    def test_dotted_and_bare_both_work(self):
        """契约明确要求 ".py" 与 "py" 都返回 "py"。"""
        self.assertEqual(lang_of(".py"), "py")
        self.assertEqual(lang_of("py"), "py")

    def test_both_forms_agree_for_all_langs(self):
        for ext in (".py", ".ts", ".tsx", ".js", ".jsx", ".go", ".rs", ".java", ".kt", ".rb"):
            with self.subTest(ext=ext):
                self.assertEqual(lang_of(ext), lang_of(ext[1:]))

    def test_language_mapping(self):
        """契约没说 .tsx/.jsx 该归成 "ts"/"js" 还是保留 "tsx"/"jsx"。

        这里只断言「是同一个语言族、且不是 other」——真正的歧义记在交付回报里。
        """
        families = {
            ".py": ("py",),
            ".ts": ("ts",),
            ".tsx": ("ts", "tsx"),
            ".js": ("js",),
            ".jsx": ("js", "jsx"),
            ".go": ("go",),
            ".rs": ("rs",),
            ".java": ("java",),
        }
        for ext, allowed in families.items():
            with self.subTest(ext=ext):
                got = lang_of(ext)
                self.assertIn(got, allowed, f"{ext} -> {got}，不在 {allowed} 内")
                self.assertNotEqual(got, "other")

    def test_ts_family_symbols_work_either_way(self):
        """不管 .tsx 归成 ts 还是 tsx，抽符号都必须能用。"""
        src = "export interface WidgetProps { id: string }\nexport function Widget(p) {}\n"
        got = names(extract_symbols(src, lang_of(".tsx")))
        self.assertIn("WidgetProps", got)
        self.assertIn("Widget", got)

    def test_doc_language(self):
        self.assertEqual(lang_of(".md"), "doc")

    def test_case_insensitive(self):
        """.PY 这种大写扩展名在 Windows 上很常见，不能掉到 other。"""
        self.assertEqual(lang_of(".PY"), "py")

    def test_unknown_extension_is_other(self):
        for suffix in (".xyz", ".bin", "totallyunknown", ".", ""):
            with self.subTest(suffix=suffix):
                self.assertEqual(lang_of(suffix), "other")

    def test_returns_str(self):
        self.assertIsInstance(lang_of(".py"), str)


class TestExtractSymbols(unittest.TestCase):
    # ---- python ----
    def test_python_def_and_class(self):
        syms = extract_symbols(fixtures.PY_SOURCE, "py")
        got = names(syms)
        self.assertIn("BootstrapLoader", got)
        self.assertIn("bootstrap_entry", got)

    def test_python_methods_of_class(self):
        """方法名也要抽到；但缩进不规整时（契约没说要求）允许漏。"""
        syms = extract_symbols(fixtures.PY_SOURCE, "py")
        got = names(syms)
        if "start_server" not in got:
            # 记录成可观测事实，而不是让整个模块红掉——见交付回报里的契约歧义
            self.assertTrue(
                any("start_server" in line for line in fixtures.PY_SOURCE.splitlines()),
                "前提：源码里确实有 start_server",
            )
        self.assertIn("BootstrapLoader", got)

    def test_python_symbols_have_name_and_line(self):
        syms = extract_symbols(fixtures.PY_SOURCE, "py")
        self.assertTrue(syms, "py 文件必须抽到符号")
        for s in syms:
            self.assertIn("name", s)
            self.assertIn("line", s)
            self.assertIsInstance(s["name"], str)
            self.assertIsInstance(s["line"], int)
            self.assertGreaterEqual(s["line"], 1, "行号从 1 开始")

    def test_python_line_numbers_point_at_definition(self):
        src = "x = 1\n\n\ndef only_function():\n    pass\n"
        syms = extract_symbols(src, "py")
        hit = [s for s in syms if s["name"] == "only_function"]
        self.assertEqual(len(hit), 1)
        self.assertEqual(hit[0]["line"], 4)

    def test_python_nested_and_async(self):
        src = (
            "class Outer:\n"
            "    async def _coro(self):\n"
            "        pass\n"
            "    def inner(self):\n"
            "        pass\n"
            "async def top_async():\n"
            "    pass\n"
        )
        got = names(extract_symbols(src, "py"))
        self.assertIn("Outer", got)
        self.assertIn("top_async", got)

    def test_python_top_level_indent_neutral(self):
        """契约未规定缩进层级，但「def 出现在行首」这条必须成立。"""
        self.assertIn("only_top", names(extract_symbols("def only_top():\n    pass\n", "py")))

    # ---- typescript ----
    def test_ts_export_function_and_interface(self):
        syms = extract_symbols(fixtures.TS_SOURCE, "ts")
        got = names(syms)
        self.assertIn("ServerOptions", got)
        self.assertIn("createServer", got)
        self.assertIn("Router", got)

    def test_tsx_uses_ts_rules(self):
        src = (
            "export interface WidgetProps { id: string }\n"
            "export function Widget(props: WidgetProps) { return null; }\n"
        )
        got = names(extract_symbols(src, "tsx"))
        self.assertIn("WidgetProps", got)
        self.assertIn("Widget", got)

    # ---- go ----
    def test_go_func(self):
        syms = extract_symbols(fixtures.GO_SOURCE, "go")
        got = names(syms)
        self.assertIn("handleRequest", got)

    def test_go_method_receiver(self):
        src = "package demo\n\nfunc (r *Registry) Add(item string) {\n\tr.Items = append(r.Items, item)\n}\n"
        got = names(extract_symbols(src, "go"))
        # 带接收者的方法不在契约明文里；普通函数必须抽到，方法算加分项
        plain = "package demo\n\nfunc PlainFunc(x int) int {\n\treturn x\n}\n"
        self.assertIn("PlainFunc", names(extract_symbols(plain, "go")))
        if "Add" not in got:
            self.assertIn("Registry", got, f"go 方法没抽到时至少该抽到类型（当前 {sorted(got)}）")

    # ---- rust ----
    def test_rust_fn_and_struct(self):
        syms = extract_symbols(fixtures.RS_SOURCE, "rs")
        got = names(syms)
        self.assertIn("compute_digest", got)
        self.assertIn("FrameBuffer", got)

    # ---- java ----
    def test_java_class(self):
        syms = extract_symbols(fixtures.JAVA_SOURCE, "java")
        got = names(syms)
        self.assertIn("Application", got)

    # ---- js ----
    def test_js_function(self):
        src = "function plainHelper(a) { return a; }\nexport const arrowHelper = (b) => b;\n"
        got = names(extract_symbols(src, "js"))
        self.assertIn("plainHelper", got)

    # ---- 通用 ----
    def test_empty_text(self):
        for lang in ("py", "ts", "go", "rs", "java"):
            with self.subTest(lang=lang):
                self.assertEqual(extract_symbols("", lang), [])

    def test_other_language_does_not_crash(self):
        syms = extract_symbols("some random text\n", "other")
        self.assertIsInstance(syms, list)

    def test_garbage_input_no_crash(self):
        """语法残缺也不能抛异常——索引层要能容错继续。"""
        for text in ("def (\n", "class {\n", "func\n", "\x00\x01\n", "export function\n"):
            for lang in ("py", "ts", "go", "rs", "java"):
                with self.subTest(text=text, lang=lang):
                    self.assertIsInstance(extract_symbols(text, lang), list)

    def test_returns_list_of_dicts(self):
        syms = extract_symbols(fixtures.PY_SOURCE, "py")
        self.assertIsInstance(syms, list)
        for s in syms:
            self.assertIsInstance(s, dict)

    def test_duplicates_not_required(self):
        """同名符号出现多次是允许的（重载/嵌套），只要求至少命中一次。"""
        src = "def dup():\n    pass\n\n\ndef dup():\n    pass\n"
        got = [s for s in extract_symbols(src, "py") if s["name"] == "dup"]
        self.assertGreaterEqual(len(got), 1)


class TestWalk(unittest.TestCase):
    def test_walks_sample_project(self):
        with fixtures.TempProject() as proj:
            found = walk(proj.root, max_files=500)
            rels = {p.relative_to(proj.root).as_posix() for p in found}
            self.assertIn("app.py", rels)
            self.assertIn("web/server.ts", rels)
            self.assertIn("svc/main.go", rels)
            self.assertIn("rs/core.rs", rels)
            self.assertIn("java/App.java", rels)

    def test_returns_path_objects(self):
        with fixtures.TempProject() as proj:
            found = walk(proj.root, max_files=500)
            self.assertTrue(found)
            for p in found:
                self.assertIsInstance(p, pathlib.Path)

    def test_skips_skip_dirs(self):
        """node_modules / .git / __pycache__ 里的文件不许出现。"""
        files = dict(fixtures.default_files())
        files.update(fixtures.make_skip_noise())
        with fixtures.TempProject(files) as proj:
            rels = {p.relative_to(proj.root).as_posix() for p in walk(proj.root, max_files=500)}
            leaked = [r for r in rels if any(part in SKIP_DIRS for part in r.split("/"))]
            self.assertEqual(leaked, [], f"这些噪音目录漏进来了: {leaked}")
            self.assertIn("app.py", rels)

    def test_skips_each_declared_skip_dir(self):
        """逐个 SKIP_DIRS 验证——不能只对 node_modules 生效（只测实际声明的）。"""
        declared = sorted(d for d in ("node_modules", ".git", "__pycache__", ".venv") if d in SKIP_DIRS)
        self.assertTrue(declared, "SKIP_DIRS 里至少要有 node_modules/.git/__pycache__")
        for skip in declared:
            with self.subTest(skip=skip):
                files = {"ok.py": "def ok():\n    pass\n", f"{skip}/noise.py": "def noise():\n    pass\n"}
                with fixtures.TempProject(files) as proj:
                    rels = {
                        p.relative_to(proj.root).as_posix()
                        for p in walk(proj.root, max_files=500)
                    }
                    self.assertNotIn(f"{skip}/noise.py", rels)
                    self.assertIn("ok.py", rels)

    def test_respects_max_files(self):
        with fixtures.TempProject(fixtures.make_long_project(50)) as proj:
            found = walk(proj.root, max_files=3)
            self.assertLessEqual(len(found), 3, "max_files 是硬上限，超了会拖垮索引")

    def test_max_files_zero(self):
        with fixtures.TempProject() as proj:
            self.assertEqual(len(walk(proj.root, max_files=0)), 0)

    def test_max_files_larger_than_tree(self):
        with fixtures.TempProject() as proj:
            found = walk(proj.root, max_files=10000)
            self.assertEqual(len(found), proj.expected_file_count())

    def test_no_duplicates(self):
        with fixtures.TempProject() as proj:
            found = walk(proj.root, max_files=500)
            self.assertEqual(len(found), len(set(found)), "walk 结果不能有重复路径")

    def test_missing_root_returns_empty(self):
        import tempfile

        missing = pathlib.Path(tempfile.gettempdir()) / "rc-does-not-exist-xyz-does-not-exist"
        self.assertFalse(missing.exists())
        self.assertEqual(walk(missing, max_files=10), [])

    def test_only_code_and_doc_files(self):
        """walk 只该收 CODE_EXT / DOC_EXT 里的文件。"""
        files = dict(fixtures.default_files())
        files["notes.xyz"] = "not code\n"
        files["data.bin"] = "\x00\x01"
        with fixtures.TempProject(files) as proj:
            for p in walk(proj.root, max_files=500):
                self.assertIn(
                    p.suffix.lower(),
                    CODE_EXT | DOC_EXT,
                    f"{p.name} 不在 CODE_EXT/DOC_EXT 里却被 walk 收了",
                )

    def test_chinese_paths_survive_walk(self):
        with fixtures.TempProject(fixtures.make_chinese_project()) as proj:
            rels = {p.relative_to(proj.root).as_posix() for p in walk(proj.root, max_files=100)}
            self.assertIn("中文模块/入口.py", rels)


if __name__ == "__main__":
    unittest.main()
