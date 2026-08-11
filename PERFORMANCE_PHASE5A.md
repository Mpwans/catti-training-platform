# Performance Phase 5A: Bootstrap SQL Batching

日期：2026-08-11
状态：已完成并发布；本阶段到此停止，未修改 Auth。

## 范围

本阶段严格串行处理了 `/api/bootstrap` 中已审计的三类 N+1 查询：

1. review events；
2. subscription pending count；
3. recent run model results。

未修改数据库 schema、权限、响应字段、认证、前端、Render 配置或 Supabase 配置。每项先在临时本地 SQLite 场景取得修改前基线，再单独改代码、加回归测试、跑完整回归、单独 commit/push/deploy，并用同一已登录管理员浏览器会话刷新页面采集线上日志。

## 修改内容

| 项目 | 旧行为 | 新行为 | commit |
| --- | --- | --- | --- |
| Review events | 先读取 reviews，随后每个 review 单独读 events，`1 + R` | 一次 `IN(review_ids)` 查询，按 `review_item_id` 分组；每组仍按 `created_at DESC` | `8a54931` |
| Subscription pending count | 每个 subscription 单独 `COUNT(*)`，`1 + S` | 一次 `GROUP BY subscription_id`；没有 pending item 的 subscription 显式回填 `0` | `19b9585` |
| Recent run model results | 先取最多 8 个 run，再每个 run 单独读 results，`1 + K` | 一次 `IN(run_ids)` 查询，按 `evaluation_run_id` 回填 | `b4efc38` |

三项都只替换内部读取方式，保留原 JSON 字段和权限过滤：

- review events 仍只从当前 owner 已筛出的 review id 集合读取；
- subscription 仍只返回当前 owner 的 subscriptions 和 pending item；
- recent runs 仍经 `attempts.owner_id` 过滤，model results 只按该次 run 集合读取。

## 本地 SQL 对比

每个场景均使用独立临时数据库，不包含任何真实用户数据或正文。

| 场景 | 关键正确性断言 | 修改前 SQL | 修改后 SQL | 结果 |
| --- | --- | ---: | ---: | --- |
| 3 个 review，事件数为 2/0/1 | 无事件 review 返回空数组；events 不串组；同一 review 内按时间倒序 | 18 | 16 | 通过 |
| 3 个 subscription，pending count 为 2/0/1 | 非 pending item 不计入；零值保留 | 18 | 16 | 通过 |
| 3 个 recent run，result 数为 2/0/1 | 空 results 保留；每个 result 只归属其 run | 18 | 16 | 通过 |

这三组本地基线的固定 session/Bootstrap 查询相同，因此每次减少的 2 条就是对应 N+1 从三项读取改为一次 grouped preload 的效果。

## 回归验证

新增到 `tests/test_web_performance_phase3.py` 的覆盖包括：

- 多 review、无 events review、事件隔离、`created_at DESC`；
- 多 subscription、pending 计数、零计数、非 pending 状态排除；
- 多 recent run、空结果、result/run 归属隔离；
- 三个场景都断言 `/api/bootstrap` 的 SQL query count 为 16。

每项发布前都重新运行了：

| 发布项 | Phase 3 定向测试 | 完整 Python 回归 | 前端测试 | lint / Python compile |
| --- | ---: | ---: | ---: | --- |
| Review events | 10 passed | 193 passed, 2 skipped | 82 passed | 通过 |
| Subscription count | 11 passed | 194 passed, 2 skipped | 82 passed | 通过 |
| Recent run results | 12 passed | 195 passed, 2 skipped | 82 passed | 通过 |

测试只有已有的 FastAPI TestClient 与 Alembic deprecation warnings，没有失败。

## 线上发布

| 项目 | Render deploy | live 时间（UTC） | 状态 |
| --- | --- | --- | --- |
| Review events `8a54931` | `dep-d9tbrr1srm7s73ab3le0` | 2026-08-11T06:17:41.145Z | live |
| Subscription count `19b9585` | `dep-d9tc26psrm7s73ab7io0` | 2026-08-11T06:31:22.016Z | live 后被下一版本替换 |
| Recent run results `b4efc38` | `dep-d9tc7ss9v7es73br3usg` | 2026-08-11T06:43:51.931Z | 当前 live |

三次均由 GitHub `main` 的 Auto-Deploy 触发，没有手动 deploy、restart、rollback 或配置写入。

## 真实线上 `/api/bootstrap` 对比

所有值均来自真实管理员浏览器会话刷新的 `web_request_performance`；只读 GET，未记录或输出 token、请求/响应正文。每一行是单次 smoke 样本，不是 p95 benchmark。

| 阶段 | total_ms | db_query_ms | db_acquisition_ms | sql_query_count |
| --- | ---: | ---: | ---: | ---: |
| Phase 4 基线 | 5270.280 | 3915.420 | 774.570 | 51 |
| Review events 后 | 4416.295 | 2699.811 | 762.492 | 33 |
| Subscription count 后 | 4673.886 | 2766.121 | 769.247 | 33 |
| Recent run results 后（当前） | 3712.554 | 2160.392 | 885.529 | 26 |

### 单项解释

**Review events**

- SQL：`51 -> 33`，减少 18 条。
- `db_query_ms`：`3915.420 -> 2699.811`，减少 1215.609 ms。
- 按旧公式 `1 + R` 与新公式最多 2 条推断，当次返回的 review 集合对应 `R=19`；因此减少 `R-1=18` 条，和线上日志一致。

**Subscription pending count**

- SQL：`33 -> 33`，本次线上样本无可观测下降。
- 这不表示实现无效：本地 `S=3` 场景已从 18 降到 16。
- 对当前线上载荷，`S-1=0`，即 subscription 数为 0 或 1；仅从安全日志无法也无需区分两者。该项仍消除了当账户订阅数增长时的 N+1 风险。

**Recent run model results**

- SQL：`33 -> 26`，减少 7 条。
- `db_query_ms`：`2766.121 -> 2160.392`，减少 605.729 ms。
- route 限制 recent runs 最多 8 条；减少 7 条与 `K=8` 时由 `1 + K` 改为 2 条查询完全一致。

### 累计结果

当前版本相对 Phase 4 基线：

- SQL query count：`51 -> 26`，减少 25 条（49.0%）；
- `db_query_ms`：`3915.420 -> 2160.392`，减少 1755.028 ms（44.8%）；
- `total_ms`：`5270.280 -> 3712.554`，减少 1557.726 ms（29.6%）；
- `db_acquisition_ms`：`774.570 -> 885.529`，单次样本上没有改善，且略有波动。

总耗时不能只归因于 SQL：三个部署都更换了 Free 单实例，认证外部调用和数据库建连也有明显样本波动。SQL query count 和 `db_query_ms` 的下降与每个独立代码变更相符，因而是本阶段可信的主要收益；`db_acquisition_ms` 需要在后续独立阶段进一步测量，不能因本次 SQL 优化而误报已解决。

## 结论与停止点

Phase 5A 已完成：三个 Bootstrap N+1 路径均已用最小批量查询替代并回归验证，最终线上版本为 `b4efc38`。当前最明显的 Bootstrap 数据库查询开销已经从约 3.9 秒降至约 2.16 秒的单次真实样本。

按维护者指令，本报告后不进入 Auth Phase 5B，不修改 `/auth/v1/user` fallback、JWT 验签或任何权限逻辑。后续 Auth 优化应另行批准，并使用独立 benchmark 归因。
