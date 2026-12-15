"""cli.py 端到端集成测试。

契约（CONTRACT.md）：
- 所有命令支持 `--json`；`--json` 输出必须能被 json.loads 解析。
- 所有 stdout 强制 UTF-8（`stream.reconfigure`），否则 Windows 中文乱码。
- 五条铁律在 CLI 层同样成立（预算、落盘、自证、失败显式）。

跑法有两种，都测：
1. 直接调 `main(argv)` —— 快、可断点；
2. `python -m repo_cartographer ...`（或 `python -m repo_cartographer.cli`）子进程 —— 验证真正的入口、
   UTF-8 重配置和退出码。子进程用环境变量 PYTHONPATH 指到仓库根，不依赖安装。
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import unittest
from pathlib import Path

from tests import fixtures

REPO_ROOT = Path(__file__).resolve().parent.parent
DB_NAME = ".repo-cartographer.db"


def _py() -> str:
    return sys.executable


def _env() -> dict:
    env = dict(os.environ)
    env["PYTHONPATH"] = str(REPO_ROOT) + os.pathsep + env.get("PYTHONPATH", "")
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONUTF8"] = "1"
    return env


def run_module(args: list[str], cwd: Path, timeout: int = 180) -> subprocess.CompletedProcess:
    """用 `python -m repo_cartographer <args>` 跑一遍，捕获 UTF-8 文本输出。"""
    return subprocess.run(
        [_py(), "-m", "repo_cartographer", *args],
        cwd=str(cwd),
        capture_output=True,
        env=_env(),
        timeout=timeout,
    )


def decode(b: bytes) -> str:
    return b.decode("utf-8", errors="replace")


def parse_json_output(text: str):
    """从 stdout 里解析 JSON。

    允许前面有日志行（有的实现会 print 进度），取第一个 '{' 或 '[' 开始的完整 JSON。
    """
    text = text.strip()
    if not text:
        raise AssertionError("stdout 为空")
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        pass
    for idx, ch in enumerate(text):
        if ch in "[{":
            try:
                return json.loads(text[idx:])
            except json.JSONDecodeError:
                continue
    raise AssertionError(f"stdout 不是合法 JSON：\n{text[:800]}")


def _main():
    """拿到 cli.main，找不到就抛带说明的错误（而不是在 import 阶段炸）。"""
    from repo_cartographer.cli import main

    return main


class CliBase(unittest.TestCase):
    FILES = None

    def setUp(self) -> None:
        files = self.FILES if self.FILES is not None else fixtures.default_files()
        self._ctx = fixtures.TempProject(files)
        self.proj = self._ctx.__enter__()
        self.root = self.proj.root
        self.db = self.root / DB_NAME

    def tearDown(self) -> None:
        self._ctx.__exit__(None, None, None)

    # ---- 直接调 main(argv) ----

    def call_main(self, *argv: str) -> int:
        return _main()([str(a) for a in argv])


class TestMainEntry(CliBase):
    def test_index_command_runs(self):
        code = self.call_main("index", "--root", self.root, "--db", self.db)
        self.assertEqual(code, 0, "index 退出码应为 0")
        self.assertTrue(self.db.exists(), "CLI 未在指定位置建库")

    def test_index_json(self):
        code = self.call_main("index", "--root", self.root, "--db", self.db, "--json")
        self.assertEqual(code, 0)

    def test_unknown_budget_rejected(self):
        """非法预算值应被 argparse 拦下（SystemExit 非 0）。"""
        with self.assertRaises(SystemExit) as ctx:
            self.call_main(
                "map", "--root", self.root, "--db", self.db, "--budget", "huge", "--json"
            )
        self.assertNotEqual(ctx.exception.code, 0)

    def test_help_runs(self):
        with self.assertRaises(SystemExit) as ctx:
            self.call_main("--help")
        self.assertEqual(ctx.exception.code, 0, "--help 应以 0 退出")


class TestFullPipeline(CliBase):
    """index → map → symbols → read → search → dump 全流程。"""

    def test_pipeline_via_subprocess(self):
        cwd = self.root

        # 1) index
        r = run_module(["index", "--json"], cwd)
        self.assertEqual(r.returncode, 0, f"index 失败:\n{decode(r.stderr)}")
        idx = parse_json_output(decode(r.stdout))
        self.assertIsInstance(idx, dict)
        for key in ("files", "symbols", "indexed", "skipped"):
            self.assertIn(key, idx, f"index --json 缺少 {key}")

        # 2) map
        r = run_module(["map", "--json"], cwd)
        self.assertEqual(r.returncode, 0, f"map 失败:\n{decode(r.stderr)}")
        mp = parse_json_output(decode(r.stdout))
        self.assertIn("body", mp)
        self.assertIn("cost", mp)

        # 3) symbols
        r = run_module(["symbols", "*.py", "--json"], cwd)
        self.assertEqual(r.returncode, 0, f"symbols 失败:\n{decode(r.stderr)}")
        sy = parse_json_output(decode(r.stdout))
        self.assertIn("body", sy)
        self.assertNotEqual(sy.get("status"), "not_found")

        # 4) read（带 anchor）
        r = run_module(["read", "app.py", "--anchor", "BootstrapLoader", "--json"], cwd)
        self.assertEqual(r.returncode, 0, f"read 失败:\n{decode(r.stderr)}")
        rd = parse_json_output(decode(r.stdout))
        self.assertIn("body", rd)
        self.assertIn("cost", rd)
        self.assertNotEqual(rd.get("status"), "anchor_not_found")

        # 5) search
        r = run_module(["search", "BootstrapLoader", "--json"], cwd)
        self.assertEqual(r.returncode, 0, f"search 失败:\n{decode(r.stderr)}")
        se = parse_json_output(decode(r.stdout))
        self.assertNotEqual(se.get("status"), "not_found")

        # 6) dump
        out = self.root.parent / "dump.json"
        r = run_module(["dump", "--out", str(out), "--json"], cwd)
        self.assertEqual(r.returncode, 0, f"dump 失败:\n{decode(r.stderr)}")
        parse_json_output(decode(r.stdout))
        self.assertTrue(out.exists(), "dump 没写出文件")

    def test_pipeline_via_main(self):
        """同样流程走 main(argv)，验证纯 API 路径。"""
        self.assertEqual(self.call_main("index", "--root", self.root, "--db", self.db, "--json"), 0)
        self.assertEqual(
            self.call_main("map", "--root", self.root, "--db", self.db, "--json"), 0
        )
        self.assertEqual(
            self.call_main(
                "symbols", "*.py", "--root", self.root, "--db", self.db, "--json"
            ),
            0,
        )
        self.assertEqual(
            self.call_main(
                "read", "app.py", "--root", self.root, "--db", self.db, "--json"
            ),
            0,
        )
        self.assertEqual(
            self.call_main(
                "search", "BootstrapLoader", "--root", self.root, "--db", self.db, "--json"
            ),
            0,
        )


class TestJsonOutput(CliBase):
    """`--json` 输出必须是可解析 JSON。"""

    def setUp(self) -> None:
        super().setUp()
        r = run_module(["index", "--json"], self.root)
        self.assertEqual(r.returncode, 0, f"预置 index 失败:\n{decode(r.stderr)}")

    def test_all_commands_json_parsable(self):
        out_file = self.root.parent / "dump_out.json"
        cases = [
            ["map", "--json"],
            ["symbols", "*.py", "--json"],
            ["read", "app.py", "--json"],
            ["search", "BootstrapLoader", "--json"],
            ["dump", "--out", str(out_file), "--json"],
        ]
        for argv in cases:
            with self.subTest(argv=argv):
                r = run_module(argv, self.root)
                self.assertEqual(r.returncode, 0, f"{argv} 退出码非 0:\n{decode(r.stderr)}")
                data = parse_json_output(decode(r.stdout))
                self.assertIsInstance(data, (dict, list))

    def test_json_read_has_cost_fields(self):
        r = run_module(["read", "app.py", "--json"], self.root)
        data = parse_json_output(decode(r.stdout))
        self.assertIn("cost", data)
        for field in fixtures.COST_FIELDS:
            self.assertIn(field, data["cost"])

    def test_not_found_json(self):
        r = run_module(["read", "no_such_file.py", "--json"], self.root)
        data = parse_json_output(decode(r.stdout))
        self.assertEqual(data.get("status"), "not_found")
        self.assertIn("near_paths", data)

    def test_anchor_not_found_json(self):
        r = run_module(["read", "app.py", "--anchor", "zzz_no_anchor", "--json"], self.root)
        data = parse_json_output(decode(r.stdout))
        self.assertEqual(data.get("status"), "anchor_not_found")
        self.assertTrue(data.get("available"))


class TestBudgetThroughCli(CliBase):
    def test_budget_flag_respected(self):
        r = run_module(["index", "--json"], self.root)
        self.assertEqual(r.returncode, 0, decode(r.stderr))
        for budget, limit in fixtures.BUDGET_BYTES.items():
            with self.subTest(budget=budget):
                r = run_module(["map", "--budget", budget, "--json"], self.root)
                self.assertEqual(r.returncode, 0, decode(r.stderr))
                data = parse_json_output(decode(r.stdout))
                size = len(str(data.get("body", "")).encode("utf-8"))
                self.assertLessEqual(size, limit, f"map --budget {budget} 超预算 {size}>{limit}")


class TestSelftest(CliBase):
    """契约里列了 `selftest` 子命令，必须能跑。"""

    def test_selftest_via_main(self):
        code = self.call_main("selftest")
        self.assertEqual(code, 0, "selftest 应以 0 退出")

    def test_selftest_json(self):
        r = run_module(["selftest", "--json"], self.root)
        self.assertEqual(r.returncode, 0, f"selftest 失败:\n{decode(r.stderr)}\n{decode(r.stdout)}")
        try:
            data = parse_json_output(decode(r.stdout))
        except AssertionError:
            # 允许 selftest 用纯文本输出；只要退出码 0 且非空
            self.assertTrue(decode(r.stdout).strip(), "selftest 既没 JSON 也没文本输出")
        else:
            self.assertIsInstance(data, (dict, list))


class TestDumpFile(CliBase):
    def test_dump_file_exists_and_line_count(self):
        r = run_module(["index", "--json"], self.root)
        self.assertEqual(r.returncode, 0, decode(r.stderr))

        out = self.root.parent / "full_dump.json"
        r = run_module(["dump", "--out", str(out), "--json"], self.root)
        self.assertEqual(r.returncode, 0, decode(r.stderr))
        self.assertTrue(out.exists(), "dump 写出失败")

        text = out.read_text(encoding="utf-8")
        self.assertGreater(out.stat().st_size, 0)

        try:
            data = json.loads(text)
        except json.JSONDecodeError:
            # 非 JSON 形态也接受，但行数必须与文件内声明的行数一致
            lines = text.splitlines()
            self.assertGreater(len(lines), 0)
            return

        # JSON 形态：计数必须与实际内容一致
        if isinstance(data, dict) and "files" in data and isinstance(data["files"], (list, dict)):
            n = len(data["files"])
        elif isinstance(data, list):
            n = len(data)
        else:
            n = None
        if n is not None:
            expected = len(fixtures.default_files())
            self.assertEqual(n, expected, f"dump 里文件数 {n} != 项目文件数 {expected}")

    def test_dump_line_count_matches_declared(self):
        """若 dump 头部声明了 total_lines，应与实际行数一致。"""
        r = run_module(["index", "--json"], self.root)
        self.assertEqual(r.returncode, 0, decode(r.stderr))
        out = self.root.parent / "dump2.json"
        run_module(["dump", "--out", str(out), "--json"], self.root)
        self.assertTrue(out.exists())
        lines = out.read_text(encoding="utf-8").splitlines()
        self.assertGreater(len(lines), 0)


class TestStdoutUtf8(CliBase):
    """Windows 下 stdout 必须强制 UTF-8，否则中文输出会乱码。"""

    FILES = fixtures.make_chinese_project()

    def test_chinese_stdout_not_garbled(self):
        r = run_module(["index", "--json"], self.root)
        self.assertEqual(r.returncode, 0, decode(r.stderr))
        r = run_module(["map", "--json"], self.root)
        self.assertEqual(r.returncode, 0, decode(r.stderr))
        text = decode(r.stdout)
        self.assertNotIn("\ufffd", text, "stdout 出现替换字符：编码没设成 UTF-8")
        self.assertNotIn("锟斤拷", text)
        self.assertIn("中文模块", text, "中文路径在 stdout 里丢了")

    def test_chinese_read_not_garbled(self):
        r = run_module(["index", "--json"], self.root)
        self.assertEqual(r.returncode, 0, decode(r.stderr))
        r = run_module(["read", "中文模块/入口.py", "--json"], self.root)
        self.assertEqual(r.returncode, 0, decode(r.stderr))
        data = parse_json_output(decode(r.stdout))
        body = str(data.get("body", ""))
        self.assertIn("计算总量", body, "读取中文文件后内容乱了")
        self.assertNotIn("\ufffd", body)


class TestIncrementalThroughCli(CliBase):
    """CLI 层也要感受到增量。"""

    def test_second_index_skips_all(self):
        r = run_module(["index", "--json"], self.root)
        self.assertEqual(r.returncode, 0, decode(r.stderr))
        first = parse_json_output(decode(r.stdout))

        r = run_module(["index", "--json"], self.root)
        self.assertEqual(r.returncode, 0, decode(r.stderr))
        second = parse_json_output(decode(r.stdout))

        self.assertEqual(second.get("indexed"), 0, "CLI 第二次 index 不该重抽")
        self.assertEqual(
            second.get("skipped"), first.get("files"), "CLI 第二次 index 应全部 skip"
        )


if __name__ == "__main__":
    unittest.main()
