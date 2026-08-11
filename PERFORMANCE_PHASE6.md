# Phase 6: PostgreSQL 应用级连接复用

## 结论

本轮已实现并上线 PostgreSQL 进程内连接池，但真实线上数据给出两个不同结论：

1. 无竞争时连接复用有效。warm `/api/bootstrap` 的 `db_acquisition_ms` 从 Phase 5B 的约 769ms 降到 42.867ms；最新实例的连续 health 请求为 0.026-0.045ms。
2. 管理后台一次会并发预取多条 API，而本轮批准的 `max_size=2` 会让多余请求排队。真实管理员页的 `/api/v1/admin/dashboard` 和 `/api/v1/admin/users` 分别出现 2333.788ms 和 2531.174ms 的 `db_acquisition_ms`。

因此没有扩大 pool，也没有继续下一轮优化。当前实现正确地复用连接，但不能把它宣称为管理员页面整体性能提升；后续是否保留该上限、回退本轮改动，或先处理前端请求扇出，需要单独批准。

## 审计结果

- 旧路径：`backend/catti_api/db_compat.py` 的每次 PostgreSQL `create_database_connection()` 都执行一次 `psycopg.connect()`；`close()` 物理关闭连接。
- Web 请求：`backend/app.py:connect()` 记录 `db_acquisition_ms`，业务调用方普遍使用 `try/finally: connection.close()`。
- Embedded worker：同一 Render Web process 中由 `asyncio.to_thread()` 执行 `backend.worker.run_once()`；worker 主连接会覆盖 task 生命周期，heartbeat 与 lease guard 各自另借连接。因此 pool 中的 borrower 仍互相独占，不能共享裸连接。
- Alembic：`backend/alembic/env.py` 保持 SQLAlchemy `NullPool` 和独立连接，未接入应用 pool。
- Session advisory lock：仅由 PostgreSQL 初始化路径显式 acquire/release；归还 pool 前仍先 release，未改变 lock 生命周期。
- 未发现 `LISTEN`、`SET SESSION/ROLE`、临时表或其他依赖 session 状态的业务 SQL。

## 实现

- 新依赖：`psycopg_pool>=3.2,<4.0`；Render 实际安装 `psycopg_pool 3.3.1`。
- PostgreSQL 专用、进程内、懒创建的 `psycopg_pool.ConnectionPool`：`min_size=1`、`max_size=2`、一个 pool maintenance worker、10 秒 checkout timeout。
- SQLite 路径保持 `sqlite3.connect()`、`row_factory` 和 foreign-key pragma，不会创建 pool。
- 每次 `connect()` 从 pool 借一条连接，`PostgresConnection.close()` 归还该 borrower；关闭后的 wrapper 不能再次执行 SQL，避免同一裸连接被复用者并发使用。
- 归还前显式 rollback 未完成事务，保留旧的“close 丢弃未提交工作”语义；失效连接仍交给 `psycopg_pool` 检测并建立替代连接。
- FastAPI shutdown 会在 embedded worker 停止流程后关闭当前进程 pool。

初版上线后，`psycopg_pool` 会对每个普通只读事务输出 `rolling back returned connection` warning，且 warning 带连接描述。已用第二个小提交改为归还前显式 rollback；最新部署后的日志检索未再出现该 warning。

## 回归

新增 `tests/test_postgres_connection_pool.py`，覆盖：

- 连续 borrower 复用同一已归还连接；
- 两个并发 borrower 获得不同连接；
- pool 满时不会共享正在使用的连接；
- broken connection 被丢弃，下一次 borrower 使用新连接；
- rollback 后下一个 borrower 不受污染；
- SQLite 不创建 PostgreSQL pool；
- pool 配置为 1/2 和单一 maintenance worker。

验证结果：

- 定向 pool、PostgreSQL 初始化锁和 worker 回归：`93 passed`；
- 全量 Python 回归：`212 passed, 2 skipped`；
- Python compile check：通过；
- 前端 lint：通过；
- 前端 build + Node tests：`82 passed`。

## 部署

| 项目 | 值 |
| --- | --- |
| 初始代码提交 | `048111a959202cd9ac435084b5544f3519f2b653` - Add PostgreSQL application connection pooling |
| 安全修正提交 | `348e39acc52606d03784718a032e0d27faf2ddda` - Reset pooled PostgreSQL connections before return |
| 最新 Render deploy | `dep-d9tgsv9srm7s73afe9j0` |
| Deploy started | 2026-08-11T11:58:53Z |
| Deploy live | 2026-08-11T12:01:29Z |
| 服务 | `catti-api`，Render Singapore，单实例 Free |
| 数据库链路 | Supavisor Session Pooler；未改为 Transaction Pooler |

## 线上数据

所有数值均来自 `web_request_performance`；未记录 token、用户资料、SQL 参数或正文。

| 场景 / API | total_ms | db_acquisition_ms | db_query_ms | SQL | 说明 |
| --- | ---: | ---: | ---: | ---: | --- |
| Phase 5B baseline `/api/bootstrap` | 2981.422 | 769.127 | 2142.246 | 26 | warm Auth 单请求样本 |
| Phase 6 warm `/api/bootstrap` | 2422.842 | 42.867 | 2101.351 | 26 | 低竞争、Auth cache hit |
| Phase 6 latest `/api/bootstrap` | 2964.398 | 445.606 | 2315.983 | 26 | 页面初始化时与其它请求并发 |
| Phase 5B baseline `/api/v1/admin/dashboard` | 4605.116 | 1184.449 | 1092.351 | 10 | cold Auth 单请求样本 |
| Phase 6 admin prefetch `/api/v1/admin/dashboard` | 5416.239 | 2333.788 | 881.737 | 10 | 多接口同时预取，不能与单请求直接归因比较 |
| Phase 5B baseline `/api/v1/admin/users` | 2725.789 | 1128.313 | 984.276 | 12 | cold Auth 单请求样本 |
| Phase 6 admin prefetch `/api/v1/admin/users` | 5600.513 | 2531.174 | 1025.286 | 12 | 多接口同时预取，pool 排队 |

最新部署后的 5 次顺序 `/api/v1/health` 全部为 HTTP 200：

| server total_ms | db_acquisition_ms | db_query_ms |
| ---: | ---: | ---: |
| 257.834 | 0.026 | 127.874 |
| 226.873 | 0.032 | 112.645 |
| 193.076 | 0.027 | 128.012 |
| 193.330 | 0.045 | 127.716 |
| 170.239 | 0.039 | 112.671 |

客户端到 Render 的对应总往返为 570.4、338.8、378.3、312.5、274.4ms，包含公网网络时间。

## 限制与后续

P0：不要把最新管理员页的结果描述为性能提升。管理员 overview 会并发 warm 多个允许的 tab，超过 pool 的两个 borrower；当前 pool 上限直接形成排队。依照本轮约束，未扩大 pool。

P1：在新的、单独批准的阶段选择其一并重新 benchmark：保留应用 pool 但让前端管理员预取受限，或回退应用级 pool。两者都不应和 Auth/SQL 改动混在一起。

P2：继续保留 SQL query count。Phase 6 没有改变 `/api/bootstrap` 的 26 条 SQL、dashboard 的 10 条或 users 的 12 条；SQL 优化应独立评估。

本阶段不修改 Auth、数据库 schema、Supavisor 类型、region、worker 数量或前端 UI。
