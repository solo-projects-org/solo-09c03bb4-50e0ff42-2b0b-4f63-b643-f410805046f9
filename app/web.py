"""Flask 网页与 JSON API。

页面：
* ``GET /``            选旧站基准 + 日期段，按有效期分段展示结论；
* ``GET /records``     现行对照（SQLite）整表浏览、导出、换报历史；
* ``GET /import``      CSV 上传 / 粘贴 / 载入样例，整表换报。

API：
* ``GET  /api/health``
* ``GET  /api/datums``
* ``GET  /api/comparisons``
* ``GET  /api/batches``
* ``GET|POST /api/query``
* ``POST /api/import``
* ``POST /api/sample``

所有查询都通过 ``Repository.load_snapshot()`` 一次性读取同一份已提交对照；
所有换报都先在内存中完成全量校验，再在单个事务内整表替换，
失败时现行对照保持不变。
"""

from __future__ import annotations

import os
import re
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any, Optional

from flask import (
    Flask,
    Response,
    flash,
    jsonify,
    redirect,
    render_template,
    request,
    send_from_directory,
    url_for,
)

from .csvio import (
    DatumRow,
    decode_csv_bytes,
    parse_csv_text,
    rows_to_csv,
)
from .datumcore import (
    STATUS_LABELS,
    Comparison,
    EvaluationCache,
    mm_text,
    plan_query,
    resolve_query_dates,
)
from .db import BatchInfo, Repository

PROJECT_ROOT = Path(__file__).resolve().parent.parent
SAMPLE_DIR = PROJECT_ROOT / "samples"
DEFAULT_SAMPLE_CSV = SAMPLE_DIR / "comparisons_sample.csv"

_DATE_PARAM_RE = re.compile(r"^(\d{4})-(\d{2})-(\d{2})$")
_TRUTHY = {"1", "true", "yes", "on", "y", "是", "含"}


class QueryParamError(ValueError):
    """查询参数不合法。"""


def _parse_date_param(value: str, field: str) -> date:
    if not value or not _DATE_PARAM_RE.match(value.strip()):
        raise QueryParamError(f"{field} 必须是 YYYY-MM-DD 格式的日期")
    try:
        return date.fromisoformat(value.strip())
    except ValueError as exc:
        raise QueryParamError(f"{field} 不是有效日期：{value}") from exc


def _as_bool(value: Any, default: bool = False) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in _TRUTHY


def extract_query_params(source: dict[str, Any]) -> dict[str, Any]:
    """从 query string 或 JSON body 提取并校验查询参数。

    日期口径：``date_to`` 默认是「截止日（含当日）」；
    传 ``end_exclusive=1`` 或 ``end_mode=exclusive`` 时视为不含止点。
    """
    old_datum = (source.get("old_datum") or "").strip() if isinstance(source.get("old_datum"), str) else ""
    target_datum = (source.get("target_datum") or "").strip() if isinstance(source.get("target_datum"), str) else ""
    date_from_raw = str(source.get("date_from") or "").strip()
    date_to_raw = str(source.get("date_to") or "").strip()

    if not old_datum:
        raise QueryParamError("缺少参数 old_datum（旧站基准名称）")
    if not target_datum:
        raise QueryParamError("缺少参数 target_datum（统一高程基准名称）")
    date_from = _parse_date_param(date_from_raw, "date_from")
    date_to = _parse_date_param(date_to_raw, "date_to")

    end_mode = str(source.get("end_mode") or "").strip().lower()
    end_exclusive = _as_bool(source.get("end_exclusive"), default=False)
    end_inclusive = True
    if end_mode == "exclusive" or end_exclusive:
        end_inclusive = False
    elif end_mode == "inclusive":
        end_inclusive = True
    # end_inclusive=false 也可显式指定
    if "end_inclusive" in source and not _as_bool(source.get("end_inclusive"), default=True):
        end_inclusive = False

    q_start, q_end_exclusive = resolve_query_dates(date_from, date_to, end_inclusive)
    if q_end_exclusive <= q_start:
        raise QueryParamError("日期段为空：起始日不能晚于截止日")

    return {
        "old_datum": old_datum,
        "target_datum": target_datum,
        "date_from": date_from,
        "date_to": date_to,
        "end_inclusive": end_inclusive,
        "q_start": q_start,
        "q_end_exclusive": q_end_exclusive,
    }


def batch_to_dict(batch: Optional[BatchInfo]) -> Optional[dict[str, Any]]:
    if batch is None:
        return None
    return {
        "id": batch.id,
        "filename": batch.filename,
        "row_count": batch.row_count,
        "status": batch.status,
        "message": batch.message,
        "created_at": batch.created_at,
    }


def comparison_to_dict(r: Comparison) -> dict[str, Any]:
    return {
        "id": r.id,
        "datum_a": r.datum_a,
        "datum_b": r.datum_b,
        "delta_mm": mm_text(r.delta_mm),
        "delta_mm_raw": format(r.delta_mm.normalize(), "f") if r.delta_mm != 0 else "0",
        "valid_from": r.valid_from.isoformat(),
        "valid_to": r.valid_to.isoformat(),
        "source": r.source,
    }


def create_app(config_overrides: Optional[dict[str, Any]] = None) -> Flask:
    app = Flask(
        __name__,
        template_folder=str(PROJECT_ROOT / "templates"),
        static_folder=str(PROJECT_ROOT / "static"),
    )
    # JSON 响应直接输出中文（Flask 3 默认 ensure_ascii=True 会转义）
    app.json.ensure_ascii = False
    app.config.update(
        DB_PATH=os.environ.get("DATUM_DB", str(PROJECT_ROOT / "data" / "datum.db")),
        SAMPLE_CSV=os.environ.get("SAMPLE_CSV", str(DEFAULT_SAMPLE_CSV)),
        SAMPLE_DIR=os.environ.get("SAMPLE_DIR", str(SAMPLE_DIR)),
        UNIFIED_DATUM=os.environ.get("UNIFIED_DATUM", "1985国家高程基准"),
        SECRET_KEY=os.environ.get("FLASK_SECRET_KEY", "datum-archive-dev-secret"),
        MAX_CONTENT_LENGTH=5 * 1024 * 1024,  # 5 MB
        JSON_AS_ASCII=False,
    )
    if config_overrides:
        app.config.update(config_overrides)

    repo = Repository(app.config["DB_PATH"])
    app.extensions["datum_repo"] = repo
    # 进程内分量核算缓存：同旧站、有效对照逐条相同的组只核算一次。
    # 键为对照内容签名，换报后内容不同自动分键；换报退回内容相同的表可复用。
    evaluation_cache = EvaluationCache(
        max_entries=int(os.environ.get("EVAL_CACHE_SIZE", "4096"))
    )
    app.extensions["evaluation_cache"] = evaluation_cache

    @app.template_filter("mm")
    def _mm_filter(value: Any) -> str:
        if isinstance(value, Decimal):
            return mm_text(value)
        return mm_text(Decimal(str(value)))

    @app.template_filter("status_label")
    def _status_label(key: str) -> str:
        return STATUS_LABELS.get(key, key)

    # 首次启动且库为空时，自动载入内置样例，保证 docker compose up 即可试查
    _seed_sample_if_empty(app, repo)

    # ---------------- 辅助 ----------------

    def get_repo() -> Repository:
        return app.extensions["datum_repo"]  # type: ignore[return-value]

    def get_cache() -> EvaluationCache:
        return app.extensions["evaluation_cache"]  # type: ignore[return-value]

    def run_query_for_params(params: dict[str, Any]) -> tuple[Any, Any, dict[str, Any]]:
        # 每次请求都在这里现读快照：本次查询只按「开始读库时已生效的批次」出数。
        snapshot = get_repo().load_snapshot()
        batch_id = snapshot.batch.id if snapshot.batch else None
        plan = plan_query(
            snapshot.records,
            params["old_datum"],
            params["target_datum"],
            params["q_start"],
            params["q_end_exclusive"],
            cache=get_cache(),
            batch_id=batch_id,
        )
        return snapshot, plan, plan.to_dict()

    def ingest_text(text: str, filename: Optional[str]) -> tuple[Any, Optional[BatchInfo]]:
        """全量校验 -> 单事务整表换报；校验失败不动数据库。"""
        parsed = parse_csv_text(text)
        if not parsed.ok:
            detail = "；".join(
                f"第{e.line}行: {e.message}" if e.line else e.message for e in parsed.errors[:8]
            )
            get_repo().record_failed_import(filename, detail)
            return parsed, None
        batch = get_repo().replace_all(parsed.rows, filename=filename)
        return parsed, batch

    def read_upload_text() -> tuple[str, Optional[str]]:
        upload = request.files.get("csv_file")
        if upload is not None and upload.filename:
            raw = upload.read()
            return decode_csv_bytes(raw), os.path.basename(upload.filename)
        text = request.form.get("csv_text", "")
        return text, (request.form.get("source_name") or "网页粘贴 CSV").strip() or "网页粘贴 CSV"

    # ---------------- 页面 ----------------

    @app.get("/")
    def index() -> str:
        repo = get_repo()
        names = repo.datum_names()
        configured_target = app.config["UNIFIED_DATUM"]

        default_old = "老港站冻结基面" if "老港站冻结基面" in names else (names[0] if names else "")
        if configured_target in names:
            default_target = configured_target
        elif "1985国家高程基准" in names:
            default_target = "1985国家高程基准"
        elif names:
            default_target = names[-1]
        else:
            default_target = configured_target

        form = {
            "old_datum": request.args.get("old_datum", default_old),
            "target_datum": request.args.get("target_datum", default_target),
            "date_from": request.args.get("date_from", "2000-01-01"),
            "date_to": request.args.get("date_to", "2020-12-31"),
            "end_mode": request.args.get("end_mode", "inclusive"),
        }

        plan_payload: Optional[dict[str, Any]] = None
        snapshot_meta: Optional[dict[str, Any]] = None
        form_error: Optional[str] = None
        params: Optional[dict[str, Any]] = None
        cache_stats = get_cache().stats()
        try:
            params = extract_query_params(form)
            snapshot, plan, plan_payload = run_query_for_params(params)
            snapshot_meta = batch_to_dict(snapshot.batch)
        except QueryParamError as exc:
            form_error = str(exc)
        except ValueError as exc:  # 防御性
            form_error = str(exc)

        return render_template(
            "index.html",
            form=form,
            datum_names=names,
            plan=plan_payload,
            snapshot=snapshot_meta,
            cache_stats=get_cache().stats(),
            form_error=form_error,
            api_query_url=url_for("api_query"),
        )

    @app.get("/records")
    def records_page() -> str:
        repo = get_repo()
        snapshot = repo.load_snapshot()
        batches = repo.list_batches(limit=20)
        replaced_id = request.args.get("replaced", type=int)
        replaced_batch = repo.get_batch(replaced_id) if replaced_id else None
        return render_template(
            "records.html",
            records=snapshot.records,
            batch=snapshot.batch,
            batches=batches,
            replaced_batch=replaced_batch,
        )

    @app.get("/import")
    def import_page() -> str:
        repo = get_repo()
        return render_template(
            "import.html",
            batches=repo.list_batches(limit=20),
            current_count=repo.count(),
            sample_name=Path(app.config["SAMPLE_CSV"]).name,
        )

    @app.post("/import")
    def import_submit() -> Response:
        text, filename = read_upload_text()
        parsed, batch = ingest_text(text, filename)
        if batch is None:
            return render_template(
                "import.html",
                batches=get_repo().list_batches(limit=20),
                current_count=get_repo().count(),
                sample_name=Path(app.config["SAMPLE_CSV"]).name,
                parse_result=parsed,
                submitted_text=text,
                submitted_filename=filename,
            ), 400
        flash(
            f"整表换报成功：批次 #{batch.id}，共导入 {batch.row_count} 条对照；"
            "旧表已在同一事务中完整替换。",
            "success",
        )
        return redirect(url_for("records_page", replaced=batch.id), code=303)

    @app.post("/import/sample")
    def import_sample_form() -> Response:
        sample_path = Path(app.config["SAMPLE_CSV"])
        if not sample_path.exists():
            flash(f"内置样例文件不存在：{sample_path}", "error")
            return redirect(url_for("import_page"), code=303)
        text = decode_csv_bytes(sample_path.read_bytes())
        _parsed, batch = ingest_text(text, f"内置样例：{sample_path.name}")
        if batch is None:
            flash("内置样例校验失败，未改动现行对照（请检查 samples 文件）。", "error")
            return redirect(url_for("import_page"), code=303)
        flash(f"已载入内置样例并整表换报：批次 #{batch.id}，{batch.row_count} 条对照。", "success")
        return redirect(url_for("records_page", replaced=batch.id), code=303)

    @app.get("/export.csv")
    def export_csv() -> Response:
        snapshot = get_repo().load_snapshot()
        rows = [
            DatumRow(
                datum_a=r.datum_a,
                datum_b=r.datum_b,
                delta_mm=r.delta_mm,
                valid_from=r.valid_from,
                valid_to=r.valid_to,
            )
            for r in snapshot.records
        ]
        csv_text = rows_to_csv(rows)
        return Response(
            csv_text,
            mimetype="text/csv; charset=utf-8",
            headers={"Content-Disposition": "attachment; filename=comparisons_current.csv"},
        )

    @app.get("/samples/<path:filename>")
    def sample_file(filename: str) -> Response:
        if not re.fullmatch(r"[A-Za-z0-9_.-]+\.csv", filename):
            return Response("bad filename", status=400)
        return send_from_directory(app.config["SAMPLE_DIR"], filename, as_attachment=True)

    # ---------------- JSON API ----------------

    @app.get("/api/health")
    def api_health() -> Any:
        repo = get_repo()
        return jsonify(
            {
                "ok": True,
                "status": "ok",
                "db_path": str(repo.path),
                "comparison_count": repo.count(),
                "unified_datum": app.config["UNIFIED_DATUM"],
                "evaluation_cache": get_cache().stats(),
            }
        )

    @app.get("/api/datums")
    def api_datums() -> Any:
        return jsonify({"ok": True, "datums": get_repo().datum_names()})

    @app.get("/api/comparisons")
    def api_comparisons() -> Any:
        snapshot = get_repo().load_snapshot()
        return jsonify(
            {
                "ok": True,
                "snapshot": batch_to_dict(snapshot.batch),
                "count": len(snapshot.records),
                "comparisons": [comparison_to_dict(r) for r in snapshot.records],
            }
        )

    @app.get("/api/batches")
    def api_batches() -> Any:
        return jsonify(
            {"ok": True, "batches": [batch_to_dict(b) for b in get_repo().list_batches(50)]}
        )

    @app.route("/api/query", methods=["GET", "POST"])
    def api_query() -> Any:
        if request.method == "POST":
            source = request.get_json(silent=True) or request.form.to_dict()
            if not source:
                source = request.args.to_dict()
        else:
            source = request.args.to_dict()
        try:
            params = extract_query_params(source)
            snapshot, plan, payload = run_query_for_params(params)
        except QueryParamError as exc:
            return jsonify({"ok": False, "error": str(exc)}), 400
        except ValueError as exc:
            return jsonify({"ok": False, "error": str(exc)}), 400
        return jsonify(
            {
                "ok": True,
                "snapshot": batch_to_dict(snapshot.batch),
                **payload,
            }
        )

    @app.post("/api/import")
    def api_import() -> Any:
        filename: Optional[str] = None
        if request.is_json:
            data = request.get_json(silent=True) or {}
            text = str(data.get("csv_text") or "")
            filename = data.get("filename") or "API JSON 导入"
        elif "csv_file" in request.files and request.files["csv_file"].filename:
            upload = request.files["csv_file"]
            text = decode_csv_bytes(upload.read())
            filename = os.path.basename(upload.filename)
        else:
            text = request.form.get("csv_text", "") or request.get_data(as_text=True)
            filename = request.form.get("source_name") or "API 文本导入"

        parsed, batch = ingest_text(text, filename)
        if batch is None:
            return (
                jsonify(
                    {
                        "ok": False,
                        "error": "CSV 校验未通过，现行对照保持不变（整表换报未执行）",
                        "errors": [e.to_dict() for e in parsed.errors],
                    }
                ),
                400,
            )
        return jsonify(
            {
                "ok": True,
                "batch": batch_to_dict(batch),
                "batch_id": batch.id,
                "row_count": batch.row_count,
                "datums": get_repo().datum_names(),
            }
        ), 201

    @app.post("/api/sample")
    def api_sample() -> Any:
        sample_path = Path(app.config["SAMPLE_CSV"])
        if not sample_path.exists():
            return jsonify({"ok": False, "error": f"样例文件不存在：{sample_path}"}), 404
        text = decode_csv_bytes(sample_path.read_bytes())
        _parsed, batch = ingest_text(text, f"内置样例：{sample_path.name}")
        if batch is None:
            return jsonify({"ok": False, "error": "内置样例校验失败"}), 500
        return jsonify(
            {"ok": True, "batch": batch_to_dict(batch), "batch_id": batch.id,
             "row_count": batch.row_count, "datums": get_repo().datum_names()}
        ), 201

    @app.errorhandler(413)
    def too_large(_err: Any) -> Response:
        return Response("上传文件超过 5 MB 限制", status=413)

    return app


def _seed_sample_if_empty(app: Flask, repo: Repository) -> None:
    """库为空且样例存在时自动载入；任何失败都不阻止应用启动。"""
    try:
        if repo.count() > 0:
            return
        sample_path = Path(app.config["SAMPLE_CSV"])
        if not sample_path.exists():
            app.logger.warning("未找到内置样例 CSV：%s", sample_path)
            return
        parsed = parse_csv_text(decode_csv_bytes(sample_path.read_bytes()))
        if not parsed.ok:
            app.logger.error(
                "内置样例校验失败，未自动载入：%s",
                "；".join(e.message for e in parsed.errors[:5]),
            )
            return
        batch = repo.replace_all(parsed.rows, filename=f"内置样例：{sample_path.name}",
                                 message="首次启动自动载入样例")
        app.logger.info("已自动载入内置样例：批次 #%s，%s 条对照", batch.id, batch.row_count)
    except Exception:  # noqa: BLE001 - 启动期播种失败不应让网页不可用
        app.logger.exception("自动载入样例失败")
