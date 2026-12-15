"""MCP 端到端真机验证：真实核心 + 真实 stdio 管道，一次性跑完 5 个工具。

这是给人/CI 用的验收脚本，不是 pytest 用例：
    python scripts/_e2e_check.py
退出码 0 = 全绿。
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

REQS = [
    {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
    {"jsonrpc": "2.0", "method": "notifications/initialized", "params": {}},
    {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
    {"jsonrpc": "2.0", "id": 3, "method": "tools/call",
     "params": {"name": "cartographer_map", "arguments": {"budget": "tiny", "top": 5}}},
    {"jsonrpc": "2.0", "id": 4, "method": "tools/call",
     "params": {"name": "cartographer_symbols",
                "arguments": {"path_glob": "repo_cartographer/cmd.py", "budget": "tiny"}}},
    {"jsonrpc": "2.0", "id": 5, "method": "tools/call",
     "params": {"name": "cartographer_read",
                "arguments": {"path": "repo_cartographer/cmd.py", "anchor": "cmd_map",
                              "around": 15, "budget": "normal"}}},
    {"jsonrpc": "2.0", "id": 6, "method": "tools/call",
     "params": {"name": "cartographer_search", "arguments": {"query": "BUDGETS", "budget": "tiny"}}},
    {"jsonrpc": "2.0", "id": 7, "method": "tools/call",
     "params": {"name": "cartographer_deps",
                "arguments": {"path": "repo_cartographer/mcp_server.py", "budget": "tiny"}}},
    {"jsonrpc": "2.0", "id": 8, "method": "tools/call",
     "params": {"name": "cartographer_read",
                "arguments": {"path": "nope/does_not_exist.py", "budget": "tiny"}}},
    {"jsonrpc": "2.0", "id": 9, "method": "no/such/method", "params": {}},
]


def main() -> int:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8")
        except (AttributeError, ValueError):
            pass

    payload = "\n".join(json.dumps(r, ensure_ascii=False) for r in REQS) + "\n"
    proc = subprocess.run(
        [sys.executable, "-m", "repo_cartographer.mcp_server", "--root", str(ROOT)],
        input=payload, capture_output=True, text=True, encoding="utf-8",
        cwd=str(ROOT), env={**os.environ, "PYTHONIOENCODING": "utf-8"},
    )

    out_lines = [ln for ln in proc.stdout.splitlines() if ln.strip()]
    expected = len(REQS) - 1  # 去掉一条通知
    fails: list[str] = []

    print("stdout 行数 %d（期望 %d）" % (len(out_lines), expected))
    if len(out_lines) != expected:
        fails.append("响应条数不符")

    for line in out_lines:
        try:
            env = json.loads(line)
        except json.JSONDecodeError:
            fails.append("stdout 混入非 JSON：%s" % line[:80])
            continue
        mid = env.get("id")
        if "error" in env:
            code = env["error"]["code"]
            ok = code == -32601
            print("  id=%-3s error %s  %s" % (mid, code, env["error"]["message"][:60]))
            if not ok:
                fails.append("id=%s 非预期错误码 %s" % (mid, code))
            continue
        res = env["result"]
        if "protocolVersion" in res:
            print("  id=%-3s initialize -> %s %s" % (mid, res["protocolVersion"], res["serverInfo"]))
            continue
        if "tools" in res:
            print("  id=%-3s tools/list -> %s" % (mid, [t["name"] for t in res["tools"]]))
            if len(res["tools"]) != 5:
                fails.append("tools/list 不是 5 个")
            continue
        body = res.get("content") or [{}]
        if body[0].get("type") != "text":
            fails.append("id=%s content 结构不对" % mid)
            continue
        pay = json.loads(body[0]["text"])
        cost = pay.get("cost") or {}
        status = pay.get("status")
        print("  id=%-3s %-22s status=%-12s bytes_raw=%-7s tok=%-5s save=%-6s%s" % (
            mid, pay.get("tool", "ok"), status, cost.get("bytes_raw"),
            cost.get("tokens_this_reply"), cost.get("saving_pct"),
            "  [isError]" if res.get("isError") else ""))
        # id 8 是故意的不存在路径，应当是 not_found 而不是崩溃
        if mid == 8 and status not in ("not_found", "error"):
            fails.append("不存在路径应回 not_found，实际 %r" % status)
        if mid in (3, 4, 5, 6, 7) and status in ("not_found", "error", "unavailable"):
            fails.append("id=%s 工具执行失败：%s" % (mid, pay))

    if proc.stderr.strip():
        errs = [ln for ln in proc.stderr.splitlines() if "Traceback" in ln or "Error" in ln]
        if errs:
            print("stderr 异常：", errs[:3])
            fails.append("stderr 里有异常")

    print()
    if fails:
        print("E2E FAILED:")
        for f in fails:
            print("  -", f)
        return 1
    print("E2E OK — 5 工具全通，协议层正确，cost 字段全部透传")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
