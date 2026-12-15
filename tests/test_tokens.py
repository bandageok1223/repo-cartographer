"""tokens.py 单元测试。

契约（CONTRACT.md）：
    def est_tokens(s: str) -> int            # ~4B/token latin, ~1.05 tok/CJK char
    def head_bytes(s: str, limit: int) -> tuple[str, bool]   # (裁剪后文本, 是否截断)

这里只按契约写断言，不假设实现里的正则或估算常数。
"""

from __future__ import annotations

import unittest

from repo_cartographer import tokens as tokens_mod


def utf8_len(s: str) -> int:
    return len(s.encode("utf-8"))


class TestEstTokens(unittest.TestCase):
    def test_empty_string_is_zero(self):
        self.assertEqual(tokens_mod.est_tokens(""), 0)

    def test_returns_int(self):
        self.assertIsInstance(tokens_mod.est_tokens("hello"), int)

    def test_latin_about_four_bytes_per_token(self):
        """英文约 4 字节 / token：100 字符以 25 token 为中心，允许 1.6x/0.6x 松紧。"""
        text = "a" * 400
        n = tokens_mod.est_tokens(text)
        self.assertGreater(n, 0)
        self.assertGreaterEqual(n, int(len(text) / 4 * 0.6))
        self.assertLessEqual(n, int(len(text) / 4 * 1.6))

    def test_latin_scales_with_length(self):
        short = tokens_mod.est_tokens("x" * 100)
        long = tokens_mod.est_tokens("x" * 400)
        self.assertLess(short, long)

    def test_cjk_about_one_token_per_char(self):
        """中文约 1 token/字：100 个汉字应落在 70~160 之间。"""
        text = "中" * 100
        n = tokens_mod.est_tokens(text)
        self.assertGreaterEqual(n, 70)
        self.assertLessEqual(n, 160)

    def test_cjk_higher_than_same_length_latin(self):
        """同长度下中文 token 数必须严格高于英文——这是契约的核心换算。"""
        cjk = "中" * 100
        latin = "a" * 100
        self.assertGreater(tokens_mod.est_tokens(cjk), tokens_mod.est_tokens(latin))

    def test_mixed_text_between_pure_latin_and_pure_cjk(self):
        mixed = "a" * 50 + "中" * 50
        self.assertGreaterEqual(tokens_mod.est_tokens(mixed), tokens_mod.est_tokens("a" * 50))
        self.assertLessEqual(tokens_mod.est_tokens(mixed), tokens_mod.est_tokens("中" * 100))

    def test_whitespace_only(self):
        n = tokens_mod.est_tokens("     ")
        self.assertGreaterEqual(n, 0)


class TestHeadBytes(unittest.TestCase):
    def test_returns_tuple_text_bool(self):
        out = tokens_mod.head_bytes("hello world", 100)
        self.assertIsInstance(out, tuple)
        self.assertEqual(len(out), 2)
        text, truncated = out
        self.assertIsInstance(text, str)
        self.assertIsInstance(truncated, bool)

    def test_no_truncation_when_under_limit(self):
        text, truncated = tokens_mod.head_bytes("hello", 100)
        self.assertEqual(text, "hello")
        self.assertFalse(truncated)

    def test_truncates_when_over_limit(self):
        text, truncated = tokens_mod.head_bytes("a" * 500, 50)
        self.assertTrue(truncated)
        self.assertLessEqual(utf8_len(text), 50)

    def test_never_exceeds_byte_limit_latin(self):
        """用 UTF-8 字节数判断，不是字符数。"""
        for limit in (0, 1, 7, 32, 100, 1000):
            text, _ = tokens_mod.head_bytes("abcdefghij" * 200, limit)
            self.assertLessEqual(utf8_len(text), limit, f"limit={limit}")

    def test_never_exceeds_byte_limit_cjk(self):
        """中文 3 字节/字，绝不能按字符数裁——那会超发 3 倍。"""
        for limit in (1, 2, 3, 4, 10, 100):
            text, _ = tokens_mod.head_bytes("中文字符测试" * 100, limit)
            self.assertLessEqual(utf8_len(text), limit, f"limit={limit}")

    def test_cjk_truncation_no_broken_utf8(self):
        """多字节字符被边界切开时不能产生乱码，也不能抛异常。"""
        src = "中文测试" * 50
        for limit in range(1, 40):
            text, _ = tokens_mod.head_bytes(src, limit)
            self.assertLessEqual(utf8_len(text), limit)
            # 能原样编码回去 = 没有孤立代理对/半个码位
            text.encode("utf-8")
            # 也不能把不完整的字符给出去
            self.assertIn(text, src, f"limit={limit} 切出了非前缀内容")

    def test_emoji_truncation_safe(self):
        """emoji 是 4 字节（含代理对），截断同样要安全。"""
        src = "🚀🔥🎉" * 20
        for limit in range(1, 30):
            text, _ = tokens_mod.head_bytes(src, limit)
            self.assertLessEqual(utf8_len(text), limit, f"limit={limit}")
            text.encode("utf-8")

    def test_limit_exactly_equals_length(self):
        """边界：limit 刚好等于内容字节数——不算截断、内容完整。"""
        src = "abcdef"
        self.assertEqual(utf8_len(src), 6)
        text, truncated = tokens_mod.head_bytes(src, 6)
        self.assertEqual(text, src)
        self.assertFalse(truncated, "刚好等于时不该标记为截断")

    def test_limit_one_byte_less_triggers_truncation(self):
        src = "abcdef"
        text, truncated = tokens_mod.head_bytes(src, 5)
        self.assertTrue(truncated)
        self.assertLessEqual(utf8_len(text), 5)
        self.assertTrue(src.startswith(text))

    def test_cjk_limit_equals_length(self):
        src = "中文测试"  # 12 字节
        text, truncated = tokens_mod.head_bytes(src, 12)
        self.assertEqual(text, src)
        self.assertFalse(truncated)

    def test_cjk_limit_one_byte_short(self):
        src = "中文测试"  # 12 字节
        text, truncated = tokens_mod.head_bytes(src, 11)
        self.assertTrue(truncated)
        self.assertLessEqual(utf8_len(text), 11)
        self.assertEqual(text, "中文测")  # 9 字节，第 4 个字放不下

    def test_zero_limit(self):
        """limit=0 且有内容：结果必须为空，且标记截断（不许超发）。"""
        text, truncated = tokens_mod.head_bytes("abc", 0)
        self.assertEqual(text, "")
        self.assertLessEqual(utf8_len(text), 0)
        self.assertTrue(truncated)

    def test_empty_string_any_limit(self):
        for limit in (0, 1, 100):
            text, truncated = tokens_mod.head_bytes("", limit)
            self.assertEqual(text, "")
            self.assertFalse(truncated, f"limit={limit} 空串不该标记截断")

    def test_result_is_prefix(self):
        """裁剪结果必须是原文前缀，否则等于篡改内容。"""
        src = "hello 中文 world 🚀 end" * 10
        for limit in range(0, 60):
            text, _ = tokens_mod.head_bytes(src, limit)
            self.assertTrue(src.startswith(text), f"limit={limit} 结果不是前缀")


if __name__ == "__main__":
    unittest.main()
