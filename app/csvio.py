"""CSV 解析与输出：整批标签的读取、校验，以及每百克含量表的生成。"""
from __future__ import annotations

import csv
import io

from .core import (
    LabelRow,
    ParseError,
    consistent_rounding,
    format_decimal,
    parse_decimal,
    per_100g_interval,
    validate_products,
)

REQUIRED_COLUMNS = ("商品", "成分", "标示份重", "每份含量", "每百克含量")
OUTPUT_COLUMNS = ("商品", "成分", "每百克含量")


class CsvError(ValueError):
    """CSV 结构或内容不合法。"""


def parse_label_csv(text):
    """解析整批标签 CSV，返回 LabelRow 列表；不合法时抛 CsvError（带行号）。"""
    reader = csv.reader(io.StringIO(text))
    try:
        header = next(reader)
    except StopIteration:
        raise CsvError("空文件") from None
    header = [h.strip() for h in header]
    missing = [c for c in REQUIRED_COLUMNS if c not in header]
    if missing:
        raise CsvError("缺少必需列: " + "、".join(missing))
    idx = {c: header.index(c) for c in REQUIRED_COLUMNS}

    def cell(rec, name):
        i = idx[name]
        return rec[i].strip() if i < len(rec) else ""

    rows = []
    for line_no, rec in enumerate(reader, start=2):
        if not rec or all(not c.strip() for c in rec):
            continue  # 跳过空行
        product, component = cell(rec, "商品"), cell(rec, "成分")
        if not product or not component:
            raise CsvError(f"第 {line_no} 行：商品或成分为空")
        try:
            w, wd = parse_decimal(cell(rec, "标示份重"))
            a, ad = parse_decimal(cell(rec, "每份含量"))
            h, hd = parse_decimal(cell(rec, "每百克含量"))
        except ParseError as e:
            raise CsvError(f"第 {line_no} 行：{e}") from e
        rows.append(
            LabelRow(
                product=product,
                component=component,
                serving_weight=w,
                serving_weight_dec=wd,
                per_serving=a,
                per_serving_dec=ad,
                per_100g=h,
                per_100g_dec=hd,
                line_no=line_no,
                serving_weight_text=cell(rec, "标示份重"),
                per_serving_text=cell(rec, "每份含量"),
                per_100g_text=cell(rec, "每百克含量"),
            )
        )
    if not rows:
        raise CsvError("没有数据行")
    return rows


def row_from_record(rec):
    """从数据库记录（保留原始文本）重建 LabelRow。"""
    w, wd = parse_decimal(rec["serving_weight"])
    a, ad = parse_decimal(rec["per_serving"])
    h, hd = parse_decimal(rec["per_100g"])
    return LabelRow(
        product=rec["product"],
        component=rec["component"],
        serving_weight=w,
        serving_weight_dec=wd,
        per_serving=a,
        per_serving_dec=ad,
        per_100g=h,
        per_100g_dec=hd,
        serving_weight_text=rec["serving_weight"],
        per_serving_text=rec["per_serving"],
        per_100g_text=rec["per_100g"],
    )


def compute_outputs(label_rows, precision):
    """对一批标签逐行求每百克含量在给定精度下的一致舍入值。

    返回 (intervals, outputs)：outputs 与 label_rows 对齐，
    元素为 Fraction（一致取值）或 None（留空）。
    """
    intervals, _incompatible = validate_products(label_rows)
    outputs = []
    for lr in label_rows:
        iv = intervals.get(lr.product)
        if iv is None:
            outputs.append(None)
            continue
        lo, hi = per_100g_interval(lr, iv)
        outputs.append(consistent_rounding(lo, hi, precision))
    return intervals, outputs


def build_output_csv(label_rows, outputs, precision):
    """生成 商品,成分,每百克含量 CSV 文本；不一致的格子留空。"""
    buf = io.StringIO()
    writer = csv.writer(buf, lineterminator="\r\n")
    writer.writerow(OUTPUT_COLUMNS)
    for lr, out in zip(label_rows, outputs):
        writer.writerow(
            [lr.product, lr.component, "" if out is None else format_decimal(out, precision)]
        )
    return buf.getvalue()
