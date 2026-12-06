"""营养标签换算核心：区间约束求解与一致性舍入。

模型
----
标示值由实际值按末位四舍五入得到。某数值写作 d 位小数的 x，则实际值落在
闭区间 [x - u/2, x + u/2]，其中 u = 10^-d。边界点（恰好一半）的归属不影响
工程结论，统一按闭区间（相容）处理。

同一商品的全部成分必须能用同一个实际份重 w 换算。对每行需存在实际每份含量
a ∈ [a_lo, a_hi]，使 100a/w 落在每百克标示区间 [h_lo, h_hi] 内，即：

    100*a_lo/w <= h_hi   且   100*a_hi/w >= h_lo

这给出 w 的逐行约束，与标示份重区间一起求交；交集为空则该商品不相容。

所有计算用 fractions.Fraction 精确进行，不作浮点近似。
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from fractions import Fraction

_NUMBER_RE = re.compile(r"^[+-]?(\d+(\.\d+)?|\.\d+)$")


class ParseError(ValueError):
    """标示数值无法解析。"""


def parse_decimal(text):
    """把十进制字符串解析为 (Fraction 值, 小数位数)，保留原始小数位信息。"""
    s = (text or "").strip()
    if not _NUMBER_RE.match(s):
        raise ParseError(f"无法解析的数字: {text!r}")
    body = s[1:] if s[:1] in "+-" else s
    decimals = len(body.partition(".")[2])
    return Fraction(s), decimals


def rounding_interval(value, decimals, clamp_zero=False):
    """标示值对应的实际值区间 [value-u/2, value+u/2]，u=10^-decimals。

    clamp_zero=True 时把下界截到 0（含量、份重等物理量不为负）。
    """
    half = Fraction(1, 2 * 10**decimals)
    lo = value - half
    hi = value + half
    if clamp_zero and lo < 0:
        lo = Fraction(0)
    return lo, hi


@dataclass
class LabelRow:
    """一行标签：商品、成分、标示份重、每份含量、每百克含量（均带原始小数位）。"""

    product: str
    component: str
    serving_weight: Fraction
    serving_weight_dec: int
    per_serving: Fraction
    per_serving_dec: int
    per_100g: Fraction
    per_100g_dec: int
    line_no: int = 0
    serving_weight_text: str = ""
    per_serving_text: str = ""
    per_100g_text: str = ""


def compatible_serving_interval(rows):
    """同一商品全部成分相容的实际份重区间 (w_lo, w_hi)；不相容返回 None。

    对每行：存在 a∈[a_lo,a_hi] 使 h_lo <= 100a/w <= h_hi
      <=> w >= 100*a_lo/h_hi （h_hi>0 时；h_hi==0 则要求 a_lo==0）
      且  w <= 100*a_hi/h_lo （h_lo>0 时；h_lo==0 不产生上界）
    """
    w_lo = w_hi = None
    for r in rows:
        lo, hi = rounding_interval(r.serving_weight, r.serving_weight_dec)
        w_lo = lo if w_lo is None else max(w_lo, lo)
        w_hi = hi if w_hi is None else min(w_hi, hi)
    for r in rows:
        a_lo, a_hi = rounding_interval(r.per_serving, r.per_serving_dec, clamp_zero=True)
        h_lo, h_hi = rounding_interval(r.per_100g, r.per_100g_dec, clamp_zero=True)
        if h_hi > 0:
            w_lo = max(w_lo, 100 * a_lo / h_hi)
        elif a_lo > 0:
            return None  # 每百克必须为 0，但每份含量不可能为 0
        if h_lo > 0:
            w_hi = min(w_hi, 100 * a_hi / h_lo)
        if w_lo > w_hi:
            return None
    if w_hi is None or w_hi <= 0:
        return None  # 份重必须为正数
    return w_lo, w_hi


def per_100g_interval(row, w_interval):
    """该成分相容的每百克实际含量区间 (lo, hi)；hi 为 None 表示无上界。"""
    w_lo, w_hi = w_interval
    a_lo, a_hi = rounding_interval(row.per_serving, row.per_serving_dec, clamp_zero=True)
    h_lo, h_hi = rounding_interval(row.per_100g, row.per_100g_dec, clamp_zero=True)
    lo = max(h_lo, 100 * a_lo / w_hi)  # w_hi > 0 由相容性保证
    if w_lo > 0:
        hi = min(h_hi, 100 * a_hi / w_lo)
    elif a_hi == 0:
        hi = Fraction(0)
    else:
        hi = None  # 份重可任意接近 0，每百克含量无上界
    return lo, hi


def round_half_up(x, precision):
    """四舍五入到 precision 位小数（Fraction 精确计算，半数进位）。"""
    scale = 10**precision
    y = x * scale + Fraction(1, 2)
    return Fraction(y.numerator // y.denominator, scale)


def consistent_rounding(lo, hi, precision):
    """区间内所有相容取值按 precision 位四舍五入结果一致时返回该值，否则 None。"""
    if hi is None:
        return None
    r_lo = round_half_up(lo, precision)
    r_hi = round_half_up(hi, precision)
    return r_lo if r_lo == r_hi else None


def format_decimal(x, precision):
    """把 10^-precision 的倍数格式化为定长小数字符串。"""
    scale = 10**precision
    n = x * scale
    if n.denominator != 1:
        raise ValueError("值不是目标精度的整数倍")
    k = n.numerator
    if precision == 0:
        return str(k)
    q, r = divmod(abs(k), scale)
    body = f"{q}.{r:0{precision}d}"
    return f"-{body}" if k < 0 else body


def validate_products(rows):
    """按商品分组求相容份重区间。

    返回 (intervals, incompatible)：intervals 为 {商品: (w_lo, w_hi)}，
    incompatible 为找不到相容取值的商品列表（保持出现顺序）。
    """
    by_product = {}
    for r in rows:
        by_product.setdefault(r.product, []).append(r)
    intervals, incompatible = {}, []
    for product, prows in by_product.items():
        iv = compatible_serving_interval(prows)
        if iv is None:
            incompatible.append(product)
        else:
            intervals[product] = iv
    return intervals, incompatible
