-- 订单库演示 schema：门店与正式订单。
-- 试跑用的快照表（trial_snap_*）和候选索引（*_idx）在试跑事务里动态创建，
-- 事务结束时回滚清理，不在此文件中定义。

CREATE SEQUENCE IF NOT EXISTS order_no_seq;

CREATE TABLE IF NOT EXISTS stores (
    id          integer PRIMARY KEY,
    name        text NOT NULL UNIQUE
);

CREATE TABLE IF NOT EXISTS orders (
    id            bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    order_no      text NOT NULL UNIQUE,
    store_id      integer NOT NULL REFERENCES stores (id),
    amount        numeric(12, 2) NOT NULL CHECK (amount > 0),
    note          text NOT NULL DEFAULT '',
    status        text NOT NULL CHECK (status IN ('draft', 'submitted', 'cancelled')),
    created_at    timestamptz NOT NULL DEFAULT now(),
    submitted_at  timestamptz,
    CONSTRAINT orders_submitted_at_required
        CHECK ((status = 'submitted') = (submitted_at IS NOT NULL))
);

-- 正式订单列表按 id 倒序展示；与试跑候选索引无关。
CREATE INDEX IF NOT EXISTS orders_recent_idx ON orders (id DESC);
