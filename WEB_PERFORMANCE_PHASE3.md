# Web 性能 Phase 3：基线、修复与验证

> 日期：2026-08-10。本文基于仓库代码、配置、临时 SQLite 追踪和真实本地 Uvicorn HTTP 测量生成。
> 没有可用的 Render URL、Supabase 凭据或真实访问令牌，因此本文不会把本地结果伪装成线上结果。

## 结论摘要

本轮已经修复了三个已确认、且会随线上网络或数据量被放大的问题：

1. 云端鉴权不再为每个请求新建 `PyJWKClient`；同一 Python 进程会复用 JWKS 缓存，且可能发生网络 I/O 的认证步骤已移出 FastAPI event loop。
2. `/api/bootstrap`、`/api/translations`、材料库摘要和管理员用户列表不再按每条材料、译文或用户继续查询。保持原有响应结构和权限规则。
3. 核心请求现在会输出一条不含正文、Token、Cookie、密码或 API Key 的结构化性能日志，可将一次慢请求拆成鉴权、建连、SQL、序列化等阶段。

本地 SQLite 环境无法解释线上 2--10 秒等待；它只能证明代码路径和查询数量已改善。线上最需要验证的仍是 Render 冷启动、Render 与 Supabase 的区域距离、PostgreSQL 新建连接时间，以及真实 JWKS/Auth 网络耗时。

## 1. 普通页面的实际数据流

```mermaid
flowchart LR
    B[浏览器 React] -->|同源 /api/*| C[Cloudflare Worker / Vinext]
    C --> P[App Router API Proxy]
    P -->|一次流式 fetch| F[Render 上的 FastAPI]
    F --> A[Supabase Auth JWKS\n必要时 /auth/v1/user]
    F --> D[(PostgreSQL\n本地开发为 SQLite)]
    F --> S[Supabase Storage\n普通读页通常不访问]
    F --> P --> C --> B
```

云端模式中，一个普通受保护请求的当前路径是：

```text
Bearer JWT
  -> FastAPI request middleware
  -> 进程缓存的 SupabaseJWTAuthProvider / PyJWKClient
  -> 本地验证签名、exp、iss、aud、sub
  -> 仅在邮箱确认声明不足时请求 Supabase /auth/v1/user
  -> 业务 users / user_identities 映射、封禁状态检查
  -> 路由业务 SQL
  -> JSON 响应
```

初次进入已登录站点的前端关键路径实际是：

```text
auth/config -> local status 或 Supabase getSession() -> /api/v1/session -> /api/bootstrap
```

它不是多个组件同时重复 `GET /api/v1/me`。`/session` 完成后才会开始 `bootstrap`，因此两者的串行耗时才是首屏关键路径。

## 2. 部署、区域与需人工确认项

### 仓库能确认的内容

- `worker/index.ts` 是 Cloudflare Worker 入口；它处理图片优化并将其余请求交给 Vinext App Router。
- `app/api/[...path]/route.ts` 将 `/api/*` 代理到 `CATTI_API_ORIGIN`。请求体和响应体均直接流式转发，未发现全量 buffer、应用层重试、重复 fetch 或 Cache API。
- `railway.toml` 的示例启动命令为：

  ```text
  python -m alembic -c backend/alembic.ini upgrade head && python -m uvicorn backend.app:app --host 0.0.0.0 --port $PORT
  ```

  该文件是 Railway 配置，**不能证明 Render 当前实际使用相同命令、Python 版本或 Uvicorn worker 数**。
- `DATABASE_URL`、Supabase URL、Storage 配置均来自环境变量。仓库没有真实值，因此也不能确认 direct PostgreSQL 还是 Supavisor pooler。

### 请维护者在 Dashboard 检查

1. Render：Start Command、Python 版本、Uvicorn workers、region、实例计划、休眠/cold start、`CATTI_TASK_MODE`、`CATTI_EMBEDDED_WORKER`、`DATABASE_URL` 的 host/port 形式，以及 `--log-level` 是否仍为默认 `info`。
2. Cloudflare：生产 Worker route、`CATTI_API_ORIGIN`、Worker Observability、上游超时，以及直连 Render origin 的 URL。
3. Supabase：Project region；Auth、Database、Storage 是否同一项目；JWT signing key 类型；access-token TTL；DB 是 direct 还是 Supavisor；pooler mode 和连接上限。
4. 比较 Render region 与 Supabase region。若一方在美国、另一方在亚洲，应列为高优先级网络延迟风险。

## 3. Auth 审计与修复

### 修改前

每个云端受保护请求都会构造新的 `SupabaseJWTAuthProvider`，随之构造新的 `PyJWKClient`。`PyJWKClient` 自己有 JWKS 缓存，但对象在请求结束后丢弃，因此缓存无法跨请求生效。同步 JWKS 或 `/auth/v1/user` 请求发生在 `async` middleware 内，单 Web worker 的 event loop 可能被网络等待占住。

### 修改后

- `cloud_auth_provider()` 用进程内 `lru_cache` 按 Supabase URL、audience、anon key 复用 provider。
- `PyJWKClient` 的内建 JWKS 缓存因此可跨请求复用；未知 `kid` 仍由库自身刷新。
- `resolve_cloud_request_user()`、本地 session 查询和匿名本地账号检查通过 `asyncio.to_thread()` 执行，不直接阻塞 event loop。
- 没有缓存 bearer token 的认证结果、用户角色、封禁状态或管理员权限。每次请求仍会验证 JWT；业务账户状态仍从数据库读取。
- 签名、`exp`、issuer、audience、subject、邮箱确认语义均保持不变。

### 网络调用数量

| 情形 | 修改前 | 修改后稳定态 | 备注 |
|---|---:|---:|---|
| 有有效、已确认邮箱声明的 JWT | JWKS 至少 1 次/请求 | JWKS 0 次；缓存 miss 时 1 次 | 不缓存 JWT 验证结论 |
| JWT 缺少可信邮箱确认声明 | JWKS 1--2 次 + `/user` 1 次 | JWKS 缓存命中时 `/user` 1 次 | `/user` 是现有安全回退 |
| 新 key / JWKS cache miss | JWKS 1--2 次 | JWKS 1--2 次 | 这是预期刷新行为 |

因此，对于缓存命中的普通 JWT，跨请求 JWKS 网络读取从 1 降到 0（100% 减少）。没有真实 Supabase token 时，不能诚实给出该网络步骤的毫秒数。

回归测试模拟云端身份解析阻塞 150 ms 时，并发 `/api/v1/health` 仍在 100 ms 内返回，证明该等待不再占住 FastAPI event loop。它不是对 Render 网络时延的替代测量。

## 4. 数据库连接与 SQL

### 当前连接方式

运行时不使用 SQLAlchemy ORM 或 `psycopg_pool`。`backend/catti_api/db_compat.py` 的 PostgreSQL 路径直接调用 `psycopg.connect(DATABASE_URL)`；`backend/app.py` 的每次 `connect()` 都可能建立新连接。没有应用级 pool、max overflow、idle lifetime 或连接复用配置可从代码确认。

本轮只增加 `db_acquisition_ms` 观测，不擅自改动连接架构。是否改为 Supavisor 或引入 pool，必须先根据真实 Render/Supabase 连接耗时、连接上限和并发数据决定。

### SQL 数量：同一临时夹具的确定性对比

下表的本地 session middleware 固定会执行四条 SQL（清理过期 session、读 session、读 user、更新 `last_seen_at`）。夹具为 1 个登录用户、2 个材料、2 个译文；它测的是查询数，不代表 PostgreSQL 耗时。

| API | 修改前 | 修改后 | 变化 |
|---|---:|---:|---:|
| `/api/v1/me` | 5 | 4 | -20.0% |
| `/api/bootstrap` | 33 | 22 | -33.3% |
| `/api/translations` | 13 | 7 | -46.2% |
| `/api/workspace?section=library` | 原实现随材料数增长 | 11 | 现在材料摘要批量读取 |
| `/api/v1/admin/users` | `6 + 5U` | 11 | `U` 为用户数；例如 U=6 时 36 -> 11，-69.4% |
| `/api/v1/admin/dashboard` | 9 | 9 | 本轮未改该聚合查询 |

修改后还用 6 条材料/译文回归测试验证：bootstrap 的 SQL 数不超过 24，译文列表不超过 8，材料库不超过 13；不是只在单条数据上“看起来更快”。

### 本轮消除的 N+1

- bootstrap：材料 revision、source、segments、references、reference revisions、AI references、pending extraction drafts 改为按 ID 批量预取。
- 译文列表：关联材料与 translation revisions 批量预取；旧数据缺少 source snapshot 时，仍保留原有兼容恢复路径。
- 材料库：卡片只读取摘要、revision preview、计数与 pending draft，不下载完整材料正文。
- 管理员用户：五个逐用户 `COUNT(*)` 改为五条按 `owner_id` 分组的聚合 SQL。

仍未消除的风险包括 bootstrap 中 review events、订阅 pending count、recent run results 的逐项读取，以及多处未分页的管理列表。这些列在 P1/P2，而不是假装已全部解决。

## 5. 前端请求链路

| 页面/场景 | 实际请求关系 | 结论 |
|---|---|---|
| 已登录首屏 | `auth/config -> session -> bootstrap` | 有一个必要串行段；没有普遍重复 `/me` |
| 首页、材料库、复盘、术语、设置 | 主要消费 bootstrap 数据 | 核心列表不由多个组件重复获取 |
| 译文库 | bootstrap 后再请求 `/api/translations` | 已有 bootstrap 译文仍有一次额外全量同步 |
| 翻译练习 | practice-state 与 references 并发 | 未发现这两个接口之间的 waterfall |
| 管理后台首次进入 | dashboard 与至多 6 个 section 并行预取 | 不是串行 waterfall，但单实例上可能形成 7 路竞争 |
| 账户中心 | sessions；有投稿权限时预取 submissions | 可并发 |

当前没有 React Query、SWR 或全局 in-flight dedupe。管理后台在预取期间切换 tab 时理论上可重复请求同一 section；本轮没有改变 UI 或 React 共享状态。

## 6. Cloudflare / 网络链路

`app/api/[...path]/route.ts` 的行为是一次上游 `fetch`：

- 保留 Authorization、Cookie、CSRF 等请求头；只去掉 `host`、`content-length`。
- 非 GET/HEAD 请求体直接转发，响应 body 直接作为新的 `Response` 返回。
- `redirect: "manual"`，不自动跟随上游 3xx。
- 没有额外 auth/session fetch、重试或完整 request/response buffer。

因此代码没有证据表明 Cloudflare proxy 本身制造秒级等待。应使用以下脚本用同一短期 token 比较 Cloudflare URL 与 direct Render URL：

```powershell
$env:PERF_API_BASE_URL = 'https://cloudflare-domain.example'
$env:PERF_COMPARE_API_BASE_URL = 'https://direct-render-api.example'
$env:PERF_ACCESS_TOKEN = 'short-lived-access-token'
.\.venv\Scripts\python.exe scripts\benchmark_web_phase3.py --runs 30 --include-admin
```

脚本只做 GET，输出 p50/p95/max 和状态分布，不输出 token、Cookie、请求或响应正文。它报告端到端 total，不能单独拆出 DNS/TCP/TLS/Cloudflare；这是 HTTP 客户端能力和跨网测量边界，而不是缺失数据。

## 7. 统一可观测性

每个 FastAPI 请求现在在 Uvicorn `info` 日志中输出一条 JSON，事件名为 `web_request_performance`。字段包括：

```text
request_id, method, path, status_code, total_ms,
auth_ms, jwks_ms, jwt_verify_ms, supabase_user_ms,
user_lookup_ms, profile_query_ms, materials_ms, translations_ms,
settings_ms, admin_or_permission_ms, users_query_ms, stats_query_ms,
query_ms, db_acquisition_ms, db_query_ms, serialization_ms,
sql_query_count, external_http_request_count
```

- `request_id` 可由 `X-Request-ID` 传入或由服务生成。
- SQL wrapper 仅计数并计时，不记录 SQL 文本或参数。
- `external_http_request_count` 对本轮核心普通请求覆盖 Supabase JWKS 与 `/auth/v1/user`；未使用全局 monkey patch。因为这些核心路由不访问 Storage/AI，该数在此范围内是准确的。
- `serialization_ms` 是业务 payload 构造完成到 middleware 返回的服务端尾段，不包含客户端下载时间。
- `/api/workspace?section=library`、`/api/translations`、`/api/bootstrap`、`/api/v1/me`、管理员 users/dashboard 都有相应的业务阶段计时点。
- 日志通道使用 `uvicorn.error`，因为仓库的 Uvicorn 默认日志配置不会为 `backend.app` 的 `INFO` 单独配置 handler。已通过 Uvicorn 配置验证该事件可输出；若 Render 强制使用 `--log-level warning`，维护者需要改为 `info` 才能采集数据。

临时夹具的一次日志样本显示：`/api/bootstrap` 为 22 条 SQL、`/api/workspace?section=library` 为 11、`/api/translations` 为 7、`/api/v1/admin/users` 为 11。它们用于判断趋势，不作为生产毫秒承诺。

## 8. 本地 HTTP benchmark

命令：

```powershell
.\.venv\Scripts\python.exe scripts\benchmark_local_web_phase3.py --runs 30 --warmup-runs 3 --items 30 --users 30
```

方法：启动一个真实 Uvicorn 子进程，使用临时 SQLite、1 个本地 owner、30 个合成材料、30 个合成译文、30 个用户；每个 endpoint 预热 3 次后顺序 keep-alive GET 30 次。夹具结束后自动清理。

| endpoint | 修改前 p50/p95/max ms | 修改后 p50/p95/max ms | p50 变化 |
|---|---:|---:|---:|
| health | 16.06 / 18.80 / 21.64 | 15.78 / 17.00 / 21.59 | -1.7% |
| session | 15.61 / 17.19 / 19.97 | 16.25 / 21.49 / 22.51 | +4.1% |
| me | 16.86 / 17.32 / 18.18 | 17.55 / 23.77 / 25.30 | +4.1% |
| bootstrap | 29.81 / 33.57 / 112.12 | 23.48 / 25.81 / 25.84 | -21.2% |
| materials library | 22.09 / 23.26 / 23.80 | 20.97 / 24.28 / 125.65 | -5.1% |
| translations | 22.16 / 23.17 / 23.49 | 19.74 / 22.63 / 23.25 | -10.9% |
| admin dashboard | 17.87 / 19.05 / 19.29 | 18.88 / 22.72 / 23.28 | +5.7% |
| admin users | 23.34 / 24.62 / 26.08 | 20.81 / 25.30 / 30.91 | -10.8% |

解释边界：这些值很小，单次 Windows/SQLite 测量会有调度抖动；例如材料库最终出现一次 125.65 ms outlier。因此 SQL 数减少和 Auth 网络调用减少是更可靠的因果证据。不要把 `session`、`me` 或 dashboard 的几毫秒波动解读为线上回归，也不要将本表用于宣称 Render 已变快。

本地 auth mode 没有真实 Supabase 网络，所以 `auth_ms`、`jwks_ms` 和 `supabase_user_ms` 均为 0；线上日志才会给出它们的真实分布。

## 9. 每项修改的贡献

| 项目 | 修改前问题 | 本轮修改 | 可验证结果 |
|---|---|---|---|
| 请求日志 | 无统一请求/SQL/建连阶段数据 | request ContextVar、DB wrapper、阶段计时 JSON 日志 | 9 个新回归测试验证字段、安全性、SQL 计数和并发行为 |
| Auth JWKS | 每个请求重新创建 provider，稳定请求仍读 JWKS | 缓存 provider，保留本地 JWT 验证和未知 key 刷新 | JWKS 稳定态网络读取 1 -> 0；无 token/角色缓存 |
| Auth event loop | 同步网络/DB 路径在 async middleware 内 | `asyncio.to_thread()` 包裹身份、session、账号检查 | 模拟 150 ms cloud 身份解析时 health 不被阻塞 |
| `/me` | middleware 已读 user，handler 又读一次 | 复用 `request.state.user` | 5 -> 4 SQL，-20.0% |
| bootstrap | 每项材料/译文继续读详情 | 相关 ID 批量预取 | 33 -> 22 SQL，-33.3%；本地 p50 -21.2% |
| translations | `1 + 4T` 型 N+1 | 材料/revision 批量加载 | 13 -> 7 SQL，-46.2%；本地 p50 -10.9% |
| admin users | `6 + 5U` 条 SQL | 五条 grouped aggregate 替代 5U 个 COUNT | 恒为 11；U=6 时 36 -> 11 |
| material library | 摘要逐材料继续查询，日志缺少阶段结束点 | 摘要批量读取，并补齐 `query_ms`/`serialization_ms` | 6 材料回归中 SQL <=13，响应 contract 保持 |

没有建立连接池、没有修改 schema、没有引入 Redis/Celery/RabbitMQ、没有增加 Uvicorn worker，也没有改 UI、Auth 权限规则或 AI provider。

## 10. 已确认的瓶颈与尚未确认的猜测

下列不是按“线上耗时大小”排序，因为线上阶段日志尚未采集；它们按代码证据分类。

| 步骤 | 状态 | 依据与处理 |
|---|---|---|
| 每请求 JWKS 网络读取 | 已修复 | provider 缓存使常态 cache hit 无网络读取 |
| 同步 Auth 阻塞 event loop | 已修复 | 移到 `asyncio.to_thread()` 并有并发测试 |
| bootstrap 材料/译文 N+1 | 已部分修复 | 批量预取；review/subscription/run 仍可能逐项查询 |
| admin user 5U COUNT | 已修复 | grouped aggregate 固定五条计数 SQL |
| PostgreSQL 每次新建连接 | 已确认，未改 | 代码直接 `psycopg.connect()`；待 `db_acquisition_ms` 线上证据 |
| 跨区域 Render--Supabase RTT | 无法从仓库确认 | Dashboard region 与双 URL benchmark 必须确认 |
| Render Free cold start / CPU throttling | 无法从仓库确认 | 分开记录首请求与预热请求 |
| admin 7 路并行预取竞争 | 已确认结构风险，未改 | 不是 waterfall；先用线上日志量化 |
| 管理列表未分页、Python 过滤 | 已确认结构风险，未改 | 例如 admin users/submissions/content；先测真实数据量 |
| 大 JSON / 完整正文序列化 | 已确认潜在风险 | 本轮只对材料库用摘要；其余需以 `serialization_ms` 和响应大小审计 |

## 11. Render Free 的剩余限制与 2C/2G 迁移

Render Free 上仍可能慢的原因应分开看：

- 代码：残留 N+1、未分页列表、bootstrap 的完整 payload、每次 PostgreSQL 建连。
- 基础设施：cold start、单实例 CPU/RAM、单 worker、Render 到 Supabase 的网络距离、Supabase connection limit。

迁到 2C/2G 后仍值得保留、无需重写的本轮改动是：JWKS provider 复用、本地签名验证、thread offload、结构化请求日志、批量 SQL、材料摘要加载和可重复 benchmark 脚本。

迁移后首先应做的是：

1. 用同一 token 跑 Cloudflare 与 direct Render benchmark，并保存冷启动和预热两套结果。
2. 从 `db_acquisition_ms`、`db_query_ms`、`auth_ms` 的 p50/p95 决定是否配置 Supavisor 或小型连接池。
3. 对大表运行真实 PostgreSQL `EXPLAIN (ANALYZE, BUFFERS)`，再决定索引。
4. 依据 response size 与 `serialization_ms` 决定分页或字段精简，不要先删业务数据。

## 12. 后续优先级

### P0

1. 在 Render/Supabase/Cloudflare 上采集至少一组真实预热数据和一组冷启动数据；确认 region 与 `DATABASE_URL` 形式。
2. 核对 Render Uvicorn 日志等级为 `info`，确认 `web_request_performance` 事件真的进入服务日志。

### P1

1. 用线上 `db_acquisition_ms` 决定 Supavisor/connection pool；没有该证据前不要盲目换连接架构。
2. 消除 bootstrap 中剩余的 review events、subscription counts、recent run results 逐项查询。
3. 给 admin users、submissions、content、jobs 等列表实施稳定分页，并把过滤下推 SQL。
4. 对 admin 并行预取加观测；只有确认竞争造成关键路径恶化后，再设计 in-flight dedupe 或限流。

### P2

1. 依据生产 `EXPLAIN (ANALYZE, BUFFERS)` 决定索引，例如 session 过期清理、常见 owner/status/order 查询组合。
2. 在用户和资料规模增长后，再审计公共库缓存和更大范围的 response 字段精简。

## 给非程序员维护者的一段说明

这个网站的网页先经过 Cloudflare，再由 FastAPI 验证登录并从 Supabase/PostgreSQL 取数据；普通页面不应读取 PDF、OCR 或 AI。此前“普通页慢”最明确的代码原因是每次登录请求都可能重复去 Supabase 取 JWKS，以及材料/用户列表会做很多重复数据库查询；本轮已把前者改成进程内安全复用、把主要重复查询改成批量查询。以后迁到 2 核 2G 时，先迁移和验证 Web 服务、数据库连接方式与区域；PDF/OCR worker 继续单独限制并发，因为它才是吃 CPU/RAM 的部分。若普通页面仍需数秒，优先看本轮日志中的 `auth_ms`、`db_acquisition_ms` 和 `db_query_ms`，不要凭感觉继续重写系统。

## 验证记录

- `pytest -q tests/test_web_performance_phase3.py tests/test_backend_api.py`：62 passed。
- `pytest -q tests/test_web_performance_phase3.py`（日志通道修正后）：9 passed。
- `python -m py_compile backend/app.py backend/catti_api/auth.py`：passed。
- `npm test`：82 passed。
- `npm run lint`：passed。
- 完整 Python suite 在 124 秒内没有输出失败但超时；本文不将它写成通过。PDF/OCR 相关完整回归保持在此前 Phase 2 验收范围，本轮未修改其算法。
