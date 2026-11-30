# 订单库 · 按门店和时段查单的复合索引试跑台

为「按门店 + 时段查单」挑选复合索引的列顺序。值班员在网页上选门店、时段和候选列顺序，
对照**同一份已提交订单快照**上加索引前后的真实执行计划与返回行数。

## 快速开始

```bash
docker compose up --build
```

打开 <http://localhost:8000>。首次启动会自动建表并灌入 6 万条示例订单（约 9 成为已提交状态），
`db` 容器健康检查通过后才启动 Web 服务。

停止并清空数据：

```bash
docker compose down -v
```

可调环境变量（可写在 `.env`，参考 `.env.example`）：

| 变量 | 默认值 | 说明 |
| --- | --- | --- |
| `SEED_ORDERS` | `60000` | 示例订单总数（仅首次初始化时写入） |
| `APP_TIMEZONE` | `Asia/Shanghai` | 页面展示和时段输入的时区 |
| `WEB_WORKERS` | `2` | gunicorn worker 数 |

## 试跑做了什么

一次试跑分两步，中间只隔一次提交：

1. **复制快照**：`BEGIN ISOLATION LEVEL REPEATABLE READ` 后执行
   `CREATE TEMP TABLE trial_snap_<uuid> AS SELECT ... FROM orders WHERE status = 'submitted'`，
   快照只含受理时已提交的订单（全部门店，不受所选门店限制），随后立即 `COMMIT`；
2. **对照查询**：只在本次连接可见的临时表上加主键、`ANALYZE`，执行**加索引前**的
   `EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON)`，再在快照上按所选列顺序 `CREATE INDEX`
   并 `ANALYZE`，重复同一查询得到**加索引后**的计划与行数；
3. 两次返回行数必须一致，否则判定试跑失败；
4. 无论成功或任何一步报错，都只展示错误、不展示对照，并清理本场快照与候选索引；
   下一场重新复制快照。

要点：

- **快照复制完成即释放正式订单表锁**：读取 `orders` 的 `ACCESS SHARE` 锁随第 1 步的提交释放，
  运维对正式订单表的独占维护不必再等整场试跑；后续建索引和两次查询只碰临时表，
  维护即使一直持锁也不影响试跑完成；
- 两次查询读取的是同一份完整快照、同一时段边界，返回行数一致是展示对照的前提；
  试跑期间新提交的订单写入 `orders`，不会进入已受理快照；
- 候选索引只建在 `trial_snap_*` 临时表上，`orders` 正式表不会被加索引；
- 维护从受理起就占着 `orders`：复制快照等锁最多 `SNAPSHOT_LOCK_TIMEOUT_MS`（2 秒），
  等不到就报“正式订单表正在维护”，页面不会无限期卡住；此时试跑页的门店已提交数
  也可能显示“暂不可用”，但页面本身照常加载；
- 试跑用会话级 advisory lock 串行化，锁一直持有到本场快照和候选索引清理完毕，
  清理完成前再次点试跑会直接提示已有试跑。

## 页面

- **索引试跑** `/`：选门店、时段、候选列顺序 `(store_id, created_at)` 或 `(created_at, store_id)`，
  展示两栏对照：返回行数、执行/规划耗时、计划总成本、索引构建耗时、节点树和完整 JSON 计划。
- **正式订单** `/orders`：录入草稿 / 直接提交，草稿可补提交。

## 本地开发与测试

```bash
python -m venv .venv && . .venv/bin/activate
pip install -r requirements-dev.txt
pytest -q
```

测试用 `pgserver` 在临时目录拉起一个本地 PostgreSQL，不需要 Docker。

不使用 Docker 运行（需自备 PostgreSQL，并设置 `DATABASE_URL`）：

```bash
pip install -r requirements.txt
export DATABASE_URL=postgresql://orders:orders@localhost:5432/orders
python run.py
```

## 结构

```
app/
  __init__.py      Flask 应用工厂与模板过滤器
  db.py            连接、建表、示例数据初始化
  schema.sql       门店 / 正式订单表
  orders.py        正式订单录入、提交
  trial.py         快照复制（提交即释放正式表锁）+ 临时表上候选索引与两次 EXPLAIN
  views.py         页面路由
  templates/       试跑页、订单页
  static/style.css
tests/             pytest（含并发提交隔离、失败清理、锁冲突与维护共存等用例）
docker-compose.yml / Dockerfile / gunicorn.conf.py
```
