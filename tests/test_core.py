"""核心换算逻辑单元测试。"""
import sys
from fractions import Fraction
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.core import (
    LabelRow,
    ParseError,
    compatible_serving_interval,
    consistent_rounding,
    format_decimal,
    parse_decimal,
    per_100g_interval,
    round_half_up,
    rounding_interval,
    validate_products,
)


def mk(product, component, w, a, h):
    W, wd = parse_decimal(w)
    A, ad = parse_decimal(a)
    H, hd = parse_decimal(h)
    return LabelRow(product, component, W, wd, A, ad, H, hd)


class TestParseDecimal:
    def test_decimals_preserved(self):
        assert parse_decimal("12.50") == (Fraction(25, 2), 2)
        assert parse_decimal("30") == (Fraction(30), 0)
        assert parse_decimal("0.500") == (Fraction(1, 2), 3)
        assert parse_decimal(" 8.00 ") == (Fraction(8), 2)

    def test_reject_bad_numbers(self):
        for bad in ["", "abc", "1e3", "1,5", "1.2.3", "--1"]:
            with pytest.raises(ParseError):
                parse_decimal(bad)


class TestRoundingInterval:
    def test_basic(self):
        lo, hi = rounding_interval(Fraction(25, 2), 2)  # 12.50
        assert lo == Fraction(12495, 1000) and hi == Fraction(12505, 1000)

    def test_clamp_zero(self):
        lo, hi = rounding_interval(Fraction(0), 1, clamp_zero=True)  # 0.0
        assert lo == 0 and hi == Fraction(5, 100)


class TestRoundHalfUp:
    def test_half_rounds_up(self):
        assert round_half_up(Fraction(5, 2), 0) == 3  # 2.5 -> 3
        assert round_half_up(Fraction(7995, 1000), 2) == 8  # 7.995 -> 8.00
        assert round_half_up(Fraction(8005, 1000), 2) == Fraction(801, 100)  # 8.005 -> 8.01

    def test_exact_fraction_arithmetic(self):
        # 浮点会误判的边界：0.125 的精确值
        assert round_half_up(Fraction(125, 1000), 2) == Fraction(13, 100)


class TestFormatDecimal:
    def test_fixed_width(self):
        assert format_decimal(Fraction(801, 100), 2) == "8.01"
        assert format_decimal(Fraction(8), 0) == "8"
        assert format_decimal(Fraction(80), 3) == "80.000"
        assert format_decimal(Fraction(4), 2) == "4.00"


class TestCompatibleServingInterval:
    def test_consistent_product(self):
        rows = [
            mk("P", "蛋白质", "30.0", "2.40", "8.00"),
            mk("P", "脂肪", "30.0", "1.20", "4.00"),
        ]
        iv = compatible_serving_interval(rows)
        # 两行约束都松于标示份重区间 [29.95, 30.05]
        assert iv == (Fraction(599, 20), Fraction(601, 20))

    def test_inconsistent_product(self):
        # 第一行要求份重约 50g，第二行要求约 10g，交集为空
        rows = [
            mk("X", "蛋白质", "50", "10.0", "20.0"),
            mk("X", "脂肪", "50", "1.0", "10.0"),
        ]
        assert compatible_serving_interval(rows) is None

    def test_tightens_interval(self):
        # 碳水化合物行把份重区间收紧到约 [29.9907, 30.0093]
        rows = [
            mk("P", "蛋白质", "30.0", "2.40", "8.00"),
            mk("P", "脂肪", "30.0", "1.20", "4.00"),
            mk("P", "碳水化合物", "30.0", "21.00", "70.00"),
        ]
        w_lo, w_hi = compatible_serving_interval(rows)
        assert Fraction("29.99") < w_lo < Fraction("30.0")
        assert Fraction("30.0") < w_hi < Fraction("30.01")

    def test_zero_amount_compatible(self):
        rows = [mk("Z", "膳食纤维", "30.0", "0.0", "0.0")]
        assert compatible_serving_interval(rows) is not None

    def test_zero_per100_with_nonzero_serving_incompatible(self):
        # 每百克标示 0.0（实际须≈0），但每份含量明显非零 → 不相容
        rows = [mk("Q", "蛋白质", "30.0", "2.0", "0.0")]
        assert compatible_serving_interval(rows) is None


class TestPer100gInterval:
    def test_interval_intersection(self):
        rows = [mk("P", "蛋白质", "30.0", "2.40", "8.00")]
        iv = compatible_serving_interval(rows)
        lo, hi = per_100g_interval(rows[0], iv)
        # [7.995, 8.005] 与 [235/30.05, 245/29.95] 的交
        assert lo == Fraction(7995, 1000)
        assert hi == Fraction(8005, 1000)

    def test_unbounded_when_serving_weight_can_be_zero(self):
        # 标示份重 0.0：实际份重可任意接近 0，每百克含量无上界
        rows = [mk("Q", "蛋白质", "0.0", "0.0", "2")]
        iv = compatible_serving_interval(rows)
        assert iv is not None
        lo, hi = per_100g_interval(rows[0], iv)
        assert hi is None
        assert consistent_rounding(lo, hi, 1) is None

    def test_zero_amount_output(self):
        rows = [mk("Z", "膳食纤维", "30.0", "0.0", "0.0")]
        iv = compatible_serving_interval(rows)
        lo, hi = per_100g_interval(rows[0], iv)
        assert consistent_rounding(lo, hi, 0) == 0  # 0 位小数一致为 0
        assert consistent_rounding(lo, hi, 2) is None  # 2 位小数在 0.00/0.05 间摇摆 → 留空


class TestConsistentRounding:
    def test_consistent(self):
        assert consistent_rounding(Fraction("7.996"), Fraction("8.004"), 1) == Fraction(8)
        assert consistent_rounding(Fraction("7.996"), Fraction("8.004"), 2) == Fraction(8)
        assert consistent_rounding(Fraction("7.996"), Fraction("8.006"), 2) is None

    def test_boundary_cells(self):
        # 区间端点恰好在进位边界上：按闭区间处理，两端舍入不同 → 留空
        assert consistent_rounding(Fraction("7.995"), Fraction("8.005"), 2) is None
        assert consistent_rounding(Fraction("7.995"), Fraction("8.005"), 1) == Fraction(8)


class TestValidateProducts:
    def test_groups_and_reports_incompatible(self):
        rows = [
            mk("好商品", "蛋白质", "50", "10.0", "20.0"),
            mk("坏商品", "蛋白质", "50", "10.0", "20.0"),
            mk("坏商品", "脂肪", "50", "1.0", "10.0"),
        ]
        intervals, incompatible = validate_products(rows)
        assert incompatible == ["坏商品"]
        assert "好商品" in intervals and "坏商品" not in intervals


class TestSampleExpectations:
    """用随附样例做端到端换算核对（期望值手工推算）。"""

    @pytest.fixture()
    def outputs(self):
        from app.csvio import compute_outputs, parse_label_csv

        text = (Path(__file__).resolve().parent.parent
                / "app" / "samples" / "sample_valid.csv").read_text(encoding="utf-8")
        rows = parse_label_csv(text)
        intervals, incompatible = validate_products(rows)
        assert incompatible == []
        return {
            p: [None if o is None else format_decimal(o, p)
                for o in compute_outputs(rows, p)[1]]
            for p in range(4)
        }

    def test_precision_0(self, outputs):
        assert outputs[0] == ["8", "4", "70", None, "5", "75", "80", "4"]

    def test_precision_1(self, outputs):
        assert outputs[1] == ["8.0", "4.0", "70.0", "12.5", "5.0", "75.0", "80.0", "4.0"]

    def test_precision_2(self, outputs):
        assert outputs[2] == [None, None, None, "12.50", "5.00", None, "80.00", "4.00"]

    def test_precision_3(self, outputs):
        assert outputs[3] == [None, None, None, None, None, None, "80.000", "4.000"]
