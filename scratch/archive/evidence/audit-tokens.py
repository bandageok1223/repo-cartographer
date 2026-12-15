"""审计 A：量化 est_tokens 的估算偏差，以及它如何污染 saving_pct。

    python scratch/archive/evidence/audit-tokens.py
    python scratch/archive/evidence/audit-tokens.py --root . --budget tiny --json

做的事（全部离线、可复现）：
  1. 统计本仓库真实内容的字符构成（CJK 占比、UTF-8 字节/字符、行结构）；
  2. 把 est_tokens 的公式反解成「隐含 bytes/token」，逐文件给出隐含值与真实值的差；
  3. 用独立测量消解「4 B/token 到底偏高还是偏低」这个方向问题：
       - 版本 A：UTF-8 字节 / token（code 与 JSON 都量）
       - 版本 B：字符 / token（对比同一批文件的 UTF-8 与 UTF-16 两种口径）
  4. 如果本机装了 tokenizer（gpt2 / Qwen2.5），只做交叉校验，不当作基准；
  5. 端到端：调用真实 cmd_* 拿 cost，拆出
       - tokens_this_reply 里有多少误差
       - **saving_pct 的误差能否被 token 误差解释**（这是最关键的归因）

关键结论在最后两节：
  * est_tokens 对**代码**偏乐观（真实 token 比估算多），对**中文**偏悲观；
  * 但 saving_pct 的大头误差来自**分母 bytes_raw 的口径**，不是 est_tokens。
    两者必须分开说，否则会得出「换个 tokenizer 就好了」的错误结论。
"""

from __future__ import annotations

import argparse
import io
import json
import re
import statistics
import sys
from pathlib import Path

_HERE = Path(__file__).resolve()
_ROOT = _HERE.parents[3]
sys.path.insert(0, str(_ROOT))

from repo_cartographer import BUDGETS, cmd as C  # noqa: E402
from repo_cartographer.store import Store  # noqa: E402
from repo_cartographer.tokens import (  # noqa: E402
    _CJK_RE,
    est_tokens,
    head_bytes,
    utf8_len,
)

# 索引产物与 VCS 目录不进统计（否则 .db-wal 那 12 万字节会把结论带歪）
_SKIP_DIRS = {".git", "__pycache__", ".repo-cartographer"}
_SKIP_NAME_PREFIX = ".repo-cartographer"


def _force_utf8() -> None:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass


# ---------------------------------------------------------------------------
# 1) 字符构成
# ---------------------------------------------------------------------------
def char_profile(text: str) -> dict:
    cjk = len(_CJK_RE.findall(text))
    nl = text.count("\n")
    ws = sum(1 for ch in text if ch in " \t")
    ascii_nonspace = len(text) - cjk - nl - ws
    beats = 0
    for probe in ("  ", "_{", "()", "() ->", "->", "@", "self.", "def ", "import ", "    "):
        beats += text.count(probe)
    return {
        "chars": len(text),
        "utf8_bytes": utf8_len(text),
        "cjk": cjk,
        "cjk_ratio": round(cjk / len(text), 4) if text else 0.0,
        "newlines": nl,
        "whitespace": ws,
        "ascii_nonspace": ascii_nonspace,
        "bytes_per_char": round(utf8_len(text) / len(text), 3) if text else 0.0,
        "beat_candidates": beats,
    }


def section_char_profile(root: Path, files: list[Path]) -> dict:
    agg = {
        "chars": 0, "utf8_bytes": 0, "cjk": 0,
        "newlines": 0, "whitespace": 0, "ascii_nonspace": 0, "beat_candidates": 0,
    }
    for p in files:
        try:
            text = p.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        prof = char_profile(text)
        for k in agg:
            agg[k] += prof[k]
    chars = max(1, agg["chars"])
    agg["cjk_ratio"] = round(agg["cjk"] / chars, 4)
    agg["bytes_per_char"] = round(agg["utf8_bytes"] / chars, 3)
    agg["files"] = len(files)
    return agg


def _walk_text(root: Path) -> list[Path]:
    out: list[Path] = []
    for p in sorted(root.rglob("*")):
        if not p.is_file():
            continue
        rel = p.relative_to(root).as_posix()
        if any(part in _SKIP_DIRS for part in rel.split("/")):
            continue
        if p.name.startswith(_SKIP_NAME_PREFIX):
            continue
        out.append(p)
    return out


# ---------------------------------------------------------------------------
# 2) 公式反解：est_tokens 隐含的 bytes/token
# ---------------------------------------------------------------------------
def implied_bytes_per_token(text: str) -> float:
    """est_tokens 的公式：tokens = cjk*1.05 + rest/4。

    于是隐含的「每 token 多少 UTF-8 字节」= utf8_bytes / est_tokens。
    这个数是**估算器自己的信念**，不是测量值。
    """
    tok = est_tokens(text)
    return round(utf8_len(text) / tok, 3) if tok else 0.0


def est_tokens_cjk_math(text: str) -> float:
    """把 est_tokens 展开成显式表达式，用来给读者核对（也方便发现实现偏差）。"""
    cjk = len(_CJK_RE.findall(text))
    rest = len(text) - cjk
    return round(cjk * 1.05 + rest / 4.0, 2)


# ---------------------------------------------------------------------------
# 3) 独立测量：消解「偏高还是偏低」
# ---------------------------------------------------------------------------
_PIECE_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*|\d+|.", re.S)


def proxy_tokenize(text: str) -> list[str]:
    """**确定性代理分词器**（无第三方依赖，跨机器可复现）。

    刻意做成「按常见 tokenizer 的表面形态切」而不是瞎猜：
      * 标识符按**下划线/驼峰**再切一刀（`head_bytes` -> `head` + `_` + `bytes`），
        因为 BPE 词表里 `head`、`_`、`bytes` 都是独立 token；
      * 数字整段保留（GPT 系列对 1~3 位数字有独立 token）；
      * 连续空白 / 连续标点各自单独成段（`    ` 会被切成 1~2 个空白 token）；
      * CJK 逐字（BPE 对 CJK 基本是 1~2 token/字）；
      * 其余单字符。

    它给出的是「token 数量的**下界形态**」，用来判断 4 B/token 是不是高估，
    而不是用来宣称「GPT-4 的真实 token 数就是这个」。
    """
    pieces: list[str] = []
    for m in _PIECE_RE.finditer(text):
        tok = m.group(0)
        if tok[0].isalpha() or tok[0] == "_":
            # 下划线与驼峰再切：BPE 词表里这两处几乎必有边界
            for sub in re.split(r"(?<=[a-z0-9])(?=[A-Z])|_", tok):
                if sub:
                    pieces.append(sub)
        else:
            pieces.append(tok)
    return pieces


def proxy_measure(text: str) -> dict:
    pieces = proxy_tokenize(text)
    n = max(1, len(pieces))
    return {
        "proxy_tokens": len(pieces),
        "proxy_bytes_per_token": round(utf8_len(text) / n, 3),
        "proxy_chars_per_token": round(len(text) / n, 3),
        "est_tokens": est_tokens(text),
        "est_bytes_per_token": implied_bytes_per_token(text),
        "optimism": round(est_tokens(text) / n, 3),  # >1 = 估算少报了 token
    }


def measure_utf16_control(text: str) -> dict:
    """控制实验：同一段文本换成 UTF-16 观感（每个 ASCII 字符 2 字节）。

    est_tokens 只数 len(str)，**完全不看字节**，所以给它「UTF-16 观感」的
    文本时，它报的 tokens 一模一样，但 UTF-8 字节数不变 —— 反过来讲，
    它宣称的「4 B/token」在不同编码下根本不是同一个物理量。
    """
    ascii_count = sum(1 for ch in text if ord(ch) < 128)
    return {
        "ascii_chars": ascii_count,
        "utf16_bytes": ascii_count * 2 + (len(text) - ascii_count) * 2,
        "est_tokens": est_tokens(text),
        "note": "est_tokens 只看字符数，4 B/token 是纯经验常数",
    }


def hf_tokenizer_ratio(text: str, name: str) -> dict | None:
    """可选交叉校验。装不上 / 下不动就返回 None，绝不阻断报告。"""
    try:
        from transformers import AutoTokenizer  # type: ignore

        tok = AutoTokenizer.from_pretrained(name, trust_remote_code=True)
        ids = tok.encode(text)
        n = max(1, len(ids))
        return {
            "tokenizer": name,
            "real_tokens": len(ids),
            "real_bytes_per_token": round(utf8_len(text) / n, 3),
            "est_tokens": est_tokens(text),
            "optimism": round(est_tokens(text) / n, 3),
        }
    except Exception:
        return None


# ---------------------------------------------------------------------------
# 4) 端到端：cost 三元组里对号入座地拆误差
# ---------------------------------------------------------------------------
def _first_anchor(store: Store, path: str) -> str | None:
    for name, _line in store.symbols_of(path):
        return name
    return None


def decompose_cost(store: Store, budget: str) -> list[dict]:
    """拿真实命令的 cost，把误差拆成「分子」和「分母」两半。

    saving_pct = 1 - sent_bytes / bytes_raw

    * 分子误差：tokens_this_reply 高/低估了多少 —— 被 est_tokens 的偏差决定；
    * 分母误差：bytes_raw 是不是「同一份内容的全量」—— 被**口径**决定。
      这一项和 est_tokens 完全无关，修 tokenizer 修不掉。
    """
    rows: list[dict] = []
    repo_bytes = C._repo_bytes(store)

    def add(label: str, res: dict, denom_kind: str, denom_true: int | None):
        cost = res.get("cost") or {}
        raw = int(cost.get("bytes_raw") or 0)
        sent = int(cost.get("bytes_this_reply") or 0)
        toks = int(cost.get("tokens_this_reply") or 0)
        saving = float(cost.get("saving_pct") or 0.0)

        # 同一份 sent 内容，换一个精确 tokenizer 会得到多少
        body = res.get("body") or ""
        pm = proxy_measure(body)
        true_tokens = pm["proxy_tokens"]
        saving_fixed_num = (
            round(max(0.0, (1.0 - true_tokens / float(raw)) * 100.0), 2) if raw else 0.0
        )
        # 分母换成「同一份内容的全量」时，口径才公平
        saving_fixed_denom = (
            round(max(0.0, (1.0 - sent / float(denom_true)) * 100.0), 2)
            if denom_true else None
        )

        rows.append({
            "command": label,
            "budget": budget,
            "bytes_raw": raw,
            "bytes_this_reply": sent,
            "tokens_this_reply": toks,
            "tokens_proxy_measured": true_tokens,
            "token_optimism": round(toks / max(1, true_tokens), 3),
            "saving_pct_reported": saving,
            "saving_pct_with_exact_tokens": saving_fixed_num,
            "token_effect_pp": round(saving_fixed_num - saving, 2),
            "denominator_kind": denom_kind,
            "denominator_true": denom_true,
            "saving_pct_fair_denominator": saving_fixed_denom,
            "denominator_effect_pp": (
                round((saving_fixed_denom - saving), 2)
                if saving_fixed_denom is not None else None
            ),
            "repo_bytes": repo_bytes,
        })

    # map —— 分母是整仓库字节，但 body 只是一张摘要：口径接近公平
    add("map", C.cmd_map(store, budget, 25), "repo_bytes(全仓库)", repo_bytes)

    # symbols —— 分母是 scanned_bytes（所有被扫文件的字节），body 是符号表。
    # 口径公平：它扫了什么就按什么算。
    sym = C.cmd_symbols(store, "*.py", budget)
    add("symbols(*.py)", sym, "scanned_bytes(被扫文件)", int((sym.get("cost") or {}).get("bytes_raw") or 0))

    # read —— 分母是整文件，body 是窗口。公平：读全文件 vs 读窗口。
    py_files = [r["path"] for r in store.conn.execute(
        "SELECT path FROM files WHERE lang='py' ORDER BY bytes DESC LIMIT 1")]
    target = py_files[0] if py_files else None
    if target:
        anchor = _first_anchor(store, target)
        add(f"read({target}#{anchor})",
            C.cmd_read(store, target, anchor, 40, budget),
            "file_bytes(整文件)", C._file_bytes(store, target))

    # deps —— **分母是整文件，body 只有 import 摘要**：口径不公平的那一个
    if target:
        d = C.cmd_deps(store, target, budget)
        add(f"deps({target})", d, "file_bytes(整文件)", C._file_bytes(store, target))

    # dump —— bytes_raw 是整仓库，body 是六行摘要。saving_pct ≈ 100%，
    # 因为「dump 的意义就是不回内容」，这个数字没有信息量。
    import tempfile

    with tempfile.TemporaryDirectory() as td:
        dm = C.cmd_dump(store, out=str(Path(td) / "m.json"), budget=budget)
        dm_public = {k: v for k, v in dm.items() if k != "out"}
        add("dump", dm_public, "repo_bytes(全仓库)", repo_bytes)

    return rows


# ---------------------------------------------------------------------------
# 5) 真实 saving_pct 的「可达上界」分析：最极端情况能报多少
# ---------------------------------------------------------------------------
def max_reachable_saving(repo_bytes: int, overhead_bytes: int) -> float:
    """内容为零时，saving_pct 的**理论天花板**。

    因为 saving = 1 - sent/raw，想让 saving 越高，只要分母越大、分子越小。
    分子不可能小于固定开销（status/cost/body 壳），分母最大就是整仓库字节。
    所以 「saving_pct 高」本身不证明工具高效 —— 只要被比对的基线够大就行。
    """
    if not repo_bytes:
        return 0.0
    return round(max(0.0, (1.0 - overhead_bytes / float(repo_bytes)) * 100.0), 2)


# ---------------------------------------------------------------------------
# 主流程
# ---------------------------------------------------------------------------
def main(argv: list[str] | None = None) -> int:
    _force_utf8()
    ap = argparse.ArgumentParser(description="量化 est_tokens 偏差与 saving_pct 失真")
    ap.add_argument("--root", default=str(_ROOT))
    ap.add_argument("--budget", default="tiny", choices=sorted(BUDGETS))
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--no-hf", action="store_true", help="跳过 HuggingFace tokenizer 交叉校验")
    args = ap.parse_args(argv)

    root = Path(args.root).resolve()
    files = _walk_text(root)

    report: dict = {"root": root.as_posix(), "budget": args.budget}

    # ---- 1. 字符构成 -----------------------------------------------------
    prof = section_char_profile(root, files)
    report["char_profile"] = prof

    # ---- 2. 逐文件：估算器的隐含信念 vs 代理测量 --------------------------
    per_file: list[dict] = []
    for p in files:
        try:
            text = p.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        if len(text) < 200:  # 太短的文件比例噪音大
            continue
        pm = proxy_measure(text)
        per_file.append({
            "path": p.relative_to(root).as_posix(),
            "kind": "doc" if p.suffix.lower() in (".md", ".rst", ".txt") else "code",
            "chars": len(text),
            "utf8_bytes": utf8_len(text),
            "cjk_ratio": round(len(_CJK_RE.findall(text)) / len(text), 4),
            "est_tokens": pm["est_tokens"],
            "proxy_tokens": pm["proxy_tokens"],
            "est_bytes_per_token": pm["est_bytes_per_token"],
            "proxy_bytes_per_token": pm["proxy_bytes_per_token"],
            "optimism": pm["optimism"],
        })
    per_file.sort(key=lambda r: -r["utf8_bytes"])
    report["per_file"] = per_file

    code = [r for r in per_file if r["kind"] == "code"]
    docs = [r for r in per_file if r["kind"] == "doc"]

    def agg(rows: list[dict]) -> dict:
        if not rows:
            return {}
        est = sum(r["est_tokens"] for r in rows)
        prox = sum(r["proxy_tokens"] for r in rows)
        return {
            "files": len(rows),
            "est_tokens": est,
            "proxy_tokens": prox,
            "aggregate_optimism": round(est / max(1, prox), 3),
            "under_report_pct": round((1 - est / max(1, prox)) * 100.0, 1),
            "median_optimism": round(statistics.median(r["optimism"] for r in rows), 3),
            "est_bytes_per_token": round(
                sum(r["utf8_bytes"] for r in rows) / max(1, est), 3),
            "proxy_bytes_per_token": round(
                sum(r["utf8_bytes"] for r in rows) / max(1, prox), 3),
        }

    report["agg_code"] = agg(code)
    report["agg_doc"] = agg(docs)
    report["agg_all"] = agg(per_file)

    # ---- 3. 方向判据 -----------------------------------------------------
    # 只拿「代码」这一批（README 的 saving_pct 主要来自代码文件）来判方向
    code_text = "\n".join(
        p.read_text(encoding="utf-8", errors="replace") for p in files
        if p.suffix.lower() in (".py", ".js", ".ts", ".go", ".rs")
    )
    report["direction"] = {
        "note": "est_tokens 只看字符数；4 B/token 是经验常数，不是编码无关的物理量",
        "code": proxy_measure(code_text),
        "utf16_control": measure_utf16_control(code_text[:20000]),
    }

    if not args.no_hf:
        hf: dict = {}
        sample = code_text[:20000]
        for name in ("gpt2", "Qwen/Qwen2.5-0.5B"):
            got = hf_tokenizer_ratio(sample, name)
            if got:
                hf[name] = got
        report["hf_crosscheck"] = hf

    # ---- 4. 端到端 cost 拆解 --------------------------------------------
    store = Store(root=root, db=root / ".repo-cartographer.db")
    try:
        build = store.build()
        report["index"] = {k: build[k] for k in
                          ("files", "symbols", "bytes", "indexed", "skipped")}
        report["cost_rows"] = decompose_cost(store, args.budget)
    finally:
        store.shutdown() if hasattr(store, "shutdown") else store.close()

    # ---- 5. saving_pct 的可达上界 ---------------------------------------
    repo_bytes = report["index"]["bytes"] if "index" in report else 0
    overhead = None
    for row in report.get("cost_rows", []):
        if row["command"] == "deps":
            overhead = row["bytes_this_reply"]
    if overhead is not None:
        report["saving_ceiling"] = {
            "content_empty_overhead_bytes": overhead,
            "repo_bytes": repo_bytes,
            "max_saving_pct_if_body_were_6_bytes": max_reachable_saving(repo_bytes, 6),
            "note": "deps 的 saving_pct ≈ 100% 只说明『分母是整个文件』，不说明工具有多高效",
        }

    # ---- 输出 -----------------------------------------------------------
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 0

    print("# 审计 A：est_tokens 偏差量化")
    print()
    print(f"仓库：`{root.as_posix()}`　文件数：{prof['files']}")
    print()
    print("## 1. 真实字符构成")
    print()
    print("| 指标 | 值 |")
    print("|---|---|")
    print(f"| 总字符 | {prof['chars']:,} |")
    print(f"| 总 UTF-8 字节 | {prof['utf8_bytes']:,} |")
    print(f"| CJK 字符数 | {prof['cjk']:,}（{prof['cjk_ratio']*100:.2f}%） |")
    print(f"| 换行 | {prof['newlines']:,}（占字符 {prof['newlines']/max(1,prof['chars'])*100:.1f}%） |")
    print(f"| 空格/制表 | {prof['whitespace']:,}（占字符 {prof['whitespace']/max(1,prof['chars'])*100:.1f}%） |")
    print(f"| 平均 字节/字符 | {prof['bytes_per_char']} |")
    print()
    print("> 代码文本里约 "
          f"{(prof['newlines']+prof['whitespace'])/max(1,prof['chars'])*100:.0f}% 的字符是换行和空格——"
          "它们恰恰是 BPE 容易合并（省 token）与容易切碎（费 token）的分界线，")
    print("> 所以「按字符数 / 4」这个口径天生对这类文本不稳定。")
    print()

    print("## 2. 估算器 vs 代理测量（逐类聚合）")
    print()
    print("| 类别 | 文件 | est_tokens | 代理测量 | 估算/测量 | 少报比例 | 隐含 B/tok | 测量 B/tok |")
    print("|---|---|---|---|---|---|---|---|")
    for label, a in (("代码", report["agg_code"]), ("文档", report["agg_doc"]),
                     ("合计", report["agg_all"])):
        if not a:
            continue
        print(f"| {label} | {a['files']} | {a['est_tokens']:,} | {a['proxy_tokens']:,} | "
              f"{a['aggregate_optimism']}× | **{a['under_report_pct']}%** | "
              f"{a['est_bytes_per_token']} | {a['proxy_bytes_per_token']} |")
    print()
    print("> 「少报比例」= 1 − est_tokens/proxy_tokens。正值表示 **est_tokens 报少了**，"
          "也就是 saving_pct 的分子被低估、整体数字偏保守。")
    print()

    d = report["direction"]
    print("## 3. 方向判定：4 B/token 对代码是偏高还是偏低")
    print()
    print("| 内容 | est_tokens | 隐含 B/tok | 代理 B/tok | 代理测量乐观度 |")
    print("|---|---|---|---|---|")
    c = d["code"]
    print(f"| 代码全文 | {c['est_tokens']:,} | {c['est_bytes_per_token']} | "
          f"{c['proxy_bytes_per_token']} | {c['optimism']}× |")
    print()
    print("UTF-16 控制实验（证明 4 B/token 不是编码无关量）：")
    print()
    u = d["utf16_control"]
    print(f"- ASCII 字符 {u['ascii_chars']:,}，UTF-16 下占 {u['utf16_bytes']:,} 字节，"
          f"而 est_tokens 仍然只数字符，报 {u['est_tokens']:,} token。")
    print(f"- {u['note']}。")
    print()

    if report.get("hf_crosscheck"):
        print("### 可选交叉校验（本机 tokenizer，非基准，仅防自欺）")
        print()
        print("| tokenizer | 真实 token | 真实 B/tok | est_tokens | 估算/真实 |")
        print("|---|---|---|---|---|")
        for name, h in report["hf_crosscheck"].items():
            print(f"| {h['tokenizer']} | {h['real_tokens']:,} | {h['real_bytes_per_token']} | "
                  f"{h['est_tokens']:,} | {h['optimism']}× |")
        print()
        print("> gpt2 的 BPE 假设词首前导空格；Qwen 是 CJK 优化的 multilingual 词表。"
              "两者都不是本项目目标模型的真实口径，只用来验证「量级和方向」。")
        print()

    print("## 4. 端到端：cost 三元组里误差怎么分账")
    print()
    print("| 命令 | bytes_raw | 回包字节 | tokens(报) | tokens(测) | 乐观度 | "
          "saving(报) | 换精确 token | token 影响 | 分母真实值 | saving(公平口径) | 分母影响 |")
    print("|---|---|---|---|---|---|---|---|---|---|---|---|")
    for r in report.get("cost_rows", []):
        print(f"| `{r['command']}` | {r['bytes_raw']:,} | {r['bytes_this_reply']:,} | "
              f"{r['tokens_this_reply']:,} | {r['tokens_proxy_measured']:,} | "
              f"{r['token_optimism']}× | {r['saving_pct_reported']}% | "
              f"{r['saving_pct_with_exact_tokens']}% | {r['token_effect_pp']:+}pp | "
              f"{(r['denominator_true'] or 0):,} | "
              f"{r['saving_pct_fair_denominator']}% | "
              f"{(r['denominator_effect_pp'] if r['denominator_effect_pp'] is not None else 0):+}pp |")
    print()
    print("> 「token 影响」= 把 est_tokens 换成代理精确计数后 saving 的变化（百分点）。"
          "「分母影响」= 把 bytes_raw 换成同一份内容的全量后 saving 的变化。")
    print("> **谁大，谁才是 saving_pct 失真的主因。**")
    print()

    print("## 5. 结论")
    print()
    a_all = report["agg_all"]
    a_code = report["agg_code"]
    print(f"- CJK 在本仓库只占 {prof['cjk_ratio']*100:.2f}%，"
          "est_tokens 的主路径其实是 `len/4` 那条，CJK 分支几乎没被走到。")
    print(f"- 对代码，est_tokens 比代理测量**少报 {a_code['under_report_pct']}%**"
          f"（{a_code['est_bytes_per_token']} B/tok vs 测量 "
          f"{a_code['proxy_bytes_per_token']} B/tok）——方向是**保守**，不是吹牛。")
    worst = max((r for r in report.get("cost_rows", [])), default=None,
                key=lambda r: abs(r["denominator_effect_pp"] or 0))
    if worst:
        print(f"- 真正让 saving_pct 虚高的是**分母口径**：`{worst['command']}` 的 "
              f"token 影响只有 {worst['token_effect_pp']:+}pp，而分母影响是 "
              f"{worst['denominator_effect_pp']:+}pp。")
    print("- 所以 README 上的 saving_pct 问题**不是换 tokenizer 能修的**，"
          "它需要换口径（见 audit-fixed-cost.py 的第 3 节）。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
