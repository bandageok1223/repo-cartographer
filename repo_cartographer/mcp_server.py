"""stdio MCP server —— JSON-RPC 2.0 / MCP 协议 2024-11-05。

设计要点（与 CONTRACT.md 对齐）：
- 纯标准库，零第三方依赖，兼容 Python 3.10+。
- MCP over stdio = newline-delimited JSON：stdin 一行一个请求，stdout 一行一个响应。
  stdout 只允许出现 JSON-RPC 报文，调试信息一律走 stderr。
- 五个工具：cartographer_map / symbols / read / search / deps，
  全部只是对 repo_cartographer.cmd 的公开接口做一层薄封装，不重写核心逻辑。
- 每个工具结果里把 cost 字段原样透传，让 agent 看得到省了多少 token。

启动方式：
    python -m repo_cartographer.mcp_server --root <PATH> [--db <PATH>]
    python -m repo_cartographer.mcp_server --root . --selftest
"""

from __future__ import annotations

import argparse
import io
import json
import os
import subprocess
import sys
import threading
import time
import traceback
from pathlib import Path
from typing import Any, Callable

__all__ = ["main", "PROTOCOL_VERSION", "TOOLS", "Server"]

PROTOCOL_VERSION = "2024-11-05"
SERVER_NAME = "repo-cartographer"
SERVER_VERSION = "1.0.0"

# 启动建索引的默认时间上限（秒）。MCP 客户端在 initialize 阶段普遍只等
# 30~60 秒，超过就该放弃等待、先让 server 起来，索引在后台慢慢建。
DEFAULT_BUILD_TIMEOUT = 30.0

# JSON-RPC 2.0 标准错误码
PARSE_ERROR = -32700
INVALID_REQUEST = -32600
METHOD_NOT_FOUND = -32601
INVALID_PARAMS = -32602
INTERNAL_ERROR = -32603


# --------------------------------------------------------------------------
# 工具定义（tools/list 返回的 schema）
# --------------------------------------------------------------------------


def _prop(typ: str, desc: str, **extra: Any) -> dict:
    """构造一个 JSON Schema 属性；每个参数都必须有 type 和 description。"""
    node: dict = {"type": typ, "description": desc}
    node.update(extra)
    return node


# 预算枚举，和 CONTRACT.md 的三档硬上限保持一致
_BUDGET_ENUM = ["tiny", "normal", "deep"]
_BUDGET_DEFAULT = "normal"

TOOLS: list[dict] = [
    {
        "name": "cartographer_map",
        "description": (
            "仓库级结构摘要（语言分布、目录、热点文件、符号统计）。"
            "范围小、有硬字节预算，是理解陌生代码库的第一步。"
            "禁止用它输出全量文件清单——那是 cartographer_dump 的职责，"
            "默认只回摘要，字节数受 budget 硬约束。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "budget": _prop(
                    "string",
                    "回复字节硬上限档位：tiny=1200 / normal=4000 / deep=12000 字节。"
                    "默认 normal，先 tiny 再按需加深。",
                    enum=_BUDGET_ENUM,
                    default=_BUDGET_DEFAULT,
                ),
                "top": _prop(
                    "integer",
                    "排名榜单长度：列出最大的 N 个文件 / 符号最多的 N 个文件，默认 10。",
                    minimum=1,
                    maximum=100,
                    default=10,
                ),
            },
            "required": [],
            "additionalProperties": False,
        },
    },
    {
        "name": "cartographer_symbols",
        "description": (
            "按文件路径 glob 列出符号（函数/类/接口/方法）及其行号。"
            "定位符号的首选工具：先拿行号，再用 cartographer_read + anchor 精确切片，"
            "不要直接整文件读取。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "path_glob": _prop(
                    "string",
                    "路径 glob 模式（相对项目根，匹配时统一用 / 分隔），"
                    "例如 'src/**/*.py'、'repo_cartographer/*.py'、'*test*'。"
                    "省略或传空字符串表示全仓库。",
                ),
                "budget": _prop(
                    "string",
                    "回复字节硬上限档位：tiny=1200 / normal=4000 / deep=12000 字节。",
                    enum=_BUDGET_ENUM,
                    default=_BUDGET_DEFAULT,
                ),
            },
            "required": [],
            "additionalProperties": False,
        },
    },
    {
        "name": "cartographer_read",
        "description": (
            "带预算的切片读取单个文件。传 anchor（符号名或行号）时只回锚点附近 "
            "around 行窗口，而不是整文件——这是省 token 的核心动作。"
            "返回体里含 total_lines / range / truncated / cost，可按需二次拉取。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "path": _prop(
                    "string",
                    "文件路径，相对项目根，用 / 或 \\ 分隔都可以，例如 'repo_cartographer/cmd.py'。",
                ),
                "anchor": {
                    "description": (
                        "锚点：符号名（如 'cmd_map'）或行号（如 128）。省略则从文件开头读。"
                        "传符号名时服务端会先解析出该符号定义所在行再做窗口切片。"
                    ),
                    "anyOf": [{"type": "string"}, {"type": "integer"}],
                },
                "around": _prop(
                    "integer",
                    "锚点上下各取多少行，默认 40。只想看签名时可以调到 5~15。",
                    minimum=1,
                    maximum=500,
                    default=40,
                ),
                "budget": _prop(
                    "string",
                    "回复字节硬上限档位：tiny=1200 / normal=4000 / deep=12000 字节。",
                    enum=_BUDGET_ENUM,
                    default=_BUDGET_DEFAULT,
                ),
            },
            "required": ["path"],
            "additionalProperties": False,
        },
    },
    {
        "name": "cartographer_search",
        "description": (
            "在已索引内容里全文检索（符号名 + 文件内容），返回带行号的命中摘要，"
            "不是整段源码。适合找「哪个文件提到了 X」。命中后继续用 symbols/read 深挖。"
            "已知查询词就是符号名、且结果大概率只有一个文件时，打开 include_impl "
            "可省掉紧随其后的 read 往返。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": _prop(
                    "string",
                    "检索词，正则或字面量由实现决定；大小写敏感的精确串最稳。",
                ),
                "include_impl": {
                    "type": "boolean",
                    "description": (
                        "命中收敛到单个文件时，顺手把该文件里与 query **同名**符号的实现切片"
                        "放进返回的 impl 字段，省掉一次 cartographer_read 往返。"
                        "什么时候该开：你已经知道准确符号名、要的是实现而不只是行号。"
                        "什么时候别开：只想看命中分布、query 是模糊的关键词（多文件命中时必然不带）、"
                        "或预算很紧（tiny）。"
                        "impl 的 body 也计入 budget：装不下就不带，并在 impl_skipped 说明原因"
                        "（multi_file / no_symbol_match / budget）。默认 false，"
                        "关闭时返回与不带此参数完全一致。"
                    ),
                    "default": False,
                },
                "budget": _prop(
                    "string",
                    "回复字节硬上限档位：tiny=1200 / normal=4000 / deep=12000 字节。",
                    enum=_BUDGET_ENUM,
                    default=_BUDGET_DEFAULT,
                ),
            },
            "required": ["query"],
            "additionalProperties": False,
        },
    },
    {
        "name": "cartographer_deps",
        "description": (
            "查看某个文件的 import 依赖：原始 import 字符串 + 解析后的仓库内目标路径。"
            "用于「改这里会不会牵连到别处」这类影响面判断。"
            "把 reverse 设成 true 则方向反过来：查「谁 import 了这个文件」，"
            "这才是回答问题「我改这个文件会炸哪些地方」的正确用法。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "path": _prop(
                    "string",
                    "文件路径，相对项目根，例如 'repo_cartographer/mcp_server.py'。",
                ),
                "reverse": _prop(
                    "boolean",
                    "true = 反查依赖者（谁 import 了我），用于影响面分析；"
                    "false（默认）= 正向查我 import 了谁。",
                    default=False,
                ),
                "depth": _prop(
                    "integer",
                    "配合 reverse：向上追几层，1 = 直接依赖者，默认 1，最大 5。",
                    default=1,
                ),
                "budget": _prop(
                    "string",
                    "回复字节硬上限档位：tiny=1200 / normal=4000 / deep=12000 字节。",
                    enum=_BUDGET_ENUM,
                    default=_BUDGET_DEFAULT,
                ),
            },
            "required": ["path"],
            "additionalProperties": False,
        },
    },
]


# --------------------------------------------------------------------------
# 核心模块的惰性导入（另一个 agent 并行写核心，导入失败要给出可读错误）
# --------------------------------------------------------------------------


def _load_core():
    """惰性导入核心公开接口，返回 (Store, cmd 模块)。"""
    from repo_cartographer.store import Store  # noqa: WPS433 (延迟导入是有意的)
    from repo_cartographer import cmd

    return Store, cmd


# --------------------------------------------------------------------------
# Server
# --------------------------------------------------------------------------


class Server:
    """一个最小的 MCP stdio server：只有工具能力，没有 resources/prompts。"""

    def __init__(
        self,
        root: Path,
        db: Path | None = None,
        autobuild: bool = True,
        build_timeout: float = DEFAULT_BUILD_TIMEOUT,
    ):
        self.root = Path(root).resolve()
        # 默认数据库位置与核心 store.py / cli 保持一致：<root>/.repo-cartographer.db
        self.db = Path(db).resolve() if db else self.root / ".repo-cartographer.db"
        self._store = None
        self._cmd = None
        # 启动建索引的时间上限（秒）；<=0 表示不限（等到底）
        self.build_timeout = float(build_timeout)
        self._build_deadline_exceeded = False
        self._last_build_info: dict = {}
        self._handlers: dict[str, Callable[[dict], Any]] = {
            "initialize": self._on_initialize,
            "tools/list": self._on_tools_list,
            "tools/call": self._on_tools_call,
            "ping": self._on_ping,
        }
        if autobuild:
            self._ensure_index()

    # -- 生命周期 ---------------------------------------------------------

    def _log(self, msg: str) -> None:
        """调试信息永远走 stderr，stdout 只能有 JSON-RPC 报文。"""
        print("[repo-cartographer] " + msg, file=sys.stderr, flush=True)

    def _connect(self):
        """拿到 Store 实例（只建一次）并确保索引可用。

        注意：`sqlite3` 的连接**绑定创建它的线程**。如果 Store 在后台建索引
        线程里创建，主线程（处理 tools/call 的那个）一碰它就会抛
        `ProgrammingError: SQLite objects created in a thread can only be used
        in that same thread`。所以这里只做「目录存在性」检查，真正的 Store
        构造永远发生在**调用方所在的线程**（见 _ensure_index 的说明）。
        """
        if self._store is not None:
            return self._store
        Store, cmd = _load_core()
        self.db.parent.mkdir(parents=True, exist_ok=True)
        self._cmd = cmd
        self._store = Store(self.root, self.db)
        return self._store

    def _ensure_index(self) -> None:
        """启动时若索引缺失就建一次；已有索引走增量（build 内部按 sha 跳过未变）。

        启动保护：超大仓库（上万文件）的 build 可能要几十秒到几分钟，而 MCP
        客户端在 initialize 阶段通常只给 30~60 秒，超时就判定 server 起不来。
        所以 build 丢进 daemon 线程，主线程最多等 build_timeout 秒：
          - 按时完成 → 照常记录，一切不变；
          - 超时     → stderr 警告 + 立刻继续启动，线程在后台把索引建完。
        initialize 永远不会因为索引没建完而卡住——客户端要的是一条响应，
        不是一个建好的索引。
        """
        try:
            store = self._connect()
        except Exception as exc:  # store 打不开是另一回事，不致命，工具调用时会再报
            self._log("store open failed: %s: %s" % (type(exc).__name__, exc))
            traceback.print_exc(file=sys.stderr)
            return

        started = time.monotonic()

        if self.build_timeout > 0:
            # 把 build 丢给子进程，而不是线程。理由：
            #  (1) sqlite3 连接绑定线程，子进程彻底绕开这条限制，主线程的 Store
            #      始终是自己线程的干净连接；
            #  (2) 超时之后主线程继续服务，子进程把索引建完再退出，增量结果落盘，
            #      后续工具调用直接读到已建好的部分；
            #  (3) 子进程崩了也带不倒 server。
            ok, detail = self._build_in_subprocess(self.build_timeout)
            if not ok:
                self._build_deadline_exceeded = True
                self._log(
                    "WARN: index build exceeded %.0fs (%s), starting anyway — build "
                    "continues in a background process and tools will see a partial "
                    "index until it finishes. Use --build-timeout 0 to wait forever, "
                    "or --no-build to skip." % (self.build_timeout, detail)
                )
                return
            # 子进程建完了：主线程这边重新打开 Store，读到的就是最新索引
            self._store = None
            try:
                self._connect()
            except Exception as exc:  # noqa: BLE001
                self._log("store reopen failed: %s: %s" % (type(exc).__name__, exc))
                return
            elapsed_ms = (time.monotonic() - started) * 1000.0
            info = self._last_build_info or {}
            self._log(
                "index ready (subprocess, {wall}ms): {indexed} indexed / {skipped} skipped / "
                "{files} files / {symbols} symbols / db {db_bytes}B -> {db}".format(
                    wall=round(elapsed_ms, 1),
                    indexed=info.get("indexed", "?"),
                    skipped=info.get("skipped", "?"),
                    files=info.get("files", "?"),
                    symbols=info.get("symbols", "?"),
                    db_bytes=info.get("db_bytes", "?"),
                    db=self.db,
                )
            )
            return

        # 不限时（--build-timeout 0）：本来就想等到底，直接同步建
        result: dict = {}

        def _worker() -> None:
            try:
                result["info"] = store.build()
            except Exception as exc:  # noqa: BLE001
                result["error"] = "%s: %s" % (type(exc).__name__, exc)
                result["tb"] = traceback.format_exc()

        _worker()

        elapsed_ms = (time.monotonic() - started) * 1000.0

        if "error" in result:
            self._log("index build failed: %s" % result["error"])
            if result.get("tb"):
                sys.stderr.write(result["tb"])
            return

        info = result.get("info") or {}
        self._log(
            "index ready: {indexed} indexed / {skipped} skipped / {files} files / "
            "{symbols} symbols / {elapsed_ms}ms / db {db_bytes}B -> {db}".format(
                indexed=info.get("indexed", 0),
                skipped=info.get("skipped", 0),
                files=info.get("files", 0),
                symbols=info.get("symbols", 0),
                elapsed_ms=info.get("elapsed_ms") or round(elapsed_ms, 1),
                db_bytes=info.get("db_bytes", 0),
                db=self.db,
            )
        )

    # -- 方法处理 ---------------------------------------------------------

    def _build_in_subprocess(self, timeout: float) -> tuple[bool, str]:
        """在子进程里建索引，最多等 timeout 秒。

        返回 (是否按时建完, 补充说明)。超时的话子进程留着继续跑（detached），
        主进程照常启动、照常服务。
        """
        python = sys.executable or "python"
        env = dict(os.environ)
        env["PYTHONPATH"] = os.pathsep.join(
            [str(Path(__file__).resolve().parent.parent)] + [env.get("PYTHONPATH", "")]
        )
        env["PYTHONIOENCODING"] = "utf-8"
        cmdline = [
            python, "-m", "repo_cartographer.mcp_server",
            "--root", str(self.root),
            "--db", str(self.db),
            "--build-timeout", "0",   # 子进程自己不许再分叉
            "--_build-only",
            "--_stats-out", str(self.db.with_suffix(".build.json")),
        ]
        try:
            proc = subprocess.Popen(
                cmdline,
                env=env,
                **_detach_kwargs(),
            )
        except OSError as exc:
            # 起不来子进程（权限/无解释器）→ 退回同步建，至少别丢索引
            self._log("subprocess build unavailable (%s), building inline" % exc)
            return self._build_inline(store=None)

        # 关键：不能用 PIPE。
        # 超时后父进程要继续 serve，而子进程还攥着管道的写端；如果这里用了
        # PIPE，父进程退出时等待管道关闭会卡住（实测把 0.1s 的退出拖成 13s）。
        # 子进程的 stdout 走继承句柄（--_build-only 只打一行统计），写入磁盘就行；
        # stderr 直接继承父进程的 stderr，建索引的异常照常可见。
        stdout_pipe = None
        stats_path = self.db.with_suffix(".build.json")
        try:
            stats_path.unlink()
        except OSError:
            pass

        try:
            returncode = proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            # 超时：别杀它，让它在后台把索引建完；主进程立刻启动
            self._log("index build pid=%s still running, detaching" % proc.pid)
            return False, "pid=%s" % proc.pid

        # 统计结果走侧信道文件，不走管道（见上）
        if stats_path.exists():
            try:
                self._last_build_info = json.loads(
                    stats_path.read_text(encoding="utf-8")
                )
            except (OSError, json.JSONDecodeError):
                self._last_build_info = {}
            try:
                stats_path.unlink()
            except OSError:
                pass
        if returncode != 0:
            self._log("subprocess build failed rc=%s (see stderr above)" % returncode)
            return False, "rc=%s" % returncode
        return True, "ok"

    def _build_inline(self, store=None) -> tuple[bool, str]:
        """同步建（兜底路径）。"""
        try:
            store = store or self._connect()
            self._last_build_info = store.build()
            return True, "inline"
        except Exception as exc:  # noqa: BLE001
            self._log("inline build failed: %s: %s" % (type(exc).__name__, exc))
            return False, "inline-failed"

    def _on_initialize(self, params: dict) -> dict:
        client = params.get("clientInfo") or {}
        if client:
            self._log(
                "client: %s %s" % (client.get("name", "?"), client.get("version", "?"))
            )
        return {
            "protocolVersion": PROTOCOL_VERSION,
            "capabilities": {"tools": {}},
            "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION},
        }

    def _on_ping(self, params: dict) -> dict:
        return {}

    def _on_tools_list(self, params: dict) -> dict:
        return {"tools": TOOLS}

    def _on_tools_call(self, params: dict) -> dict:
        name = params.get("name")
        args = params.get("arguments") or {}
        if not isinstance(args, dict):
            raise _RpcError(INVALID_PARAMS, "arguments 必须是对象")

        handler = {
            "cartographer_map": self._tool_map,
            "cartographer_symbols": self._tool_symbols,
            "cartographer_read": self._tool_read,
            "cartographer_search": self._tool_search,
            "cartographer_deps": self._tool_deps,
        }.get(name)
        if handler is None:
            raise _RpcError(METHOD_NOT_FOUND, "未知工具: %r" % (name,))

        try:
            payload = handler(args)
        except _RpcError:
            raise
        except Exception as exc:
            # 工具执行失败按 MCP 约定回 isError 文本，而不是把整个调用打成协议错误
            return _text_result(
                {
                    "status": "error",
                    "error": "%s: %s" % (type(exc).__name__, exc),
                    "tool": name,
                },
                is_error=True,
            )

        return payload

    # -- 五个工具（薄封装，逻辑在 cmd 里） --------------------------------

    def _budget(self, args: dict) -> str:
        budget = args.get("budget") or _BUDGET_DEFAULT
        if budget not in _BUDGET_ENUM:
            raise _RpcError(
                INVALID_PARAMS,
                "budget 必须是 %s 之一，收到 %r" % ("/".join(_BUDGET_ENUM), budget),
            )
        return budget

    def _tool_map(self, args: dict) -> dict:
        store = self._connect()
        budget = self._budget(args)
        top = _as_int(args.get("top", 10), "top", 1, 100)
        return _wrap(self._cmd.cmd_map(store, budget, top))

    def _tool_symbols(self, args: dict) -> dict:
        store = self._connect()
        budget = self._budget(args)
        path_glob = args.get("path_glob") or None
        return _wrap(self._cmd.cmd_symbols(store, path_glob, budget))

    def _tool_read(self, args: dict) -> dict:
        store = self._connect()
        budget = self._budget(args)
        path = args.get("path")
        if not isinstance(path, str) or not path.strip():
            raise _RpcError(INVALID_PARAMS, "path 必填，且必须是非空字符串")
        anchor = args.get("anchor")
        if anchor in ("", None):
            anchor = None
        elif isinstance(anchor, bool):
            raise _RpcError(INVALID_PARAMS, "anchor 必须是字符串或整数")
        elif isinstance(anchor, (int, float)):
            anchor = int(anchor)
        elif isinstance(anchor, str):
            # 纯数字字符串当行号处理，否则当符号名
            anchor = int(anchor) if anchor.strip().isdigit() else anchor
        else:
            raise _RpcError(INVALID_PARAMS, "anchor 必须是字符串或整数")
        around = _as_int(args.get("around", 40), "around", 1, 500)
        return _wrap(self._cmd.cmd_read(store, path, anchor, around, budget))

    def _tool_search(self, args: dict) -> dict:
        store = self._connect()
        budget = self._budget(args)
        query = args.get("query")
        if not isinstance(query, str) or not query.strip():
            raise _RpcError(INVALID_PARAMS, "query 必填，且必须是非空字符串")
        # include_impl 只做布尔透传，不在这里判条件——条件全在 cmd_search 里，
        # 免得同一套规则在两层各写一遍。
        include_impl = args.get("include_impl")
        if include_impl is None:
            include_impl = False
        elif not isinstance(include_impl, bool):
            raise _RpcError(INVALID_PARAMS, "include_impl 必须是布尔值")
        return _wrap(self._cmd.cmd_search(store, query, budget, include_impl))

    def _tool_deps(self, args: dict) -> dict:
        store = self._connect()
        budget = self._budget(args)
        path = args.get("path")
        if not isinstance(path, str) or not path.strip():
            raise _RpcError(INVALID_PARAMS, "path 必填，且必须是非空字符串")
        # cmd_deps 由 graph.py 侧实现（并行开发中）。缺失时显式报错，不猜、不编。
        fn = getattr(self._cmd, "cmd_deps", None)
        if not callable(fn):
            return _text_result(
                {
                    "status": "unavailable",
                    "tool": "cartographer_deps",
                    "detail": "cmd.cmd_deps 尚未由核心模块提供（graph.py 实现中）",
                },
                is_error=True,
            )
        # reverse / depth 只在显式传了才带，保证旧调用行为不变
        kwargs = {}
        if "reverse" in args:
            kwargs["reverse"] = bool(args.get("reverse"))
        if "depth" in args:
            try:
                kwargs["depth"] = int(args.get("depth"))
            except (TypeError, ValueError):
                raise _RpcError(INVALID_PARAMS, "depth 必须是整数")
        return _wrap(fn(store, path, budget, **kwargs))

    # -- 分发 -------------------------------------------------------------

    def handle_message(self, msg: Any) -> dict | None:
        """处理一条已解析的 JSON-RPC 消息；通知类返回 None（不写 stdout）。"""
        if not isinstance(msg, dict):
            return _error_response(None, INVALID_REQUEST, "请求必须是 JSON 对象")

        method = msg.get("method")
        msg_id = msg.get("id", None)
        has_id = "id" in msg and msg_id is not None

        if not isinstance(method, str) or not method:
            return _error_response(msg_id, INVALID_REQUEST, "缺少 method 字段")

        # 通知：没有 id，按规范不返回任何响应
        if not has_id:
            if method == "notifications/initialized":
                self._log("initialized")
            elif method == "notifications/cancelled":
                self._log("cancelled")
            else:
                self._log("ignoring notification: %s" % method)
            return None

        handler = self._handlers.get(method)
        if handler is None:
            return _error_response(msg_id, METHOD_NOT_FOUND, "未知方法: %s" % method)

        params = msg.get("params") or {}
        if not isinstance(params, dict):
            return _error_response(msg_id, INVALID_PARAMS, "params 必须是对象")

        try:
            result = handler(params)
        except _RpcError as exc:
            return _error_response(msg_id, exc.code, exc.message)
        except Exception as exc:
            self._log("internal error on %s: %s" % (method, exc))
            traceback.print_exc(file=sys.stderr)
            return _error_response(
                msg_id, INTERNAL_ERROR, "%s: %s" % (type(exc).__name__, exc)
            )

        return {"jsonrpc": "2.0", "id": msg_id, "result": result}

    def serve(self, stdin=None, stdout=None) -> int:
        """逐行读 newline-delimited JSON，逐行回写；EOF 干净退出。"""
        stdin = stdin if stdin is not None else sys.stdin
        stdout = stdout if stdout is not None else sys.stdout
        # 用一把能容纳孤立代理项的编码器：即使 payload 里混进坏字符，
        # 也绝不能因为一次 dumps/encode 失败就掐断整条 stdio 会话。
        encoder = json.JSONEncoder(ensure_ascii=False)

        for raw in stdin:
            line = raw.strip()
            if not line:
                continue
            try:
                msg = json.loads(line)
            except json.JSONDecodeError as exc:
                resp: dict | None = _error_response(
                    None, PARSE_ERROR, "JSON 解析失败: %s" % exc
                )
            else:
                resp = self.handle_message(msg)

            if resp is None:
                continue
            line_out = encoder.encode(resp)
            try:
                line_out.encode("utf-8")
            except UnicodeEncodeError:
                # 极端情况兜底：退回纯 ASCII 转义（仍是合法 JSON，只是人读着难受）
                line_out = json.dumps(resp, ensure_ascii=True)
            stdout.write(line_out)
            stdout.write("\n")
            stdout.flush()
        return 0

    def shutdown(self) -> None:
        store = self._store
        self._store = None
        closer = getattr(store, "close", None)
        if callable(closer):
            try:
                closer()
            except Exception:
                pass


# --------------------------------------------------------------------------
# 辅助
# --------------------------------------------------------------------------


class _RpcError(Exception):
    def __init__(self, code: int, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


def _error_response(msg_id: Any, code: int, message: str) -> dict:
    return {
        "jsonrpc": "2.0",
        "id": msg_id,
        "error": {"code": code, "message": message},
    }


def _text_result(payload: Any, is_error: bool = False) -> dict:
    """把任意结果包成 MCP 的 content 结构；正文是 JSON 字符串。"""
    try:
        text = json.dumps(payload, ensure_ascii=False, default=_json_default)
    except (TypeError, ValueError) as exc:
        # 核心模块返回了不可序列化的对象：降级成一个可读的错误，而不是 500
        text = json.dumps(
            {
                "status": "error",
                "error": "结果无法 JSON 序列化: %s" % exc,
                "repr": repr(payload)[:500],
            },
            ensure_ascii=False,
        )
        is_error = True
    result = {"content": [{"type": "text", "text": text}]}
    if is_error:
        result["isError"] = True
    return result


def _wrap(payload: Any) -> dict:
    """工具结果统一出口：透传 cost 字段（放在 payload 内，天然可见）。"""
    return _text_result(payload)


def _json_default(obj: Any):
    if isinstance(obj, Path):
        return str(obj).replace(os.sep, "/")
    if isinstance(obj, (set, frozenset)):
        return sorted(obj, key=str)
    if isinstance(obj, bytes):
        return obj.decode("utf-8", "replace")
    return str(obj)


def _detach_kwargs() -> dict:
    """让超时后残留的建索引子进程脱离父进程，父进程退出后它继续跑。"""
    if os.name == "nt":
        flags = getattr(subprocess, "DETACHED_PROCESS", 0) | getattr(
            subprocess, "CREATE_NEW_PROCESS_GROUP", 0
        )
        return {"creationflags": flags} if flags else {}
    return {"start_new_session": True}


def _as_int(value: Any, name: str, lo: int, hi: int) -> int:
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        raise _RpcError(INVALID_PARAMS, "%s 必须是整数" % name)
    try:
        num = int(value)
    except (TypeError, ValueError):
        raise _RpcError(INVALID_PARAMS, "%s 必须是整数，收到 %r" % (name, value))
    if num < lo or num > hi:
        raise _RpcError(INVALID_PARAMS, "%s 需在 %d..%d 之间，收到 %d" % (name, lo, hi, num))
    return num


# --------------------------------------------------------------------------
# selftest：自己喂 JSON-RPC 请求，验证 initialize / tools/list / tools/call
# --------------------------------------------------------------------------

_SELFTEST_LINES = [
    '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2024-11-05","capabilities":{},"clientInfo":{"name":"selftest","version":"0.0.1"}}}',
    '{"jsonrpc":"2.0","method":"notifications/initialized","params":{}}',
    '{"jsonrpc":"2.0","id":2,"method":"tools/list","params":{}}',
    '{"jsonrpc":"2.0","id":3,"method":"tools/call","params":{"name":"cartographer_map","arguments":{"budget":"tiny","top":5}}}',
    '{"jsonrpc":"2.0","id":4,"method":"tools/call","params":{"name":"cartographer_symbols","arguments":{"path_glob":"repo_cartographer/*.py","budget":"tiny"}}}',
    '{"jsonrpc":"2.0","id":5,"method":"tools/call","params":{"name":"cartographer_read","arguments":{"path":"CONTRACT.md","budget":"tiny","around":10}}}',
    '{"jsonrpc":"2.0","id":6,"method":"tools/call","params":{"name":"cartographer_search","arguments":{"query":"BUDGETS","budget":"tiny"}}}',
    '{"jsonrpc":"2.0","id":7,"method":"tools/call","params":{"name":"cartographer_deps","arguments":{"path":"repo_cartographer/mcp_server.py","budget":"tiny"}}}',
    '{"jsonrpc":"2.0","id":8,"method":"tools/call","params":{"name":"cartographer_nope","arguments":{}}}',
    '{"jsonrpc":"2.0","id":9,"method":"bogus/method","params":{}}',
    'not json at all',
]


def selftest(root: Path, db: Path | None = None,
             build_timeout: float = DEFAULT_BUILD_TIMEOUT) -> int:
    """跑一遍 selftest，结果写到 stderr（和普通输出都可能），返回 0/1。"""
    out = io.StringIO()
    server = Server(root, db=db, autobuild=True, build_timeout=build_timeout)
    try:
        code = server.serve(stdin=io.StringIO("\n".join(_SELFTEST_LINES) + "\n"), stdout=out)
    finally:
        server.shutdown()
    raw = [ln for ln in out.getvalue().splitlines() if ln.strip()]

    failures: list[str] = []
    parsed: list[dict | None] = []
    for ln in raw:
        try:
            parsed.append(json.loads(ln))
        except json.JSONDecodeError as exc:
            failures.append("stdout 出现了非 JSON 行: %s (%s)" % (ln[:80], exc))
            parsed.append(None)

    def pick(msg_id: int) -> dict | None:
        for item in parsed:
            if item and item.get("id") == msg_id:
                return item
        return None

    # 1) 报文条数：11 条输入里有 1 条通知 + 1 条坏 JSON ... 坏 JSON 也要回 -32700
    #    => 响应数 = 输入数 - 通知数 = 11 - 1 = 10
    if len(parsed) != 10:
        failures.append("响应条数应为 10，实际 %d" % len(parsed))

    # 2) initialize
    init = pick(1) or {}
    res = init.get("result") or {}
    if res.get("protocolVersion") != PROTOCOL_VERSION:
        failures.append("initialize.protocolVersion 不对: %r" % (res.get("protocolVersion"),))
    if (res.get("serverInfo") or {}).get("name") != SERVER_NAME:
        failures.append("initialize.serverInfo.name 不对")
    if "tools" not in (res.get("capabilities") or {}):
        failures.append("initialize.capabilities.tools 缺失")

    # 3) tools/list
    listing = (pick(2) or {}).get("result") or {}
    tools = listing.get("tools") or []
    names = [t.get("name") for t in tools]
    expected = [
        "cartographer_map",
        "cartographer_symbols",
        "cartographer_read",
        "cartographer_search",
        "cartographer_deps",
    ]
    if names != expected:
        failures.append("tools/list 工具名不符: %r" % (names,))
    for tool in tools:
        schema = tool.get("inputSchema") or {}
        if schema.get("type") != "object":
            failures.append("%s 的 inputSchema.type 必须是 object" % tool.get("name"))
        if not isinstance(schema.get("properties"), dict):
            failures.append("%s 的 inputSchema.properties 缺失" % tool.get("name"))
        if "required" not in schema:
            failures.append("%s 的 inputSchema.required 缺失" % tool.get("name"))
        for pname, pnode in (schema.get("properties") or {}).items():
            if not isinstance(pnode, dict):
                failures.append("%s.%s 属性不是对象" % (tool.get("name"), pname))
                continue
            if "type" not in pnode and "anyOf" not in pnode:
                failures.append("%s.%s 缺少 type" % (tool.get("name"), pname))
            if not pnode.get("description"):
                failures.append("%s.%s 缺少 description" % (tool.get("name"), pname))

    # 4) 五个 tools/call
    call_ids = {"3": "map", "4": "symbols", "5": "read", "6": "search", "7": "deps"}
    for raw_id, label in call_ids.items():
        env = pick(int(raw_id))
        if not env:
            failures.append("%s: 没有收到响应" % label)
            continue
        if "error" in env:
            failures.append("%s: 返回 error %r" % (label, env["error"]))
            continue
        content = (env.get("result") or {}).get("content") or []
        if not content or content[0].get("type") != "text":
            failures.append("%s: content 结构不对" % label)
            continue
        try:
            payload = json.loads(content[0]["text"])
        except json.JSONDecodeError as exc:
            failures.append("%s: content.text 不是合法 JSON (%s)" % (label, exc))
            continue
        if not isinstance(payload, dict):
            failures.append("%s: payload 不是对象" % label)
            continue
        cost = payload.get("cost")
        if not isinstance(cost, dict):
            failures.append("%s: 缺少 cost 字段 (keys=%r)" % (label, sorted(payload)[:8]))
        else:
            for key in ("bytes_raw", "tokens_this_reply", "saving_pct"):
                if key not in cost:
                    failures.append("%s: cost 缺少 %s" % (label, key))

    # 5) 未知工具 / 未知方法 / 坏 JSON
    if ((pick(8) or {}).get("error") or {}).get("code") != METHOD_NOT_FOUND:
        failures.append("未知工具应回 -32601")
    if ((pick(9) or {}).get("error") or {}).get("code") != METHOD_NOT_FOUND:
        failures.append("未知方法应回 -32601")
    if not any((item or {}).get("error", {}).get("code") == PARSE_ERROR for item in parsed):
        failures.append("坏 JSON 应回 -32700")

    # 6) 通知不得有响应
    #    注意：JSON-RPC 解析失败（-32700）按规范回 id=null，那是合法响应，
    #    不能算作「通知产生了响应」。
    for item in parsed:
        if item is None:
            continue
        if item.get("id") is None and "error" in item:
            if item["error"].get("code") != PARSE_ERROR:
                failures.append("id=null 的响应只允许是 -32700，实际 %r" % (item["error"],))
        elif item.get("id") is None:
            failures.append("通知不应产生响应")

    report_path = server.db.with_suffix(".selftest.json")
    report = {
        "ok": not failures,
        "responses": len(parsed),
        "failures": failures,
        "sample": parsed[:2],
    }
    try:
        report_path.write_text(
            json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8"
        )
    except OSError:
        report_path = None

    if failures:
        sys.stderr.write("\nSELFTEST FAILED (%d):\n" % len(failures))
        for item in failures:
            sys.stderr.write("  - %s\n" % item)
        return 1

    sys.stderr.write("\nSELFTEST OK: %d responses, 5 tools, all schemas valid\n" % len(parsed))
    if report_path:
        sys.stderr.write("report: %s\n" % report_path)
    return 0 if code == 0 else code


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------


def _force_utf8() -> None:
    """Windows 控制台默认 GBK，中文/emoji 会炸；stdout/stderr 一律强制 UTF-8。"""
    for stream in (sys.stdout, sys.stderr, sys.stdin):
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            try:
                reconfigure(encoding="utf-8", errors="replace", newline="\n")
            except (ValueError, OSError):
                pass


def main(argv: list[str] | None = None) -> int:
    _force_utf8()
    parser = argparse.ArgumentParser(
        prog="repo_cartographer.mcp_server",
        description="repo-cartographer 的 stdio MCP server（JSON-RPC 2.0，协议 2024-11-05）",
    )
    parser.add_argument(
        "--root", default=".", help="项目根目录（默认当前目录）"
    )
    parser.add_argument(
        "--db", default=None, help="索引数据库路径（默认 <root>/.repo-cartographer.db）"
    )
    parser.add_argument(
        "--no-build", action="store_true", help="启动时不建索引（工具调用时再懒建）"
    )
    parser.add_argument(
        "--build-timeout",
        type=float,
        default=DEFAULT_BUILD_TIMEOUT,
        help=(
            "启动建索引的最长等待秒数（默认 %.0f）。超时后照常启动，索引在后台继续建。"
            "传 0 表示一直等到建完。" % DEFAULT_BUILD_TIMEOUT
        ),
    )
    parser.add_argument(
        "--selftest", action="store_true", help="内部自喂 JSON-RPC 请求做自测，然后退出"
    )
    # 内部用：作为「建索引子进程」被 Fork 时走这条路径，建完把统计打到 stdout 就退
    parser.add_argument(
        "--_build-only", dest="build_only", action="store_true", help=argparse.SUPPRESS
    )
    parser.add_argument(
        "--_stats-out", dest="stats_out", default=None, help=argparse.SUPPRESS
    )
    args = parser.parse_args(argv)

    root = Path(args.root).expanduser()
    if not root.is_dir():
        sys.stderr.write("--root 不是目录: %s\n" % root)
        return 2
    db = Path(args.db).expanduser() if args.db else None
    build_timeout = 0.0 if args.build_timeout <= 0 else args.build_timeout

    if args.build_only:
        # 只建索引。统计写侧信道文件（父进程用 PIPE 会卡住退出），
        # 失败信息走 stderr。
        try:
            from repo_cartographer.store import Store

            db_path = db or (root / ".repo-cartographer.db")
            db_path.parent.mkdir(parents=True, exist_ok=True)
            info = Store(root=root, db=db_path).build()
            if args.stats_out:
                Path(args.stats_out).write_text(
                    json.dumps(info, ensure_ascii=False, default=_json_default),
                    encoding="utf-8",
                )
            return 0
        except Exception as exc:  # noqa: BLE001
            sys.stderr.write("build-only failed: %s: %s\n" % (type(exc).__name__, exc))
            return 1

    if args.selftest:
        return selftest(root, db, build_timeout=build_timeout)

    server = Server(
        root, db=db, autobuild=not args.no_build, build_timeout=build_timeout
    )
    try:
        return server.serve()
    except KeyboardInterrupt:
        return 0
    finally:
        server.shutdown()


if __name__ == "__main__":
    raise SystemExit(main())
