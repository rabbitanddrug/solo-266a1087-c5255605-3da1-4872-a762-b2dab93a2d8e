"""Flask 入口：初始化数据库后启动服务。"""

from __future__ import annotations

import logging

from app import create_app
from app.db import init_db

logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")

app = create_app()
init_db(app)


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=8000, debug=False)
