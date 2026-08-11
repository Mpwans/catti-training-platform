# PERFORMANCE_PHASE7

日期：2026-08-11

本阶段只处理管理员前端首次进入时的 API request fan-out。未修改后端连接池、`max_size=2`、Auth、数据库 schema、SQL、API contract 或 UI 视觉。

## 审计结论

`CattiApp` 仅在用户第一次进入管理员页面后挂载 `AdminWorkspace`，并在离开页面后保留该组件。因此其内存缓存会在同一登录会话中保留，直到用户切换或退出。

旧逻辑在 `useEffect` 中先调用 `prefetchMostUsedSections(active)`，再调用 `load(active)`。Owner 的首次进入会在同一个 tick 发出以下 7 个管理员请求：

| Section | 触发 API | 首次进入是否当前可见 | 实际依赖 |
| --- | --- | --- | --- |
| overview | `/api/v1/admin/dashboard` | 是 | 概览指标和角色分布 |
| users | `/api/v1/admin/users` | 否 | 用户 tab |
| submissions | `/api/v1/admin/submissions?status=pending` | 否 | 投稿 tab |
| content | `/api/v1/admin/content` | 否 | 公共内容 tab |
| prompts | 无管理员 API | 否 | 复用已有 `/api/bootstrap` 的 prompts 数据 |
| jobs | `/api/v1/admin/jobs` | 否 | 任务 tab |
| audit | `/api/v1/admin/audit` | 否 | 审计 tab |
| settings | `/api/v1/admin/settings` | 否 | 设置 tab |

其中有 HTTP 请求的 7 个 section 中，首次页面实际需要的只有 dashboard。旧代码的峰值并发为 7 个管理员 API；这与 Phase 6 中 `max_size=2` pool 的排队现象一致。

权限由 `adminSectionsForPermissions()` 决定可见 tab。旧预取已遵守该过滤，但仍会预取所有允许但隐藏的 tab；没有发现同一 endpoint 的其他初始调用来源。

## 修改内容

`app/account-admin.tsx`：

- 删除 `prefetchMostUsedSections()` 和首次 mount 的隐藏 tab 预取；
- 首次进入仅执行当前 `active` section 的 `load()`，Owner 默认为 overview/dashboard；
- 每个 tab 保持现有的按需 endpoint，切换 tab 后才加载；
- 成功加载后用组件实例内的 `loadedSectionsRef` 与现有 UI state 缓存结果，往返切换不重新请求；
- 使用按 section 与 mutation version 绑定的 in-flight Promise 去重。快速切换回同一未完成 tab 时复用同一个请求；发生 mutation 时 version 递增，旧响应不会覆盖新数据；
- `load()` 再次检查当前 permission sections，避免未授权 tab 被调用；
- 保持 force refresh、mutation 后 700ms background sync、loading/error 提示和现有 response shape 不变。

## 回归验证

新增/更新 `tests/admin-prefetch-frontend.test.mjs`，覆盖：

- 首次 mount 不再预取隐藏 tab；
- 每个管理 endpoint 只在对应 section branch 中调用；
- 已加载 section 缓存和 in-flight 去重仍存在；
- 无权限 section 不加载，loading/error 处理保留。

本地结果：

| 检查 | 结果 |
| --- | --- |
| `node --experimental-strip-types --test tests/admin-prefetch-frontend.test.mjs` | 4/4 passed |
| `npm test` | 83/83 passed |
| `npm run lint` | passed |
| `pytest -q tests/test_accounts_admin_api.py tests/test_postgres_connection_pool.py tests/test_web_performance_phase3.py` | 48/48 passed |
| `python -m compileall -q backend` | passed |

## 发布

- Git commit：`0b004a2` (`Lazy load admin tabs to reduce initial API fan-out`)
- Render 服务：`catti-api`，Singapore，Free，`WEB_CONCURRENCY=1`
- 自动部署开始：`2026-08-11T12:55:59.661Z`
- 自动部署 live：`2026-08-11T12:58:46.580Z`
- `/api/v1/health`：Cloudflare 和 Direct Render 均为 HTTP 200。

## 线上验证

测试使用已登录管理员页面进行正常 UI 导航，仅触发 GET；没有读取或输出浏览器 cookie、localStorage、token、用户资料或响应正文。

### 首次进入 Admin

点击管理员导航后，Render 日志只出现 1 条管理员 API 性能记录：`/api/v1/admin/dashboard`。没有 users、submissions、content、jobs、audit 或 settings 请求，实际并发管理员 API 数为 1。

### 按需加载与缓存

点击“用户”tab 后才出现一条 `/api/v1/admin/users`。随后执行概览 -> 用户往返，日志窗口中没有新增 `web_request_performance`，说明同一 `AdminWorkspace` 实例复用了已加载 tab 数据。

### 与 Phase 6 并发预取基线对比

以下都是单次真实线上 smoke 样本，不能当作 p50/p95。`total_ms` 还受 Auth cache、Supabase 外部调用和网络波动影响；本阶段直接证明的收益是请求数下降和 `db_acquisition_ms` 排队消失。

| API | Phase 6 并发预取 total_ms | Phase 6 acquisition_ms | Phase 7 total_ms | Phase 7 acquisition_ms | db_query_ms | SQL |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| `/api/v1/admin/dashboard` | 5416.239 | 2333.788 | 2014.281 | 0.086 | 903.707 | 10 |
| `/api/v1/admin/users` | 5600.513 | 2531.174 | 1779.433 | 0.054 | 1015.901 | 12 |

dashboard 的 acquisition 下降约 2333.7ms，users 的 acquisition 下降约 2531.1ms。两个 API 的 SQL query count 与 Phase 6 相同（10、12），符合本阶段未改后端 SQL 的范围。

Phase 7 样本的 `external_http_request_count` 仍为 1；dashboard 的 `auth_ms=725.925`，users 的 `auth_ms=382.714`。这不是本阶段的修改对象。线上日志窗口未发现 pool timeout 或 error；更直接的证据是两条按需请求的 acquisition 都低于 0.1ms。

## 结论与停止点

P0：已完成。管理员首屏不再把 7 个 API 同时压入 2-connection pool，连接池排队从多秒级恢复到约 0.05-0.09ms。

P1：暂不处理。管理员单个 tab 的 `db_query_ms` 仍约 0.9-1.0 秒，应在独立阶段基于更多样本审计 SQL，而不是和本次前端调度混改。

P2：暂不处理。不扩大 `max_size=2`，不改 Auth cache、Supavisor、region 或服务规格。先观察真实管理员使用下的持续日志，再决定是否需要下一轮。
