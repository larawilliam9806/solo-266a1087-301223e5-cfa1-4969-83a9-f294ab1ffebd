"""HTTP 路由：网页 + JSON API。"""
from __future__ import annotations

from flask import Blueprint, current_app, jsonify, render_template, request

bp = Blueprint("main", __name__)


def _center():
    return current_app.extensions["alert_center"]


def _json_body() -> dict:
    return request.get_json(silent=True) or {}


@bp.get("/")
def index():
    return render_template("index.html")


@bp.get("/api/state")
def state():
    return jsonify(_center().snapshot())


@bp.post("/api/fault")
def report_fault():
    service = _json_body().get("service", "")
    result = _center().report_fault(service)
    return jsonify(result), 200 if result.get("ok") else 400


@bp.post("/api/recovery")
def report_recovery():
    service = _json_body().get("service", "")
    result = _center().report_recovery(service)
    return jsonify(result), 200 if result.get("ok") else 400


@bp.post("/api/table/submit")
def submit_table():
    body = _json_body()
    text = body.get("text")
    if text is None:  # 兼容直接 POST 纯文本
        text = request.get_data(as_text=True)
    result = _center().submit_table(text or "")
    return jsonify(result), 200 if result.get("ok") else 400


@bp.post("/api/table/confirm")
def confirm_table():
    result = _center().confirm_table()
    return jsonify(result), 200 if result.get("ok") else 400


@bp.post("/api/table/discard")
def discard_table():
    return jsonify(_center().discard_pending_table())


@bp.post("/api/inbox/clear")
def clear_inbox():
    return jsonify(_center().clear_inbox())


@bp.get("/api/history")
def history():
    """交班回查：以受理时的快照为准，可按 ?service=xxx 查某服务的故障 episode。"""
    service = request.args.get("service")
    return jsonify(_center().query_history(service))


@bp.post("/api/reset")
def reset():
    _center().reset()
    return jsonify({"ok": True})
