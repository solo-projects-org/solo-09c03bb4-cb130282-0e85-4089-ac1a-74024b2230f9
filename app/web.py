"""Flask 网页应用：整批上传营养标签 CSV，校验后生效，按所选精度下载每百克含量表。

供数语义：
- 新批次只有在全部商品都相容时才原子生效；任一商品不相容则整批退回，原批次继续供数。
- 生效批次切换是单个事务，下载在请求开始时取一次快照（生效批次 + 其全部行），
  因此换报期间下载不中断，且每份下载文件只含开始取数时已生效的那一批。
"""
from __future__ import annotations

import os
import sqlite3
import time
from datetime import datetime
from pathlib import Path

from flask import (
    Flask,
    Response,
    abort,
    flash,
    redirect,
    render_template,
    request,
    send_file,
    url_for,
)

from .core import format_decimal, validate_products
from .csvio import (
    CsvError,
    build_output_csv,
    compute_outputs,
    parse_label_csv,
    row_from_record,
)

BASE_DIR = Path(__file__).resolve().parent
SAMPLE_DIR = BASE_DIR / "samples"
SAMPLE_NAMES = ("valid", "invalid")
DEFAULT_DB = BASE_DIR / "data" / "nutrition.db"
MAX_PRECISION = 3
PREVIEW_LIMIT = 200

SCHEMA = """
CREATE TABLE IF NOT EXISTS batches (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    filename TEXT NOT NULL,
    source TEXT NOT NULL DEFAULT 'upload',
    uploaded_at TEXT NOT NULL,
    is_active INTEGER NOT NULL DEFAULT 0,
    product_count INTEGER NOT NULL,
    row_count INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS label_rows (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    batch_id INTEGER NOT NULL REFERENCES batches(id),
    product TEXT NOT NULL,
    component TEXT NOT NULL,
    serving_weight TEXT NOT NULL,
    per_serving TEXT NOT NULL,
    per_100g TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_label_rows_batch ON label_rows(batch_id);
"""


def connect(db_path):
    con = sqlite3.connect(db_path, timeout=10, isolation_level=None)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA busy_timeout=10000")
    return con


def init_db(db_path):
    """建库建表。多进程同时首次启动时可能互相短暂锁定，重试若干次。"""
    Path(db_path).parent.mkdir(parents=True, exist_ok=True)
    delay = 0.1
    for attempt in range(20):
        try:
            con = connect(db_path)
            try:
                # WAL：换报写入期间仍可下载（读写并发）
                con.execute("PRAGMA journal_mode=WAL")
                con.executescript(SCHEMA)
            finally:
                con.close()
            return
        except sqlite3.OperationalError as e:
            if "locked" not in str(e) or attempt == 19:
                raise
            time.sleep(delay)
            delay = min(delay * 2, 2.0)


def snapshot_active_batch(db_path):
    """读取取数开始时生效的批次及其全部行。

    生效批次由单个事务切换，旧批次的行不被修改，因此先读批次再读其行
    即得到一份一致快照；即使随后有新批次生效，本快照内容不变。
    """
    con = connect(db_path)
    try:
        batch = con.execute(
            "SELECT * FROM batches WHERE is_active=1 ORDER BY id DESC LIMIT 1"
        ).fetchone()
        if batch is None:
            return None, []
        rows = con.execute(
            "SELECT * FROM label_rows WHERE batch_id=? ORDER BY id", (batch["id"],)
        ).fetchall()
        return batch, rows
    finally:
        con.close()


def activate_batch(db_path, label_rows, filename, source="upload"):
    """把校验通过的一整批原子地切换为生效批次。"""
    con = connect(db_path)
    try:
        con.execute("BEGIN IMMEDIATE")
        con.execute("UPDATE batches SET is_active=0 WHERE is_active=1")
        cur = con.execute(
            "INSERT INTO batches(filename, source, uploaded_at, is_active,"
            " product_count, row_count) VALUES (?,?,?,1,?,?)",
            (
                filename,
                source,
                datetime.now().astimezone().isoformat(timespec="seconds"),
                len({r.product for r in label_rows}),
                len(label_rows),
            ),
        )
        batch_id = cur.lastrowid
        con.executemany(
            "INSERT INTO label_rows(batch_id, product, component,"
            " serving_weight, per_serving, per_100g) VALUES (?,?,?,?,?,?)",
            [
                (
                    batch_id,
                    r.product,
                    r.component,
                    r.serving_weight_text,
                    r.per_serving_text,
                    r.per_100g_text,
                )
                for r in label_rows
            ],
        )
        con.commit()
        return batch_id
    except Exception:
        con.rollback()
        raise
    finally:
        con.close()


def list_batches(db_path, limit=20):
    con = connect(db_path)
    try:
        return con.execute(
            "SELECT * FROM batches ORDER BY id DESC LIMIT ?", (limit,)
        ).fetchall()
    finally:
        con.close()


def parse_precision(raw):
    """解析 0-3 位小数精度；不合法返回 None。"""
    try:
        p = int(raw)
    except (TypeError, ValueError):
        return None
    return p if 0 <= p <= MAX_PRECISION else None


def create_app(db_path=None):
    app = Flask(__name__)
    app.secret_key = os.environ.get("SECRET_KEY", "dev-secret-key")
    app.config["DB_PATH"] = str(db_path or os.environ.get("DB_PATH") or DEFAULT_DB)
    app.config["MAX_CONTENT_LENGTH"] = 16 * 1024 * 1024
    init_db(app.config["DB_PATH"])

    def db():
        return app.config["DB_PATH"]

    def render_index(precision=1, error=None, status=200):
        batch, rows = snapshot_active_batch(db())
        preview = None
        truncated = False
        if batch is not None:
            label_rows = [row_from_record(r) for r in rows]
            _intervals, outputs = compute_outputs(label_rows, precision)
            preview = [
                {
                    "product": lr.product,
                    "component": lr.component,
                    "serving_weight": lr.serving_weight_text,
                    "per_serving": lr.per_serving_text,
                    "per_100g": lr.per_100g_text,
                    "result": "" if out is None else format_decimal(out, precision),
                }
                for lr, out in zip(label_rows, outputs)
            ]
            truncated = len(preview) > PREVIEW_LIMIT
            preview = preview[:PREVIEW_LIMIT]
        return (
            render_template(
                "index.html",
                precision=precision,
                max_precision=MAX_PRECISION,
                batch=batch,
                preview=preview,
                truncated=truncated,
                history=list_batches(db()),
                error=error,
            ),
            status,
        )

    def ingest(data, filename, source):
        """解析 → 校验 → 生效；任一步失败则整批退回，原表继续供数。"""
        try:
            text = data.decode("utf-8-sig")
        except UnicodeDecodeError:
            return render_index(error={"message": "文件编码不是 UTF-8，无法读取。"}, status=400)
        try:
            label_rows = parse_label_csv(text)
        except CsvError as e:
            return render_index(error={"message": f"CSV 解析失败：{e}"}, status=400)
        _intervals, incompatible = validate_products(label_rows)
        if incompatible:
            return render_index(
                error={
                    "message": "以下商品找不到相容的实际份重，整批已退回，原表继续供数：",
                    "products": incompatible,
                },
                status=400,
            )
        batch_id = activate_batch(db(), label_rows, filename, source)
        flash(
            f"批次 #{batch_id} 已生效：{filename}"
            f"（{len({r.product for r in label_rows})} 个商品，{len(label_rows)} 行）",
            "ok",
        )
        return redirect(url_for("index"))

    @app.get("/")
    def index():
        precision = parse_precision(request.args.get("p"))
        if precision is None:
            precision = 1
        return render_index(precision=precision)

    @app.post("/upload")
    def upload():
        f = request.files.get("file")
        if f is None or not f.filename:
            flash("请选择要上传的 CSV 文件", "error")
            return redirect(url_for("index"))
        return ingest(f.read(), f.filename, source="upload")

    @app.post("/load_sample/<name>")
    def load_sample(name):
        if name not in SAMPLE_NAMES:
            abort(404)
        path = SAMPLE_DIR / f"sample_{name}.csv"
        return ingest(path.read_bytes(), path.name, source="sample")

    @app.get("/sample/<name>.csv")
    def sample_csv(name):
        if name not in SAMPLE_NAMES:
            abort(404)
        return send_file(
            SAMPLE_DIR / f"sample_{name}.csv",
            mimetype="text/csv; charset=utf-8",
            as_attachment=True,
            download_name=f"sample_{name}.csv",
        )

    @app.get("/download")
    def download():
        precision = parse_precision(request.args.get("precision"))
        if precision is None:
            return "precision 必须是 0-3 的整数", 400
        # 取数开始时的生效批次快照；此后换报不影响本文件内容
        batch, rows = snapshot_active_batch(db())
        if batch is None:
            return "当前没有生效的批次，请先上传或载入样例。", 404
        label_rows = [row_from_record(r) for r in rows]
        _intervals, outputs = compute_outputs(label_rows, precision)
        text = build_output_csv(label_rows, outputs, precision)
        filename = f"per100g_batch{batch['id']}_p{precision}.csv"
        return Response(
            "\ufeff" + text,  # 开头为 BOM，便于 Excel 直接打开
            content_type="text/csv; charset=utf-8",
            headers={"Content-Disposition": f"attachment; filename={filename}"},
        )

    return app


if __name__ == "__main__":
    create_app().run(host="0.0.0.0", port=8000, threaded=True)
