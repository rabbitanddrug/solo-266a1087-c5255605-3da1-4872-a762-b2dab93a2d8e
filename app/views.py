"""页面路由：索引试跑页 + 正式订单录入/提交。"""

from __future__ import annotations

from datetime import datetime, timedelta

from flask import Blueprint, current_app, flash, redirect, render_template, request, url_for
from zoneinfo import ZoneInfo

from .orders import (
    OrderError,
    create_order,
    list_orders,
    list_stores,
    submit_order,
    submitted_counts,
)
from .trial import INDEX_ORDERS, TrialError, run_trial

bp = Blueprint("web", __name__)


def _local_tz() -> ZoneInfo:
    return ZoneInfo(current_app.config["APP_TIMEZONE"])


def _parse_local(value: str | None, name: str) -> datetime:
    """把 <input type="datetime-local"> 的值解析为站点时区的时间。"""
    if not value:
        raise TrialError(f"请选择{name}。")
    try:
        naive = datetime.fromisoformat(value)
    except ValueError:
        raise TrialError(f"{name}格式不正确。") from None
    if naive.tzinfo is not None:
        naive = naive.replace(tzinfo=None)
    return naive.replace(tzinfo=_local_tz())


def _default_range() -> tuple[datetime, datetime]:
    end = datetime.now(_local_tz()).replace(minute=0, second=0, microsecond=0)
    return end - timedelta(days=7), end


def _trial_form_defaults() -> dict:
    start, end = _default_range()
    return {
        "store_id": "",
        "range_start": start.strftime("%Y-%m-%dT%H:%M"),
        "range_end": end.strftime("%Y-%m-%dT%H:%M"),
        "index_order": "store_time",
    }


def _stores_with_counts() -> list[dict]:
    rows = list_stores()
    # 正式订单表被维护锁住时 counts 为 None：页面仍可加载、可提交试跑，
    # 由试跑自己决定是拿到快照还是给出维护中的错误。
    counts = submitted_counts()
    for row in rows:
        row["submitted_orders"] = (
            None if counts is None else counts.get(row["id"], 0)
        )
    return rows


def _render_trial(form: dict, result=None, error: str | None = None):
    return render_template(
        "index.html",
        stores=_stores_with_counts(),
        form=form,
        index_orders=INDEX_ORDERS,
        result=result,
        error=error,
    )


@bp.get("/")
def index():
    return _render_trial(_trial_form_defaults())


@bp.post("/trial")
def trial():
    form = {
        "store_id": request.form.get("store_id", "").strip(),
        "range_start": request.form.get("range_start", "").strip(),
        "range_end": request.form.get("range_end", "").strip(),
        "index_order": request.form.get("index_order", "store_time").strip(),
    }
    try:
        if not form["store_id"].isdigit():
            raise TrialError("请选择门店。")
        range_start = _parse_local(form["range_start"], "时段开始")
        range_end = _parse_local(form["range_end"], "时段结束")
        if range_start >= range_end:
            raise TrialError("时段开始必须早于结束。")
        result = run_trial(
            int(form["store_id"]), range_start, range_end, form["index_order"]
        )
    except TrialError as exc:
        # 任一步失败：只展示错误，不展示任何对照数据。
        return _render_trial(form, error=str(exc))
    return _render_trial(form, result=result)


def _render_orders(form: dict, error: str | None = None, status: int = 200):
    return (
        render_template(
            "orders.html",
            stores=list_stores(),
            data=list_orders(1),
            form=form,
            error=error,
        ),
        status,
    )


@bp.get("/orders")
def orders_page():
    page = request.args.get("page", "1")
    data = list_orders(int(page) if page.isdigit() else 1)
    return render_template(
        "orders.html",
        stores=list_stores(),
        data=data,
        form={"store_id": "", "amount": "", "note": ""},
        error=None,
    )


@bp.post("/orders")
def create_order_view():
    form = {
        "store_id": request.form.get("store_id", "").strip(),
        "amount": request.form.get("amount", "").strip(),
        "note": request.form.get("note", "").strip(),
    }
    submit = request.form.get("action") == "submit"
    try:
        if not form["store_id"].isdigit():
            raise OrderError("请选择门店。")
        created = create_order(
            int(form["store_id"]), form["amount"], form["note"], submit
        )
    except OrderError as exc:
        return _render_orders(form, error=str(exc), status=400)
    flash(
        f"已{'录入并提交' if submit else '保存草稿'}：{created['order_no']}",
        "success",
    )
    return redirect(url_for("web.orders_page"))


@bp.post("/orders/<int:order_id>/submit")
def submit_order_view(order_id: int):
    try:
        order = submit_order(order_id)
        flash(f"已提交：{order['order_no']}", "success")
    except OrderError as exc:
        flash(str(exc), "error")
    return redirect(url_for("web.orders_page"))
