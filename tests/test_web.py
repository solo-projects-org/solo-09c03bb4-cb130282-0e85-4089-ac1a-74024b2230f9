"""Flask 端点与供数语义测试。"""
import io
import sys
import threading
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.csvio import (
    build_output_csv,
    compute_outputs,
    parse_label_csv,
    row_from_record,
)
from app.web import create_app, snapshot_active_batch

SAMPLE_DIR = Path(__file__).resolve().parent.parent / "app" / "samples"
VALID_CSV = (SAMPLE_DIR / "sample_valid.csv").read_bytes()
INVALID_CSV = (SAMPLE_DIR / "sample_invalid.csv").read_bytes()

CSV_A = "商品,成分,标示份重,每份含量,每百克含量\n商品甲,蛋白质,30.0,2.40,8.00\n"
CSV_B = "商品,成分,标示份重,每份含量,每百克含量\n商品乙,蛋白质,40.00,5.000,12.50\n"


@pytest.fixture()
def env(tmp_path):
    db_path = str(tmp_path / "test.db")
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


def expected_body(csv_text, precision):
    rows = parse_label_csv(csv_text)
    _, outputs = compute_outputs(rows, precision)
    return build_output_csv(rows, outputs, precision)


class TestBasics:
    def test_index_without_batch(self, env):
        client, _ = env
        r = client.get("/")
        assert r.status_code == 200
        assert "尚无生效批次" in r.get_data(as_text=True)

    def test_download_without_batch_404(self, env):
        client, _ = env
        assert client.get("/download?precision=1").status_code == 404

    def test_precision_validation(self, env):
        client, _ = env
        upload(client, VALID_CSV)
        for bad in ["4", "-1", "abc", ""]:
            assert client.get(f"/download?precision={bad}").status_code == 400
        for good in ["0", "1", "2", "3"]:
            assert client.get(f"/download?precision={good}").status_code == 200


class TestUploadAndDownload:
    def test_valid_batch_activates(self, env):
        client, _ = env
        r = upload(client, VALID_CSV, "valid.csv")
        assert r.status_code == 302
        r = client.get("/")
        text = r.get_data(as_text=True)
        assert "批次 #1" in text and "valid.csv" in text
        assert "3 个商品" in text or "3 个商品".replace(" ", "") in text.replace(" ", "")

    def test_download_content_each_precision(self, env):
        client, _ = env
        upload(client, VALID_CSV)
        expected = {
            0: ["8", "4", "70", "", "5", "75", "80", "4"],
            1: ["8.0", "4.0", "70.0", "12.5", "5.0", "75.0", "80.0", "4.0"],
            2: ["", "", "", "12.50", "5.00", "", "80.00", "4.00"],
            3: ["", "", "", "", "", "", "80.000", "4.000"],
        }
        for p, col in expected.items():
            r = client.get(f"/download?precision={p}")
            assert r.status_code == 200
            assert r.headers["Content-Disposition"].endswith(f"_p{p}.csv")
            body = r.data.decode("utf-8-sig")
            lines = [ln.split(",") for ln in body.strip().splitlines()]
            assert lines[0] == ["商品", "成分", "每百克含量"]
            assert [ln[2] for ln in lines[1:]] == col

    def test_download_has_bom(self, env):
        client, _ = env
        upload(client, VALID_CSV)
        r = client.get("/download?precision=1")
        assert r.data.startswith(b"\xef\xbb\xbf")

    def test_invalid_batch_rejected_old_keeps_serving(self, env):
        client, _ = env
        upload(client, VALID_CSV)
        before = client.get("/download?precision=1").data
        r = upload(client, INVALID_CSV, "invalid.csv")
        assert r.status_code == 400
        text = r.get_data(as_text=True)
        assert "整批已退回" in text and "测试饼干" in text and "正常饼干" not in text
        # 原表继续供数，内容不变
        after = client.get("/download?precision=1")
        assert after.status_code == 200 and after.data == before
        assert "batch1" in after.headers["Content-Disposition"]

    def test_replacement_switches_atomically(self, env):
        client, _ = env
        upload(client, CSV_A.encode(), "a.csv")
        upload(client, CSV_B.encode(), "b.csv")
        r = client.get("/download?precision=1")
        assert "batch2" in r.headers["Content-Disposition"]
        body = r.data.decode("utf-8-sig")
        assert "商品乙" in body and "商品甲" not in body

    def test_malformed_csv_rejected(self, env):
        client, _ = env
        r = upload(client, "商品,成分\n甲,蛋白质\n".encode())
        assert r.status_code == 400
        assert "缺少必需列" in r.get_data(as_text=True)
        r = upload(client, CSV_A.replace("2.40", "abc").encode())
        assert r.status_code == 400
        assert "第 2 行" in r.get_data(as_text=True)
        r = upload(client, "not utf8 \xff\xfe".encode("latin-1"))
        assert r.status_code == 400

    def test_no_file(self, env):
        client, _ = env
        r = client.post("/upload", data={}, content_type="multipart/form-data")
        assert r.status_code == 302  # 回到首页并提示


class TestSamples:
    def test_sample_download(self, env):
        client, _ = env
        assert client.get("/sample/valid.csv").status_code == 200
        assert client.get("/sample/invalid.csv").status_code == 200
        assert client.get("/sample/other.csv").status_code == 404

    def test_load_valid_sample(self, env):
        client, _ = env
        r = client.post("/load_sample/valid")
        assert r.status_code == 302
        assert client.get("/download?precision=1").status_code == 200

    def test_load_invalid_sample_rejected(self, env):
        client, _ = env
        r = client.post("/load_sample/invalid")
        assert r.status_code == 400
        assert "测试饼干" in r.get_data(as_text=True)
        assert client.get("/download?precision=1").status_code == 404


class TestServingSemantics:
    def test_snapshot_isolated_from_later_replacement(self, env):
        """取数开始时的快照不受随后换报影响。"""
        client, db_path = env
        upload(client, CSV_A.encode(), "a.csv")
        batch, rows = snapshot_active_batch(db_path)
        assert batch["filename"] == "a.csv"
        upload(client, CSV_B.encode(), "b.csv")  # 换报生效
        label_rows = [row_from_record(r) for r in rows]
        _, outputs = compute_outputs(label_rows, 1)
        text = build_output_csv(label_rows, outputs, 1)
        assert "商品甲" in text and "商品乙" not in text

    def test_concurrent_downloads_during_reupload(self, env):
        """换报期间下载不中断，且每份文件只含单一批次。"""
        client, _ = env
        upload(client, CSV_A.encode(), "a.csv")
        big_a = "商品,成分,标示份重,每份含量,每百克含量\n" + "".join(
            f"甲{i},蛋白质,30.0,2.40,8.00\n" for i in range(60)
        )
        big_b = "商品,成分,标示份重,每份含量,每百克含量\n" + "".join(
            f"乙{i},蛋白质,40.00,5.000,12.50\n" for i in range(60)
        )
        upload(client, big_a.encode(), "big_a.csv")
        expected = {
            expected_body(big_a, 1),
            expected_body(big_b, 1),
        }
        results, errors = [], []

        def uploader(csv_text, name):
            c = app_client()
            for i in range(4):
                c.post(
                    "/upload",
                    data={"file": (io.BytesIO(csv_text.encode()), f"{name}{i}.csv")},
                    content_type="multipart/form-data",
                )

        def downloader():
            c = app_client()
            for _ in range(20):
                r = c.get("/download?precision=1")
                if r.status_code != 200:
                    errors.append(r.status_code)
                else:
                    results.append(r.data.decode("utf-8-sig"))

        app_client = client.application.test_client
        threads = [
            threading.Thread(target=uploader, args=(big_a, "a")),
            threading.Thread(target=uploader, args=(big_b, "b")),
            *[threading.Thread(target=downloader) for _ in range(6)],
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        assert errors == []
        assert len(results) == 120
        for body in results:
            assert body in expected  # 每份文件完整等于某一批，绝不混杂
