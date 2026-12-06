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
from .screen import (
    SCREEN_PAGE_SIZE,
    VERDICT_LABELS,
    VERDICT_ORDER,
    VERDICT_PASS,
    ScreenInputError,
    paginate,
    parse_limit,
    parse_page,
    screen_products,
)

BASE_DIR = Path(__file__).resolve().parent
SAMPLE_DIR = BASE_DIR / "samples"
SAMPLE_NAMES = ("valid", "invalid", "screen")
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


def load_batch(db_path, batch_id):
    """按批次 id 读取任意批次及其全部行（含已被替换的旧批次）。

    筛查结果翻页时必须继续使用当次筛查锁定的批次，因此这里不要求该批次
    仍是生效批次；批次行不可变，重新计算结果与首次筛查一致。
    """
    con = connect(db_path)
    try:
        batch = con.execute(
            "SELECT * FROM batches WHERE id=?", (batch_id,)
        ).fetchone()
        if batch is None:
            return None, []
        rows = con.execute(
            "SELECT * FROM label_rows WHERE batch_id=? ORDER BY id", (batch_id,)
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
        result = ingest(path.read_bytes(), path.name, source="sample")
        # ingest 成功时返回 302 Response；失败时返回 (错误页, 400) 元组。
        if isinstance(result, Response) and result.status_code == 302:
            nxt = request.form.get("next") or request.args.get("next") or ""
            if nxt.startswith("/") and not nxt.startswith("//"):
                return redirect(nxt)
        return result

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

    def screen_page_url(batch_id, na_raw, fat_raw, verdict, page):
        """筛查结果分页/切结论链接：始终携带锁定批次与当次限值。"""
        return url_for(
            "screen",
            bid=batch_id,
            na=na_raw,
            fat=fat_raw,
            v=verdict,
            page=page,
        )

    def render_screen_form(error=None, na="", fat="", status=200):
        active_batch, _ = snapshot_active_batch(db())
        return (
            render_template(
                "screen.html",
                mode="form",
                error=error,
                na=na,
                fat=fat,
                active_batch=active_batch,
                tabs=[],
                items=[],
                pager=None,
                counts={},
                batch=None,
                batch_is_active=False,
            ),
            status,
        )

    @app.route("/screen", methods=["GET", "POST"])
    def screen():
        """营养限值筛查页。

        批次与限值的锁定语义：
        - 不带 ``bid`` 的提交（填写限值点"开始筛查"，或表单 GET）是一次**新筛查**，
          在请求处理开始时取当前生效批次快照，整次结果都属于该批次；
        - 带 ``bid`` 的请求是翻看已打开结果的翻页/切换结论，按 id 读取**当次筛查
          锁定的批次**（即使它随后已被换报替换），限值随链接原样带回，重新计算
          结果与首次筛查逐商品一致。

        限值字段同时接受 ``na/fat`` 与 ``sodium_limit/fat_limit`` 两种命名；
        ``/screening`` 是同一页面的备用路径（见工厂末尾的别名注册）。
        """
        params = request.values
        na_raw = (params.get("na") or params.get("sodium_limit") or "").strip()
        fat_raw = (params.get("fat") or params.get("fat_limit") or "").strip()
        bid_raw = (params.get("bid") or "").strip()
        verdict = params.get("v", VERDICT_PASS)
        if verdict not in VERDICT_LABELS:
            verdict = VERDICT_PASS
        page_no = parse_page(params.get("page"))

        # 首次打开筛查页：只展示填写表单与当前生效批次
        if not na_raw and not fat_raw:
            return render_screen_form()

        if not na_raw or not fat_raw:
            return render_screen_form(
                error="请同时填写“每份钠上限”和“每百克脂肪上限”两项数值（两项都必填）。",
                na=na_raw,
                fat=fat_raw,
                status=400,
            )
        try:
            na_limit = parse_limit(na_raw)
            fat_limit = parse_limit(fat_raw)
        except ScreenInputError as e:
            return render_screen_form(error=f"限值无效：{e}", na=na_raw, fat=fat_raw, status=400)

        if bid_raw:
            # 已打开结果的后续页：锁定当次筛查批次（含已被替换的旧批次）
            try:
                batch_id = int(bid_raw)
            except ValueError:
                return render_screen_form(
                    error=f"筛查结果引用的批次编号无效：{bid_raw!r}",
                    na=na_raw,
                    fat=fat_raw,
                    status=400,
                )
            batch, rows = load_batch(db(), batch_id)
            if batch is None:
                return render_screen_form(
                    error=f"筛查结果引用的批次 #{bid_raw} 不存在，无法翻页。",
                    na=na_raw,
                    fat=fat_raw,
                    status=404,
                )
            active_batch, _ = snapshot_active_batch(db())
        else:
            # 新筛查：用请求开始时已生效的那一批
            batch, rows = snapshot_active_batch(db())
            active_batch = batch
            if batch is None:
                return render_screen_form(
                    error="当前没有生效批次，请先上传标签 CSV，或一键载入试筛样例后再筛查。",
                    na=na_raw,
                    fat=fat_raw,
                    status=400,
                )

        label_rows = [row_from_record(r) for r in rows]
        results, counts = screen_products(label_rows, na_limit, fat_limit)

        group = [r for r in results if r.verdict == verdict]
        page_items, page_no, total_pages, total = paginate(group, page_no, SCREEN_PAGE_SIZE)
        items = [r.view(na_limit, fat_limit) for r in page_items]

        tabs = [
            {
                "key": vk,
                "label": VERDICT_LABELS[vk],
                "count": counts[vk],
                "url": screen_page_url(batch["id"], na_raw, fat_raw, vk, 1),
                "active": vk == verdict,
            }
            for vk in VERDICT_ORDER
        ]

        window = 2
        page_numbers = list(range(max(1, page_no - window), min(total_pages, page_no + window) + 1))
        pager = {
            "page": page_no,
            "total_pages": total_pages,
            "total": total,
            "page_size": SCREEN_PAGE_SIZE,
            "prev_url": screen_page_url(batch["id"], na_raw, fat_raw, verdict, page_no - 1)
            if page_no > 1
            else None,
            "next_url": screen_page_url(batch["id"], na_raw, fat_raw, verdict, page_no + 1)
            if page_no < total_pages
            else None,
            "pages": [
                {
                    "n": p,
                    "url": screen_page_url(batch["id"], na_raw, fat_raw, verdict, p),
                    "active": p == page_no,
                }
                for p in page_numbers
            ],
        }

        return render_template(
            "screen.html",
            mode="result",
            error=None,
            na=na_raw,
            fat=fat_raw,
            batch=batch,
            batch_is_active=bool(batch["is_active"]),
            active_batch=active_batch,
            tabs=tabs,
            current_verdict=verdict,
            current_label=VERDICT_LABELS[verdict],
            counts=counts,
            items=items,
            pager=pager,
        )

    # 备用路径：同一筛查视图，独立端点名，避免 url_for('screen') 指向别名
    app.add_url_rule(
        "/screening", endpoint="screening_alias", view_func=screen,
        methods=["GET", "POST"],
    )

    return app


if __name__ == "__main__":
    create_app().run(host="0.0.0.0", port=8000, threaded=True)
