"""营养限值筛查核心：按"每份钠 / 每百克脂肪"两项上限对商品做三分类。

分类语义（与需求逐条对应）
--------------------------
对每个商品，标签相容求解给出**同一个实际份重区间** ``W=[w_lo,w_hi]``
（沿用 :func:`app.core.validate_products`，由该商品全部成分行的约束求交得到）。
钠限值作用于"每份钠"（每份实际含量 ``a_N``），脂肪限值作用于"每百克脂肪"
（``h_F = 100 a_F / w``）。两项核对必须落在同一个 ``w`` 上，因此是否"能同时
达标"要在联合相容集合上判断，而不能把两项各自最宽松的端点拼在一起。

设事件 E = "存在一组相容取值使两项限值同时满足"，U = "所有相容取值都满足两项"：

- ``U`` 为真 → **达标**（直接入选；等于上限按闭区间处理，算达标）；
- ``E`` 为假 → **不达标**（两项在相容取值内无法同时满足，含某项必超、
  以及两项各自可能达标但所需实际份重区间不相交）；
- 其余（E 真而 U 假，即部分相容取值达标、部分不达标）→ **待复核**（补测）。

另外，钠或脂肪缺报、钠或脂肪重复标示的商品不做数值判定，直接**待复核**并注明原因。

全部计算使用 ``fractions.Fraction`` 精确进行。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from fractions import Fraction

from .core import (
    LabelRow,
    parse_decimal,
    per_100g_interval,
    rounding_interval,
    validate_products,
)

SODIUM_COMPONENT = "钠"
FAT_COMPONENT = "脂肪"

VERDICT_PASS = "pass"
VERDICT_FAIL = "fail"
VERDICT_REVIEW = "review"
VERDICT_LABELS = {
    VERDICT_PASS: "达标",
    VERDICT_FAIL: "不达标",
    VERDICT_REVIEW: "待复核",
}
VERDICT_ORDER = (VERDICT_PASS, VERDICT_FAIL, VERDICT_REVIEW)

SCREEN_PAGE_SIZE = 10


class ScreenInputError(ValueError):
    """筛查上限输入不合法。"""


def parse_limit(raw):
    """解析限值输入：非负十进制数（Fraction，保留精确值）。"""
    text = (raw or "").strip()
    if not text:
        raise ScreenInputError("请填写含量上限。")
    try:
        value, _dec = parse_decimal(text)
    except Exception as e:  # ParseError
        raise ScreenInputError(f"上限不是合法数字：{text!r}") from e
    if value < 0:
        raise ScreenInputError("含量上限不能为负数。")
    return value


def find_component_rows(rows, component):
    """取商品内成分名精确等于 ``component`` 的行（去空白后比较），保持顺序。"""
    return [r for r in rows if r.component.strip() == component]


@dataclass
class CriterionBounds:
    """一条筛查成分行的标示舍入区间（含量下界截 0）。"""

    row: LabelRow
    a_lo: Fraction  # 每份含量实际区间下界
    a_hi: Fraction  # 每份含量实际区间上界
    h_lo: Fraction  # 每百克含量实际区间下界
    h_hi: Fraction  # 每百克含量实际区间上界


def _bounds(row: LabelRow) -> CriterionBounds:
    a_lo, a_hi = rounding_interval(row.per_serving, row.per_serving_dec, clamp_zero=True)
    h_lo, h_hi = rounding_interval(row.per_100g, row.per_100g_dec, clamp_zero=True)
    return CriterionBounds(row, a_lo, a_hi, h_lo, h_hi)


def sodium_pass_w_interval(b: CriterionBounds, limit: Fraction):
    """钠（每份上限 ``L``）在给定份重 w 下存在相容 a_N≤L 的 w 子区间。

    固定 w 时，钠每份实际含量的可行区间是
    ``A_N ∩ [w·h_lo/100, w·h_hi/100]``，其下界为
    ``max(a_lo, w·h_lo/100)``；存在 ≤L 的取值当且仅当该下界 ≤L，即
    ``a_lo ≤ L`` 且 ``w·h_lo/100 ≤ L``。

    返回 ``(w_lo, w_hi)``（``w_hi=None`` 表示无上界，下界以 0 表示物理 w>0）；
    若任何 w 下都不可能满足（``a_lo > L``）返回 None。
    """
    if b.a_lo > limit:
        return None
    w_lo = Fraction(0)
    w_hi = Fraction(100) * limit / b.h_lo if b.h_lo > 0 else None
    return w_lo, w_hi


def fat_pass_w_interval(b: CriterionBounds, limit: Fraction):
    """脂肪（每百克上限 ``L``）存在相容 h_F≤L 的 w 子区间。

    固定 w 时脂肪每百克可行含量下界为 ``max(h_lo, 100·a_lo/w)``；
    存在 ≤L 的取值当且仅当 ``h_lo ≤ L`` 且 ``100·a_lo/w ≤ L``，
    即 ``w ≥ 100·a_lo/L``（L=0 时还要求 a_lo=0）。
    """
    if b.h_lo > limit:
        return None
    if b.a_lo > 0:
        if limit == 0:
            return None
        w_lo = Fraction(100) * b.a_lo / limit
    else:
        w_lo = Fraction(0)
    return w_lo, None


def intersect_w_intervals(*intervals):
    """求若干 w 区间的交；区间为 ``(lo, hi)``，hi=None 表示 +∞。

    物理份重严格为正，下界统一与 0 取 max；返回的交可能含端点 0，
    调用方按 ``hi>0 且 lo<=hi`` 判断是否存在正的实际份重。
    """
    lo = Fraction(0)
    hi = None
    for iv in intervals:
        if iv is None:
            return None
        l, h = iv
        if l > lo:
            lo = l
        if h is not None:
            hi = h if hi is None else min(hi, h)
    return lo, hi


def sodium_worst_per_serving(b: CriterionBounds, w_hi: Fraction) -> Fraction:
    """所有相容 (w, a_N) 取值中每份钠的最大可能实际值。

    a_N ≤ a_hi（标示每份值舍入区间）且 a_N ≤ w·h_hi/100 ≤ w_hi·h_hi/100，
    上界在 w=w_hi 处可达（W 保证该行在 w_hi 相容）。
    """
    return min(b.a_hi, w_hi * b.h_hi / 100)


def _fmt_fraction(x, digits=6):
    """把 Fraction 四舍五入到 digits 位小数并去掉多余的 0，供页面展示。"""
    from .core import format_decimal, round_half_up

    if x is None:
        return None
    if digits < 0:
        digits = 0
    rounded = round_half_up(x, digits)
    text = format_decimal(rounded, digits)
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text or "0"


@dataclass
class ScreenResult:
    """单个商品的筛查结论（内含精确 Fraction 依据，视图层再格式化）。"""

    product: str
    verdict: str
    reasons: list[str] = field(default_factory=list)
    w_interval: tuple[Fraction, Fraction] | None = None
    sodium: dict | None = None
    fat: dict | None = None
    joint_w: tuple[Fraction, Fraction] | None = None

    def view(self, na_limit: Fraction, fat_limit: Fraction) -> dict:
        """生成模板可直接渲染的字典（数值已格式化为字符串）。"""
        out = {
            "product": self.product,
            "verdict": self.verdict,
            "verdict_label": VERDICT_LABELS[self.verdict],
            "reasons": list(self.reasons),
            "w_range": None,
            "sodium": None,
            "fat": None,
            "joint_w": None,
        }
        if self.w_interval is not None:
            wl, wh = self.w_interval
            out["w_range"] = f"[{_fmt_fraction(wl)}, {_fmt_fraction(wh)}] g"
        if self.joint_w is not None:
            jl, jh = self.joint_w
            out["joint_w"] = (
                f"[{_fmt_fraction(jl)}, {_fmt_fraction(jh) if jh is not None else '∞'}] g"
            )
        if self.sodium is not None:
            s = self.sodium
            out["sodium"] = {
                "label_text": s["label_text"],
                "limit_text": _fmt_fraction(na_limit),
                "worst_text": _fmt_fraction(s["worst"]),
                "range_text": (
                    f"[{_fmt_fraction(s['a_lo'])}, {_fmt_fraction(s['a_hi'])}]"
                ),
                "state": s["state"],  # all_pass / cross / impossible
                "all_pass": s["all_pass"],
            }
        if self.fat is not None:
            f = self.fat
            lo, hi = f["h_interval"]
            out["fat"] = {
                "label_text": f["label_text"],
                "limit_text": _fmt_fraction(fat_limit),
                "range_text": (
                    f"[{_fmt_fraction(lo)}, "
                    f"{_fmt_fraction(hi) if hi is not None else '∞'}]"
                ),
                "state": f["state"],  # all_pass / cross / impossible
                "all_pass": f["all_pass"],
            }
        return out


def screen_product(product, prows, intervals, na_limit, fat_limit):
    """对单个商品做筛查，返回 :class:`ScreenResult`。"""
    na_rows = find_component_rows(prows, SODIUM_COMPONENT)
    fat_rows = find_component_rows(prows, FAT_COMPONENT)

    # —— 行政性待复核：缺报 / 重复标示，直接定待复核并注明原因 ——
    admin_reasons = []
    if not na_rows:
        admin_reasons.append("钠缺报：标签中没有“钠”成分行")
    elif len(na_rows) > 1:
        admin_reasons.append(f"钠重复标示：同一商品有 {len(na_rows)} 行“钠”标示")
    if not fat_rows:
        admin_reasons.append("脂肪缺报：标签中没有“脂肪”成分行")
    elif len(fat_rows) > 1:
        admin_reasons.append(f"脂肪重复标示：同一商品有 {len(fat_rows)} 行“脂肪”标示")
    if admin_reasons:
        return ScreenResult(product=product, verdict=VERDICT_REVIEW, reasons=admin_reasons)

    w_interval = intervals.get(product)
    if w_interval is None:
        # 正常流程下生效批次均已通过整批相容校验；走到这里说明标签本身不相容。
        return ScreenResult(
            product=product,
            verdict=VERDICT_REVIEW,
            reasons=["标签各成分找不到相容的实际份重，无法按相容规则核对，需补测/复核"],
        )

    na_b = _bounds(na_rows[0])
    fat_b = _bounds(fat_rows[0])
    w_lo, w_hi = w_interval

    # —— 全称条件：所有相容取值都满足两项 ——
    na_worst = sodium_worst_per_serving(na_b, w_hi)
    na_all_pass = na_worst <= na_limit
    fat_h_interval = per_100g_interval(fat_rows[0], w_interval)
    fat_lo, fat_hi = fat_h_interval
    fat_all_pass = fat_hi is not None and fat_hi <= fat_limit

    # 单项状态（供页面展示与原因说明）
    if na_all_pass:
        na_state = "all_pass"
    elif na_b.a_lo > na_limit:
        na_state = "impossible"
    else:
        na_state = "cross"
    if fat_all_pass:
        fat_state = "all_pass"
    elif fat_lo > fat_limit:
        fat_state = "impossible"
    else:
        fat_state = "cross"

    sodium_info = {
        "label_text": na_rows[0].per_serving_text,
        "a_lo": na_b.a_lo,
        "a_hi": na_b.a_hi,
        "worst": na_worst,
        "all_pass": na_all_pass,
        "state": na_state,
    }
    fat_info = {
        "label_text": fat_rows[0].per_100g_text,
        "h_interval": fat_h_interval,
        "all_pass": fat_all_pass,
        "state": fat_state,
    }

    # —— 存在条件：两项能否在同一个实际份重下同时满足 ——
    w_base = (w_lo, w_hi)
    na_w = sodium_pass_w_interval(na_b, na_limit)
    fat_w = fat_pass_w_interval(fat_b, fat_limit)
    joint_w = intersect_w_intervals(w_base, na_w, fat_w)
    joint_possible = (
        joint_w is not None
        and joint_w[1] is not None
        and joint_w[1] > 0
        and joint_w[0] <= joint_w[1]
    )

    if na_all_pass and fat_all_pass:
        verdict = VERDICT_PASS
        reasons = ["所有相容取值均满足两项上限（等于上限亦算达标），可直接入选"]
    elif not joint_possible:
        verdict = VERDICT_FAIL
        reasons = _fail_reasons(
            na_state, fat_state, na_w, fat_w, w_interval, joint_w, na_limit, fat_limit
        )
    else:
        verdict = VERDICT_REVIEW
        bits = []
        if na_state == "cross":
            bits.append("每份钠的相容取值跨上限（部分 ≤ 上限、部分 > 上限）")
        if fat_state == "cross":
            bits.append("每百克脂肪的相容取值跨上限（部分 ≤ 上限、部分 > 上限）")
        if not bits:
            bits.append("两项限值在相容取值中部分可同时满足、部分不可")
        bits.append("需补测确认实际值后再定入选")
        reasons = bits

    return ScreenResult(
        product=product,
        verdict=verdict,
        reasons=reasons,
        w_interval=w_interval,
        sodium=sodium_info,
        fat=fat_info,
        joint_w=joint_w if joint_possible else None,
    )


def _fail_reasons(na_state, fat_state, na_w, fat_w, w_interval, joint_w, na_limit, fat_limit):
    """生成不达标原因（含"同一实际份重"不重叠的精确说明）。"""
    reasons = []
    if na_state == "impossible" or na_w is None:
        reasons.append(
            f"每份钠在所有相容取值下都高于上限 {_fmt_fraction(na_limit)}（含舍入区间下界）"
        )
    if fat_state == "impossible" or fat_w is None:
        reasons.append(
            f"每百克脂肪在所有相容取值下都高于上限 {_fmt_fraction(fat_limit)}（含舍入区间下界）"
        )
    if na_w is not None and fat_w is not None:
        wl, wh = w_interval
        # 两项各自存在达标取值，但所需 w 区间与共同相容 W 交不出非空交集
        if joint_w is None or not (
            joint_w[1] is not None and joint_w[1] > 0 and joint_w[0] <= joint_w[1]
        ):
            na_hi = na_w[1]
            fat_lo = fat_w[0]
            detail = (
                "两项无法用同一个实际份重同时满足："
                f"钠达标要求实际份重 w ≤ {_fmt_fraction(na_hi) if na_hi is not None else '∞'} g，"
                f"脂肪达标要求 w ≥ {_fmt_fraction(fat_lo)} g；"
                f"该商品标签的相容份重区间仅为 [{_fmt_fraction(wl)}, {_fmt_fraction(wh)}] g"
            )
            reasons.append(detail)
    if not reasons:
        reasons.append("两项限值在标签相容取值内无法同时满足，列为不达标")
    return reasons


def screen_products(label_rows, na_limit, fat_limit):
    """对一整批行做筛查。

    返回 ``(results, counts)``：results 按商品在 CSV 中首次出现的顺序排列，
    counts 为 ``{verdict: n}``（三类齐全）。
    """
    intervals, _incompatible = validate_products(label_rows)
    order = []
    by_product = {}
    for r in label_rows:
        if r.product not in by_product:
            by_product[r.product] = []
            order.append(r.product)
        by_product[r.product].append(r)

    results = [
        screen_product(p, by_product[p], intervals, na_limit, fat_limit) for p in order
    ]
    counts = {v: 0 for v in VERDICT_ORDER}
    for r in results:
        counts[r.verdict] += 1
    return results, counts


def paginate(items, page, page_size=SCREEN_PAGE_SIZE):
    """稳定分页：返回 (当前页 items, 归一化页码, 总页数, 总条数)。"""
    total = len(items)
    total_pages = max(1, (total + page_size - 1) // page_size)
    try:
        page = int(page)
    except (TypeError, ValueError):
        page = 1
    page = min(max(1, page), total_pages)
    start = (page - 1) * page_size
    return items[start : start + page_size], page, total_pages, total


def parse_page(raw):
    """解析页码；非法或小于 1 归一为 1。"""
    try:
        p = int(raw)
    except (TypeError, ValueError):
        return 1
    return p if p >= 1 else 1
