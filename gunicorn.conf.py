import os

bind = "0.0.0.0:8000"
workers = int(os.environ.get("WEB_WORKERS", "2"))
threads = 4
timeout = 120
# 试跑是单请求内的重查询，限制并发 worker 数即可；web 进程不做 DB 事务常驻。
