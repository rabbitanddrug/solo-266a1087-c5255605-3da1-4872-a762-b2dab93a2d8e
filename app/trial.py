"""试跑：在只读快照上比较候选复合索引前后的执行计划。

一次试跑分两步，中间只隔着一次提交：

1. 快照阶段：`BEGIN ISOLATION LEVEL REPEATABLE READ` 后把受理时刻的已提交订单
   复制到会话级临时表 `trial_snap_*`，随即 `COMMIT`。提交后正式订单表 `orders`
   上的 ACCESS SHARE 锁立即释放，运维对正式表的独占维护不必再等整场试跑。
2. 对照阶段：只在临时表上建候选索引、执行加索引前后的两次真实查询。临时表
   只有本连接可见、且全程不被修改，因此两次查询读到的是受理时同一份完整快照，
   试跑期间正式订单表上新增/提交的订单不会混进来。

本场试跑用会话级 advisory lock 串行化；锁一直持有到本场快照和候选索引清理
完毕，所以清理完成前再次点试跑会直接提示已有试跑。任一步失败都只报错，并在
`finally` 中清理本场临时表和候选索引；下一场会重新复制快照。
"""

from __future__ import annotations

import json
import logging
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

# 复制快照要读正式订单表；若维护正持有冲突锁，最多等这么久就报错，
# 不让页面无限期卡住。正常复制快照不涉及等锁，不受此限制。
SNAPSHOT_LOCK_TIMEOUT_MS = 2_000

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
    lock_held = False

    try:
        # 会话级锁：跨过下面的提交一直持有，直到本场清理结束。
        lock_held = conn.execute(
            "SELECT pg_try_advisory_lock(%s) AS locked", (TRIAL_LOCK_KEY,)
        ).fetchone()["locked"]
        if not lock_held:
            raise TrialError("已有试跑正在进行，请稍后再试。")

        snapshot = _copy_snapshot(conn, snapshot_table, store_id)
        # 到这里快照已提交：orders 表上的读锁已释放，维护不再被本场试跑挡住。
        # 后续只在临时表上操作，临时表在本连接内不会被别的会话看到或修改。

        _prepare_snapshot(conn, snapshot_table)
        snapshot_rows = _snapshot_rows(conn, snapshot_table)
        if snapshot_rows == 0:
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
            store_name=snapshot["store_name"],
            range_start=range_start,
            range_end=range_end,
            index_order=index_order,
            index_columns=INDEX_ORDERS[index_order],
            snapshot_at=snapshot["snapshot_at"],
            snapshot_rows=snapshot_rows,
            before=before,
            after=after,
        )
    except TrialError:
        raise
    except psycopg.errors.LockNotAvailable as exc:
        raise TrialError(
            "正式订单表正在维护，暂时无法复制快照，请稍后再试。"
        ) from exc
    except psycopg.Error as exc:
        raise TrialError(f"数据库执行失败：{_first_line(exc)}") from exc
    except Exception as exc:  # 兜底：任何一步意外失败都按试跑失败处理
        raise TrialError(f"试跑执行失败：{exc}") from exc
    finally:
        # 先清理本场快照和候选索引，再释放 advisory lock：
        # 清理完成前再次点试跑会直接得到“已有试跑”的提示。
        try:
            if lock_held:
                _drop_snapshot(conn, snapshot_table)
        finally:
            _release_trial_lock(conn, lock_held)


def _copy_snapshot(
    conn: psycopg.Connection, snapshot_table: str, store_id: int
) -> dict[str, Any]:
    """在 REPEATABLE READ 事务里复制受理时刻的已提交订单，并立即提交。

    提交是这里的重点：快照复制一完成就释放 `orders` 上的 ACCESS SHARE 锁，
    后续建索引、跑查询都不会再挡住正式表的独占维护。
    """
    conn.execute("BEGIN ISOLATION LEVEL REPEATABLE READ")
    try:
        # 只在拿不到共享锁时生效；正常复制快照不会等待。
        conn.execute(f"SET LOCAL lock_timeout = '{SNAPSHOT_LOCK_TIMEOUT_MS}ms'")

        # now() 是事务开始时间，也就是本次试跑受理时刻。
        snapshot_at = conn.execute("SELECT now() AS snapshot_at").fetchone()[
            "snapshot_at"
        ]
        store = conn.execute(
            "SELECT id, name FROM stores WHERE id = %s", (store_id,)
        ).fetchone()
        if store is None:
            raise TrialError("门店不存在。")

        # 快照包含受理时全部门店、全部已提交的正式订单；不受所选门店限制。
        conn.execute(
            sql.SQL(
                """
                CREATE TEMP TABLE {snapshot} AS
                SELECT id, order_no, store_id, amount, status, created_at
                FROM orders
                WHERE status = 'submitted'
                  AND submitted_at IS NOT NULL
                  AND submitted_at <= now()
                """
            ).format(snapshot=sql.Identifier(snapshot_table))
        )
        conn.execute("COMMIT")
    except BaseException:
        try:
            conn.execute("ROLLBACK")
        except psycopg.Error:
            pass
        raise
    return {"store_name": store["name"], "snapshot_at": snapshot_at}


def _prepare_snapshot(conn: psycopg.Connection, snapshot_table: str) -> None:
    # 与原先一致：先给快照加主键并统计，再比较候选索引前后的计划。
    conn.execute(
        sql.SQL("ALTER TABLE {snapshot} ADD PRIMARY KEY (id)").format(
            snapshot=sql.Identifier(snapshot_table)
        )
    )
    conn.execute(
        sql.SQL("ANALYZE {snapshot}").format(snapshot=sql.Identifier(snapshot_table))
    )


def _snapshot_rows(conn: psycopg.Connection, snapshot_table: str) -> int:
    return conn.execute(
        sql.SQL("SELECT count(*) AS rows FROM {snapshot}").format(
            snapshot=sql.Identifier(snapshot_table)
        )
    ).fetchone()["rows"]


def _drop_snapshot(conn: psycopg.Connection, snapshot_table: str) -> None:
    """清理本场临时表和候选索引；失败时连接关闭也会兜底清掉临时对象。"""
    try:
        conn.execute(
            sql.SQL("DROP TABLE IF EXISTS {snapshot}").format(
                snapshot=sql.Identifier(snapshot_table)
            )
        )
    except Exception as exc:  # 清理失败不应覆盖真正的试跑错误
        logging.getLogger(__name__).warning(
            "清理试跑快照 %s 失败：%s", snapshot_table, exc
        )


def _release_trial_lock(conn: psycopg.Connection, held: bool) -> None:
    if not held:
        return
    try:
        conn.execute("SELECT pg_advisory_unlock(%s)", (TRIAL_LOCK_KEY,))
    except Exception as exc:  # 连接关闭时 PostgreSQL 也会释放会话锁
        logging.getLogger(__name__).warning("释放试跑锁失败：%s", exc)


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
