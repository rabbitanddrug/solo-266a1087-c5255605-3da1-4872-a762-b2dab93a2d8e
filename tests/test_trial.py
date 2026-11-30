from __future__ import annotations

from datetime import datetime, timedelta

import psycopg
import pytest

from app import trial as trial_module
from app.db import connect_db
from tests.conftest import temp_objects

START = (datetime.now() - timedelta(days=30)).strftime("%Y-%m-%dT00:00")
END = (datetime.now() - timedelta(days=20)).strftime("%Y-%m-%dT00:00")


def trial_form(**overrides):
    form = {
        "store_id": "3",
        "range_start": START,
        "range_end": END,
        "index_order": "store_time",
    }
    form.update(overrides)
    return form


def submitted_count(conn) -> int:
    return conn.execute(
        "SELECT count(*) AS n FROM orders WHERE status = 'submitted'"
    ).fetchone()["n"]


def db_of(app):
    return connect_db(app.config["DATABASE_URL"], app.config["APP_TIMEZONE"])


def test_index_page_loads(client):
    response = client.get("/")
    assert response.status_code == 200
    assert "候选复合索引试跑" in response.get_data(as_text=True)


def test_trial_shows_comparison_and_cleans_up(client, db):
    orders_before = db.execute("SELECT count(*) AS n FROM orders").fetchone()["n"]
    response = client.post("/trial", data=trial_form())
    body = response.get_data(as_text=True)

    assert response.status_code == 200
    assert "试跑失败" not in body
    assert "试跑对照" in body
    assert "两次查询均执行成功" in body
    assert "加索引前" in body and "加索引后" in body
    assert "(store_id, created_at)" in body

    # 试跑的临时表与候选索引已随事务回滚清理。
    assert temp_objects(db) == []
    # 正式订单不受影响。
    assert db.execute("SELECT count(*) AS n FROM orders").fetchone()["n"] == orders_before


def test_snapshot_contains_only_submitted_orders(client, db):
    snapshot_rows = submitted_count(db)
    response = client.post("/trial", data=trial_form())
    body = response.get_data(as_text=True)
    assert f"{snapshot_rows} 单（仅已提交）" in body


def test_snapshot_isolated_from_orders_submitted_during_trial(
    client, app, db, monkeypatch
):
    """试跑进行中提交的新订单不进入快照，两次查询仍读同一份数据。"""
    original = trial_module._explain
    calls = {"n": 0}

    def explain_with_concurrent_submit(conn, query, params):
        calls["n"] += 1
        if calls["n"] == 1:
            # 在 before 查询之后、建索引之前，通过另一条连接提交正式订单。
            other = connect_db(
                app.config["DATABASE_URL"], app.config["APP_TIMEZONE"]
            )
            try:
                other.execute(
                    """
                    INSERT INTO orders (order_no, store_id, amount, note, status,
                                        created_at, submitted_at)
                    VALUES ('SO-CONCURRENT-1', 3, 10.00, '', 'submitted',
                            now(), now())
                    """
                )
            finally:
                other.close()
        return original(conn, query, params)

    monkeypatch.setattr(trial_module, "_explain", explain_with_concurrent_submit)

    before_rows = submitted_count(db)
    response = client.post("/trial", data=trial_form())
    body = response.get_data(as_text=True)
    assert "试跑对照" in body

    check = connect_db(app.config["DATABASE_URL"], app.config["APP_TIMEZONE"])
    try:
        after_rows = submitted_count(check)
    finally:
        check.close()
    assert after_rows == before_rows + 1
    # 快照仍是受理时刻的数据。
    assert f"{before_rows} 单（仅已提交）" in body
    assert calls["n"] == 2


def test_second_query_failure_reports_error_and_cleans_up(client, db, monkeypatch):
    original = trial_module._explain
    calls = {"n": 0}

    def fail_second(conn, query, params):
        calls["n"] += 1
        if calls["n"] == 2:
            raise trial_module.TrialError("模拟加索引后查询失败")
        return original(conn, query, params)

    monkeypatch.setattr(trial_module, "_explain", fail_second)
    response = client.post("/trial", data=trial_form())
    body = response.get_data(as_text=True)

    assert response.status_code == 200
    assert "试跑失败" in body
    assert "模拟加索引后查询失败" in body
    assert "试跑对照" not in body
    assert temp_objects(db) == []


def test_database_error_during_trial_cleans_up(client, db, monkeypatch):
    original = trial_module._explain
    calls = {"n": 0}

    def fail_with_db_error(conn, query, params):
        calls["n"] += 1
        if calls["n"] == 1:
            raise psycopg.errors.UndefinedTable("模拟数据库错误")
        return original(conn, query, params)

    monkeypatch.setattr(trial_module, "_explain", fail_with_db_error)
    response = client.post("/trial", data=trial_form())
    body = response.get_data(as_text=True)
    assert "试跑失败" in body
    assert "模拟数据库错误" in body
    assert temp_objects(db) == []


def test_active_trial_lock_blocks_second_trial(client, db):
    with psycopg.connect(db.info.dsn) as lock_conn:
        lock_conn.autocommit = False
        lock_conn.execute("SELECT pg_advisory_xact_lock(%s)", (trial_module.TRIAL_LOCK_KEY,))
        response = client.post("/trial", data=trial_form())
        body = response.get_data(as_text=True)
        assert "已有试跑正在进行" in body
        assert "试跑对照" not in body
        lock_conn.rollback()
    # 锁释放后可正常试跑。
    response = client.post("/trial", data=trial_form())
    assert "试跑对照" in response.get_data(as_text=True)


def test_trial_lock_is_released_after_cleanup(client, db):
    """本场清理完成后锁随请求释放，下一场可以直接开始。"""
    response = client.post("/trial", data=trial_form())
    assert "试跑对照" in response.get_data(as_text=True)
    assert temp_objects(db) == []

    # 同一连接上锁必须已释放，否则下一场会被自己的旧锁挡住。
    leaked = db.execute(
        """
        SELECT count(*) AS n FROM pg_locks
        WHERE locktype = 'advisory'
          AND ((classid::bigint << 32) | objid::bigint) = %s
        """,
        (trial_module.TRIAL_LOCK_KEY,),
    ).fetchone()["n"]
    assert leaked == 0
    response = client.post("/trial", data=trial_form())
    assert "试跑对照" in response.get_data(as_text=True)


def test_snapshot_copy_releases_orders_lock_before_comparison(
    client, app, monkeypatch
):
    """快照复制一完成，正式订单表读锁即释放；快照之后才建索引。"""
    observed = {}
    original = trial_module._explain

    def probe_then_explain(conn, query, params):
        # 这里已进入对照阶段（快照已提交）。从另一条连接对 orders 取
        # ACCESS EXCLUSIVE 锁，应当立即成功而不是等本场试跑结束。
        other = connect_db(
            app.config["DATABASE_URL"], app.config["APP_TIMEZONE"]
        )
        try:
            with other.transaction():
                other.execute("SET LOCAL lock_timeout = '1000ms'")
                other.execute("LOCK TABLE orders IN ACCESS EXCLUSIVE MODE")
            observed["orders_lock_released"] = True
        finally:
            other.close()
        return original(conn, query, params)

    monkeypatch.setattr(trial_module, "_explain", probe_then_explain)
    response = client.post("/trial", data=trial_form())

    assert observed.get("orders_lock_released") is True
    assert "试跑对照" in response.get_data(as_text=True)


def test_maintenance_lock_blocks_snapshot_with_error(client, app):
    """维护从受理起就占着正式表：快照复制等不到锁，只报错不卡死。"""
    maintenance = connect_db(
        app.config["DATABASE_URL"], app.config["APP_TIMEZONE"]
    )
    maintenance.autocommit = False
    maintenance.execute("LOCK TABLE orders IN ACCESS EXCLUSIVE MODE")
    try:
        # orders 被维护锁住时，门店已提交数无法统计，但页面/试跑仍可继续。
        page = client.get("/")
        assert page.status_code == 200
        assert "已提交数暂不可用" in page.get_data(as_text=True)

        response = client.post("/trial", data=trial_form())
        body = response.get_data(as_text=True)
        assert response.status_code == 200
        # 维护锁阻塞了快照复制：只显示错误、不显示对照，也不无限期等待。
        assert "试跑失败" in body
        assert "维护" in body
        assert "试跑对照" not in body
        # 本场没有留下任何快照或候选索引。
        session_db = db_of(app)
        try:
            assert temp_objects(session_db) == []
        finally:
            session_db.close()
    finally:
        maintenance.rollback()
        maintenance.close()


def test_snapshot_survives_maintenance_lock_during_comparison(
    client, app, monkeypatch
):
    """快照复制完成后维护持锁，加索引与两次查询都只读本场快照。"""
    original = trial_module._explain
    calls = {"n": 0}
    maintenance = connect_db(
        app.config["DATABASE_URL"], app.config["APP_TIMEZONE"]
    )
    maintenance.autocommit = False

    def lock_after_snapshot(conn, query, params):
        calls["n"] += 1
        if calls["n"] == 1:
            # 第一次查询时快照已复制完；此刻让维护锁住正式订单表。
            maintenance.execute("LOCK TABLE orders IN ACCESS EXCLUSIVE MODE")
        return original(conn, query, params)

    monkeypatch.setattr(trial_module, "_explain", lock_after_snapshot)
    try:
        response = client.post("/trial", data=trial_form())
    finally:
        maintenance.rollback()
        maintenance.close()
    body = response.get_data(as_text=True)

    assert "试跑对照" in body
    assert "试跑失败" not in body
    assert calls["n"] == 2
    session_db = db_of(app)
    try:
        assert temp_objects(session_db) == []
    finally:
        session_db.close()


@pytest.mark.parametrize(
    "overrides, message",
    [
        ({"store_id": ""}, "请选择门店"),
        ({"store_id": "999"}, "门店不存在"),
        ({"range_start": END, "range_end": START}, "时段开始必须早于结束"),
        ({"index_order": "bogus"}, "未知的候选索引列顺序"),
        ({"range_start": ""}, "请选择时段开始"),
    ],
)
def test_invalid_input(client, overrides, message):
    response = client.post("/trial", data=trial_form(**overrides))
    body = response.get_data(as_text=True)
    assert "试跑失败" in body
    assert message in body
    assert "试跑对照" not in body


def test_both_index_orders_render(client):
    for order in ("store_time", "time_store"):
        response = client.post("/trial", data=trial_form(index_order=order))
        body = response.get_data(as_text=True)
        assert "试跑对照" in body
        cols = "(store_id, created_at)" if order == "store_time" else "(created_at, store_id)"
        assert cols in body


def test_narrow_range_uses_candidate_index(client):
    """收窄到几小时时，加索引后的计划应实际使用候选索引。"""
    day = (datetime.now() - timedelta(days=10)).strftime("%Y-%m-%d")
    form = trial_form(range_start=f"{day}T00:00", range_end=f"{day}T06:00")
    response = client.post("/trial", data=form)
    body = response.get_data(as_text=True)
    assert "试跑对照" in body
    assert "Index Scan" in body or "Bitmap Index Scan" in body
