# -*- coding: utf-8 -*-
"""chapterlog.js 洗牌参数解析器（移植自 Montaro2017/bili_novel_packer 的 Dart 实现）。

哔哩轻小说用 ``chapterlog.js`` 把正文段落打乱并插入诱饵段落。本模块负责从
脚本源码里解析出 LCG（线性同余）参数，供 restore.py 还原段落顺序。

支持两种脚本形态：
1. 明文：seed 表达式 + ``(x * a + c) % mod`` 形式的 LCG；
2. 混淆：变量经过多层函数调用包裹，fixedLength 等藏在逗号表达式里。

同时实现了一个安全的整数表达式求值器（支持 + - * / % << >> ^ ~ 与 0x 十六进制），
不使用 ``eval``，避免执行书源脚本里的任意代码。
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Dict, Optional, Tuple

# 明文脚本：if (xxx > ...) 形式的 fixedLength 起点
_FIXED_LENGTH_START = re.compile(r"if\s*\(\s*[_$a-zA-Z0-9]+\s*>(?!=)\s*")
# seed 表达式（中缀形式：= (Number(chapterId)*k + off, ...)）
_INFIX_SEED = re.compile(r"=\s*(Number\s*\(\s*([_$a-zA-Z][_$a-zA-Z0-9]*)\s*\)[^,;]+)\s*[,;]")
_SEED_EXPR = re.compile(r"=\s*(.+?Number\s*\(\s*chapterId\s*\).+?)\s*;")
_LCG_EXPR = re.compile(r"=\s*(\(\s*[_$a-zA-Z0-9]+\s*\*.+?\)\s*%\s*.+?)\s*;")
# 混淆脚本
_OBF_SEED = re.compile(
    r"var\s+[_$a-zA-Z0-9]+\s*=\s*[^;]*?Number\s*\(\s*[_$a-zA-Z0-9]+\s*\)\s*,\s*([^,)]+?)\s*\)\s*,\s*([^,)]+?)\s*\)\s*,"
)
_OBF_LCG = re.compile(
    r"([_$a-zA-Z0-9]+)\s*=\s*[^;]*?\(\s*\1\s*,\s*([^,)]+?)\s*\)\s*,\s*([^,)]+?)\s*\)\s*,\s*([^;)]+?)\s*\)\s*;"
)
_CHAPTER_ID = re.compile(r'["\']?chapterid["\']?\s*:\s*["\'](\d+)["\']', re.I)
_IDENT = re.compile(r"^[_$a-zA-Z][_$a-zA-Z0-9]*$")
_FIRST_IDENT = re.compile(r"[_$a-zA-Z][_$a-zA-Z0-9]*")

DEFAULT_FIXED_LENGTH = 20


class ChapterLogError(Exception):
    """chapterlog.js 解析失败。"""


@dataclass(frozen=True)
class ShuffleParams:
    """一次章节正文还原所需的全部 LCG 参数。"""

    fixedLength: int
    seed: int
    a: int
    c: int
    mod: int

    def as_dict(self) -> Dict[str, int]:
        return {
            "fixedLength": self.fixedLength,
            "seed": self.seed,
            "a": self.a,
            "c": self.c,
            "mod": self.mod,
        }


@dataclass(frozen=True)
class ChapterLogTemplate:
    """从 chapterlog.js 提取的模板参数（与具体章节 ID 无关）。"""

    fixedLength: int
    seedMultiplier: int
    seedOffset: int
    a: int
    c: int
    mod: int

    def to_shuffle_params(self, chapter_id: int) -> ShuffleParams:
        return ShuffleParams(
            fixedLength=self.fixedLength,
            seed=chapter_id * self.seedMultiplier + self.seedOffset,
            a=self.a,
            c=self.c,
            mod=self.mod,
        )


# ---------------------------------------------------------------- 表达式求值

class _IntExprParser:
    """递归下降的整数表达式求值器（Dart _ChapterLogExpressionParser 的移植）。"""

    def __init__(self, source: str) -> None:
        self.source = source
        self.index = 0

    def parse(self) -> int:
        value = self._bitwise_xor()
        self._skip_ws()
        if self.index != len(self.source):
            raise ChapterLogError(f"表达式尾部有多余内容: {self.source[self.index:]!r}")
        return value

    def _bitwise_xor(self) -> int:
        value = self._shift()
        while True:
            self._skip_ws()
            if not self._match("^"):
                return value
            value ^= self._shift()

    def _shift(self) -> int:
        value = self._add_sub()
        while True:
            self._skip_ws()
            if self._match("<<"):
                value <<= self._add_sub()
                continue
            if self._match(">>>") or self._match(">>"):
                value >>= self._add_sub()
                continue
            return value

    def _add_sub(self) -> int:
        value = self._mul_div_mod()
        while True:
            self._skip_ws()
            if self._match("+"):
                value += self._mul_div_mod()
                continue
            if self._match("-"):
                value -= self._mul_div_mod()
                continue
            return value

    def _mul_div_mod(self) -> int:
        value = self._unary()
        while True:
            self._skip_ws()
            if self._match("*"):
                value *= self._unary()
                continue
            if self._match("/"):
                divisor = self._unary()
                if divisor == 0:
                    raise ChapterLogError("除零")
                value = int(value / divisor)  # 向零取整，等价 Dart 的 ~/
                continue
            if self._match("%"):
                divisor = self._unary()
                if divisor == 0:
                    raise ChapterLogError("取模除零")
                value %= divisor
                continue
            return value

    def _unary(self) -> int:
        self._skip_ws()
        if self._match("+"):
            return self._unary()
        if self._match("-"):
            return -self._unary()
        if self._match("~"):
            return ~self._unary()
        return self._primary()

    def _primary(self) -> int:
        self._skip_ws()
        if self._match("("):
            value = self._bitwise_xor()
            self._skip_ws()
            if not self._match(")"):
                raise ChapterLogError("缺少右括号")
            return value
        start = self.index
        while self.index < len(self.source) and self.source[self.index] in "0123456789abcdefABCDEFxX":
            self.index += 1
        if start == self.index:
            raise ChapterLogError(f"期望数字，实际 {self.source[self.index:self.index + 10]!r}")
        token = self.source[start:self.index]
        try:
            if token[:2].lower() == "0x":
                return int(token[2:], 16)
            return int(token, 10)
        except ValueError as exc:
            raise ChapterLogError(f"非法数字 {token!r}") from exc

    def _match(self, value: str) -> bool:
        if self.source.startswith(value, self.index):
            self.index += len(value)
            return True
        return False

    def _skip_ws(self) -> None:
        while self.index < len(self.source) and self.source[self.index] in " \t\n\r":
            self.index += 1


def _eval_int(expression: Optional[str]) -> Optional[int]:
    if not expression:
        return None
    try:
        return _IntExprParser(expression).parse()
    except ChapterLogError:
        return None


# ---------------------------------------------------------------- 辅助函数

def _split_top_level(expression: str, operator: str) -> list:
    parts, start, depth = [], 0, 0
    i = 0
    while i < len(expression):
        ch = expression[i]
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
        elif depth == 0 and expression.startswith(operator, i):
            parts.append(expression[start:i].strip())
            start = i + len(operator)
            i += len(operator) - 1
        i += 1
    parts.append(expression[start:].strip())
    return parts


def _strip_outer_parens(expression: str) -> str:
    value = expression.strip()
    while value.startswith("(") and value.endswith(")"):
        depth = 0
        wraps = True
        for i, ch in enumerate(value):
            if ch == "(":
                depth += 1
            elif ch == ")":
                depth -= 1
                if depth == 0 and i != len(value) - 1:
                    wraps = False
                    break
        if not wraps:
            return value
        value = value[1:-1].strip()
    return value


def _extract_trailing_expression(source: str, pattern: re.Pattern,
                                 terminator: str) -> Optional[str]:
    match = pattern.search(source)
    if match is None:
        return None
    depth = 0
    for i in range(match.end(), len(source)):
        ch = source[i]
        if ch == "(":
            depth += 1
            continue
        if ch == ")":
            if depth == 0 and terminator == ")":
                return source[match.end():i].strip()
            depth -= 1
            continue
        if depth == 0 and ch in terminator:
            return source[match.end():i].strip()
    return None


def _eval_with_var(expression: str, var_name: str, value: int) -> Optional[int]:
    """把变量（含 Number(var) 形式）替换为定值后求值。"""
    normalized = re.sub(
        r"Number\s*\(\s*" + re.escape(var_name) + r"\s*\)", str(value), expression)
    normalized = re.sub(
        r"(?<![_$a-zA-Z0-9])" + re.escape(var_name) + r"(?![_$a-zA-Z0-9])",
        str(value), normalized)
    return _eval_int(normalized)


def _parse_seed_expression(expr: Optional[str],
                           var_name: str = "chapterId") -> Optional[Tuple[int, int]]:
    """返回 (multiplier, offset)：seed = chapterId * multiplier + offset。"""
    if not expr:
        return None
    offset = _eval_with_var(expr, var_name, 0)
    one = _eval_with_var(expr, var_name, 1)
    if offset is None or one is None:
        return None
    return one - offset, offset


def _parse_lcg_expression(expr: Optional[str]) -> Optional[Tuple[int, int, int]]:
    """返回 (a, c, mod)：x = (x * a + c) % mod。"""
    if not expr:
        return None
    parts = _split_top_level(expr, "%")
    if len(parts) != 2:
        return None
    mod = _eval_int(parts[1])
    if mod is None or mod == 0:
        return None
    left = _strip_outer_parens(parts[0])
    ident_match = _FIRST_IDENT.search(left)
    if not ident_match:
        return None
    var = ident_match.group(0)
    c = _eval_with_var(left, var, 0)
    one = _eval_with_var(left, var, 1)
    if c is None or one is None:
        return None
    return one - c, c, mod


# ---------------------------------------------------------------- 模板解析

def _try_parse_plain(js: str) -> Optional[ChapterLogTemplate]:
    fixed_expr = _extract_trailing_expression(js, _FIXED_LENGTH_START, ")")
    seed_match = _INFIX_SEED.search(js)
    seed_var = seed_match.group(2) if seed_match else "chapterId"
    if seed_match is None:
        seed_match = _SEED_EXPR.search(js)
    lcg_match = _LCG_EXPR.search(js)
    if fixed_expr is None or seed_match is None or lcg_match is None:
        return None

    fixed = _eval_int(_strip_outer_parens(fixed_expr))
    if fixed is None:
        var = _strip_outer_parens(fixed_expr)
        if _IDENT.match(var):
            pattern = re.compile(r"(?:\bvar\s+|[,;]\s*)" + re.escape(var) + r"\s*=\s*")
            fixed = _eval_int(_extract_trailing_expression(js, pattern, ",;"))
    seed_params = _parse_seed_expression(seed_match.group(1), seed_var)
    lcg_params = _parse_lcg_expression(lcg_match.group(1))
    if fixed is None or seed_params is None or lcg_params is None:
        return None
    return ChapterLogTemplate(
        fixedLength=fixed,
        seedMultiplier=seed_params[0], seedOffset=seed_params[1],
        a=lcg_params[0], c=lcg_params[1], mod=lcg_params[2],
    )


def _try_parse_obfuscated(js: str) -> Optional[ChapterLogTemplate]:
    seed_params = None
    for match in _OBF_SEED.finditer(js):
        multiplier = _eval_int(match.group(1))
        offset = _eval_int(match.group(2))
        if multiplier is not None and offset is not None and multiplier > 0 and offset >= 0:
            seed_params = (multiplier, offset)
            break
    lcg_params = None
    for match in _OBF_LCG.finditer(js):
        a = _eval_int(match.group(2))
        c = _eval_int(match.group(3))
        mod = _eval_int(match.group(4))
        if (a is not None and c is not None and mod is not None
                and a > 0 and c >= 0 and mod > a and mod > c):
            lcg_params = (a, c, mod)
            break
    if seed_params is None or lcg_params is None:
        return None
    return ChapterLogTemplate(
        fixedLength=DEFAULT_FIXED_LENGTH,
        seedMultiplier=seed_params[0], seedOffset=seed_params[1],
        a=lcg_params[0], c=lcg_params[1], mod=lcg_params[2],
    )


def parse_template(js: str) -> Optional[ChapterLogTemplate]:
    """解析 chapterlog.js 源码为模板参数。"""
    return _try_parse_plain(js) or _try_parse_obfuscated(js)


def get_shuffle_params(js: str, chapter_id: int) -> ShuffleParams:
    """解析脚本并用章节 ID 生成最终洗牌参数。"""
    template = parse_template(js)
    if template is None:
        raise ChapterLogError("无法解析 chapterlog.js 参数")
    return template.to_shuffle_params(chapter_id)


def extract_chapter_id(page_html: str) -> Optional[int]:
    """从章节页面 HTML 里提取 chapterid。"""
    match = _CHAPTER_ID.search(page_html)
    return int(match.group(1)) if match else None
