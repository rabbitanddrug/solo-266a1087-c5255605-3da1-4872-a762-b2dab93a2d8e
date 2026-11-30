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
    return [
        row["name"]
        for row in conn.execute(
            """
            SELECT relname AS name FROM pg_class
            WHERE relname LIKE 'trial\\_snap\\_%'
            UNION ALL
            SELECT indexname AS name FROM pg_indexes
            WHERE indexname LIKE 'trial\\_snap\\_%'
            """
        ).fetchall()
    ]
