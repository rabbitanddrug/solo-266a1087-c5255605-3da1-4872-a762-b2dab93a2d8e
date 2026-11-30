"""正式订单：列表、录入草稿、提交。

试跑期间这些操作照常写入 orders 表；试跑读取的是事务内的只读快照，
因此互不影响，候选索引也永远不会建在 orders 表上。
"""

from __future__ import annotations

import math

import psycopg

from .db import get_db

PAGE_SIZE = 25

# 统计门店已提交订单数要扫正式订单表。正式表做独占维护时不能让页面无限期等锁，
# 短暂等不到就放弃统计，页面照常渲染试跑表单。
COUNT_LOCK_TIMEOUT_MS = 1_500


class OrderError(Exception):
    """订单操作失败；消息直接展示给值班员。"""


def list_stores() -> list[dict]:
    return get_db().execute("SELECT id, name FROM stores ORDER BY id").fetchall()


def submitted_counts() -> dict[int, int] | None:
    """各门店已提交订单数；正式订单表被独占维护锁住时返回 None。"""
    conn = get_db()
    try:
        with conn.transaction():
            conn.execute(f"SET LOCAL lock_timeout = '{COUNT_LOCK_TIMEOUT_MS}ms'")
            rows = conn.execute(
                """
                SELECT store_id, count(*) AS n
                FROM orders
                WHERE status = 'submitted'
                GROUP BY store_id
                """
            ).fetchall()
    except psycopg.errors.LockNotAvailable:
        return None
    return {row["store_id"]: row["n"] for row in rows}


def list_orders(page: int = 1) -> dict:
    conn = get_db()
    page = max(page, 1)
    total = conn.execute("SELECT count(*) AS n FROM orders").fetchone()["n"]
    pages = max((total + PAGE_SIZE - 1) // PAGE_SIZE, 1)
    page = min(page, pages)
    rows = conn.execute(
        """
        SELECT o.id, o.order_no, o.store_id, s.name AS store_name, o.amount,
               o.note, o.status, o.created_at, o.submitted_at
        FROM orders o
        JOIN stores s ON s.id = o.store_id
        ORDER BY o.id DESC
        LIMIT %s OFFSET %s
        """,
        (PAGE_SIZE, (page - 1) * PAGE_SIZE),
    ).fetchall()
    return {"rows": rows, "page": page, "pages": pages, "total": total}


def create_order(store_id: int, amount: str, note: str, submit: bool) -> dict:
    conn = get_db()
    try:
        amount_value = float(amount)
    except (TypeError, ValueError):
        raise OrderError("金额格式不正确。") from None
    if not math.isfinite(amount_value):
        raise OrderError("金额格式不正确。")
    if amount_value <= 0:
        raise OrderError("金额必须大于 0。")
    if amount_value > 1_000_000:
        raise OrderError("金额超出演示范围（不超过 1,000,000）。")
    note = (note or "").strip()[:200]

    try:
        with conn.transaction():
            store = conn.execute(
                "SELECT id FROM stores WHERE id = %s", (store_id,)
            ).fetchone()
            if store is None:
                raise OrderError("门店不存在。")

            # 先用占位单号插入，再在同一事务里换成顺序单号，
            # 避免并发录单争抢唯一单号。
            row = conn.execute(
                """
                INSERT INTO orders (order_no, store_id, amount, note, status)
                VALUES ('TMP-' || gen_random_uuid(), %s, %s, %s, 'draft')
                RETURNING id
                """,
                (store_id, round(amount_value, 2), note),
            ).fetchone()
            conn.execute(
                """
                UPDATE orders
                SET order_no = 'SO' || lpad(nextval('order_no_seq')::text, 8, '0')
                WHERE id = %s
                """,
                (row["id"],),
            )
            if submit:
                _submit(conn, row["id"])
            return conn.execute(
                "SELECT id, order_no, status FROM orders WHERE id = %s", (row["id"],)
            ).fetchone()
    except psycopg.Error as exc:
        raise OrderError(f"数据库执行失败：{_first_line(exc)}") from exc


def submit_order(order_id: int) -> dict:
    conn = get_db()
    try:
        with conn.transaction():
            return _submit(conn, order_id)
    except psycopg.Error as exc:
        raise OrderError(f"数据库执行失败：{_first_line(exc)}") from exc


def _submit(conn: psycopg.Connection, order_id: int) -> dict:
    order = conn.execute(
        "SELECT id, status FROM orders WHERE id = %s", (order_id,)
    ).fetchone()
    if order is None:
        raise OrderError("订单不存在。")
    if order["status"] != "draft":
        raise OrderError("只有草稿订单可以提交。")
    # submitted_at 取数据库当前时间；试跑快照只读取已提交订单。
    return conn.execute(
        """
        UPDATE orders
        SET status = 'submitted', submitted_at = now()
        WHERE id = %s
        RETURNING id, order_no, status, submitted_at
        """,
        (order_id,),
    ).fetchone()


def _first_line(exc: psycopg.Error) -> str:
    message = str(exc).strip()
    return message.splitlines()[0] if message else exc.__class__.__name__
