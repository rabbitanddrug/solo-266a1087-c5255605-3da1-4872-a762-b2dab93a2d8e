from __future__ import annotations

import tempfile
from pathlib import Path

import pgserver
import pytest

from app import create_app
from app.db import init_db

SEED = 24_000


@pytest.fixture(scope="session")
def pg_server():
    data_dir = Path(tempfile.mkdtemp(prefix="orders-pg-")) / "data"
    server = pgserver.get_server(data_dir, cleanup_mode="delete")
    yield server


@pytest.fixture(scope="session")
def database_url(pg_server) -> str:
    return pg_server.get_uri()


@pytest.fixture(scope="session")
def app(database_url):
    app = create_app(
        {
            "TESTING": True,
            "DATABASE_URL": database_url,
            "SEED_ORDERS": SEED,
            "APP_TIMEZONE": "Asia/Shanghai",
        }
    )
    init_db(app)
    return app


@pytest.fixture()
def client(app):
    return app.test_client()


@pytest.fixture()
def db(app):
    from app.db import connect_db

    conn = connect_db(app.config["DATABASE_URL"], app.config["APP_TIMEZONE"])
    yield conn
    conn.close()


def temp_objects(conn) -> list[str]:
    # 试跑快照与候选索引是会话级临时对象，建在临时 schema 里，
    # 用跟踪临时对象的视图检查（会话结束后它们自动消失）。
    return [
        row["relname"]
        for row in conn.execute(
            """
            SELECT relname FROM pg_class
            JOIN pg_namespace ON pg_namespace.oid = pg_class.relnamespace
            WHERE pg_namespace.nspname LIKE 'pg_temp%'
              AND relname LIKE 'trial\\_snap\\_%'
            """
        ).fetchall()
    ]
