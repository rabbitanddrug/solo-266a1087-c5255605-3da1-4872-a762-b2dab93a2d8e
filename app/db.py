from __future__ import annotations

import logging
import time
from pathlib import Path

import psycopg
from flask import current_app, g
from psycopg.rows import dict_row

SCHEMA_PATH = Path(__file__).with_name("schema.sql")

# 初始化时串行化，避免多个 gunicorn worker 同时建表、灌示例数据。
INIT_ADVISORY_LOCK = 7_312_004_915

STORES = [
    (1, "东湖店"),
    (2, "江汉路店"),
    (3, "光谷店"),
    (4, "汉口店"),
    (5, "汉阳店"),
    (6, "武昌店"),
    (7, "青山店"),
    (8, "洪山店"),
    (9, "硚口店"),
    (10, "江夏店"),
    (11, "东西湖店"),
    (12, "黄陂店"),
]


def connect_db(dsn: str, app_timezone: str) -> psycopg.Connection:
    # autocommit：页面上的独立语句（录单、提交）立即生效；
    # 试跑自己用显式 BEGIN / ROLLBACK 控制事务边界。
    return psycopg.connect(
        dsn,
        row_factory=dict_row,
        autocommit=True,
        options=f"-c TimeZone={app_timezone}",
    )


def get_db() -> psycopg.Connection:
    if "db" not in g:
        g.db = connect_db(
            current_app.config["DATABASE_URL"],
            current_app.config["APP_TIMEZONE"],
        )
    return g.db


def close_db(_exc: BaseException | None = None) -> None:
    conn = g.pop("db", None)
    if conn is not None:
        conn.close()


def init_app(app) -> None:
    app.teardown_appcontext(close_db)


def init_db(app) -> None:
    """建表并写入一次性的示例订单；可以安全重复执行。"""
    schema_sql = SCHEMA_PATH.read_text(encoding="utf-8")
    attempts = 60
    for attempt in range(1, attempts + 1):
        try:
            conn = connect_db(
                app.config["DATABASE_URL"], app.config["APP_TIMEZONE"]
            )
            try:
                with conn.transaction():
                    conn.execute(
                        "SELECT pg_advisory_xact_lock(%s)", (INIT_ADVISORY_LOCK,)
                    )
                    conn.execute(schema_sql)
                    _seed(conn, int(app.config["SEED_ORDERS"]))
            finally:
                conn.close()
            return
        except psycopg.OperationalError:
            if attempt == attempts:
                raise
            logging.getLogger(__name__).warning(
                "PostgreSQL 尚未就绪，2 秒后重试（%s/%s）", attempt, attempts
            )
            time.sleep(2)


def _seed(conn: psycopg.Connection, requested_orders: int) -> None:
    with conn.cursor() as cur:
        cur.executemany(
            """
            INSERT INTO stores (id, name) VALUES (%s, %s)
            ON CONFLICT (id) DO UPDATE SET name = EXCLUDED.name
            """,
            STORES,
        )

    existing = conn.execute("SELECT count(*) AS n FROM orders").fetchone()["n"]
    missing = max(requested_orders - existing, 0)
    if missing == 0:
        return

    # 示例订单覆盖最近 180 天：约 91% 已提交、6% 草稿、3% 已取消。
    # 已提交订单的 submitted_at 一定早于当前时间。
    conn.execute("SELECT setseed(0.42)")
    conn.execute(
        """
        WITH base AS (
            SELECT g,
                   now() - interval '10 minutes'
                       - (random() * interval '180 days') AS created_at,
                   random() AS r_status,
                   random() AS r_amount,
                   random() AS r_note,
                   random() AS r_submit
            FROM generate_series(1, %s) AS g
        ),
        typed AS (
            SELECT *,
                   CASE
                       WHEN r_status < 0.06 THEN 'draft'
                       WHEN r_status < 0.09 THEN 'cancelled'
                       ELSE 'submitted'
                   END AS status
            FROM base
        )
        INSERT INTO orders (
            order_no, store_id, amount, note, status, created_at, submitted_at
        )
        SELECT 'SO' || lpad(nextval('order_no_seq')::text, 8, '0'),
               1 + floor(random() * 12)::int,
               round((30 + r_amount * 470)::numeric, 2),
               (ARRAY['', '加急配送', '客户要求发票', '门口自提', '电话确认后发货'])
                   [1 + floor(r_note * 5)::int],
               status,
               created_at,
               CASE WHEN status = 'submitted'
                    THEN created_at + (r_submit * interval '5 minutes')
                    ELSE NULL
               END
        FROM typed
        """,
        (missing,),
    )
    conn.execute("ANALYZE orders")
