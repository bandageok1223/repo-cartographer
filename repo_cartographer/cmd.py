"""五个读命令：map / symbols / read / search / dump。

契约（CONTRACT.md）：每个都返回 dict，且必须带 `cost` 字段：
    {"bytes_raw": int, "tokens_this_reply": int, "saving_pct": float}

铁律 2 的落地方式（本模块唯一重要的事）：
  * `body` 一定先按 UTF-8 字节裁到 <= BUDGETS[budget]，再交给调用方；
  * 裁了就 `truncated = True`，并且给出 `next_range` / `next_cursor`
    之类的二次拉取提示，绝不静默；
  * `cost` 用**最终实际发出的 body** 计算 —— 不是估算，是实测。

why 只留明细在头上、把长尾压成计数：全局化会把上下文撑爆（上游实测 -247%），
所以 map 只回摘要，全量一律走 dump 落盘。
"""

from __future__ import annotations

import json
import re
from pathlib import Path

from . import BUDGETS
from .scan import lang_of
from .tokens import est_tokens, head_bytes, utf8_len

__all__ = [
    "cmd_map",
    "cmd_symbols",
    "cmd_read",
    "cmd_search",
    "cmd_dump",
    "cmd_deps",
    "budget_bytes",
    "cost_of",
]

# 文件总字节的兜底：拿不到就用 0，避免整条命令因一次 stat 失败崩掉
_MAX_SCAN_BYTES = 64 * 1024 * 1024


def budget_bytes(budget: str) -> int:
    """把预算名映射成字节数；未知名字按 normal 处理（宽进，但必须有界）。"""
    if isinstance(budget, (int, float)):
        return max(0, int(budget))
    key = str(budget or "normal").strip().lower()
    return BUDGETS.get(key, BUDGETS["normal"])


def cost_of(body: str, bytes_raw: int) -> dict:
    """实测成本：body 的真实字节数 / token 估算 / 相对原始内容的节省比例。"""
    sent = utf8_len(body)
    tokens = est_tokens(body)
    raw = max(int(bytes_raw), 0)
    if raw <= 0:
        saving = 0.0
    else:
        saving = round(max(0.0, (1.0 - sent / float(raw)) * 100.0), 2)
    return {
        "bytes_raw": raw,
        "bytes_this_reply": sent,
        "tokens_this_reply": tokens,
        "saving_pct": saving,
    }


def _fit(body: str, budget: str) -> tuple[str, bool]:
    """把 body 压进预算，返回 (body, truncated)。"""
    return head_bytes(body, budget_bytes(budget))


def _repo_bytes(store) -> int:
    try:
        row = store.conn.execute("SELECT COALESCE(SUM(bytes),0) s FROM files").fetchone()
        return int(row["s"]) if row else 0
    except Exception:
        return 0


def _file_bytes(store, path: str) -> int:
    row = store.get_file(path)
    return int(row["bytes"]) if row else 0


def _glob_to_re(pattern: str) -> re.Pattern[str]:
    """glob -> 正则：`**` 跨目录，`*` 不跨目录，`?` 单字符。大小写不敏感。"""
    p = pattern.replace("\\", "/")
    out = []
    i = 0
    n = len(p)
    while i < n:
        c = p[i]
        if c == "*":
            if i + 1 < n and p[i + 1] == "*":
                # `**/` 允许零层目录
                if i + 2 < n and p[i + 2] == "/":
                    out.append("(?:.*/)?")
                    i += 3
                    continue
                out.append(".*")
                i += 2
                continue
            out.append("[^/]*")
            i += 1
            continue
        if c == "?":
            out.append("[^/]")
            i += 1
            continue
        out.append(re.escape(c))
        i += 1
    return re.compile("^" + "".join(out) + "$", re.IGNORECASE)


def _match_glob(paths: list[str], pattern: str) -> list[str]:
    """按 glob 过滤路径；没匹配上就退化成子串匹配（用户常只写文件名）。"""
    rx = _glob_to_re(pattern)
    hit = [p for p in paths if rx.match(p)]
    if hit:
        return hit
    needle = pattern.strip("*").replace("\\", "/").lower()
    return [p for p in paths if needle and needle in p.lower()]


def _near_paths(store, needle: str, limit: int = 8) -> list[str]:
    """not_found 时候选路径。

    分四层，从严格到宽松，前一层有结果就不往下走：
    1. 整串子串命中
    2. 文件名完全相等
    3. 词干子串命中
    4. 模糊匹配（difflib）——兜住拼错、缩写、漏字母这些真实情况

    第 4 层是关键：没有它，`mserver.py` 这种「漏了几个字母」的输入会拿到空列表，
    而铁律 5 要求必须给出候选，让调用方自己判断。
    """
    needle = (needle or "").replace("\\", "/").strip().lower()
    paths = [r["path"] for r in store.conn.execute("SELECT path FROM files ORDER BY path")]
    if not needle:
        return paths[:limit]

    hit = [p for p in paths if needle in p.lower()]
    if hit:
        return hit[:limit]

    base = needle.rsplit("/", 1)[-1]
    hit = [p for p in paths if p.lower().rsplit("/", 1)[-1] == base]
    if hit:
        return hit[:limit]

    stem = base.rsplit(".", 1)[0]
    if stem:
        hit = [p for p in paths if stem in p.lower()]
        if hit:
            return hit[:limit]

    # 第 4 层：模糊匹配。拿文件名（含扩展名）和词干各算一次，
    # 取较高的相似度，阈值 0.5 是为了容忍缩写但排除噪声。
    import difflib

    scored: list[tuple[float, str]] = []
    for p in paths:
        name = p.rsplit("/", 1)[-1]
        name_stem = name.rsplit(".", 1)[0]
        score = max(
            difflib.SequenceMatcher(None, base, name.lower()).ratio(),
            difflib.SequenceMatcher(None, stem, name_stem.lower()).ratio() if stem else 0.0,
            # 输入是目标子序列也算（用户常漏字）：
            # "mserver" 是 "mcp_server" 去掉 c p _ 的子序列
            _subsequence_ratio(stem or base, name_stem.lower()),
        )
        if score >= 0.5:
            scored.append((score, p))

    if not scored:
        # 一个都没有：至少给个目录线索，别让调用方两眼一黑
        top = needle.rsplit("/", 1)[0] if "/" in needle else ""
        if top:
            hit = [p for p in paths if p.startswith(top)]
            if hit:
                return hit[:limit]
        return []

    scored.sort(key=lambda x: (-x[0], x[1]))
    return [p for _, p in scored[:limit]]


def _subsequence_ratio(needle: str, hay: str) -> float:
    """needle 作为 hay 的子序列能匹配多少字符，返回 0..1。

    子序列（允许中间插字）比子串宽松，能接住 "mserver" -> "mcp_server" 这类输入，
    但仍有长度惩罚，避免短词乱命中。
    """
    if not needle or not hay:
        return 0.0
    i = 0
    for ch in hay:
        if i < len(needle) and ch == needle[i]:
            i += 1
    if i == 0:
        return 0.0
    matched = i / len(needle)
    # 长度比做惩罚：needle 只占 hay 很小一部分时降权
    length_penalty = min(1.0, len(needle) / max(1, len(hay)))
    return matched * (0.75 + 0.25 * length_penalty)


def _pick_definition_line(lines: list[str], hits: list[int]) -> int:
    """多个同名命中时，挑最像「真正的定义行」的那个行号。

    为什么需要这一步：同一个名字可能在文件里出现多次——
      1. 模块文档字符串里照抄的接口契约（`    def build(...)` 无缩进的文本行）
      2. 真正的实现（`    def build(self, ...) -> dict:`）
    只取 hits[0] 会把用户带到文档字符串，读到一堆注释而不是代码。
    返回错误的代码段比返回空更糟——用户会以为那就是实现。

    打分：含定义关键字 > 行尾有冒号或花括号 > 缩进合理；最后按行号先后。
    """
    if not hits:
        return 1
    if len(hits) == 1:
        return int(hits[0])

    define_kw = re.compile(
        r"\b(def|class|fn|func|function|fun|struct|interface|enum|trait|impl|"
        r"module|type|const|let|var|public|private|protected)\b"
    )

    best, best_score = int(hits[0]), float("-inf")
    for ln in hits:
        idx = int(ln) - 1
        if idx < 0 or idx >= len(lines):
            continue
        raw = lines[idx]
        text = raw.strip()
        score = 0.0
        if define_kw.search(text):
            score += 3.0
        if text.endswith(":") or text.endswith("{") or text.endswith("{"):
            score += 2.0
        if re.match(r"^(def|class|fn|func|function|pub|public|private|protected|"
                    r"async|static|export)\b", text):
            score += 2.0
        # 有缩进说明在某个作用域里；无缩进的定义行也可能是真定义，不加不减
        if raw[:1] in (" ", "\t"):
            score += 0.5
        # 行号越大越可能是实现（契约摘要通常在文件开头），给极小权重做兜底
        score += min(0.9, idx / max(1, len(lines)))
        if score > best_score:
            best, best_score = int(ln), score
    return best


def _read_text_file(store, path: str) -> str | None:
    fp = store.root / path
    try:
        raw = fp.read_bytes()
    except OSError:
        return None
    if len(raw) > _MAX_SCAN_BYTES:
        return None
    return raw.decode("utf-8", "replace")


# ---------------------------------------------------------------------------
# map —— 只回摘要，明细一律落盘
# ---------------------------------------------------------------------------
def cmd_map(store, budget="normal", top=25) -> dict:
    """结构总览：按目录聚合 + 最重要的文件 + 符号最多的文件。

    铁律 1：这里绝不吐全量符号表。全量走 cmd_dump。

    预算策略：逐行累加，任何一行放不下就整行丢弃（绝不写半行），
    确保 body 完整可读且严格 <= 预算。
    """
    conn = store.conn
    cap = budget_bytes(budget)
    n_files = conn.execute("SELECT COUNT(*) c FROM files").fetchone()["c"]
    n_syms = conn.execute("SELECT COUNT(*) c FROM symbols").fetchone()["c"]
    total_bytes = _repo_bytes(store)
    langs = {
        r["lang"]: r["c"]
        for r in conn.execute("SELECT lang, COUNT(*) c FROM files GROUP BY lang ORDER BY c DESC")
    }

    # 按顶层目录聚合成一行摘要
    dirs: dict[str, dict] = {}
    for r in conn.execute("SELECT path, bytes, symbols FROM files ORDER BY path"):
        rel = r["path"]
        key = rel.split("/", 1)[0] + ("/" if "/" in rel else "")
        d = dirs.setdefault(key, {"path": key, "files": 0, "symbols": 0, "bytes": 0})
        d["files"] += 1
        d["symbols"] += int(r["symbols"])
        d["bytes"] += int(r["bytes"])

    dir_rows = sorted(dirs.values(), key=lambda d: (-d["bytes"], d["path"]))
    top_rows = conn.execute(
        "SELECT path, lang, bytes, lines, symbols FROM files ORDER BY symbols DESC, bytes DESC LIMIT ?",
        (max(1, int(top)),),
    ).fetchall()
    big_rows = conn.execute(
        "SELECT path, lang, bytes, lines, symbols FROM files ORDER BY bytes DESC LIMIT ?",
        (max(1, min(int(top), 10)),),
    ).fetchall()

    lines: list[str] = []
    used = [0]  # 已用字节（含换行）

    def push(line: str) -> bool:
        """放得下就追加，返回是否成功。"""
        need = utf8_len(line) + 1
        if used[0] + need > cap:
            return False
        lines.append(line)
        used[0] += need
        return True

    # ------------------------------------------------------------------
    # 按仓库规模自适应（针对实测「map 在小仓库比 ls -R 亏 109%」的修复）
    #
    # 小仓库的病根：三张小节（dirs / 符号最多 / 最大）说的是同一批文件，
    # 而读者看一眼目录名就懂了。固定骨架 297 tok 里有相当部分是空行和标题。
    #
    # 阈值 50：ls -R 约 6 tok/文件，map 固定开销约 297 tok，
    #         297 / 6 ≈ 50 —— 低于这个数聚合信息买不回来。
    # ------------------------------------------------------------------
    SMALL = 50

    # 路径行对 agent 无意义：它知道自己把 --root 指到哪儿了。
    push(f"files={n_files} symbols={n_syms} bytes={total_bytes}")
    push("langs: " + ", ".join(f"{k}:{v}" for k, v in langs.items()))

    dirs_shown = 0
    if n_files < SMALL:
        # 小仓库：只回顶层目录名+文件数，一行一个，不排版、不加小标题。
        # 目标 < 150 tok，对齐 `ls` 的心智模型。
        for d in dir_rows:
            if not push(f"{d['path']} {d['files']}"):
                break
            dirs_shown += 1
    else:
        if push("") and push("## dirs (by bytes)"):
            for d in dir_rows:
                row = (f"{d['path']:<32} files={d['files']:<5} "
                       f"symbols={d['symbols']:<6} bytes={d['bytes']}")
                if not push(row):
                    rest = len(dir_rows) - dirs_shown
                    if rest > 0:
                        push(f"... (+{rest} more dirs；用 dump 拿全量)")
                    break
                dirs_shown += 1

        # 只保留一节：按符号数排，顺带把 bytes/lines 一起给。
        # 旧实现里「符号最多」和「最大」两张表在大仓库上是两个视角，
        # 但同一批文件重复出现两次，性价比不划算。
        if push("") and push("## 热点文件"):
            for r in top_rows:
                push(f"{r['path']}  [{r['lang']}] lines={r['lines']} "
                     f"symbols={r['symbols']} bytes={r['bytes']}")

    raw = "\n".join(lines)
    body, truncated = _fit(raw, budget)
    # 元数据同样进上下文，别把 body 里已有的东西再写一遍。
    # root 是冗余的（agent 自己传的 --root）；
    # langs/dirs 的结构化副本只在需要机器处理时才给。
    result = {
        "status": "ok",
        "truncated": truncated,
        "cost": cost_of(body, total_bytes),
        "body": body,
    }
    if n_files >= SMALL and budget != "tiny":
        # 大仓库 + 非 tiny 预算才带结构化副本：
        # 它可以被机器按 langs 过滤、按 dirs 排序，但在 tiny 档下
        # 它与 body 内容一字不差地重复，实测多花 1000+ B。
        result["langs"] = langs
        result["dirs"] = dir_rows[: max(1, dirs_shown)]
    if truncated:
        result["next_cursor"] = "本回复被预算裁剪；`dump --out map.json` 拿全量，或换 --budget deep"
        result["next_range"] = None
    return result


# ---------------------------------------------------------------------------
# symbols —— 列某文件/某 glob 的符号表
# ---------------------------------------------------------------------------
def cmd_symbols(store, path_glob, budget="normal") -> dict:
    conn = store.conn
    all_paths = [r["path"] for r in conn.execute("SELECT path FROM files ORDER BY path")]
    pattern = path_glob if path_glob else "*"
    matched = _match_glob(all_paths, pattern)

    if not matched:
        return {
            "status": "not_found",
            "query": pattern,
            "near_paths": _near_paths(store, pattern),
            "cost": cost_of("", 0),
        }

    cap = budget_bytes(budget)
    lines: list[str] = []
    files_out: list[dict] = []
    truncated = False
    scanned_bytes = 0
    total_matched = len(matched)
    done = 0

    for rel in matched:
        row = store.get_file(rel)
        if row is None:
            continue
        scanned_bytes += int(row["bytes"])
        syms = store.symbols_of(rel)
        # 没有符号的文件整块跳过：只留一个表头是纯浪费预算。
        # 实测 tiny 档里 `## __main__.py [py] lines=11 symbols=0` 白占 49B。
        if not syms:
            continue
        # 表头按预算档分详略：tiny 只要"哪个文件"，不关心 lang/lines 这些元数据。
        if budget == "tiny":
            head = f"## {rel}"
        else:
            head = f"## {rel} [{row['lang']}] lines={row['lines']} symbols={len(syms)}"
        # 行号不对齐填充：`{line:<6}` 每行多 2-5 个空格纯装饰，
        # 而"路径:行号:名字"已经是可解析的紧凑形式。
        new_lines = [head] + [f"  {line} {name}" for name, line in syms] + [""]
        added = utf8_len("\n".join(new_lines)) + 1
        if utf8_len("\n".join(lines)) + added > cap and done > 0:
            truncated = True
            break
        lines.extend(new_lines)
        # files_out 里**不再重复符号名**。实测 deep 档 432 个符号名占 10,964B，
        # 与 body 里的 7,529B 完全重复——body 已经是 `行号 名字` 的完整列表。
        # 结构化副本只留"哪些文件、各有多少符号"，那部分 body 里没有。
        files_out.append({
            "path": rel,
            "lang": row["lang"],
            "lines": row["lines"],
            "symbol_count": len(syms),
        })
        done += 1
        if utf8_len("\n".join(lines)) > cap:
            truncated = True
            break

    body, cut = _fit("\n".join(lines).rstrip("\n"), budget)
    truncated = truncated or cut
    # ------------------------------------------------------------------
    # 预算必须约束整个回包，不只是 body。
    #
    # 实测发现的阻断问题（audit-dev 报，已验证）：
    #   symbols@deep  body=11,719B 看似合规（限 12,000）
    #                 但 MCP 线上实发 25,324B，超 2.1 倍
    # 根因是 files[].symbols 把 body 里已有的符号名又完整序列化了一遍。
    # 21 个「命令×预算」组合里 10 个线上超发，而 bytes_this_reply
    # 只量 body，让自证字段反过来掩盖了超发——这比不报更糟。
    #
    # 修法：body 收紧到回报预算的 60%，剩下的留给元数据与外壳。
    # 结构化副本只在确实需要机器处理时才带（见下）。
    # ------------------------------------------------------------------
    # body 的额度按实测膨胀率反推。
    #
    # 实测各档开销（symbols 最重）：
    #   tiny   body 720B -> 线上 1206B   膨胀 ~486B
    #   normal body 2400B -> 线上 4452B  膨胀 ~2052B（含 files 结构化副本）
    #   deep   body 7200B -> 线上 10324B 膨胀 ~3124B
    # 膨胀不是常数：body 越长，行号前缀和换行越多，元数据里的 counts 也涨。
    # 用固定预留（700B）在 normal/deep 上不够，用 60% 比例在 tiny 上不够。
    #
    # 折中：取两者的较小值——小预算受固定开销限制，大预算受比例限制。
    OVERHEAD_FIXED = 500
    # 0.55 而不是 0.62：真实 MCP 报文比内层 dict 多约 25%，
    # 0.62 在小 fixture 上刚好顶到 1276B > 1200（实测）。
    body_cap = min(cap - OVERHEAD_FIXED, int(cap * 0.55))
    body_cap = max(1, body_cap)
    body, clamped = head_bytes(body, body_cap)
    truncated = truncated or clamped
    result = {
        "status": "ok",
        "query": pattern,
        "truncated": truncated,
        "cost": cost_of(body, scanned_bytes),
        "body": body,
    }
    # 结构化副本按预算分档给，但 **normal 及以上必须给**：
    # 早先只给 deep，导致 normal 档只剩 body 却仍返回 truncated/remaining——
    # 调用方看到"被截断了、还剩 1 个文件"却拿不到任何文件清单，
    # 这是信息不一致（铁律 5：失败要显式，不能让人猜）。
    #
    # deep 给完整字段；normal 只给路径，省掉 lang/lines/count（body 表头里都有）。
    # tiny 不给：预算 1200B，files[] 每条 50B 会直接顶穿。
    if budget == "deep":
        result["files"] = files_out
        result["matched_files"] = total_matched
        result["files_returned"] = len(files_out)
    elif budget == "normal":
        result["files"] = [{"path": f["path"]} for f in files_out]
        result["matched_files"] = total_matched
    result["budget"] = str(budget)
    result["budget_bytes"] = cap
    if truncated:
        result["next_range"] = None
        result["remaining"] = total_matched - len(files_out)
        # 续拉提示要按预算分档：tiny 档里 next_paths(256B) + next_cursor(35B)
        # 比实际内容(764B)还占地方，把回包顶到 1.5 倍预算。
        # 小预算时只留一句最短的指引，路径列表交给调用方自己用 glob 缩窄。
        if budget == "tiny":
            result["next"] = f"+{total_matched - len(files_out)} 个文件；缩窄 glob"
        else:
            rest = matched[len(files_out): len(files_out) + 8]
            result["next_cursor"] = "缩窄 glob 或换下一批文件"
            result["next_paths"] = rest
    return result


# ---------------------------------------------------------------------------
# read —— 带 anchor 的符号窗口，最常用的命令
# ---------------------------------------------------------------------------

def _file_body(store, path: str):
    """取一个已入库文件的原始文本与元信息，返回 (info, error)。

    这是 cmd_read 和「search 附带 impl」共用的入口：路径容错、磁盘读、
    sqlite 行信息只在这里判一次，两处不许各写一套。
    error 非空时 info 是可直接返回给调用方的失败 dict。
    """
    path = str(path or "").replace("\\", "/").lstrip("./")
    row = store.get_file(path)
    if row is None:
        # 退一步：允许只给文件名/后缀
        cand = _near_paths(store, path, limit=8)
        exact = [c for c in cand if c.lower() == path.lower()]
        if exact:
            path = exact[0]
            row = store.get_file(path)
    if row is None:
        return None, {
            "status": "not_found",
            "query": path,
            "near_paths": _near_paths(store, path),
            "cost": cost_of("", 0),
        }

    total_bytes = int(row["bytes"])
    text = _read_text_file(store, path)
    if text is None:
        return None, {
            "status": "not_found",
            "query": path,
            "near_paths": [path],
            "reason": "文件已不在磁盘或不可读，请重新 index",
            "cost": cost_of("", total_bytes),
        }

    lines = text.splitlines()
    if not lines and text:
        lines = [text]
    info = {
        "path": path,
        "lang": row["lang"],
        "total_bytes": total_bytes,
        "total_lines": len(lines) or int(row["lines"]),
        "lines": lines,
    }
    return info, None


def _window_slice(lines: list[str], start_line: int, around: int, budget_b: int) -> tuple[str, int, int, bool]:
    """从 start_line 起切窗口，并按字节预算收窄，返回 (body, start, end, truncated)。

    预算不足时是「逐行收窄」而不是直接按字节砍——砍在半个函数中间
    比少给几行更难用。收窄到只剩一行还超预算，才交给 head_bytes 硬裁。

    关键不变量：返回的 end 必须和 body 里实际出现的最后一行一致。
    早先版本 `_fit` 硬裁后没回写 end，于是 range 说 672 行、
    body 里却只有半截——调用方按 range 二次拉取时会拿到错位的窗口。
    """
    total_lines = len(lines)
    end_line = min(total_lines, start_line + around - 1)

    def slice_text(a: int, b: int) -> str:
        chunk = lines[a - 1 : b]
        return "\n".join(f"{i:>6}| {ln}" for i, ln in enumerate(chunk, start=a))

    body = slice_text(start_line, end_line)
    truncated = False
    # 预算不够就继续收窄窗口，保证 body 严格不超预算
    while utf8_len(body) > budget_b and end_line > start_line:
        end_line -= 1
        body = slice_text(start_line, end_line)
        truncated = True
    body, cut = _fit(body, budget_b)
    # 超宽行检测：逐行收窄到只剩 start_line 仍超预算，说明**这一行本身**
    # 就比预算宽（minified JS、base64 内嵌资源、超长字符串字面量）。
    # 此时再按 next_range 续拉会进入死循环——每次都从这一行开始，
    # 每次都装不下，永远拿不到后半截。调用方也看不出是 bug。
    # 用一个显式标记告诉它"这行太宽，换 --budget deep 或者别的工具"。
    if cut:
        # 逐行收窄到底还是超预算（单行本身太宽），只能硬裁：
        # 此时 end 要跟着 body 里真正出现的最后一行回退，
        # 否则 range 会谎报"我给了这行"——那比少给更坏。
        shown = _last_line_no(body)
        end_line = max(start_line, shown if shown is not None else start_line)
        truncated = True
    return body, start_line, end_line, truncated


def _wide_line_at(lines: list[str], line_no: int, budget_b: int) -> bool:
    """判断某一行单独放进预算里是否放不下（含行号前缀）。"""
    if not (1 <= line_no <= len(lines)):
        return False
    probe = f"{line_no:>6}| {lines[line_no - 1]}"
    return utf8_len(probe) > budget_b


def _last_line_no(body: str) -> int | None:
    """从 `   156| 内容` 形态的切片里取最后一行真实行号；空切片返回 None。"""
    for line in reversed(body.splitlines()):
        head = line.split("|", 1)[0].strip()
        if head.isdigit():
            return int(head)
    return None


def cmd_read(store, path, anchor=None, around=40, budget="normal") -> dict:
    """读文件的一个窗口。

    - 给 anchor：在 symbols 表精确查（大小写敏感）该符号行号 L，
      返回 [L-2, L-2+around]（行号从 1 计，自动钳到文件边界）。
    - 不给 anchor：从头返回前 around 行。
    - anchor 找不到 → status=anchor_not_found + available（该文件前 12 个符号名）。
    """
    info, error = _file_body(store, path)
    if error is not None:
        return error
    path = info["path"]
    lang = info["lang"]
    total_bytes = info["total_bytes"]
    total_lines = info["total_lines"]
    lines = info["lines"]
    try:
        around = max(1, int(around))
    except (TypeError, ValueError):
        around = 40

    anchor_used = None
    if anchor:
        # 行号锚点：cli/mcp 的文档都写了"符号名或行号"，但实现只认符号名，
        # 传 `3` 会被拿去 symbols 表里查然后报 anchor_not_found（实测）。
        # 这在按 next_range 续拉时是致命的：next_range[0] 就是行号。
        _anchor_s = str(anchor).strip()
        if _anchor_s.lstrip("+-").isdigit():
            _ln = int(_anchor_s)
            if 1 <= _ln <= total_lines:
                hits = [_ln]
                anchor_used = "line"
                start_line = max(1, _ln - 2)
                budget_b0 = budget_bytes(budget)
                body, s0, e0, cut0 = _window_slice(
                    lines, start_line, around, budget_b0)
                rest0 = max(0, total_lines - e0)
                res0 = {
                    "status": "ok",
                    "path": path,
                    "lang": lang,
                    "total_lines": total_lines,
                    "range": [s0, e0],
                    "anchor": _anchor_s,
                    "anchor_match": "line",
                    "truncated": cut0 or rest0 > 0,
                    "budget": str(budget),
                    "budget_bytes": budget_b0,
                    "cost": cost_of(body, total_bytes),
                    "body": body,
                }
                if rest0 > 0:
                    res0["next_range"] = [e0 + 1, min(total_lines, e0 + around)]
                    res0["remaining_lines"] = rest0
                return res0

        def symbol_hits() -> tuple[list[int], str | None]:
            exact = store.symbol_lines(path, str(anchor))
            if exact:
                return exact, "exact"
            # 退一步：大小写不敏感的子串匹配（用户常记不全名字）
            needle = str(anchor).lower()
            fuzzy = [
                ln
                for name, ln in store.symbols_of(path)
                if needle == name.lower() or needle in name.lower()
            ]
            return fuzzy, ("fuzzy" if fuzzy else None)

        hits, anchor_used = symbol_hits()
        if not hits:
            # 第二道退路：anchor 可能是文档字符串里的词（如 "build(self, max_files"）。
            # 直接在源码里找第一次出现的位置 —— 比直接判死有用得多。
            low = str(anchor).lower()
            for i, ln in enumerate(lines, 1):
                if low in ln.lower():
                    hits = [i]
                    anchor_used = "text"
                    break
        if not hits:
            avail = [n for n, _ in store.symbols_of(path)][:12]
            syms = store.symbols_of(path)
            # 给前几个候选附上定义行原文，用户一眼就知道该用哪个
            choices = []
            for name, ln in syms[:8]:
                peek = store.preview(path, ln, 1)
                choices.append(
                    {"name": name, "line": ln, "text": (peek[0].strip() if peek else "")[:120]}
                )
            return {
                "status": "anchor_not_found",
                "path": path,
                "anchor": str(anchor),
                "available": avail,
                "choices": choices,
                "total_lines": total_lines,
                "hint": "用上面 available 里的名字重试，或省掉 --anchor 从头读",
                "cost": cost_of("", total_bytes),
            }
        start_line = max(1, _pick_definition_line(lines, hits) - 2)
    else:
        start_line = 1

    budget_b = budget_bytes(budget)
    # 预算必须约束整个回包。read 的元数据比别的命令多
    # （path/lang/total_lines/range/anchor/anchor_match/budget 七个字段，
    # 加 MCP 外壳约 520B），所以 body 只能用剩余额度。
    # 实测：tiny 档 body 用满 1200B 时线上实发 1744B，超 1.5 倍。
    READ_OVERHEAD = 520
    body_budget = max(1, budget_b - READ_OVERHEAD)
    body, start_line, end_line, truncated = _window_slice(
        lines, start_line, around, body_budget)

    rest = max(0, total_lines - end_line)
    result = {
        "status": "ok",
        "path": path,
        "lang": lang,
        "total_lines": total_lines,
        "range": [start_line, end_line],
        "anchor": str(anchor) if anchor else None,
        "anchor_match": anchor_used,
        "truncated": truncated or rest > 0,
        "budget": str(budget),
        "budget_bytes": budget_b,
        "cost": cost_of(body, total_bytes),
        "body": body,
    }
    if rest > 0:
        nxt = end_line + 1
        # 下一行如果本身就比预算还宽，next_range 会变成死循环：
        # 每次都从这一行开始，每次都装不下。明确告诉调用方换方式，
        # 而不是给一个永远拉不完的 next_range。
        if _wide_line_at(lines, nxt, body_budget):
            result["next_range"] = None
            result["remaining_lines"] = rest
            result["wide_line"] = {
                "line": nxt,
                "bytes": utf8_len(lines[nxt - 1]),
                "note": ("这一行本身超过预算，继续拉也是半截。"
                         "换更宽的 --budget，或用 grep -n / sed -n 按字符窗口取"),
            }
        else:
            result["next_range"] = [nxt, min(total_lines, end_line + around)]
            result["remaining_lines"] = rest
    return result


# ---------------------------------------------------------------------------
# search —— 全文/符号检索，结果只回命中行附近
# ---------------------------------------------------------------------------
def _like_terms(query: str) -> list[str]:
    """把查询拆成人话 token：多词用空格，引号内保持整体。"""
    q = (query or "").strip()
    parts = re.findall(r'"([^"]+)"|(\S+)', q)
    terms = [a or b for a, b in parts]
    return [t for t in terms if t]


def _search_fts(store, terms: list[str]) -> list[tuple[str, str]]:
    """FTS5 前缀检索，返回 [(path, snippet_context)]。失败回空表走 LIKE 兜底。"""
    if not getattr(store, "_fts_ready", False) or not terms:
        return []
    match = " AND ".join(t.replace('"', "") + "*" for t in terms)
    try:
        rows = store.conn.execute(
            "SELECT path FROM fts WHERE fts MATCH ? ORDER BY rank LIMIT 400", (match,)
        ).fetchall()
    except Exception:
        return []
    return [(r["path"], "") for r in rows]


# ---------------------------------------------------------------------------
# search --include-impl —— 命中收敛到单文件时，顺手把实现带回来
# ---------------------------------------------------------------------------
# 为什么值得做：实测「找到某函数的实现」现在要两次往返
#   search 拿行号（~137 tok）+ read --anchor 拿实现（~365 tok）
# 比 grep + 整读的 3257 tok 已经省 85%，但往返的价值不在 token，
# 在**延迟**和**上下文被截断的概率**——每多一次往返就多一次被截断的机会。
# 命中只剩一个文件、且文件里真有同名符号时，下一个动作是可以预测的，
# 那就别让调用方再猜一次。

# 附带切片的窗口上限（行）。真正的边界由 _symbol_extent 按符号算出来，
# 这个值只作为兜底——符号抽不出来时才退化成固定窗口。
# 实测教训：`_like_terms` 只有 8 行，固定窗口 40 行把后面两个函数也带回来了，
# 调用方会以为那两段也属于这个符号。
IMPL_AROUND = 40


def _symbol_extent(lines: list[str], start: int, symbols: list[tuple[str, int]],
                   limit: int) -> int:
    """算出一个符号实现体的结束行（1 基，含）。

    规则：从 start 开始，遇到**下一个符号的定义行**就停（不含那一行），
    但不短于 start，也不超过 start+limit。

    为什么按符号边界而不是固定窗口：给调用方一段"多带了两个无关函数"的代码，
    和给一段"少了函数后半截"的代码一样糟——前者让他以为那些代码也相关。
    """
    if not lines:
        return start
    total = len(lines)
    later = [ln for _nm, ln in symbols if ln > start]
    stop = min(later) - 1 if later else total
    # 至少覆盖定义行本身；再按 limit 收顶
    return max(start, min(stop, total, start + limit - 1))

# 给 impl 时 body 的占用上限比例（相对预算）。
# 留这条路是因为：body 是**定位信息**，impl 是**实现内容**，
# 预算吃紧时先保定位——否则调用方拿到一段代码却不知道该改哪个文件。
# body 本来就放得下的场合（绝大多数），这条不生效，impl 吃掉剩余全部额度。
IMPL_BODY_SHARE = 0.5

# impl 的骨架开销（键名 path/symbol/range/body/tokens 加上括号引号）。
# MCP 会把整个 dict 再序列化一次，骨架也是要付钱的，不许假装它不存在。
IMPL_SHELL_BYTES = 128


def _impl_symbol(store, path: str, query: str) -> tuple[str, int] | None:
    """在 path 的 symbols 表里找一个**与查询同名**的符号，返回 (name, line)。

    只认大小写敏感的同名。搜索会命中 `_cmd_map`（子串、且是调用点），
    但那不是查询要的 `cmd_map`——给了它比不给更糟：调用方会以为
    这就是实现，读到的却是个三行的 CLI 转发函数。
    """
    exact = store.symbol_lines(path, str(query))
    return (str(query), int(exact[0])) if exact else None


def _impl_attached(store, query: str, paths: list[str], body: str, cap: int, budget: str) -> dict:
    """决定要不要附带实现切片，返回 impl 相关字段。

    总是返回 {"impl": ..., "impl_skipped": ...}，调用方无条件展开：
      * 不带时 impl 必须是 None（不是缺键）——调用方不该靠 "in" 判断；
      * impl_skipped 说明缺的原因，失败显式（铁律 5）。
    """
    size = utf8_len(body)

    if not paths:
        return {"impl": None, "impl_skipped": "no_symbol_match"}
    if len(paths) > 1:
        # 多文件时读者还不知道该看哪个，先给命中让他自己判断
        return {"impl": None, "impl_skipped": "multi_file"}

    path = paths[0]
    hit = _impl_symbol(store, path, query)
    if hit is not None:
        name, line = hit
    else:
        # 数量上收敛到单文件，但没有同名符号：退一步取该文件里
        # 包含查询串的符号（只此一个才算数，多个说明还是不知道该取谁）。
        cand = [
            (nm, ln)
            for nm, ln in store.symbols_of(path)
            if str(query).lower() in nm.lower()
        ]
        if len(cand) != 1:
            return {"impl": None, "impl_skipped": "no_symbol_match"}
        name, line = cand[0]

    # 复用它，不要重写切片：锚点定位、逐行收窄、硬裁全在 _window_slice 里。
    # 这里传行号而不是符号名，是为了跳过 cmd_read 的"fuzzy/文本兜底"分支——
    # 我们已经确证了这个符号，不需要它再猜一次。
    room = cap - IMPL_SHELL_BYTES - size
    if size > cap * IMPL_BODY_SHARE:
        # body 自己就把预算吃掉一半以上：连定位都快发不出去了，
        # 这时候硬塞 impl 只会两头都残缺。
        return {"impl": None, "impl_skipped": "budget"}

    # cmd_read 自己是按"整份预算"裁的，会把 body 裁到预算大小；
    # 这里借它的切片内核（_file_body + _window_slice）按剩余额度裁，
    # 逻辑只有一份，差别只在预算参数。
    info, error = _file_body(store, path)
    if error is not None or room <= 0:
        return {"impl": None, "impl_skipped": "budget"}

    # 窗口起点和 cmd_read 一样从「定义行前两行」开始：
    # 装饰器和紧邻的注释就挂在那儿，砍掉它们会把实现变成半截。
    # 两边起切点不一致，会让"search 带的 impl"和"read 拿到的窗口"对不上，
    # 调用方切换工具时就得多看一次——那就白省了。
    start_line = max(1, line - 2)
    # 按符号边界收窄，而不是固定 40 行：
    # 短函数不该连带后面几个函数，长函数也不该被 40 行腰斩。
    extent = _symbol_extent(info["lines"], line, store.symbols_of(path), IMPL_AROUND)
    all_lines = info["lines"]
    # 剥掉头部空行：`line - 2` 是为了保住装饰器和紧邻注释，
    # 但那两行常常是空行——空行不承载信息，只会把 range 撑大。
    while start_line < line and not all_lines[start_line - 1].strip():
        start_line += 1
    # 再从尾部剥掉空行：`range: [39, 48]` 里 39/40/47/48 全是空行，
    # 那四行什么信息都不给，却占了 body 的字节和读者的注意力。
    while extent > line and not all_lines[extent - 1].strip():
        extent -= 1
    around = max(1, extent - start_line + 1)
    body_impl, start, end, truncated = _window_slice(info["lines"], start_line, around, room)
    if not body_impl:
        return {"impl": None, "impl_skipped": "budget"}
    # 硬裁出来的 impl 是坏的：符号定义行可能被切掉一半，
    # "给了实现"和"给了半截实现"在调用方眼里没区别，反而更容易误导。
    # 于是这里比 cmd_read 更严——只有拿到完整窗口才发，否则明确说预算不够。
    if truncated:
        return {"impl": None, "impl_skipped": "budget"}

    payload = {
        "path": path,
        "symbol": name,
        "range": [start, end],
        "body": body_impl,
        "tokens": est_tokens(body_impl),
    }
    # 骨架按真实序列化量出来的算，不用估：MCP 会把整个 dict 再序列化一次，
    # 键名和引号一样要付钱。
    shell = max(
        IMPL_SHELL_BYTES,
        utf8_len(json.dumps(payload, ensure_ascii=False)) - utf8_len(body_impl),
    )
    if size + utf8_len(body_impl) + shell > cap:
        # 死了就是死了：绝不许超发（铁律 2）
        return {"impl": None, "impl_skipped": "budget"}
    return {"impl": payload, "impl_skipped": None}


def cmd_search(store, query, budget="normal", include_impl=False) -> dict:
    """在文件内容 + 符号名里搜。

    先走 FTS5（快），退化时用符号表 + 内容 LIKE。
    返回逐条命中：路径、行号、命中符号名（若有）。body 里只放这些，不放整文件。

    include_impl=True 时，若命中收敛到单个文件、该文件里又真有与查询同名的符号，
    就把那段实现一起带回来（新字段 `impl`），省掉一次 read 往返。
    不满足条件时 `impl` 为 None，`impl_skipped` 说明原因。
    """
    from .tokens import head_bytes as _hb  # 局部引用，避免名字抢眼

    needle = (query or "").strip()
    if not needle:
        return {"status": "not_found", "query": "", "near_paths": [], "cost": cost_of("", 0)}

    terms = _like_terms(needle)
    low = needle.lower()
    conn = store.conn

    # 1) 符号名命中（便宜且最有用）
    sym_hits: list[tuple[str, int, str]] = []
    for r in conn.execute(
        "SELECT path, name, line FROM symbols WHERE name LIKE ? ORDER BY path, line LIMIT 300",
        (f"%{needle}%",),
    ):
        sym_hits.append((r["path"], int(r["line"]), r["name"]))
    if not sym_hits:
        # 拆词再试一次，别把 "incremental index" 这种查询直接判死
        for t in terms:
            for r in conn.execute(
                "SELECT path, name, line FROM symbols WHERE name LIKE ? ORDER BY path, line LIMIT 120",
                (f"%{t}%",),
            ):
                sym_hits.append((r["path"], int(r["line"]), r["name"]))

    # 2) 全文命中（FTS 优先，退化用 LIKE + 只取命中行）
    content_hits: list[tuple[str, int, str]] = []
    fts_paths = [p for p, _ in _search_fts(store, terms)]

    # 单文件命中上限：不设上限时，一个测试文件能吃掉全部命中份额
    # （实测 tests/test_tokens.py 独占 12 条，把真正的实现挤出了预算）。
    # 每文件最多留 PER_FILE 条，保证结果在文件之间分摊。
    PER_FILE = 3

    def _collect(rel: str, wanted: int) -> int:
        """把 rel 里的命中追加进 content_hits，返回实际收集条数。"""
        text = _read_text_file(store, rel)
        if not text:
            return 0
        got = 0
        for i, line in enumerate(text.splitlines(), 1):
            if got >= wanted or len(content_hits) >= 200:
                break
            hit = low in line.lower() if not terms else (
                all(t.lower() in line.lower() for t in terms))
            if hit:
                content_hits.append((rel, i, line.strip()[:200]))
                got += 1
        return got

    if fts_paths:
        for rel in fts_paths[:120]:
            _collect(rel, PER_FILE)
            if len(content_hits) >= 200:
                break
    else:
        for r in conn.execute("SELECT path FROM files ORDER BY path LIMIT 4000"):
            _collect(r["path"], PER_FILE)
            if len(content_hits) >= 60:
                break

    if not sym_hits and not content_hits:
        return {
            "status": "not_found",
            "query": needle,
            "near_paths": _near_paths(store, needle),
            "available": [],
            "cost": cost_of("", 0),
        }

    # 排序：实现优先于测试，测试优先于文档。
    # 理由：搜一个函数名时，用户想看到的是它的定义，不是 30 处调用它的断言。
    def _rank(item: tuple) -> tuple[int, str, int]:
        path = item[0]
        lower = path.lower()
        if (lower.startswith("tests/") or "/tests/" in lower
                or "/test_" in lower or lower.startswith("test_")):
            tier = 2
        elif lower.endswith((".md", ".txt", ".rst")):
            tier = 3
        else:
            tier = 1
        return (tier, path, int(item[1]))

    sym_hits.sort(key=_rank)
    content_hits.sort(key=_rank)

    cap = budget_bytes(budget)
    # search 的元数据也不轻（status/query/mode/truncated/cost/budget 等，
    # 加 MCP 外壳约 520B）。实测 tiny 档 body 270B 却线上 1743B——
    # 说明超发跟 body 大小无关，是固定开销本身就越过了 1200B 的预算。
    scanned = 0
    for p in {h[0] for h in sym_hits} | {h[0] for h in content_hits}:
        scanned += _file_bytes(store, p)

    # 内容命中收敛到几个文件——include_impl 的判定依据。
    # 只看 content_hits 不看 sym_hits：符号名命中本身已经指向定义，
    # 而内容命中（调用点、引用、文档提及）才是"还得知道实现在哪"的那种困惑。
    matched_paths = sorted({h[0] for h in content_hits})

    # ------------------------------------------------------------------
    # 输出自适应（针对实测「search 比 grep 亏 46%」的修复）
    #
    # 旧实现在 body 和 results 里把同一批命中写了两遍：
    # body 604B + results 907B，双写成本约 3 倍，而 body 本身只有 151 tok。
    # 谁都用不到两份——人看 body 时 results 是废的，agent 看 results 时 body 是废的。
    #
    # 新策略：预算应先装信息，不该装格式。
    #   - 命中少、纯文本装得下 → 裸模式：只回文本行，results 留空
    #   - 命中多、结构化才划算 → 结构模式：results 承载数据，body 只留摘要行
    # 控制字段（status/cost/truncated）两种模式都给，因为那是控制流不是数据。
    # ------------------------------------------------------------------
    PLAIN_HEAD = f"# search {needle!r}  sym_hits={len(sym_hits)} content_hits={len(content_hits)}"
    # 裸模式直接对齐 `grep -rn` 的形态：`path:line:内容`，不加前缀、不加标题。
    # 实测 grep 只花 467B/116tok 就能给出同样 6 条命中；
    # 我们的 SYM/TXT 前缀和标题行纯属自找的开销——它们只是分类标签，
    # 而"符号命中"和"文本命中"在行内容上本来就分得清。
    plain_rows: list[str] = [f"{p}:{ln}:{nm}" for p, ln, nm in sym_hits]
    plain_rows += [f"{p}:{ln}:{s}" for p, ln, s in content_hits]
    plain_text = "\n".join(plain_rows)

    # 裸模式的容量必须扣掉元数据与 MCP 外壳。
    # 旧值 cap*0.88 只算了 body，实测 tiny 档因此误判成"装得下"，
    # 走 plain 却仍带 results(788B) + 元数据(165B) + 外壳(283B)，
    # 线上 1743B 超预算 1.5 倍。
    # 固定 520B 是实测的元数据+外壳开销；小预算下比例下限防止负数。
    SEARCH_OVERHEAD = 520
    plain_cap = max(1, min(int(cap * 0.62), cap - SEARCH_OVERHEAD))
    # tiny 档强制走 plain：
    # structured 的 results（每条约 100B，键名重复）在 1200B 预算里装不下
    # 任何有意义的内容——实测 tiny 走 structured 时线上 1743B，超 1.5 倍。
    # tiny 的语义本来就是"给我方向"，不是"给我机器可读副本"。
    # 想要结构化结果的调用方应该用 normal/deep。
    plain_fits = budget == "tiny" or utf8_len(plain_text) <= plain_cap

    r: list[dict] = []
    truncated = False

    if plain_fits:
        # 裸模式：文本即数据。results 必须真的为空——
        # 只是"不打印"没用，dict 最终会被整体序列化发出去，
        # 留着等于换个地方付同样的钱。
        mode = "plain"
        body, cut = _hb(plain_text, plain_cap)
        truncated = cut
        r = []
    else:
        # 结构模式：results 承载全部数据，body 只留一行摘要。
        #
        # 实测这一档原来仍在双写：cmd_map 命中 18 条时
        # body 1129B + results 1713B = 2842B，同一批命中写了两遍。
        # 裸模式已经修过，这一档漏了。
        #
        # 为什么这一档必须保留结构：命中多、可能被截断，
        # 调用方需要能机器遍历的 results 来决定下一步。
        # 但既然 results 里已经有完整数据，body 就不该再渲染一遍。
        mode = "structured"
        lines = [PLAIN_HEAD]
        for path, line, name in sym_hits:
            r.append({"kind": "symbol", "path": path, "line": line, "name": name})
        for path, line, snippet in content_hits:
            r.append({"kind": "text", "path": path, "line": line, "text": snippet})

        # 条数上限：结构化记录每条约 128B，其中键名 kind/path/line/text
        # 占了大头（19 条 = 2434B，键名重复 19 次）。
        # tiny 预算的本意是"给我方向"，不是"给我全部"——
        # 给 19 条完整记录既撑预算，又淹没真正的命中。
        # 按预算档给上限，超出部分用计数说明，让调用方自己决定要不要加预算再来。
        MAX_REC = {"tiny": 8, "normal": 24, "deep": 80}.get(str(budget), 24)
        overflow = 0
        if len(r) > MAX_REC:
            overflow = len(r) - MAX_REC
            r = r[:MAX_REC]

        # body 只回摘要行 + 前几条最关键定位，避免与 results 重复。
        # 取前 3 条符号命中即可让人扫一眼知道方向。
        for rec in r[:3]:
            if rec["kind"] == "symbol":
                lines.append(f"{rec['path']}:{rec['line']}:{rec['name']}")
            else:
                lines.append(f"{rec['path']}:{rec['line']}:{rec['text']}")
        shown = len(r)
        if len(r) > 3:
            lines.append(f"... 共 {shown} 条在 results")
        if overflow:
            lines.append(f"... 另有 {overflow} 条未列出（换 deep 预算或缩窄 query）")
        body, cut = _hb("\n".join(lines), cap)
        # structured 模式下 truncated 的语义是"结果被预算拦了"，
        # 由 results 的长度决定，而不是 body 的裁剪。
        truncated = cut or bool(overflow)

    result = {
        "status": "ok",
        "query": needle,
        "mode": mode,
        "truncated": truncated,
        "cost": cost_of(body, scanned),
        "body": body,
    }
    # 元数据也要花钱：整个 dict 会被 MCP 序列化后进上下文。
    # 只在需要的时候带冗余字段——裸模式下 results 为空，
    # sym_hits/content_hits/returned 三个计数器没有一个能帮调用方做决策。
    if mode != "plain":
        result["results"] = r
        result["terms"] = terms
        result["sym_hits"] = len(sym_hits)
        result["content_hits"] = len(content_hits)
        result["returned"] = len(r)
        result["budget"] = str(budget)
        result["budget_bytes"] = cap
    if truncated:
        result["next_cursor"] = "结果被预算裁剪；缩窄 query（加引号短语）或用 deep 预算"
        result["next_range"] = None

    # include_impl 放在最后一步：只有前面全部确定（mode / truncated / body 定稿）
    # 才好算剩余额度，也保证 include_impl=False 时这里一行都不执行——
    # 默认输出与加参数之前逐字节一致。
    if include_impl:
        # 判据从「content 命中收敛到单文件」放宽到「符号定义唯一」。
        #
        # 原因（实测）：只按 content 命中判断时触发率只有 2/12——
        # cmd_map / cmd_read / budget_bytes 这些最常用的查询，
        # 因为调用点散落在好几个文件，全被 multi_file 拒掉了。
        # 但调用点散落并不代表读者需要判断：全文里只有一处 **精确定义**，
        # 答案就是唯一的，此时不给 impl 等于白扔一次往返。
        #
        # 仍然拒绝的情况（保持严格）：
        #   - 同名符号出现在多个文件（如 est_tokens 在实现和测试里都 import）
        #   - 零个精确定义（query 只是子串或模块名，如 scan/graph）
        impl_paths = _impl_definition_paths(store, needle)
        result.update(_impl_attached(store, needle, impl_paths, body, cap, budget))
    return result


def _impl_definition_paths(store, query: str) -> list[str]:
    """找出 query 作为符号名**精确定义**所在的文件集合。

    大小写敏感（COLLATE BINARY）：搜索会命中 `_cmd_map` 这种子串，
    但 impl 必须给"用户问的那个符号"，不是"名字里含这几个字的符号"。
    多个文件都有同名定义时返回全部，由调用方判 >1 而拒绝。
    """
    rows = store.conn.execute(
        "SELECT DISTINCT path FROM symbols WHERE name = ? COLLATE BINARY",
        (str(query),),
    ).fetchall()
    return sorted({r["path"] for r in rows})


# ---------------------------------------------------------------------------
# dump —— 全量落盘（铁律 1 的唯一出口）
# ---------------------------------------------------------------------------
def cmd_dump(store, out=None, budget="normal") -> dict:
    """把全量索引写到 out（默认 <root>/.repo-cartographer-map.json），只回摘要。

    相对路径按 **store.root** 解析，不是 Path.cwd()。
    早先用 cwd 时有个真实后果：在任何别的目录调 dump，文件都会落到那个目录，
    而不是被索引的项目里——测试跑起来还把产物写进了仓库根，被误提交。
    索引描述的是 root 那个项目，产物就该跟着 root 走。
    """
    conn = store.conn
    files = []
    for r in conn.execute("SELECT path, lang, bytes, lines, symbols FROM files ORDER BY path"):
        rel = r["path"]
        files.append(
            {
                "path": rel,
                "lang": r["lang"],
                "bytes": int(r["bytes"]),
                "lines": int(r["lines"]),
                "symbols": [{"name": n, "line": ln} for n, ln in store.symbols_of(rel)],
            }
        )
    payload = {
        "root": str(store.root),
        "files": files,
        "stats": store.stats(),
    }

    if out is None:
        out_path = store.root / ".repo-cartographer-map.json"
    else:
        out_path = Path(out)
        if not out_path.is_absolute():
            out_path = store.root / out_path
    out_path.parent.mkdir(parents=True, exist_ok=True)
    data = json.dumps(payload, ensure_ascii=False, indent=1)
    out_path.write_text(data, encoding="utf-8")

    total_raw = _repo_bytes(store)
    summary = (
        f"# dump ok\npath={out_path}\nfiles={len(files)}\n"
        f"symbols={sum(len(f['symbols']) for f in files)}\n"
        f"json_bytes={utf8_len(data)}\nsource_bytes={total_raw}\n"
        f"note=全量已落盘，别把它塞进上下文"
    )
    body, truncated = _fit(summary, budget)
    # dump 的 saving_pct 也是恒等式：它按定义就不把内容送进上下文，
    # 分母又是整个仓库，所以永远是 99.9x%。这个数字不证明它比谁好，
    # 只证明"写文件 ≠ 读文件"。置 null，别让它冒充性能指标。
    dump_cost = cost_of(body, total_raw)
    dump_cost["saving_pct"] = None
    dump_cost["saving_pct_note"] = (
        "unset: dump 只写盘不返内容，saving 是恒等式")
    return {
        "status": "ok",
        "out": str(out_path),
        "files": len(files),
        "symbols": sum(len(f["symbols"]) for f in files),
        "json_bytes": utf8_len(data),
        "budget": str(budget),
        "truncated": truncated,
        "cost": dump_cost,
        "body": body,
    }


# ---------------------------------------------------------------------------
# deps —— 依赖图（graph.py 存在时用真解析，否则结构化退化）
# ---------------------------------------------------------------------------
def _resolve_candidates(raw: str, path: str, lang: str) -> list[str]:
    """把一个 import 目标展开成仓库内候选路径（按优先级）。

    第三方包要老实解析不出来 —— 宁可 resolved=None，也不许撒谎。
    """
    base = path.rsplit("/", 1)[0] if "/" in path else ""
    base_parts = [p for p in base.split("/") if p]
    stem_ext = path.rsplit(".", 1)[0] if "." in path.rsplit("/", 1)[-1] else path
    cands: list[str] = []

    def norm(parts: list[str]) -> str:
        out: list[str] = []
        for p in parts:
            if p in ("", "."):
                continue
            if p == "..":
                if out:
                    out.pop()
                continue
            out.append(p)
        return "/".join(out)

    if raw.startswith("."):
        # 相对 import：数前导点，1 个点 = 当前目录，2 个点 = 上一级
        dots = len(raw) - len(raw.lstrip("."))
        rest = raw.lstrip(".").strip()
        up = max(0, dots - 1)
        root_parts = base_parts[: len(base_parts) - up] if up else list(base_parts)
        if not rest:
            # `from . import x` / `from .. import x`：目标就是那个包本身
            stem = norm(root_parts)
            if stem:
                cands.append(stem + "/__init__.py")
                cands.append(stem + ".py")
            return cands
        tail = [x for x in re.split(r"[/.]", rest) if x]
        stem = norm(root_parts + tail)
        if stem:
            for ext in (".py", "/__init__.py", ".ts", ".tsx", ".js", ".jsx", ".mjs", ".vue", ".svelte"):
                cands.append(stem + ext)
            for idx in (".ts", ".tsx", ".js", ".jsx"):
                cands.append(stem + "/index" + idx)
        return cands

    if lang in {"js", "jsx", "ts", "tsx", "mjs", "cjs", "vue", "svelte"}:
        if raw.startswith("@") or raw.startswith("http") or raw.startswith("node:"):
            return []  # 第三方 / 协议包，不猜
        stem = norm(base_parts + [x for x in raw.split("/") if x])
        stem = re.sub(r"\.(js|jsx|ts|tsx|mjs|cjs|vue|svelte)$", "", stem)
        for ext in (".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs", ".vue", ".svelte"):
            cands.append(stem + ext)
        for idx in (".ts", ".tsx", ".js", ".jsx"):
            cands.append(stem + "/index" + idx)
        return cands

    if lang in {"c"}:
        return [raw.replace("\\", "/")]

    if lang in {"rs", "go"} and raw:
        # rust `crate::a::b` / go 包路径：先试仓库内同名后缀
        seg = raw.replace("::", "/").replace(".", "/").rsplit("/", 1)[-1]
        if seg:
            cands.extend([seg + ".py", seg + ".rs", seg + ".go"])
        return cands

    # 绝对 import（py / java / kt / ...）：先试仓库内顶层同名模块
    flat = raw.replace(".", "/")
    head = raw.split(".")[0]
    for stem in (flat, head):
        if not stem:
            continue
        for ext in (".py", "/__init__.py", ".ts", "/index.ts", ".js", "/index.js"):
            cands.append(stem + ext)
    return cands


def _resolve_deps_builtin(store, path: str) -> list[dict]:
    """没有 graph.py 时的内置解析：候选列表 + files 表命中。"""
    row = store.get_file(path)
    lang = row["lang"] if row else lang_of(path)
    raws = [r["raw"] for r in store.conn.execute("SELECT raw FROM imports WHERE path = ? ORDER BY raw", (path,))]
    out: list[dict] = []
    for raw in raws:
        hit = None
        for c in _resolve_candidates(raw, path, lang):
            if c and store.get_file(c) is not None:
                hit = c
                break
        out.append({"raw": raw, "resolved": hit})
    return out


def cmd_deps(store, path, budget="normal") -> dict:
    """某文件的 import 关系。graph.py 提供 resolve_imports 就用它，否则内置解析。"""
    path = str(path or "").replace("\\", "/").lstrip("./")
    row = store.get_file(path)
    if row is None:
        cand = _near_paths(store, path, limit=8)
        for c in cand:
            if c.lower().endswith(path.lower()) or c.lower() == path.lower():
                path, row = c, store.get_file(c)
                break
    if row is None:
        return {
            "status": "not_found",
            "query": path,
            "near_paths": _near_paths(store, path),
            "cost": cost_of("", 0),
        }

    resolved: list[dict] = []
    try:
        from .graph import resolve_imports

        resolved = list(resolve_imports(store, path))
    except Exception:
        resolved = _resolve_deps_builtin(store, path)

    unresolved = [d for d in resolved if not d.get("resolved")]
    lines = [f"# deps {path}  total={len(resolved)} resolved={len(resolved) - len(unresolved)} external={len(unresolved)}"]
    for d in resolved:
        tgt = d.get("resolved") or "(external)"
        lines.append(f"{d.get('raw')}  -> {tgt}")

    total = _file_bytes(store, path)
    body, truncated = _fit("\n".join(lines), budget)

    # ------------------------------------------------------------------
    # deps 的 saving_pct 置 null，并说明原因。
    #
    # 实测：deps 报 saving 99.44%（分母=整个文件 57,098B），
    # 但对位基线不是"整读文件"——用户要看 import 会用
    # `grep -n "import\|from" file`，那只有 967B。
    # 而 deps 的完整回包是 1,009B，**实际比 grep 贵 42B**。
    #
    # 继续报 99% 属于用数字自我美化：它回答的是"我少读了多少文件"，
    # 不是"比替代方案好在哪"。宁可给 null，也不给一个会误导的百分比。
    # deps 的真实价值在"解析出了哪些项目内依赖"（resolved），不在省 token。
    # ------------------------------------------------------------------
    cost = cost_of(body, total)
    cost["saving_pct"] = None
    cost["saving_pct_note"] = (
        "unset: 对位基线是 grep -n import（967B），deps 回包 1009B，不省反亏"
    )
    result = {
        "status": "ok",
        "path": path,
        "truncated": truncated,
        "cost": cost,
        "body": body,
    }
    # imports 数组与 body 是同一份数据（body 里就是 `raw -> resolved` 逐行）。
    # 实测 imports 占 427B、body 333B，tiny 档合计把回包顶到 1302B 超预算。
    # tiny 的语义是"给我方向"，机器可读副本交给 normal/deep。
    if budget != "tiny":
        result["imports"] = resolved
    result["count"] = len(resolved)
    result["resolved_count"] = len(resolved) - len(unresolved)
    result["budget"] = str(budget)
    return result
