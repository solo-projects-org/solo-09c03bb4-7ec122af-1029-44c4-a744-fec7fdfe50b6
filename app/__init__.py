"""Flask application factory: web UI and JSON API.

查询类接口只读取已发布结果表（``monthly_results`` 等），
重算事务未提交时读到的始终是上一版结果。
"""

from __future__ import annotations

import json
from typing import Any

from flask import Flask, abort, jsonify, redirect, render_template, request, url_for, flash

from . import services
from .db import connect, init_db
from .services import ValidationError


def create_app() -> Flask:
    app = Flask(__name__)
    app.config["SECRET_KEY"] = "yield-comparison-demo"

    @app.before_request
    def _ensure_schema() -> None:
        # 幂等建表，保证容器首次启动/空卷也可访问
        init_db()

    def _conn():
        return connect()

    # ------------------------------------------------------------------ pages
    @app.get("/")
    def index():
        conn = _conn()
        try:
            rows = services.list_published_months(conn)
            versions = services.list_versions(conn)
            baseline = services.get_baseline_month(conn)
            current_vid = services.current_version_id(conn)
            return render_template(
                "index.html",
                rows=rows, versions=versions,
                baseline=baseline, current_vid=current_vid,
            )
        finally:
            conn.close()

    @app.get("/months/<month>")
    def month_detail(month: str):
        conn = _conn()
        try:
            version_id = request.args.get("version_id", type=int)
            data = services.get_published_month(conn, month, version_id)
            if data is None:
                abort(404)
            return render_template("month.html", data=data)
        finally:
            conn.close()

    @app.get("/reports")
    def reports_page():
        conn = _conn()
        try:
            month = request.args.get("month") or None
            rows = services.list_raw_reports(conn, month)
            months = services.distinct_months(conn)
            baseline = services.get_baseline_month(conn)
            return render_template(
                "reports.html", rows=rows, months=months,
                selected_month=month, baseline=baseline,
            )
        finally:
            conn.close()

    @app.post("/publish")
    def publish_form():
        """网页表单发布：records 为 JSON 文本，支持批量更正。"""
        baseline_month = (request.form.get("baseline_month") or "").strip() or None
        raw_text = request.form.get("records", "").strip()
        note = request.form.get("note", "").strip()
        try:
            records = json.loads(raw_text) if raw_text else []
            if not isinstance(records, list):
                raise ValidationError("records 必须是 JSON 数组")
        except json.JSONDecodeError as exc:
            flash(f"records 不是合法 JSON：{exc}", "error")
            return redirect(url_for("reports_page"))

        conn = _conn()
        try:
            vid = services.publish(
                conn, records,
                baseline_month=baseline_month,
                note=note or "网页表单发布",
            )
            flash(f"发布成功：版本 v{vid}，更正 {len(records)} 条报数已与新结果同时生效", "ok")
        except ValidationError as exc:
            flash(f"发布失败，已回滚，沿用原数据和结果：{exc}", "error")
        finally:
            conn.close()
        return redirect(url_for("index"))

    # ------------------------------------------------------------------- API
    @app.get("/api/health")
    def health():
        return jsonify(status="ok")

    @app.get("/api/baseline")
    def api_baseline():
        conn = _conn()
        try:
            return jsonify(baseline_month=services.get_baseline_month(conn),
                           current_version_id=services.current_version_id(conn))
        finally:
            conn.close()

    @app.get("/api/results")
    def api_results():
        """直接取当前（或指定）已发布版本，不做即时计算。"""
        conn = _conn()
        try:
            version_id = request.args.get("version_id", type=int)
            rows = services.list_published_months(conn, version_id)
            return jsonify({
                "current_version_id": services.current_version_id(conn),
                "results": [dict(r) for r in rows],
            })
        finally:
            conn.close()

    @app.get("/api/results/<month>")
    def api_result_month(month: str):
        conn = _conn()
        try:
            version_id = request.args.get("version_id", type=int)
            data = services.get_published_month(conn, month, version_id)
            if data is None:
                return jsonify(error="该月份在指定版本中没有已发布结果"), 404
            return jsonify({
                "header": dict(data["header"]),
                "lines": [dict(r) for r in data["lines"]],
                "details": [dict(r) for r in data["details"]],
            })
        finally:
            conn.close()

    @app.get("/api/versions")
    def api_versions():
        conn = _conn()
        try:
            return jsonify(versions=[dict(r) for r in services.list_versions(conn)])
        finally:
            conn.close()

    @app.get("/api/reports")
    def api_reports():
        conn = _conn()
        try:
            month = request.args.get("month") or None
            return jsonify(reports=[dict(r) for r in services.list_raw_reports(conn, month)])
        finally:
            conn.close()

    @app.post("/api/publish")
    def api_publish():
        payload: Any = request.get_json(silent=True)
        if not isinstance(payload, dict):
            return jsonify(error="请求体必须是 JSON 对象"), 400
        records = payload.get("records", [])
        if not isinstance(records, list):
            return jsonify(error="records 必须是数组"), 400
        baseline_month = payload.get("baseline_month")
        note = str(payload.get("note", "API 发布"))
        conn = _conn()
        try:
            vid = services.publish(
                conn, records,
                baseline_month=baseline_month, note=note,
            )
        except ValidationError as exc:
            # 事务已回滚；明确返回旧版本仍在生效
            return jsonify(
                error=str(exc),
                rolled_back=True,
                current_version_id=services.current_version_id(conn),
            ), 400
        finally:
            conn.close()
        return jsonify(version_id=vid, corrected_count=len(records)), 201

    @app.errorhandler(404)
    def not_found(_err):
        if request.path.startswith("/api/"):
            return jsonify(error="not found"), 404
        return render_template("404.html"), 404

    return app
