from __future__ import annotations

import os

from flask import Flask

from . import db, views


def create_app(config: dict | None = None) -> Flask:
    app = Flask(__name__, instance_relative_config=False)
    app.config.update(
        DATABASE_URL=os.environ.get(
            "DATABASE_URL", "postgresql://orders:orders@localhost:5432/orders"
        ),
        APP_TIMEZONE=os.environ.get("APP_TIMEZONE", "Asia/Shanghai"),
        SEED_ORDERS=int(os.environ.get("SEED_ORDERS", "60000")),
        MAX_CONTENT_LENGTH=1024 * 1024,
        SECRET_KEY=os.environ.get("SECRET_KEY", "orders-index-trial-dev"),
    )
    if config:
        app.config.update(config)

    db.init_app(app)
    app.register_blueprint(views.bp)
    app.add_template_filter(_fmt_dt, "dt")
    app.add_template_filter(_fmt_ms, "ms")
    app.add_template_filter(_fmt_plan_metrics, "plan_metrics")

    return app


def _fmt_dt(value, pattern: str = "%Y-%m-%d %H:%M:%S") -> str:
    if value is None:
        return "—"
    return value.strftime(pattern)


def _fmt_ms(value) -> str:
    if value is None:
        return "—"
    return f"{float(value):.3f}"


def _fmt_plan_metrics(plan: dict) -> list[tuple[str, str]]:
    """把执行计划里的核心指标整理成页面表格行。"""
    rows: list[tuple[str, str]] = []
    rows.append(("顶层节点", plan.get("Node Type", "—")))
    if "Index Name" in plan:
        rows.append(("索引", plan["Index Name"]))
    if "Relation Name" in plan:
        rows.append(("关系", plan["Relation Name"]))
    rows.append(("计划行数", str(plan.get("Plan Rows", "—"))))
    rows.append(("实际行数", str(plan.get("Actual Rows", "—"))))
    rows.append(("总成本", f'{float(plan.get("Total Cost", 0)):.2f}'))
    if "Actual Total Time" in plan:
        rows.append(("节点实际耗时", f'{float(plan["Actual Total Time"]):.3f} ms'))
    if "Shared Hit Blocks" in plan:
        rows.append(
            (
                "共享块命中/读取",
                f'{plan.get("Shared Hit Blocks", 0)} / {plan.get("Shared Read Blocks", 0)}',
            )
        )
    return rows
