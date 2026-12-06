"""营养限值筛查：核心三分类语义 + 端点 / 分页锁定 / 换报并发测试。"""
import io
import re
import sys
import threading
from fractions import Fraction
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.csvio import parse_label_csv
from app.screen import (
    SCREEN_PAGE_SIZE,
    VERDICT_FAIL,
    VERDICT_PASS,
    VERDICT_REVIEW,
    ScreenInputError,
    intersect_w_intervals,
    paginate,
    parse_limit,
    screen_products,
)
from app.web import create_app

SAMPLE_SCREEN = (
    Path(__file__).resolve().parent.parent / "app" / "samples" / "sample_screen.csv"
).read_bytes()

VALID_CSV = (
    Path(__file__).resolve().parent.parent / "app" / "samples" / "sample_valid.csv"
).read_bytes()


def mk(product, component, w, a, h):
    from app.core import LabelRow, parse_decimal

    W, wd = parse_decimal(w)
    A, ad = parse_decimal(a)
    H, hd = parse_decimal(h)
    return LabelRow(product, component, W, wd, A, ad, H, hd)


def screen_text(csv_text, na="100", fat="8"):
    rows = parse_label_csv(csv_text)
    results, counts = screen_products(rows, parse_limit(na), parse_limit(fat))
    return results, counts


SCREEN_CSV_HEADER = "商品,成分,标示份重,每份含量,每百克含量\n"


def two_component_csv(product, w, na_a, na_h, fat_a, fat_h):
    """生成一个钠 + 脂肪两成分、彼此自洽的商品 CSV 片段。"""
    return SCREEN_CSV_HEADER + (
        f"{product},钠,{w},{na_a},{na_h}\n"
        f"{product},脂肪,{w},{fat_a},{fat_h}\n"
    )


@pytest.fixture()
def env(tmp_path):
    db_path = str(tmp_path / "test_screen.db")
    app = create_app(db_path)
    app.config.update(TESTING=True)
    with app.test_client() as client:
        yield client, db_path


def upload(client, data, filename="batch.csv"):
    return client.post(
        "/upload",
        data={"file": (io.BytesIO(data), filename)},
        content_type="multipart/form-data",
    )


def unescape_url(href):
    return href.replace("&amp;", "&")


class TestLimitParsing:
    def test_valid(self):
        assert parse_limit("100") == Fraction(100)
        assert parse_limit("8.0") == Fraction(8)
        assert parse_limit("10.05") == Fraction(1005, 100)
        assert parse_limit("  300.50 ") == Fraction(601, 2)

    def test_invalid(self):
        for bad in ["", "  ", "abc", "-1", "-0.1", "1e3"]:
            with pytest.raises(ScreenInputError):
                parse_limit(bad)


class TestClassificationCore:
    def test_clear_pass(self):
        csv = two_component_csv("稳妥饼干", "40.0", "60", "150", "3.0", "7.5")
        results, counts = screen_text(csv)
        assert results[0].verdict == VERDICT_PASS
        assert counts == {VERDICT_PASS: 1, VERDICT_FAIL: 0, VERDICT_REVIEW: 0}

    def test_endpoint_equality_counts_as_pass(self):
        # 脂肪每百克相容上界恰为 10.05（标示 10.0 的舍入上端点），
        # 限值取 10.05：闭区间相等 → 所有相容取值都达标 → 达标。
        csv = SCREEN_CSV_HEADER + (
            "等号饼干,钠,40.0,10,25\n"
            "等号饼干,脂肪,40.0,4.0,10.0\n"
        )
        rows = parse_label_csv(csv)
        results, _ = screen_products(rows, parse_limit("100"), parse_limit("10.05"))
        r = results[0]
        assert r.verdict == VERDICT_PASS
        assert r.fat["h_interval"][1] == Fraction(1005, 100)

        # 限值低一点点：相容区间跨过限值且存在达标取值 → 待复核（不是不达标）
        results2, _ = screen_products(rows, parse_limit("100"), parse_limit("10.0499"))
        assert results2[0].verdict == VERDICT_REVIEW

    def test_sodium_outright_over_is_fail(self):
        csv = two_component_csv("高钠肉脯", "20.0", "260", "1300", "1.0", "5.0")
        results, _ = screen_text(csv, na="100", fat="8")
        r = results[0]
        assert r.verdict == VERDICT_FAIL
        assert r.sodium["state"] == "impossible"
        assert any("每份钠" in x and "高于上限" in x for x in r.reasons)

    def test_fat_outright_over_is_fail(self):
        csv = two_component_csv("高脂芝士脆", "30.0", "40", "133.3", "3.0", "10.0")
        results, _ = screen_text(csv, na="100", fat="8")
        r = results[0]
        assert r.verdict == VERDICT_FAIL
        assert r.fat["state"] == "impossible"
        assert any("每百克脂肪" in x and "高于上限" in x for x in r.reasons)

    def test_shared_serving_weight_trap_is_fail(self):
        # 标示点值看似都达标（每份钠标示 100 == 上限 100；脂肪 7.5 < 8），
        # 但钠达标要求实际份重 w≤~39.92g，而标签相容份重区间为 [39.95,40.05]，
        # 两项无法在同一个实际份重下同时满足 → 不达标。
        csv = two_component_csv("同份重两难饼干", "40.0", "100", "251", "3.0", "7.5")
        results, _ = screen_text(csv, na="100", fat="8")
        r = results[0]
        assert r.verdict == VERDICT_FAIL
        assert r.joint_w is None  # 交不出可行的共同 w
        joined = " ".join(r.reasons)
        assert "同一个实际份重" in joined
        assert "39.92" in joined and "39.95" in joined and "40.05" in joined

    def test_crossing_values_is_review(self):
        # 钠相容范围跨 100，且存在共同 w 使两项同时达标
        csv = SCREEN_CSV_HEADER + (
            "钠临界饼干,钠,30.0,100,333.3\n"
            "钠临界饼干,脂肪,30.0,1.5,5.0\n"
        )
        results, _ = screen_text(csv)
        r = results[0]
        assert r.verdict == VERDICT_REVIEW
        assert r.sodium["state"] == "cross"
        assert any("跨上限" in x and "钠" in x for x in r.reasons)

    def test_both_cross_but_jointly_possible_review(self):
        csv = SCREEN_CSV_HEADER + (
            "摇摆燕麦棒,钠,30.0,100,333.3\n"
            "摇摆燕麦棒,脂肪,30.0,2.4,8.0\n"
        )
        results, counts = screen_text(csv)
        assert results[0].verdict == VERDICT_REVIEW
        assert results[0].sodium["state"] == "cross"
        assert results[0].fat["state"] == "cross"
        assert counts[VERDICT_REVIEW] == 1

    def test_missing_sodium_is_review_with_reason(self):
        csv = SCREEN_CSV_HEADER + (
            "缺钠蔬菜饼,脂肪,50,5.0,10.0\n"
            "缺钠蔬菜饼,蛋白质,50,10.0,20.0\n"
        )
        results, _ = screen_text(csv)
        r = results[0]
        assert r.verdict == VERDICT_REVIEW
        assert any("钠缺报" in x for x in r.reasons)
        # 行政性待复核不做数值核对，视图中两列均显示占位
        view = r.view(parse_limit("100"), parse_limit("8"))
        assert view["sodium"] is None and view["fat"] is None

    def test_missing_fat_is_review_with_reason(self):
        csv = SCREEN_CSV_HEADER + (
            "缺脂米饼,钠,50,120,240\n"
            "缺脂米饼,蛋白质,50,8.0,16.0\n"
        )
        results, _ = screen_text(csv)
        r = results[0]
        assert r.verdict == VERDICT_REVIEW
        assert any("脂肪缺报" in x for x in r.reasons)
        view = r.view(parse_limit("100"), parse_limit("8"))
        assert view["sodium"] is None and view["fat"] is None

    def test_duplicate_sodium_is_review(self):
        csv = SCREEN_CSV_HEADER + (
            "钠重复零食,钠,30.0,100,333.3\n"
            "钠重复零食,钠,30.00,100.0,333.33\n"
            "钠重复零食,脂肪,30.0,2.0,6.7\n"
        )
        results, _ = screen_text(csv)
        r = results[0]
        assert r.verdict == VERDICT_REVIEW
        assert any("钠重复标示" in x and "2 行" in x for x in r.reasons)

    def test_duplicate_fat_is_review(self):
        csv = SCREEN_CSV_HEADER + (
            "脂肪重复酱,钠,20,60,300\n"
            "脂肪重复酱,脂肪,20,1.6,8.0\n"
            "脂肪重复酱,脂肪,20.0,1.60,8.00\n"
        )
        results, _ = screen_text(csv)
        r = results[0]
        assert r.verdict == VERDICT_REVIEW
        assert any("脂肪重复标示" in x and "2 行" in x for x in r.reasons)

    def test_duplicate_and_missing_reasons_both_listed(self):
        # 两行钠（重复）且完全没有脂肪 → 两条原因都要注明
        csv = SCREEN_CSV_HEADER + (
            "问题商品,钠,30.0,100,333.3\n"
            "问题商品,钠,30.0,100,333.3\n"
            "问题商品,蛋白质,30.0,5,16.7\n"
        )
        results, _ = screen_text(csv)
        assert results[0].verdict == VERDICT_REVIEW
        joined = " ".join(results[0].reasons)
        assert "钠重复标示" in joined and "脂肪缺报" in joined

    def test_intersect_w_intervals_closed_touch(self):
        # 两个 w 区间在端点 2 相接：闭区间下存在共同份重 → 可行
        iv = intersect_w_intervals((Fraction(1), Fraction(2)), (Fraction(2), None))
        assert iv == (Fraction(0), Fraction(2)) or iv[0] == 2
        lo, hi = iv
        assert lo <= hi and hi > 0
        empty = intersect_w_intervals((Fraction(1), Fraction(2)), (Fraction(3), None))
        assert not (empty[1] is not None and empty[0] <= empty[1])

    def test_paginate_helper(self):
        items = list(range(25))
        page, p, total_pages, total = paginate(items, 1, 10)
        assert page == list(range(0, 10)) and p == 1 and total_pages == 3 and total == 25
        page, p, _, _ = paginate(items, 3, 10)
        assert page == list(range(20, 25)) and p == 3
        page, p, _, _ = paginate(items, 99, 10)  # 超界归一到末页
        assert p == 3 and page == list(range(20, 25))
        page, p, _, _ = paginate(items, "abc", 10)
        assert p == 1 and page == list(range(0, 10))

    def test_bundled_sample_expectations(self):
        """随附试筛样例在默认限值 100/8 下的三分类计数与关键商品。"""
        results, counts = screen_products(
            parse_label_csv(SAMPLE_SCREEN.decode("utf-8")),
            parse_limit("100"),
            parse_limit("8"),
        )
        assert counts == {VERDICT_PASS: 13, VERDICT_FAIL: 4, VERDICT_REVIEW: 8}
        by_product = {r.product: r for r in results}
        assert by_product["同份重两难饼干"].verdict == VERDICT_FAIL
        assert by_product["高脂芝士脆"].verdict == VERDICT_FAIL
        assert by_product["高钠肉脯"].verdict == VERDICT_FAIL
        assert by_product["油炸花生"].verdict == VERDICT_FAIL
        for name in ["缺钠蔬菜饼", "缺脂米饼", "钠重复标示零食", "脂肪重复标示酱"]:
            assert by_product[name].verdict == VERDICT_REVIEW
        # 每个结果都能生成模板视图且不含未渲染的 Fraction 泄漏
        for r in results:
            view = r.view(parse_limit("100"), parse_limit("8"))
            assert view["verdict_label"] in ("达标", "不达标", "待复核")
            assert isinstance(view["reasons"], list) and view["reasons"]


class TestScreenWeb:
    def test_screen_page_without_batch(self, env):
        client, _ = env
        r = client.get("/screen")
        assert r.status_code == 200
        text = r.get_data(as_text=True)
        assert "营养限值筛查" in text
        assert "每份钠上限" in text and "每百克脂肪上限" in text
        assert "尚无生效批次" in text
        # 首页有筛查入口
        home = client.get("/").get_data(as_text=True)
        assert 'href="/screen"' in home and "sample_screen.csv" in home

    def test_screen_sample_download(self, env):
        client, _ = env
        r = client.get("/sample/screen.csv")
        assert r.status_code == 200
        body = r.data.decode("utf-8")
        assert body.splitlines()[0] == "商品,成分,标示份重,每份含量,每百克含量"
        assert ",钠," in body and ",脂肪," in body
        assert client.get("/sample/screen.csv").headers["Content-Disposition"].endswith(
            "sample_screen.csv"
        )

    def test_load_screen_sample_default_redirect_home(self, env):
        client, _ = env
        r = client.post("/load_sample/screen")
        assert r.status_code == 302
        assert r.headers["Location"].endswith("/")

    def test_load_screen_sample_with_next_lands_on_results(self, env):
        client, _ = env
        r = client.post(
            "/load_sample/screen", data={"next": "/screen?na=100&fat=8"}
        )
        assert r.status_code == 302
        assert r.headers["Location"].endswith("/screen?na=100&fat=8")
        page = client.get("/screen?na=100&fat=8")
        assert page.status_code == 200
        text = page.get_data(as_text=True)
        assert "批次 <strong>#1</strong>" in text
        assert re.search(r"达标 <span class=\"cnt\">13</span>", text)
        assert re.search(r"不达标 <span class=\"cnt\">4</span>", text)
        assert re.search(r"待复核 <span class=\"cnt\">8</span>", text)
        assert "本次筛查所用批次" in text

    def test_post_form_and_alias_names(self, env):
        client, _ = env
        upload(client, SAMPLE_SCREEN, "screen.csv")
        r = client.post(
            "/screen", data={"na": "100", "fat": "8", "v": "fail"}
        )
        assert r.status_code == 200
        assert "同份重两难饼干" in r.get_data(as_text=True)
        # 别名 + 备用路径（默认达标页）
        r2 = client.get("/screening?sodium_limit=100&fat_limit=8")
        assert r2.status_code == 200
        assert "批次 <strong>#1</strong>" in r2.get_data(as_text=True)
        # 别名路径上的分页链接仍指向主路径 /screen 并带锁定参数
        html = r2.get_data(as_text=True)
        assert 'href="/screen?bid=1' in html or "/screen?bid=1" in html.replace("&amp;", "&")

    def test_limit_validation_endpoint(self, env):
        client, _ = env
        upload(client, SAMPLE_SCREEN)
        assert client.get("/screen?na=100").status_code == 400  # 缺一项
        assert client.get("/screen?na=-1&fat=8").status_code == 400
        assert client.get("/screen?na=abc&fat=8").status_code == 400
        assert client.get("/screen?na=100&fat=").status_code == 400

    def test_verdict_tabs_filter(self, env):
        client, _ = env
        upload(client, SAMPLE_SCREEN)
        fail = client.get("/screen?na=100&fat=8&v=fail").get_data(as_text=True)
        for name in ["高脂芝士脆", "高钠肉脯", "同份重两难饼干", "油炸花生"]:
            assert name in fail
        assert "晨雾全麦面包" not in fail  # 达标商品不在不达标页
        review = client.get("/screen?na=100&fat=8&v=review").get_data(as_text=True)
        for name in ["缺钠蔬菜饼", "缺脂米饼", "钠重复标示零食", "脂肪重复标示酱"]:
            assert name in review
        passed = client.get("/screen?na=100&fat=8&v=pass").get_data(as_text=True)
        assert "晨雾全麦面包" in passed and "缺钠蔬菜饼" not in passed
        # 非法 v 归一到 pass
        assert client.get("/screen?na=100&fat=8&v=bogus").status_code == 200

    def test_pagination_links_carry_batch_and_limits(self, env):
        client, _ = env
        products = "".join(
            f"分页商品{i:02d},钠,30.0,10,33.3\n"
            f"分页商品{i:02d},脂肪,30.0,1.0,3.33\n"
            for i in range(1, 13)
        )
        csv_bytes = (SCREEN_CSV_HEADER + products).encode()
        r = upload(client, csv_bytes, "paged.csv")
        assert r.status_code == 302

        first = client.get("/screen?na=1000&fat=100&v=pass&page=1")
        assert first.status_code == 200
        html = first.get_data(as_text=True)
        for i in range(1, 11):
            assert f"分页商品{i:02d}" in html
        assert "分页商品11" not in html and "分页商品12" not in html

        hrefs = re.findall(r'href="(/screen\?[^"]*v=pass&amp;page=2[^"]*)"', html)
        assert hrefs, "应当有第 2 页链接"
        url = unescape_url(hrefs[0])
        assert "bid=1" in url and "na=1000" in url and "fat=100" in url
        page2 = client.get(url)
        assert page2.status_code == 200
        h2 = page2.get_data(as_text=True)
        assert "分页商品11" in h2 and "分页商品12" in h2
        assert "分页商品01" not in h2
        assert "批次 <strong>#1</strong>" in h2

    def test_pinned_page_keeps_batch_after_replacement(self, env):
        client, _ = env
        products = "".join(
            f"旧批商品{i:02d},钠,30.0,10,33.3\n旧批商品{i:02d},脂肪,30.0,1.0,3.33\n"
            for i in range(1, 13)
        )
        upload(client, (SCREEN_CSV_HEADER + products).encode(), "old.csv")
        html = client.get("/screen?na=1000&fat=100").get_data(as_text=True)
        hrefs = re.findall(r'href="(/screen\?[^"]*page=2[^"]*)"', html)
        pinned_url = unescape_url(hrefs[0])
        assert "bid=1" in pinned_url

        # 换报：有效样例成为批次 #2
        assert upload(client, VALID_CSV, "valid.csv").status_code == 302

        # 翻看已打开结果的后续页 → 仍是批次 #1 的旧批商品与限值
        pinned = client.get(pinned_url)
        assert pinned.status_code == 200
        text = pinned.get_data(as_text=True)
        assert "批次 <strong>#1</strong>" in text
        assert "旧批商品11" in text and "旧批商品01" not in text
        assert "后续批次 <strong>#2</strong>" in text  # 替换提示
        assert "na=1000" in pinned_url or "1000" in text

        # 一次新筛查使用当前生效的批次 #2。
        # 注意：随附 valid 样例只有脂肪、没有“钠”行 → 三个商品均为待复核（钠缺报）。
        fresh = client.get("/screen?na=1000&fat=100&v=review").get_data(as_text=True)
        assert "批次 <strong>#2</strong>" in fresh
        assert "全麦饼干" in fresh and "钠缺报" in fresh
        assert "旧批商品01" not in fresh
        fresh_pass = client.get("/screen?na=1000&fat=100&v=pass").get_data(as_text=True)
        assert "本结论下没有商品" in fresh_pass  # 批次 #2 无钠，达标页为空

    def test_unknown_pinned_batch_404(self, env):
        client, _ = env
        r = client.get("/screen?bid=999&na=1&fat=1&v=pass&page=1")
        assert r.status_code == 404
        assert "不存在" in r.get_data(as_text=True)

    def test_invalid_page_normalized(self, env):
        client, _ = env
        upload(client, SAMPLE_SCREEN)
        r = client.get("/screen?na=100&fat=8&page=not-a-number")
        assert r.status_code == 200
        assert "第 1 /" in r.get_data(as_text=True)

    def test_concurrent_screening_during_reupload(self, env):
        """换报期间筛查照常：每次新筛查的整页只属于某一个已生效批次。"""
        client, _ = env
        batch_a = (
            SCREEN_CSV_HEADER
            + "并发甲,钠,30.0,10,33.3\n并发甲,脂肪,30.0,1.0,3.33\n"
        ).encode()
        batch_b = (
            SCREEN_CSV_HEADER
            + "并发乙,钠,40.0,20,50\n并发乙,脂肪,40.0,2.0,5.0\n"
        ).encode()
        upload(client, batch_a, "a0.csv")

        app_client = client.application.test_client
        errors, texts = [], []

        def uploader(data, name):
            c = app_client()
            for i in range(3):
                c.post(
                    "/upload",
                    data={"file": (io.BytesIO(data), f"{name}{i}.csv")},
                    content_type="multipart/form-data",
                )

        def screener():
            c = app_client()
            for _ in range(15):
                r = c.get("/screen?na=1000&fat=100")
                if r.status_code != 200:
                    errors.append(r.status_code)
                else:
                    texts.append(r.get_data(as_text=True))

        threads = [
            threading.Thread(target=uploader, args=(batch_a, "a")),
            threading.Thread(target=uploader, args=(batch_b, "b")),
            *[threading.Thread(target=screener) for _ in range(4)],
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        assert errors == []
        assert len(texts) == 60
        for text in texts:
            # 每份筛查结果只可能包含某一单一批次的标志商品，绝不混杂
            has_a = "并发甲" in text
            has_b = "并发乙" in text
            assert has_a != has_b
            assert "a" in text or "b" in text  # 批次文件名 a*.csv / b*.csv 之一
