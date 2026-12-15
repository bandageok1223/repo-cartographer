"""token 估算与字节级硬裁剪。

契约（CONTRACT.md）：~4 字节/token（latin），~1.05 token/字（CJK）。

本模块只做两件事：估算 token、按 UTF-8 字节硬裁。
裁剪必须在字节层面精确 —— 铁律 2 说的是"字节"，不是字符，所以中文
一个字 3 字节，绝不能按 len(str) 算。

关于估算精度：`len(s)/4` 对自然语言够用，对代码可能偏低（BPE 会切分
snake_case、短标点各自成 token）。但没有真实 tokenizer 就无法校准，
所以这里**保持简单公式**，改为在对外声明 saving_pct 时注明估算口径，
不假装它是精确值。见 README「基准」一节的口径说明。
"""

from __future__ import annotations

import re

__all__ = ["est_tokens", "head_bytes", "utf8_len"]

# CJK 及全角标点区段：这些字符按 ~1.05 token/字计，其余按 4 字节/token 计
_CJK_RE = re.compile(
    "["
    "\u1100-\u11ff"  # 谚文字母
    "\u2e80-\u2eff"  # CJK 部首补充
    "\u3000-\u303f"  # CJK 标点
    "\u3040-\u30ff"  # 平假名 / 片假名
    "\u3400-\u4dbf"  # CJK 扩展 A
    "\u4e00-\u9fff"  # CJK 基本区
    "\uac00-\ud7af"  # 谚文音节
    "\uf900-\ufaff"  # CJK 兼容表意
    "\ufe30-\ufe4f"  # CJK 兼容标点
    "\uff00-\uffef"  # 全角 ASCII / 半角 CJK 标点
    "\U00020000-\U0002fa1f"  # CJK 扩展 B~F
    "]"
)


def utf8_len(s: str) -> int:
    """返回 s 按 UTF-8 编码后的字节数（不做编解码往返，走快路径）。"""
    try:
        return len(s.encode("utf-8"))
    except UnicodeEncodeError:  # 孤立代理项等异常输入，用 replace 兜底
        return len(s.encode("utf-8", "replace"))


def est_tokens(s: str) -> int:
    """粗略估算 token 数。

    规则：CJK 字符每个约 1.05 token，其余字符约 4 字节/token。
    两者相加后向上取整，至少为 1（非空串），空串为 0。

    这是估算，不是真实 tokenizer。对代码可能偏差 ±10%，
    所以对外报 saving_pct 时应说明这是估算值。
    """
    if not s:
        return 0
    cjk = len(_CJK_RE.findall(s))
    if cjk:
        rest = len(s) - cjk
        # 非 CJK 部分按 4 字符/token 估（latin 文本的常见比例）
        return max(1, int(cjk * 1.05 + rest / 4.0 + 0.9999))
    return max(1, int(len(s) / 4.0 + 0.9999))


def head_bytes(s: str, limit: int) -> tuple[str, bool]:
    """按 UTF-8 字节数硬裁 s，返回 (裁剪后文本, 是否截断)。

    - 绝不超发：结果编码后的字节数严格 <= limit（limit 为负时按 0 处理）。
    - 不产生半个字符：在字符边界上切，不会切坏多字节序列。
    - 已整体放得下时原样返回，truncated=False。
    """
    if s is None:
        return "", False
    if limit <= 0:
        return "", bool(s)
    raw = s.encode("utf-8", "surrogatepass")
    if len(raw) <= limit:
        return s, False
    # errors="ignore" 会丢掉被切断的尾字符，保证结果合法 UTF-8 且不超字节数
    cut = raw[:limit].decode("utf-8", "ignore")
    return cut, True
