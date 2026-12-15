"""bench.py 的过滤逻辑回归测试。

真机 bug 背景：`scripts/bench.py` 曾把 SQLite 的 `-wal` / `-shm` 文件当文本读，
虚拟出 403KB / 10 万 token，直接让基准数字失真。这里把过滤逻辑钉住。

bench.py 里过滤被拆成三个可直接 import 的纯函数：
    _is_index_artifact(path) -> bool   # 索引产物（.repo-cartographer*）
    _looks_binary(path) -> bool        # 前 8KB 含 NUL 字节
    _walk_files(root, limit) -> list   # 串起来用，是 naive 侧统计的唯一入口
所以这里既测单元（前两个），也测集成（_walk_files + strategy_naive）。
"""

from __future__ import annotations

import importlib.util
import sys
import tempfile
import unittest
from pathlib import Path

from tests import fixtures

REPO_ROOT = Path(__file__).resolve().parent.parent
BENCH_PATH = REPO_ROOT / "scripts" / "bench.py"

# 几百 KB 纯文本，塞进 -wal 会给 naive 侧虚增几十万 token
BIG_TEXT = ("SELECT * FROM files WHERE path = 'x';\n" * 12_000)


def load_bench():
    """按文件路径导入 scripts/bench.py（scripts/ 不是包，不能直接 import）。"""
    if not BENCH_PATH.exists():
        raise unittest.SkipTest(f"bench.py 不存在：{BENCH_PATH}")
    spec = importlib.util.spec_from_file_location("rc_bench_under_test", BENCH_PATH)
    if spec is None or spec.loader is None:
        raise unittest.SkipTest(f"无法加载 bench.py：{BENCH_PATH}")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


class BenchFilterTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.bench = load_bench()
        cls._ctx = fixtures.TempProject()
        cls.proj = cls._ctx.__enter__()

        root = cls.proj.root
        # ① 索引产物：故意塞大段文本
        (root / ".repo-cartographer.db").write_text(BIG_TEXT, encoding="utf-8")
        (root / ".repo-cartographer.db-wal").write_text(BIG_TEXT, encoding="utf-8")
        (root / ".repo-cartographer.db-shm").write_text(BIG_TEXT, encoding="utf-8")
        (root / ".repo-cartographer.selftest.json").write_text(BIG_TEXT, encoding="utf-8")
        # ② 带 NUL 的二进制文件（无已知二进制扩展名）
        (root / "blob.dat").write_bytes(b"\x00\x01\x02" + BIG_TEXT.encode("utf-8")[:4096])
        (root / "noext_binary").write_bytes(b"PK\x00\x00" + b"\x00" * 256)
        # ③ 对照组：正常文本文件，必须保留
        (root / "keeper.py").write_text("def keeper():\n    return 1\n", encoding="utf-8")

    @classmethod
    def tearDownClass(cls) -> None:
        cls._ctx.__exit__(None, None, None)

    # ---- 单元：_is_index_artifact ----

    def test_is_index_artifact_true_for_wal_shm(self):
        for name in (
            ".repo-cartographer.db",
            ".repo-cartographer.db-wal",
            ".repo-cartographer.db-shm",
            ".repo-cartographer.selftest.json",
        ):
            with self.subTest(name=name):
                self.assertTrue(
                    self.bench._is_index_artifact(self.proj.root / name),
                    f"{name} 应被识别为索引产物",
                )

    def test_is_index_artifact_false_for_source(self):
        for name in ("app.py", "docs/readme.md", "keeper.py"):
            with self.subTest(name=name):
                self.assertFalse(
                    self.bench._is_index_artifact(self.proj.root / name),
                    f"{name} 是正常源码，不该被当成索引产物",
                )

    # ---- 单元：_looks_binary ----

    def test_looks_binary_detects_nul(self):
        self.assertTrue(self.bench._looks_binary(self.proj.root / "blob.dat"))
        self.assertTrue(self.bench._looks_binary(self.proj.root / "noext_binary"))

    def test_looks_binary_false_for_text(self):
        self.assertFalse(self.bench._looks_binary(self.proj.root / "keeper.py"))
        self.assertFalse(self.bench._looks_binary(self.proj.root / "app.py"))

    def test_looks_binary_missing_file(self):
        self.assertTrue(
            self.bench._looks_binary(self.proj.root / "nope.bin"),
            "读不到的文件应保守当二进制处理",
        )

    # ---- 集成：_walk_files ----

    def _walked_names(self) -> set[str]:
        files = self.bench._walk_files(self.proj.root)
        return {p.name for p in files}

    def test_walk_files_excludes_index_artifacts(self):
        names = self._walked_names()
        for banned in (
            ".repo-cartographer.db",
            ".repo-cartographer.db-wal",
            ".repo-cartographer.db-shm",
            ".repo-cartographer.selftest.json",
        ):
            with self.subTest(banned=banned):
                self.assertNotIn(
                    banned,
                    names,
                    f"_walk_files 把索引产物 {banned} 收进来了——这会让基准虚增几十万 token",
                )

    def test_walk_files_excludes_binary(self):
        names = self._walked_names()
        self.assertNotIn("blob.dat", names, "含 NUL 的二进制文件被当文本收了")
        self.assertNotIn("noext_binary", names, "无扩展名的二进制文件被当文本收了")

    def test_walk_files_keeps_real_sources(self):
        names = self._walked_names()
        self.assertIn("keeper.py", names, "正常源码不该被误杀")
        self.assertIn("app.py", names)

    # ---- 集成：naive 策略的 token 数不得被污染 ----

    def test_naive_strategy_token_count_not_inflated(self):
        """naive 侧统计里绝不能出现索引产物的内容。"""
        result = self.bench.strategy_naive(self.proj.root)
        self.assertIsInstance(result, dict)
        self.assertIn("parts", result)
        part_names = {p["name"] for p in result["parts"]}
        for banned in (".repo-cartographer.db-wal", ".repo-cartographer.db-shm"):
            with self.subTest(banned=banned):
                self.assertNotIn(banned, part_names, f"naive 统计里混进了 {banned}")
                self.assertNotIn(banned, " ".join(part_names))

    def test_naive_tokens_under_sane_ceiling(self):
        """索引产物若被计入，token 会直接炸到十万级；这里卡一个合理上限。"""
        result = self.bench.strategy_naive(self.proj.root)
        # 真实源码总量约几 KB，加上文件清单，几万 token 已经很宽松
        self.assertLess(
            result["tokens"],
            60_000,
            f"naive 侧 token 数 {result['tokens']} 异常偏高，疑似把 -wal/-shm 当文本读了",
        )

    def test_naive_bytes_under_sane_ceiling(self):
        result = self.bench.strategy_naive(self.proj.root)
        self.assertLess(
            result["bytes"],
            300_000,
            f"naive 侧 bytes {result['bytes']} 异常偏高，疑似读进了索引产物",
        )


def _build_store(root: Path):
    """按契约 Store(root, db) 建一个索引，供 strategy_cartographer 使用。"""
    from repo_cartographer.store import Store

    db = root.parent / "bench_index.db"
    store = Store(root, db)
    built = store.build()
    db_bytes = sum(
        (Path(str(db) + suffix).stat().st_size if Path(str(db) + suffix).exists() else 0)
        for suffix in ("", "-wal", "-shm")
    )
    return store, db_bytes, built


class BenchStrategySmoke(unittest.TestCase):
    """bench 两条策略至少能跑通并给出结构完整的数字。"""

    @classmethod
    def setUpClass(cls) -> None:
        cls.bench = load_bench()

    def test_both_strategies_return_numbers(self):
        with fixtures.TempProject() as proj:
            naive = self.bench.strategy_naive(proj.root)
            store, db_bytes, _built = _build_store(proj.root)
            try:
                cart = self.bench.strategy_cartographer(
                    proj.root, store, fixtures.cmd_module(), None, db_bytes
                )
            finally:
                proj.close_store()
            for name, res in (("naive", naive), ("cartographer", cart)):
                with self.subTest(strategy=name):
                    self.assertIsInstance(res, dict)
                    self.assertIn("tokens", res)
                    self.assertIn("bytes", res)
                    self.assertIsInstance(res["tokens"], int)
                    self.assertGreaterEqual(res["tokens"], 0)

    def test_cartographer_saves_tokens(self):
        with fixtures.TempProject(fixtures.make_long_project(400)) as proj:
            naive = self.bench.strategy_naive(proj.root)
            store, db_bytes, _built = _build_store(proj.root)
            try:
                cart = self.bench.strategy_cartographer(
                    proj.root, store, fixtures.cmd_module(), None, db_bytes
                )
            finally:
                proj.close_store()
            self.assertGreater(
                naive["tokens"],
                0,
                "naive 侧 tokens 为 0，说明基准没读到内容",
            )
            # cart 侧排除索引本身占用（index_tokens 是常量性的元数据，不该算进回读成本）
            cart_reply = cart["tokens"] - cart.get("index_tokens", 0)
            self.assertLess(
                cart_reply,
                naive["tokens"],
                f"结构化回读没省：cart={cart_reply}(total={cart['tokens']}, "
                f"index={cart.get('index_tokens')}) naive={naive['tokens']}",
            )


if __name__ == "__main__":
    unittest.main()
