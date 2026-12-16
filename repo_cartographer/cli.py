"""argparse 入口。

    python -m repo_cartographer.cli --root . index
    python -m repo_cartographer.cli --root . --budget tiny map
    python -m repo_cartographer.cli --root . symbols "*.py"
    python -m repo_cartographer.cli --root . read repo_cartographer/store.py --anchor build
    python -m repo_cartographer.cli --root . search incremental
    python -m repo_cartographer.cli --root . dump --out map.json
    python -m repo_cartographer.cli selftest

约定：
  * 默认输出人类可读的报告（body + 一行 cost 标签），`--json` 输出完整 dict；
  * 退出码：0 成功；1 not_found / anchor_not_found；2 参数或运行错误；
  * Windows 下强制 UTF-8 重定向 stdout/stderr，避免中文乱码。
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

# --- Windows 中文乱码修复：必须在任何输出之前 ---
for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8")  # type: ignore[attr-defined]
    except Exception:
        pass

from . import BUDGETS, __version__
from . import cmd
from .store import Store

__all__ = ["main", "build_parser"]

DEFAULT_DB_NAME = ".repo-cartographer.db"


def _mk_store(args) -> Store:
    root = Path(args.root).resolve()
    db = Path(args.db).resolve() if args.db else root / DEFAULT_DB_NAME
    return Store(root=root, db=db)


def _emit(result: dict, as_json: bool) -> int:
    """输出结果并决定退出码。"""
    if as_json:
        print(json.dumps(result, ensure_ascii=False, indent=2, default=str))
    else:
        status = result.get("status", "ok")
        body = result.get("body")
        if body:
            # 人类可读模式：先刷掉多余空白行
            print(body)
        elif status != "ok":
            print(json.dumps(result, ensure_ascii=False, indent=2, default=str))
        elif result.get("human"):
            # index 这类没有 body 的命令，用 human 单行摘要
            print(result["human"])
        cost = result.get("cost") or {}
        if cost:
            print(
                "--- cost: bytes_raw={raw} bytes_sent={sent} tokens={tok} saving={sv}%".format(
                    raw=cost.get("bytes_raw", 0),
                    sent=cost.get("bytes_this_reply", 0),
                    tok=cost.get("tokens_this_reply", 0),
                    sv=cost.get("saving_pct", 0.0),
                ),
                file=sys.stderr,
            )

    status = result.get("status", "ok")
    if status == "ok":
        return 0
    if status in ("not_found", "anchor_not_found"):
        return 1
    return 2


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="repo-cartographer",
        description="给 coding agent 用的代码库结构化回读层：增量索引 + 硬预算切片 + 自证省了多少 token",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "示例:\n"
            "  repo-cartographer --root . index\n"
            "  repo-cartographer --root . --budget tiny map\n"
            '  repo-cartographer --root . symbols "*.py"\n'
            '  repo-cartographer --root . read repo_cartographer/store.py --anchor build\n'
            '  repo-cartographer --root . search incremental\n'
            "  repo-cartographer --root . dump --out map.json\n"
        ),
    )
    p.add_argument("--root", default=".", help="仓库根目录（默认当前目录）")
    p.add_argument("--db", default=None, help=f"索引库路径（默认 <root>/{DEFAULT_DB_NAME}）")
    p.add_argument(
        "--budget",
        default="normal",
        choices=sorted(BUDGETS),
        help="单次回复字节预算：tiny=1200 / normal=4000 / deep=12000",
    )
    p.add_argument("--json", action="store_true", help="输出完整 JSON（机器可读）")
    p.add_argument("--version", action="version", version=f"repo-cartographer {__version__}")

    # 全局开关在子命令后面也要能写（`index --json` 一样合法）
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--root", default=argparse.SUPPRESS, help="仓库根目录")
    common.add_argument("--db", default=argparse.SUPPRESS, help="索引库路径")
    common.add_argument(
        "--budget",
        default=argparse.SUPPRESS,
        choices=sorted(BUDGETS),
        help="tiny=1200 / normal=4000 / deep=12000",
    )
    common.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="输出 JSON")

    sub = p.add_subparsers(dest="command", metavar="<command>")

    sp = sub.add_parser("index", parents=[common], help="增量建索引（sha 未变的文件直接跳过）")
    sp.add_argument("--max-files", type=int, default=20000, help="最多索引多少个文件")
    sp.add_argument("--force", action="store_true", help="忽略 sha 缓存，全部重抽")
    sp.set_defaults(func=_cmd_index)

    sp = sub.add_parser("map", parents=[common], help="结构总览摘要（全量走 dump）")
    sp.add_argument("--top", type=int, default=25, help="列出多少个重点文件")
    sp.set_defaults(func=_cmd_map)

    sp = sub.add_parser("dump", parents=[common], help="把全量索引落盘成 JSON")
    sp.add_argument("--out", default=None, help="输出路径（相对路径按当前工作目录解析）")
    sp.set_defaults(func=_cmd_dump)

    sp = sub.add_parser("symbols", parents=[common], help="列出文件符号表，支持 glob")
    sp.add_argument("glob", nargs="?", default="*", help='文件 glob，如 "*.py" 或 "src/**/*.ts"')
    sp.set_defaults(func=_cmd_symbols)

    sp = sub.add_parser("read", parents=[common], help="读文件窗口（--anchor 定位到符号）")
    sp.add_argument("path", help="相对仓库根的路径，用 / 分隔")
    sp.add_argument("--anchor", default=None, help="符号名，返回 [行号-2, 行号-2+around]")
    sp.add_argument("--around", type=int, default=40, help="返回多少行（默认 40）")
    sp.set_defaults(func=_cmd_read)

    sp = sub.add_parser("search", parents=[common], help="搜符号名与全文")
    sp.add_argument("query", help="查询词，可用引号包短语")
    sp.add_argument(
        "--include-impl", action="store_true", dest="include_impl",
        help="命中收敛到单文件时，把那段实现一起带回来（省一次 read 往返）",
    )
    sp.set_defaults(func=_cmd_search)

    sp = sub.add_parser("deps", parents=[common], help="看某文件的 import 关系")
    sp.add_argument("path", help="相对仓库根的路径")
    sp.add_argument(
        "--reverse", action="store_true",
        help="反查：谁 import 了这个文件（回答「改这里会影响谁」）")
    sp.add_argument(
        "--depth", type=int, default=1,
        help="配合 --reverse：向上追几层依赖，默认 1，最大 5")
    sp.set_defaults(func=_cmd_deps)

    sp = sub.add_parser("stats", parents=[common], help="库的统计信息（不扫盘）")
    sp.set_defaults(func=_cmd_stats)

    sp = sub.add_parser("selftest", parents=[common], help="自检：预算、裁剪、增量、not_found 语义")
    sp.set_defaults(func=_cmd_selftest)

    return p


# --------------------------------------------------------------------- 子命令
def _cmd_index(args) -> int:
    with _mk_store(args) as store:
        r = store.build(max_files=args.max_files, force=args.force)
    return _emit({"status": "ok", **r, "human": _fmt_index(r)}, args.json)


def _fmt_index(r: dict) -> str:
    return (
        f"indexed={r['indexed']} skipped={r['skipped']} removed={r['removed']} "
        f"files={r['files']} symbols={r['symbols']} bytes={r['bytes']} "
        f"elapsed_ms={r['elapsed_ms']} db_bytes={r['db_bytes']}"
    )


def _cmd_map(args) -> int:
    with _mk_store(args) as store:
        r = cmd.cmd_map(store, budget=args.budget, top=args.top)
    return _emit(r, args.json)


def _cmd_dump(args) -> int:
    with _mk_store(args) as store:
        r = cmd.cmd_dump(store, out=args.out)
    return _emit(r, args.json)


def _cmd_symbols(args) -> int:
    with _mk_store(args) as store:
        r = cmd.cmd_symbols(store, args.glob, budget=args.budget)
    return _emit(r, args.json)


def _cmd_read(args) -> int:
    with _mk_store(args) as store:
        r = cmd.cmd_read(store, args.path, anchor=args.anchor, around=args.around, budget=args.budget)
    return _emit(r, args.json)


def _cmd_search(args) -> int:
    with _mk_store(args) as store:
        r = cmd.cmd_search(
            store, args.query, budget=args.budget,
            include_impl=getattr(args, "include_impl", False),
        )
    return _emit(r, args.json)


def _cmd_deps(args) -> int:
    with _mk_store(args) as store:
        r = cmd.cmd_deps(
            store, args.path, budget=args.budget,
            reverse=getattr(args, "reverse", False),
            depth=getattr(args, "depth", 1),
        )
    return _emit(r, args.json)


def _cmd_stats(args) -> int:
    with _mk_store(args) as store:
        r = store.stats()
    if args.json:
        print(json.dumps(r, ensure_ascii=False, indent=2, default=str))
    else:
        print(f"root={r['root']}")
        print(f"db={r['db']}  db_bytes={r['db_bytes']}")
        print(f"files={r['files']}  symbols={r['symbols']}  bytes={r['bytes']}")
        print("langs=" + ", ".join(f"{k}:{v}" for k, v in r["langs"].items()))
    return 0


# ------------------------------------------------------------------- selftest
def _cmd_selftest(args) -> int:
    """不依赖外部仓库的自检：全部用临时目录造 fixture。"""
    import tempfile
    import time
    import gc

    from .scan import extract_symbols, is_artifact, lang_of, walk
    from .tokens import est_tokens, head_bytes, utf8_len

    checks: list[tuple[str, bool, str]] = []

    def chk(name: str, cond: bool, detail: str = "") -> None:
        checks.append((name, bool(cond), detail))

    # --- tokens ---
    s = "def build(self):\n    return 1\n"
    chk("est_tokens>0", est_tokens(s) > 0, str(est_tokens(s)))
    chk("est_tokens('')==0", est_tokens("") == 0)
    chk("est_tokens CJK 单调", est_tokens("中文代码库") > est_tokens("abc"))
    for limit in (0, 1, 2, 3, 7, 100):
        cut, tr = head_bytes("中文中文中文abc", limit)
        chk(f"head_bytes<={limit}B", utf8_len(cut) <= limit, f"got={utf8_len(cut)}")
    cut, tr = head_bytes("中文", 4)  # 3 字节字符容不下第二个
    chk("head_bytes 不切半字", cut == "中" and tr, repr(cut))
    chk("head_bytes 放得下不裁", head_bytes("abc", 99) == ("abc", False))

    # --- scan ---
    chk("lang_of .py", lang_of(".py") == "py")
    chk("lang_of py", lang_of("py") == "py")
    chk("lang_of .md", lang_of(".md") == "doc")
    chk("lang_of .xyz", lang_of(".xyz") == "other")
    code = (
        "import os\n"
        "def alpha():\n"
        "    pass\n"
        "class Beta:\n"
        "    def gamma(self):\n"
        "        pass\n"
    )
    syms = extract_symbols(code, "py")
    names = [x["name"] for x in syms]
    chk("extract alpha", "alpha" in names, str(names))
    chk("extract Beta", "Beta" in names, str(names))
    chk("extract gamma", "gamma" in names, str(names))
    chk("行号正确", syms[0]["line"] == 2, str(syms[0]))
    chk("doc 标题", [x["name"] for x in extract_symbols("# T\n## U\n", "doc")] == ["T", "U"])

    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
        root = Path(td)
        (root / "pkg").mkdir()
        (root / "pkg" / "a.py").write_text("def hello():\n    pass\n", encoding="utf-8")
        (root / "pkg" / "b.ts").write_text("export function wow() {}\n", encoding="utf-8")
        (root / "node_modules").mkdir()
        (root / "node_modules" / "c.js").write_text("function skipme(){}", encoding="utf-8")
        (root / "README.md").write_text("# hi\n", encoding="utf-8")
        # 工具自身的产物必须被挡住
        (root / ".repo-cartographer.db").write_bytes(b"\x00\x01binary")
        (root / ".repo-cartographer.db-wal").write_bytes(b"\x00\x01binary")
        (root / "x.sqlite3").write_bytes(b"\x00\x01binary")
        got = walk(root, 100)
        rels = {str(p.relative_to(root)).replace("\\", "/") for p in got}
        chk("walk 跳过 node_modules", not any("node_modules" in r for r in rels), str(rels))
        chk("walk 收录 a.py", "pkg/a.py" in rels, str(rels))
        chk("walk 收录 README.md", "README.md" in rels, str(rels))
        chk("walk 跳过 .db", not any(".db" in r for r in rels), str(rels))
        chk("walk 跳过 sqlite", not any("sqlite" in r for r in rels), str(rels))
        chk("is_artifact wal", is_artifact(".repo-cartographer.db-wal"))
        chk("is_artifact 正常文件", not is_artifact("store.py"))

        # --- store 增量 ---
        db = root / ".rc-test.db"
        st = Store(root=root, db=db)
        r1 = st.build()
        chk("首次 indexed>0", r1["indexed"] > 0, str(r1))
        chk("首次 skipped==0", r1["skipped"] == 0, str(r1))
        t0 = time.perf_counter()
        r2 = st.build()
        dt = (time.perf_counter() - t0) * 1000
        chk("二次 indexed==0", r2["indexed"] == 0, str(r2))
        chk("二次 skipped==files", r2["skipped"] == r2["files"], str(r2))
        chk("二次很快", dt < max(800.0, r1["elapsed_ms"]), f"{dt:.1f}ms vs {r1['elapsed_ms']}ms")

        # 改一个文件 -> 只重抽那一个
        (root / "pkg" / "a.py").write_text("def hello():\n    pass\n\ndef added():\n    pass\n", encoding="utf-8")
        r3 = st.build()
        chk("改动后 indexed==1", r3["indexed"] == 1, str(r3))
        chk("改动后 skipped==files-1", r3["skipped"] == r3["files"] - 1, str(r3))

        # 删文件 -> 三表都清
        (root / "pkg" / "b.ts").unlink()
        r4 = st.build()
        chk("删除后 removed>=1", r4["removed"] >= 1, str(r4))
        chk("删除后 files 减一", r4["files"] == r3["files"] - 1, str(r4))
        chk("files 表无 b.ts", st.get_file("pkg/b.ts") is None)
        chk("symbols 表无 b.ts", st.symbols_of("pkg/b.ts") == [])

        # --- 命令 + 预算 ---
        for budget in ("tiny", "normal", "deep"):
            cap = BUDGETS[budget]
            for name, res in (
                ("map", cmd.cmd_map(st, budget=budget)),
                ("symbols", cmd.cmd_symbols(st, "*.py", budget=budget)),
                ("read", cmd.cmd_read(st, "pkg/a.py", anchor="hello", budget=budget)),
                ("read-top", cmd.cmd_read(st, "pkg/a.py", budget=budget)),
                ("search", cmd.cmd_search(st, "hello", budget=budget)),
            ):
                blen = utf8_len(res.get("body") or "")
                chk(f"{name}[{budget}] 不超预算", blen <= cap, f"{blen} > {cap}")
                chk(f"{name}[{budget}] 有 cost", "cost" in res, str(list(res)))

        rcost = cmd.cmd_read(st, "pkg/a.py", anchor="hello")["cost"]
        chk("cost 三元组齐全", {"bytes_raw", "tokens_this_reply", "saving_pct"} <= set(rcost), str(rcost))

        nf = cmd.cmd_read(st, "nope/missing.py")
        chk("read not_found", nf["status"] == "not_found" and "near_paths" in nf, str(nf))
        anf = cmd.cmd_read(st, "pkg/a.py", anchor="zzz_not_here")
        chk("anchor_not_found", anf["status"] == "anchor_not_found" and "available" in anf, str(anf))
        chk("available<=12", len(anf.get("available", [])) <= 12, str(len(anf.get("available", []))))

        # CJK 路径的预算也要对
        (root / "中文目录").mkdir()
        cjk = root / "中文目录" / "模块.py"
        cjk.write_text("def 函数():\n    return '中文注释' * 200\n", encoding="utf-8")
        st.build()
        rc = cmd.cmd_read(st, "中文目录/模块.py", budget="tiny")
        chk("CJK 路径可读", rc.get("status") == "ok", str(rc.get("status")))
        chk("CJK tiny 不超预算", utf8_len(rc.get("body") or "") <= BUDGETS["tiny"], str(rc.get("cost")))

        # dump 落盘
        out = root / "sub" / "deep" / "map.json"
        d = cmd.cmd_dump(st, out=str(out))
        chk("dump 写文件", out.exists() and d["status"] == "ok", str(d.get("out")))
        st.close()
        del st
        gc.collect()  # Windows 下句柄没放干净会卡住 TemporaryDirectory 清理

    failed = [c for c in checks if not c[1]]
    for name, ok, detail in checks:
        print(("PASS  " if ok else "FAIL  ") + name + (f"   [{detail}]" if detail and not ok else ""))
    print(f"\nselftest: {len(checks) - len(failed)}/{len(checks)} passed")
    return 0 if not failed else 1


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if not getattr(args, "func", None):
        parser.print_help()
        return 0
    try:
        return int(args.func(args) or 0)
    except FileNotFoundError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        print("interrupted", file=sys.stderr)
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
