"""repo-cartographer — 给 coding agent 用的代码库结构化回读层。

增量索引 + 硬预算切片 + 可自证省了多少 token。
纯标准库，零运行时依赖。
"""

from __future__ import annotations

__version__ = "1.0.0"

__all__ = ["__version__", "Store", "est_tokens", "head_bytes", "BUDGETS"]

# 三档预算（单位：字节），见 CONTRACT.md 铁律 3
BUDGETS = {
    "tiny": 1200,
    "normal": 4000,
    "deep": 12000,
}


def __getattr__(name):  # 惰性导入，避免 import 期拉起 sqlite3
    """按需导出，保持 `from repo_cartographer import Store` 可用。"""
    if name == "Store":
        from .store import Store

        return Store
    if name == "est_tokens":
        from .tokens import est_tokens

        return est_tokens
    if name == "head_bytes":
        from .tokens import head_bytes

        return head_bytes
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
