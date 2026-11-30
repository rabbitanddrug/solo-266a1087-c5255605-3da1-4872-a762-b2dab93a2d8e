"""试跑：在只读快照上比较候选复合索引前后的执行计划。

一次试跑 = 一个 PostgreSQL 事务（显式 BEGIN ... ROLLBACK）：
  * REPEATABLE READ 让快照只包含试跑受理时已提交的订单，且前后两次查询
    读到的完全是同一份数据；
  * 快照表和候选索引都建在事务内，结束时统一回滚，正式订单表不受影响；
  * 任一步失败即整体回滚并向页面报错，不会留下半成品。
"""

from __future__ import annotations

import json
import time
import uuid
from dataclasses import dataclass
from datetime import datetime
from typing import Any

import psycopg
from psycopg import sql

from .db import get_db

INDEX_ORDERS: dict[str, tuple[str, ...]] = {
    "store_time": ("store_id", "created_at"),
    "time_store": ("created_at", "store_id"),
}

# 页面同一时刻只允许一个试跑，临时表名不会互相冲突。
TRIAL_LOCK_KEY = 8_154_223_067

QUERY_SQL = sql.SQL(
    """
    SELECT id, order_no, store_id, amount, status, created_at
    FROM {snapshot}
    WHERE store_id = %s
      AND created_at >= %s
      AND created_at < %s
    ORDER BY created_at DESC, id DESC
    """
)


class TrialError(Exception):
    """试跑失败；消息直接展示给值班员。"""


@dataclass(frozen=True)
class TrialResult:
    store_id: int
    store_name: str
    range_start: datetime
    range_end: datetime
    index_order: str
    index_columns: tuple[str, ...]
    snapshot_at: datetime
    snapshot_rows: int
    before: dict[str, Any]
    after: dict[str, Any]


def run_trial(
    store_id: int,
    range_start: datetime,
    range_end: datetime,
    index_order: str,
) -> TrialResult:
    if index_order not in INDEX_ORDERS:
        raise TrialError("未知的候选索引列顺序。")
    if range_start >= range_end:
        raise TrialError("时段开始必须早于结束。")

    conn = get_db()
    trial_id = uuid.uuid4()
    snapshot_table = f"trial_snap_{trial_id.hex}"
    index_name = f"{snapshot_table}_idx"

    try:
        conn.execute("BEGIN ISOLATION LEVEL REPEATABLE READ")
        try:
            locked = conn.execute(
                "SELECT pg_try_advisory_xact_lock(%s) AS locked", (TRIAL_LOCK_KEY,)
            ).fetchone()["locked"]
            if not locked:
                raise TrialError("已有试跑正在进行，请稍后再试。")

            store = conn.execute(
                "SELECT id, name FROM stores WHERE id = %s", (store_id,)
            ).fetchone()
            if store is None:
                raise TrialError("门店不存在。")

            # 快照只取受理时已提交的订单。REPEATABLE READ 的事务快照
            # 在这条查询处建立；试跑期间新提交的订单不会进来。
            conn.execute(
                sql.SQL(
                    """
                    CREATE TABLE {snapshot} AS
                    SELECT id, order_no, store_id, amount, status, created_at
                    FROM orders
                    WHERE status = 'submitted'
                      AND submitted_at IS NOT NULL
                      AND submitted_at <= now()
                    """
                ).format(snapshot=sql.Identifier(snapshot_table))
            )
            conn.execute(
                sql.SQL("ALTER TABLE {snapshot} ADD PRIMARY KEY (id)").format(
                    snapshot=sql.Identifier(snapshot_table)
                )
            )
            conn.execute(
                sql.SQL("ANALYZE {snapshot}").format(
                    snapshot=sql.Identifier(snapshot_table)
                )
            )
            snapshot = conn.execute(
                sql.SQL(
                    "SELECT count(*) AS rows, now() AS snapshot_at FROM {snapshot}"
                ).format(snapshot=sql.Identifier(snapshot_table))
            ).fetchone()
            if snapshot["rows"] == 0:
                raise TrialError("快照为空：当前没有已提交的正式订单。")

            query = QUERY_SQL.format(snapshot=sql.Identifier(snapshot_table))
            params = (store_id, range_start, range_end)

            before = _explain(conn, query, params)

            started = time.perf_counter()
            conn.execute(
                sql.SQL("CREATE INDEX {index} ON {snapshot} ({columns})").format(
                    index=sql.Identifier(index_name),
                    snapshot=sql.Identifier(snapshot_table),
                    columns=sql.SQL(", ").join(
                        sql.Identifier(col) for col in INDEX_ORDERS[index_order]
                    ),
                )
            )
            build_ms = (time.perf_counter() - started) * 1000
            conn.execute(
                sql.SQL("ANALYZE {snapshot}").format(
                    snapshot=sql.Identifier(snapshot_table)
                )
            )

            after = _explain(conn, query, params)
            after["index_build_ms"] = round(build_ms, 3)

            # 同一份快照、同一个查询，前后返回行数必须一致，否则整次试跑作废。
            if before["rows"] != after["rows"]:
                raise TrialError(
                    "加索引前后返回行数不一致"
                    f"（{before['rows']} 行 vs {after['rows']} 行），本次试跑作废。"
                )

            return TrialResult(
                store_id=store_id,
                store_name=store["name"],
                range_start=range_start,
                range_end=range_end,
                index_order=index_order,
                index_columns=INDEX_ORDERS[index_order],
                snapshot_at=snapshot["snapshot_at"],
                snapshot_rows=snapshot["rows"],
                before=before,
                after=after,
            )
        finally:
            # 无论成功还是失败都回滚：快照表、候选索引一并清理。
            conn.rollback()
    except TrialError:
        raise
    except psycopg.Error as exc:
        raise TrialError(f"数据库执行失败：{_first_line(exc)}") from exc
    except Exception as exc:  # 兜底：任何一步意外失败都按试跑失败处理
        raise TrialError(f"试跑执行失败：{exc}") from exc


def _explain(
    conn: psycopg.Connection,
    query: sql.Composable,
    params: tuple[Any, ...],
) -> dict[str, Any]:
    # EXPLAIN ANALYZE 会真实执行查询，返回行数和耗时都来自实际运行。
    row = conn.execute(
        sql.SQL("EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON) ") + query, params
    ).fetchone()
    doc = row["QUERY PLAN"]
    if isinstance(doc, str):
        doc = json.loads(doc)
    if not isinstance(doc, list) or not doc or "Plan" not in doc[0]:
        raise TrialError("无法解析查询计划。")
    entry = doc[0]
    plan = entry["Plan"]
    rows = plan.get("Actual Rows")
    if rows is None:
        raise TrialError("查询计划缺少实际返回行数。")
    try:
        execution_ms = float(entry["Execution Time"])
        planning_ms = float(entry["Planning Time"])
        total_cost = float(plan["Total Cost"])
    except (KeyError, TypeError, ValueError) as exc:
        raise TrialError(f"查询计划字段不完整：{exc}") from exc
    return {
        "rows": int(rows),
        "plan": plan,
        "plan_json": json.dumps(plan, indent=2, ensure_ascii=False),
        "execution_time_ms": round(execution_ms, 3),
        "planning_time_ms": round(planning_ms, 3),
        "total_cost": round(total_cost, 2),
        "node_types": _node_types(plan),
    }


def _node_types(plan: dict[str, Any]) -> list[str]:
    nodes: list[str] = []

    def walk(node: dict[str, Any]) -> None:
        label = node.get("Node Type", "?")
        if node.get("Index Name"):
            label = f"{label} · {node['Index Name']}"
        nodes.append(label)
        for child in node.get("Plans", []):
            walk(child)

    walk(plan)
    return nodes


def _first_line(exc: psycopg.Error) -> str:
    message = str(exc).strip()
    return message.splitlines()[0] if message else exc.__class__.__name__
