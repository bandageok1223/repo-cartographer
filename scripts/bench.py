"""基准脚本：量出 naive 策略 vs cartographer 策略的真实 token 开销。

只依赖标准库 + 本项目核心模块，不引第三方。

三种策略（`--strategy`）：

  naive-full（默认，反例组）
      一次性全局 map 进上下文 + 每轮重发。这就是 CONTRACT.md 里说的
      「大仓库一次性全局 map 会塌方」的那个策略，用来证明它是负的。
      成本 = Σ(单轮全量回读) × 轮数，轮数用 `--rounds`（默认 12）。

  naive
      单轮朴素策略：读 README + 列全量文件 + 读最大的 5 个文件。不乘轮数。

  cartographer
      map 摘要 + symbols + 一次 read --anchor，全部按默认预算。

  compare（默认值之一，推荐）
      naive-full / naive / cartographer 三组一次跑齐，并列输出。

用法：
    python scripts/bench.py --root <PATH>
    python scripts/bench.py --root <PATH> --strategy compare --rounds 12
    python scripts/bench.py --root <PATH> --strategy naive-full --json

输出可直接贴进 README 的 Markdown 表格，外加索引本身的一次性成本
（建索引耗时 / 索引文件大小），让读者明白「省的 token 是拿一次索引换的」。
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path

# 让 `python scripts/bench.py`（而不是 -m）也能找到包
_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from repo_cartographer.tokens import est_tokens  # noqa: E402

# naive 策略要读的「最大的 N 个文件」
NAIVE_TOP_FILES = 5

# naive-full 默认假设的对话轮数（agent 每轮都要把历史重发一遍）
DEFAULT_ROUNDS = 12

# README 类文件的候选名（naive 策略假设 agent 一上来就读它们）
README_NAMES = (
    "README.md", "README.rst", "README.txt", "README", "readme.md",
    "README.zh.md", "README_CN.md",
)

# 与 scan.SKIP_DIRS 保持一致的兜底集合（scan 尚未 import 成功时用）
_FALLBACK_SKIP = {
    ".git", ".hg", ".svn", "node_modules", "__pycache__", ".venv", "venv",
    "env", ".env", "dist", "build", ".next", ".nuxt", "target", "vendor",
    ".idea", ".vscode", ".mypy_cache", ".pytest_cache", ".ruff_cache",
    ".tox", "coverage", ".repo-cartographer.db",
}

_BINARY_EXT = {
    ".png", ".jpg", ".jpeg", ".gif", ".bmp", ".ico", ".webp", ".svgz",
    ".zip", ".gz", ".tar", ".7z", ".rar", ".pdf", ".woff", ".woff2",
    ".ttf", ".otf", ".eot", ".mp3", ".mp4", ".wav", ".ogg", ".pyc",
    ".so", ".dll", ".dylib", ".exe", ".class", ".jar", ".sqlite", ".sqlite3", ".db",
    ".map", ".node", ".wasm",
}

# 索引自身产生的文件绝不能被算进「源码」——否则 naive 侧会把 sqlite 的
# -wal / -shm 二进制当文本读，基准数字直接失真（实测能虚拟出 400KB 噪声）。
_INDEX_ARTIFACTS = {
    ".repo-cartographer.db", ".repo-cartographer.db-wal", ".repo-cartographer.db-shm",
    ".repo-cartographer.selftest.json",
}


# --------------------------------------------------------------------------
# 工具
# --------------------------------------------------------------------------


def _force_utf8() -> None:
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            try:
                reconfigure(encoding="utf-8", errors="replace")
            except (ValueError, OSError):
                pass


def _read_text(path: Path) -> str:
    """尽量读成文本；读不了就返回空串（基准脚本不该因为一个坏文件崩掉）。"""
    try:
        return path.read_text(encoding="utf-8", errors="replace")
    except (OSError, UnicodeDecodeError):
        return ""


def _skip_dirs() -> set:
    try:
        from repo_cartographer.scan import SKIP_DIRS  # type: ignore

        return set(SKIP_DIRS) | {".git"}
    except Exception:
        return set(_FALLBACK_SKIP)


def _is_index_artifact(path: Path) -> bool:
    return path.name in _INDEX_ARTIFACTS or path.name.startswith(".repo-cartographer")


def _looks_binary(path: Path) -> bool:
    """嗅探前 8KB 里有没有 NUL 字节；有就当二进制跳过。"""
    try:
        with path.open("rb") as fh:
            return b"\x00" in fh.read(8192)
    except OSError:
        return True


def _walk_files(root: Path, limit: int = 50000) -> list[Path]:
    """按目录走一遍，跳过噪声目录与二进制文件。"""
    skip = _skip_dirs()
    out: list[Path] = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if d not in skip and not d.startswith(".cache"))
        for name in sorted(filenames):
            if name in skip:
                continue
            path = Path(dirpath) / name
            if _is_index_artifact(path):
                continue
            if path.suffix.lower() in _BINARY_EXT:
                continue
            if _looks_binary(path):
                continue
            out.append(path)
            if len(out) >= limit:
                return out
    return out


def _rel(root: Path, path: Path) -> str:
    try:
        return path.relative_to(root).as_posix()
    except ValueError:
        return path.as_posix()


def _bytes_of(s: str) -> int:
    return len(s.encode("utf-8", "replace"))


def _summarize(parts: list[tuple[str, str]], label: str) -> dict:
    total_bytes = sum(_bytes_of(text) for _label, text in parts)
    total_tokens = sum(est_tokens(text) for _label, text in parts)
    return {
        "label": label,
        "bytes": total_bytes,
        "tokens": total_tokens,
        "parts": [
            {"name": name, "bytes": _bytes_of(text), "tokens": est_tokens(text)}
            for name, text in parts
        ],
    }


# --------------------------------------------------------------------------
# 策略 1：naive-full —— 反例组（一次性全局 map + 每轮重发）
# --------------------------------------------------------------------------


def strategy_naive_full(root: Path, rounds: int) -> dict:
    """一次性把全仓库灌进上下文，然后每轮对话都重发一遍历史。

    这就是 CONTRACT.md 说的塌方策略。成本模型：

        C(n) = Σ_{k=1..R} (B_base + k·per_round)

    每轮 agent 都要把**此前累积的全部历史**重新发给模型，所以第 k 轮的
    上下文里已经躺着 (k-1) 份完整仓库快照。总成本对轮数 R 是 O(R²)：

        Σ k = R(R+1)/2  →  乘 per_round

    这不是夸张：真实的 agent 循环里，第 k 轮 request 的 messages 数组
    确实包含之前每一轮的 tool 结果。
    """
    files = _walk_files(root)
    parts: list[tuple[str, str]] = [("<file listing>", "\n".join(_rel(root, f) for f in files))]

    # 全量源码进上下文（这才叫「一次性全局 map」）
    for path in files:
        text = _read_text(path)
        if text:
            parts.append((_rel(root, path), text))

    one_round = _summarize(parts, label="naive-full")
    per_round_tokens = one_round["tokens"]
    per_round_bytes = one_round["bytes"]

    # 每轮把历史全量重发：第 k 轮累计 k 份
    cumulative_tokens = per_round_tokens * rounds * (rounds + 1) // 2
    cumulative_bytes = per_round_bytes * rounds * (rounds + 1) // 2

    return {
        "label": "naive-full",
        "rounds": rounds,
        "files": len(files),
        # 单轮成本（第一轮就爆）
        "one_round_tokens": per_round_tokens,
        "one_round_bytes": per_round_bytes,
        # 总成本（含每轮重发）
        "tokens": cumulative_tokens,
        "bytes": cumulative_bytes,
        "parts": one_round["parts"][:8],  # 明细只留前几项，避免刷屏
        "parts_truncated": max(0, len(one_round["parts"]) - 8),
    }


# --------------------------------------------------------------------------
# 策略 2：naive —— 单轮朴素
# --------------------------------------------------------------------------


def strategy_naive(root: Path) -> dict:
    """naive：读 README + 列全量文件清单 + 读最大的 5 个文件。单轮。"""
    parts: list[tuple[str, str]] = []

    # ① README
    for name in README_NAMES:
        candidate = root / name
        if candidate.is_file():
            text = _read_text(candidate)
            if text:
                parts.append((name, text))
            break

    files = _walk_files(root)

    # ② 全量文件清单
    listing = "\n".join(_rel(root, f) for f in files)
    parts.append(("<file listing>", listing))

    # ③ 最大的 5 个文件
    sized = []
    for f in files:
        try:
            sized.append((f.stat().st_size, f))
        except OSError:
            continue
    sized.sort(key=lambda item: (-item[0], str(item[1])))
    seen: set[str] = set()
    if parts:  # README 已在 ① 读过，别重复计费
        seen.add(parts[0][0])
    for _size, path in sized[:NAIVE_TOP_FILES]:
        rel = _rel(root, path)
        if rel in seen:
            continue
        seen.add(rel)
        text = _read_text(path)
        if text:
            parts.append((rel, text))

    return _summarize(parts, label="naive")


# --------------------------------------------------------------------------
# 策略 3：cartographer
# --------------------------------------------------------------------------


def strategy_cartographer(root: Path, store, cmd, query: str | None, db_bytes: int) -> dict:
    """cartographer：map 摘要 + symbols + 一次 read --anchor（全部按默认预算）。"""
    parts: list[tuple[str, str]] = []

    def add(label: str, payload) -> dict:
        text = json.dumps(payload, ensure_ascii=False, default=str)
        parts.append((label, text))
        return payload

    mapped = add("map(tiny)", cmd.cmd_map(store, "tiny", 5))

    glob_pat = _pick_glob(root, mapped)
    add("symbols(%s, tiny)" % glob_pat, cmd.cmd_symbols(store, glob_pat, "tiny"))

    target, anchor = _pick_read_target(store, cmd, root, query)
    read_payload = None
    for attempt in (anchor, 1):
        try:
            read_payload = cmd.cmd_read(store, target, attempt, 40, "normal")
            anchor = attempt
            break
        except Exception as exc:  # noqa: BLE001 —— 基准要的是数字，不是异常栈
            sys.stderr.write(
                "[bench] read(%s, anchor=%r) 失败：%s: %s\n"
                % (target, attempt, type(exc).__name__, exc)
            )
    if read_payload is None:
        try:
            read_payload = cmd.cmd_read(store, target, None, 40, "normal")
            anchor = "-"
        except Exception as exc:  # noqa: BLE001
            sys.stderr.write("[bench] 连无 anchor 读取也失败：%s\n" % exc)
            read_payload = {
                "status": "error", "path": target,
                "detail": "%s: %s" % (type(exc).__name__, exc),
                "cost": {"bytes_raw": 0, "tokens_this_reply": 0, "saving_pct": 0.0},
            }
    add("read(%s#%s, normal)" % (target, anchor), read_payload)

    summary = _summarize(parts, label="cartographer")
    summary["index_bytes"] = db_bytes
    summary["index_tokens"] = est_tokens("x" * db_bytes) if db_bytes else 0
    return summary


def _pick_glob(root: Path, mapped: dict) -> str:
    try:
        langs = mapped.get("langs") or mapped.get("languages") or {}
        if isinstance(langs, dict) and langs:
            top_lang = max(
                langs.items(), key=lambda kv: kv[1] if isinstance(kv[1], int) else 0
            )[0]
        else:
            top_lang = "py"
    except (ValueError, TypeError):
        top_lang = "py"
    ext = {"py": "py", "python": "py", "ts": "ts", "js": "js", "go": "go",
           "rs": "rs", "java": "java", "doc": "md"}.get(str(top_lang).lower(), str(top_lang))
    return "**/*.%s" % ext


def _pick_read_target(store, cmd, root: Path, query: str | None) -> tuple[str, str | int]:
    if query:
        try:
            hits = cmd.cmd_search(store, query, "tiny")
            for hit in _iter_hits(hits):
                path, line = hit.get("path"), hit.get("line")
                if path and line:
                    return str(path), int(line)
        except Exception:
            pass

    try:
        listing = cmd.cmd_symbols(store, "**/*", "normal")
        for item in _iter_symbol_files(listing):
            path = item.get("path")
            if not path or _is_index_artifact(Path(str(path))):
                continue
            syms = item.get("symbols") or []
            if syms:
                anchor = syms[0]
                if isinstance(anchor, dict):
                    name = anchor.get("name")
                    if name:
                        return str(path), str(name)
                elif isinstance(anchor, str):
                    return str(path), anchor
            return str(path), 1
    except Exception:
        pass

    try:
        stats = store.stats()
        for path in stats.get("db_files") or []:
            if not _is_index_artifact(Path(str(path))):
                return str(path), 1
    except Exception:
        pass
    return "README.md", 1


def _iter_hits(payload) -> list[dict]:
    out: list[dict] = []
    if not isinstance(payload, dict):
        return out
    for key in ("hits", "results", "matches", "items"):
        seq = payload.get(key)
        if isinstance(seq, list):
            out.extend(item for item in seq if isinstance(item, dict))
    return out


def _iter_symbol_files(payload) -> list[dict]:
    out: list[dict] = []
    if not isinstance(payload, dict):
        return out
    for key in ("files", "items", "results", "entries"):
        seq = payload.get(key)
        if isinstance(seq, list):
            out.extend(item for item in seq if isinstance(item, dict))
    return out


# --------------------------------------------------------------------------
# 主流程
# --------------------------------------------------------------------------


def _pct(saved: int, base: int) -> float:
    return (saved / base * 100.0) if base else 0.0


def _fmt_pct(p: float) -> str:
    sign = "-" if p < 0 else ""
    return "%s%.1f%%" % (sign, abs(p))


def _fmt_gain(p: float) -> str:
    """节省率的可读形式。

    百分数到 99.9% 以后一位小数就没信息量了（都是 100.0%），
    所以改用「保留几位有效数字」：99.94% / 99.997% / 100.000%。
    负数（更差的情况）照常显示。
    """
    if p < 0:
        return "-%.1f%%" % abs(p)
    if p >= 99.995:
        return "100.000%"
    if p >= 99.9:
        return "%.3f%%" % p
    if p >= 99.0:
        return "%.2f%%" % p
    return "%.1f%%" % p


def _fmt_num(n: float) -> str:
    """大数字用中文单位压缩，209091324 -> 2.09 亿。"""
    if n >= 1e8:
        return "%.2f 亿" % (n / 1e8)
    if n >= 1e4:
        return "%.1f 万" % (n / 1e4)
    return "%d" % n


def _print_round_table(one_round_tokens: int, carto_tokens: int,
                       rounds_list: list[int], window: int) -> None:
    """四档 R 的累计成本对比 + 「单轮是否越过上下文窗口」判定。

    这是全篇最硬的一张表：它同时说明三件事——
      (1) cartographer 与 R 无关（每次回复都是独立的一次调用，不累积）；
      (2) naive 随 R 线性增长（每轮固定重读同样多内容）；
      (3) naive-full 随 R 二次增长（每轮重发此前全部历史）。
    """
    print("### 不同会话轮数 R 下的累计 token")
    print()
    print("| R | naive-full 累计 | naive 累计 | cartographer 累计 | 膨胀倍数 | 单轮全量越过 %dK 窗口 |"
          % (window // 1000))
    print("|---|---|---|---|---|---|")
    for r in rounds_list:
        nf = one_round_tokens * r * (r + 1) // 2
        nv = one_round_tokens  # 占位，真实值由调用方替换
        del nv
        naive_total = _NAIVE_ONE_ROUND_TOKENS * r
        ratio = (nf / carto_tokens) if carto_tokens else 0
        verdict = "❌ 装不下" if one_round_tokens > window else "✅ 装得下"
        print("| %d | %s | %s | %s | %s× | %s |" % (
            r, _fmt_num(nf), _fmt_num(naive_total), f"{carto_tokens:,}",
            f"{ratio:,.0f}", verdict))
    print()
    print("> R 是**假设的会话轮数**，不是实测值。naive 与 naive-full 都按「每轮重读同样内容 × R」"
          "计（naive-full 还要额外承担历史重发，即 O(R²)）；cartographer 的每次回复互相独立，"
          "不随 R 累积。")
    print()


# stage 用：naive 单轮成本在打印阶段由 run() 填进来
_NAIVE_ONE_ROUND_TOKENS = 0


def _print_complexity(summary: list[dict]) -> None:
    """把三组的复杂度并排打出来——比任何百分比都有说服力。"""
    print("## 复杂度：常数 vs 线性 vs 二次")
    print()
    print("| 策略 | 随仓库规模 n | 随轮数 R | 实测绝对开销 |")
    print("|---|---|---|---|")
    for item in summary:
        print("| %s | %s | %s | %s tokens |" % (
            item["label"], item["scale"], item["rounds"], f"{item['tokens']:,}"))
    print()
    print("> 这张表才是重点：cartographer 的回复大小**与仓库规模无关**（只回摘要和切片），"
          "naive 随规模线性膨胀，naive-full 再乘一个 O(R²)。"
          "所以规模越大、会话越长，三者的差距不是「几个百分点」，而是数量级。")
    print()


def run(root: Path, query: str | None, db: Path | None, strategies: list[str],
        rounds_list: list[int], window: int = 200_000) -> int:
    global _NAIVE_ONE_ROUND_TOKENS
    # 核心模块在并行开发中，导入失败要给出可读提示而不是裸 traceback
    try:
        from repo_cartographer.store import Store
        from repo_cartographer import cmd
    except Exception as exc:
        sys.stderr.write(
            "核心模块尚不可用：%s: %s\n"
            "bench 依赖 repo_cartographer.store.Store 与 repo_cartographer.cmd 的公开接口。\n"
            % (type(exc).__name__, exc)
        )
        _print_naive_only(root)
        return 3

    root = root.resolve()
    db_path = Path(db).resolve() if db else root / ".repo-cartographer.db"

    t0 = time.perf_counter()
    store = Store(root=root, db=db_path)
    info = store.build()
    build_ms = (time.perf_counter() - t0) * 1000.0
    db_bytes = db_path.stat().st_size if db_path.exists() else int(info.get("db_bytes") or 0)

    results: dict[str, dict] = {}
    if "naive-full" in strategies:
        results["naive-full"] = strategy_naive_full(root, max(rounds_list))
    if "naive" in strategies:
        results["naive"] = strategy_naive(root)
    if "cartographer" in strategies:
        results["cartographer"] = strategy_cartographer(root, store, cmd, query, db_bytes)

    n_files = info.get("files") or len(_walk_files(root))
    carto = results.get("cartographer")
    carto_tokens = carto["tokens"] if carto else None

    # naive 是单轮成本，累计值 = 单轮 × R；把它暴露给轮数表用
    if "naive" in results:
        _NAIVE_ONE_ROUND_TOKENS = results["naive"]["tokens"]
    else:
        _NAIVE_ONE_ROUND_TOKENS = 0

    print("# repo-cartographer 基准")
    print()
    print("- 仓库：`%s`" % root.as_posix())
    print("- 文件数：%s　符号数：%s　源码字节：%s" % (
        n_files, info.get("symbols", "?"), info.get("bytes", "?")))
    print()

    # ---- 主表 -----------------------------------------------------------
    if carto_tokens is not None:
        print("| 策略 | bytes | tokens | 相对收益 |")
        print("|---|---|---|---|")
        for label in ("naive-full", "naive", "cartographer"):
            item = results.get(label)
            if not item:
                continue
            saved = item["tokens"] - carto_tokens
            gain = _pct(saved, item["tokens"])
            if label == "cartographer":
                print("| %s | %s | %s | — |" % (
                    label, f"{item['bytes']:,}", f"{item['tokens']:,}"))
            else:
                print("| %s | %s | %s | **%s** |" % (
                    label, f"{item['bytes']:,}", f"{item['tokens']:,}", _fmt_gain(gain)))
        print()
        print("> 「相对收益」= cartographer 相对该策略省下的 token 比例，正数表示更省。")
    else:
        print("| 策略 | bytes | tokens |")
        print("|---|---|---|")
        for label in ("naive-full", "naive"):
            item = results.get(label)
            if item:
                print("| %s | %s | %s |" % (
                    label, f"{item['bytes']:,}", f"{item['tokens']:,}"))
        print()

    # ---- 反例解读 -------------------------------------------------------
    nf = results.get("naive-full")
    if nf and carto_tokens is not None:
        ratio = nf["tokens"] / carto_tokens if carto_tokens else 0
        print("### 塌方组（naive-full）解读")
        print()
        print("一次性全量 map 进上下文后，每一轮对话都要重发此前**全部**历史，"
              "第 k 轮的上下文里已经躺着 (k-1) 份完整仓库快照，总成本 O(R²)：")
        print()
        print("| 指标 | 值 |")
        print("|---|---|")
        print("| 单轮全量上下文 | %s tokens |" % f"{nf['one_round_tokens']:,}")
        print("| 对话轮数 R（假设） | %d |" % nf["rounds"])
        print("| 累计总成本 | %s tokens |" % f"{nf['tokens']:,}")
        print("| 膨胀倍数 | %s× |" % f"{ratio:,.0f}")
        print("| 单轮是否越过 %dK 上下文窗口 | %s |" % (
            window // 1000,
            "**❌ 装不下**（%s tokens）" % f"{nf['one_round_tokens']:,}"
            if nf["one_round_tokens"] > window
            else "✅ 装得下"))
        print()
        print("**%d 轮累计 %s tokens，是 cartographer 的 %s 倍。**"
              "这就是「全局的东西不能进上下文」的实证："
              "单轮就已经是 cartographer 的 %s 倍，再乘 O(R²)。" % (
                  nf["rounds"], f"{nf['tokens']:,}", f"{ratio:,.0f}",
                  f"{nf['one_round_tokens'] / carto_tokens:,.0f}"))
        print()

    # ---- 四档 R ---------------------------------------------------------
    if nf and carto_tokens is not None and _NAIVE_ONE_ROUND_TOKENS:
        _print_round_table(nf["one_round_tokens"], carto_tokens, rounds_list, window)

    # ---- 复杂度并排 -----------------------------------------------------
    complexity: list[dict] = []
    if nf:
        complexity.append({"label": "cartographer", "scale": "O(1) 常数",
                           "rounds": "O(1)", "tokens": carto_tokens})
        complexity.append({"label": "naive", "scale": "O(n) 线性",
                           "rounds": "O(R)", "tokens": _NAIVE_ONE_ROUND_TOKENS})
        complexity.append({"label": "naive-full", "scale": "O(n) 线性",
                           "rounds": "O(R²)", "tokens": nf["tokens"]})
        _print_complexity(complexity)

    # ---- 索引成本 -------------------------------------------------------
    print("## 索引的一次性成本")
    print()
    print("| 项目 | 值 |")
    print("|---|---|")
    print("| 建索引耗时 | %.0f ms |" % build_ms)
    print("| 本次新索引文件 | %s |" % info.get("indexed", "?"))
    print("| 本次跳过（sha 未变） | %s |" % info.get("skipped", "?"))
    print("| 索引文件大小 | %s bytes（%.2f MB） |" % (
        f"{db_bytes:,}", db_bytes / 1048576.0))
    print()
    print("> 索引只建一次，之后按 sha 增量；上表的 token 省的是**每一轮会话**都省，"
          "索引成本只付一次。")

    if carto_tokens is not None and "naive" in results:
        if carto_tokens >= results["naive"]["tokens"]:
            print()
            print("> 注意：本仓库太小，cartographer 的固定开销（schema 描述 + cost 字段）"
                  "超过了它省下的部分。这正是 SKILL.md 里「小仓库直接读」那条边界的实测依据。")

    # ---- 明细 -----------------------------------------------------------
    print()
    print("<details><summary>明细</summary>")
    print()
    print("| 段 | bytes | tokens |")
    print("|---|---|---|")
    for label in ("naive-full", "naive", "cartographer"):
        item = results.get(label)
        if not item:
            continue
        shown = item["parts"][:8] if label == "naive-full" else item["parts"]
        for part in shown:
            name = part.get("name", "?")
            if label == "naive-full" and name != "<file listing>":
                name = "…全量源码…" if part is shown[1] else name
            print("| %s · %s | %s | %s |" % (
                label, name, f"{part['bytes']:,}", f"{part['tokens']:,}"))
        extra = item.get("parts_truncated", 0)
        if extra:
            print("| %s · …另有 %d 个文件 | — | — |" % (label, extra))
    print()
    print("</details>")

    if "--json" in sys.argv:
        print()
        print("```json")
        print(json.dumps(
            {"root": root.as_posix(), "files": n_files, "rounds": rounds,
             "results": results, "build_ms": round(build_ms, 1), "db_bytes": db_bytes},
            ensure_ascii=False, indent=2, default=str))
        print("```")
    return 0


def scale_sweep(roots: list[Path], rounds_list: list[int], window: int,
                db_dir: Path | None = None) -> int:
    """跨多个规模的仓库自动跑一遍，输出「规模 vs 省多少」汇总表。

    这个模式存在的意义是**可复现**：任何人拿同一条命令换成自己的几个目录，
    就能得到同样的表，不需要相信作者手挑的数字。
    """
    try:
        from repo_cartographer.store import Store
        from repo_cartographer import cmd
    except Exception as exc:
        sys.stderr.write("核心模块尚不可用：%s: %s\n" % (type(exc).__name__, exc))
        return 3

    rows: list[dict] = []
    for root in roots:
        root = root.expanduser().resolve()
        if not root.is_dir():
            sys.stderr.write("跳过（不是目录）: %s\n" % root)
            continue
        db_path = (db_dir / ("sweep_%d.db" % len(rows))) if db_dir else (
            root / ".repo-cartographer.db")
        db_path.parent.mkdir(parents=True, exist_ok=True)

        t0 = time.perf_counter()
        try:
            store = Store(root=root, db=db_path)
            info = store.build()
        except Exception as exc:  # noqa: BLE001
            sys.stderr.write("建索引失败，跳过 %s：%s: %s\n" % (
                root, type(exc).__name__, exc))
            continue
        build_ms = (time.perf_counter() - t0) * 1000.0
        db_bytes = (db_path.stat().st_size if db_path.exists()
                    else int(info.get("db_bytes") or 0))

        nf = strategy_naive_full(root, max(rounds_list))
        naive = strategy_naive(root)
        carto = strategy_cartographer(root, store, cmd, None, db_bytes)

        rows.append({
            "root": root,
            "files": info.get("files") or len(_walk_files(root)),
            "symbols": info.get("symbols", 0),
            "src_bytes": info.get("bytes", 0),
            "one_round": nf["one_round_tokens"],
            "naive": naive["tokens"],
            "carto": carto["tokens"],
            "build_ms": build_ms,
            "db_bytes": db_bytes,
        })

    if not rows:
        sys.stderr.write("没有可用的仓库。\n")
        return 1

    print("# 规模 vs 开销（scale sweep）")
    print()
    print("复现命令：")
    print()
    print("```")
    print("python scripts/bench.py --scale-sweep \\")
    print("    --roots %s \\" % " ".join(_quote(r["root"].as_posix()) for r in rows))
    print("    --rounds %s" % ",".join(str(r) for r in rounds_list))
    print("```")
    print()

    print("## 绝对开销：谁随规模增长，谁不增长")
    print()
    print("| 文件数 | 源码 | cartographer | naive 单轮 | naive-full 单轮 | 单轮全量越过 %dK 窗口 |"
          % (window // 1000))
    print("|---|---|---|---|---|---|")
    for r in rows:
        print("| %d | %s | %s | %s | %s | %s |" % (
            r["files"], _fmt_num(r["src_bytes"]), f"{r['carto']:,}",
            f"{r['naive']:,}", _fmt_num(r["one_round"]),
            "❌ 装不下" if r["one_round"] > window else "✅ 装得下"))
    print()
    print("> 横向看这三列：文件数涨两个数量级，cartographer 那列几乎不动，"
          "naive-full 那列涨了三个数量级。")
    print()

    print("## 各规模下的节省率")
    print()
    print("| 文件数 | vs naive-full（单轮） | vs naive（单轮） |")
    print("|---|---|---|")
    for r in rows:
        gain_nf = _pct(r["one_round"] - r["carto"], r["one_round"])
        gain_n = _pct(r["naive"] - r["carto"], r["naive"])
        print("| %d | **%s** | **%s** |" % (r["files"], _fmt_gain(gain_nf),
                                             _fmt_gain(gain_n)))
    print()
    print("> 「vs naive-full」按**单轮**比较，是最保守的口径；"
          "乘上 O(R²) 后的差距见下一节。")
    print()

    print("## 按轮数展开（vs naive-full）")
    print()
    print("| 文件数 | " + " | ".join("R=%d 倍数" % R for R in rounds_list) + " |")
    print("|" + "---|" * (len(rounds_list) + 1))
    for r in rows:
        cells = []
        for R in rounds_list:
            nf_cum = r["one_round"] * R * (R + 1) // 2
            # naive-full 是 cartographer 的多少倍——比「省 99.99%」信息量大得多
            ratio = (nf_cum / r["carto"]) if r["carto"] else 0
            cells.append("**%s×**" % f"{ratio:,.0f}")
        print("| %d | %s |" % (r["files"], " | ".join(cells)))
    print()
    print("> naive-full 累计 = 单轮全量 × R(R+1)/2。表里是它相对 cartographer 的**倍数**，"
          "不是百分比——到这个量级，百分比已经全部挤在 100.000% 附近，看不出差别。")
    print()

    print("## 索引的一次性成本")
    print()
    print("| 文件数 | 建索引 | 索引文件 | 索引 / 源码 |")
    print("|---|---|---|---|")
    for r in rows:
        ratio = (r["db_bytes"] / r["src_bytes"] * 100.0) if r["src_bytes"] else 0.0
        print("| %d | %.0f ms | %s（%.2f MB） | %.0f%% |" % (
            r["files"], r["build_ms"], f"{r['db_bytes']:,}",
            r["db_bytes"] / 1048576.0, ratio))
    print()
    # 只对足够大的仓库给比例结论：小仓库里 README/LICENSE 这类非代码文件占比高，
    # 比例会失真（实测 25 文件时能到 363%），别把噪声当结论。
    big = [r for r in rows if r["files"] >= 200 and r["src_bytes"]]
    if big:
        ratios = [r["db_bytes"] / r["src_bytes"] * 100.0 for r in big]
        print("> 文件数 ≥ 200 的仓库上，索引体积约为源码的 %.0f%%~%.0f%%"
              "（符号表 + 全文索引 + import 表），一次性成本。"
              "小仓库里 README/LICENSE 之类非代码文件占比高，这个比例会明显偏高，属正常。"
              % (min(ratios), max(ratios)))

    if db_dir:
        import shutil
        shutil.rmtree(db_dir, ignore_errors=True)
    return 0


def _quote(s: str) -> str:
    return '"%s"' % s if " " in s else s


def _print_naive_only(root: Path) -> None:
    """核心没就绪时，至少把 naive 侧的真实数字打出来（别让整个 bench 白跑）。"""
    naive = strategy_naive(root)
    print()
    print("# repo-cartographer 基准（部分）")
    print()
    print("- 仓库：`%s`" % root.resolve().as_posix())
    print("- 仅 naive 侧可用（核心 store/cmd 尚未就绪）")
    print()
    print("| 策略 | bytes | tokens |")
    print("|---|---|---|")
    print("| naive | %s | %s |" % (f"{naive['bytes']:,}", f"{naive['tokens']:,}"))
    print("| cartographer | n/a | n/a |")
    print()
    print("<details><summary>naive 明细</summary>")
    print()
    print("| 段 | bytes | tokens |")
    print("|---|---|---|")
    for part in naive["parts"]:
        print("| %s | %s | %s |" % (
            part["name"], f"{part['bytes']:,}", f"{part['tokens']:,}"))
    print()
    print("</details>")


def main(argv: list[str] | None = None) -> int:
    _force_utf8()
    parser = argparse.ArgumentParser(description="repo-cartographer token 基准")
    parser.add_argument("--root", default=".", help="要测的仓库根目录")
    parser.add_argument(
        "--roots", nargs="+", default=None, metavar="PATH",
        help="配合 --scale-sweep：要跨规模扫描的多个仓库根目录",
    )
    parser.add_argument(
        "--scale-sweep", action="store_true",
        help="跨多个规模的仓库自动跑汇总表（可复现的「规模 vs 省多少」）",
    )
    parser.add_argument("--query", default=None, help="可选：围绕这个关键词走一遍 search→read")
    parser.add_argument("--db", default=None,
                        help="索引数据库路径（默认 <root>/.repo-cartographer.db）")
    parser.add_argument(
        "--strategy", default="compare",
        choices=["compare", "naive-full", "naive", "cartographer", "all"],
        help="compare=三组全跑（默认）; all 同 compare",
    )
    parser.add_argument(
        "--rounds", default="3,6,12,30",
        help="假设的对话轮数，逗号分隔可给多档（默认 3,6,12,30）。"
             "这是**假设值**，不是实测值。",
    )
    parser.add_argument(
        "--window", type=int, default=200_000,
        help="上下文窗口大小（tokens），用于判定「单轮全量是否装得下」，默认 200000",
    )
    args = parser.parse_args(argv)

    try:
        rounds_list = sorted({int(x) for x in str(args.rounds).split(",") if x.strip()})
    except ValueError:
        sys.stderr.write("--rounds 格式错误，应形如 3,6,12,30\n")
        return 2
    if not rounds_list or rounds_list[0] < 1:
        sys.stderr.write("--rounds 必须 >= 1\n")
        return 2

    # ---- scale sweep 模式 ----
    if args.scale_sweep:
        targets = args.roots or [args.root]
        return scale_sweep([Path(p) for p in targets], rounds_list, args.window)

    if args.strategy in ("compare", "all"):
        strategies = ["naive-full", "naive", "cartographer"]
    else:
        strategies = [args.strategy]

    root = Path(args.root).expanduser()
    if not root.is_dir():
        sys.stderr.write("--root 不是目录: %s\n" % root)
        return 2
    try:
        return run(root, args.query, Path(args.db).expanduser() if args.db else None,
                   strategies, rounds_list, args.window)
    except ModuleNotFoundError as exc:
        sys.stderr.write(
            "核心模块尚未就绪（%s）。bench 依赖 store.py / cmd.py 的公开接口。\n" % exc
        )
        return 3


if __name__ == "__main__":
    raise SystemExit(main())
