# Web 性能 Phase 3：优化前 Baseline

> 日期：2026-08-10。本文是任何 Phase 3 生产优化之前的基线快照。
> 证据来自当前仓库、临时 SQLite 追踪、真实本地 Uvicorn HTTP 基准，以及 Cloudflare/React 配置审计。当前环境没有 Render URL、Supabase 凭据或真实访问令牌；所有无法在本地确认的线上结论均明确标记为“待线上测量”。

## 结论先行

当前“普通页面等待数秒”的已确认代码风险不只一个，且它们可叠加：

1. 云端认证每个受保护请求都会新建 `PyJWKClient`，导致本应 300 秒缓存的 JWKS 跨请求失效；正常请求至少多一次 Supabase JWKS 网络读取。这个同步网络调用发生在 `async` middleware 中，可能阻塞单个 Web worker 的 event loop。
2. 运行时没有应用级 PostgreSQL connection pool。每一次 `connect()` 都会调用 `psycopg.connect(DATABASE_URL)`；一个请求中还可能打开 2–3 个连接。真实 URL 是 direct 还是 Supavisor pooler、连接时间是多少，仓库无法确认。
3. 首屏实际关键路径是 `/api/v1/session` 后的 `/api/bootstrap`，不是前端重复 `GET /api/v1/me`。`bootstrap` 全量装载资料详情、译文、复盘和订阅相关数据，存在随数据量线性增长的 N+1 查询及大 JSON 返回。
4. 管理员首次进入会在 overview 之外并行预取最多 6 个 section；其中 `/api/v1/admin/users` 已确认是 `6 + 5U` 条 SQL 的 N+1（`U` 为用户数）。这不是前端 waterfall，但在单实例上可能使所有请求争用同一 CPU、网络和数据库连接。
5. Cloudflare 代理代码本身是流式的一次转发，未发现额外全量 buffer、重试或重复 fetch。它的真实额外延迟取决于 Cloudflare edge、Render 和 Supabase 的区域，当前无法从仓库确认。

本地 30 材料 / 30 译文 / 30 用户的真实 Uvicorn + SQLite 基准只有约 16–30 ms p50，不能解释线上 2–10 秒等待。这不证明线上代码没有问题；它证明需要把“Render 冷启动/跨区网络/真实 PostgreSQL 建连”与上述已确认代码路径分开测量。

## 范围和保护边界

- PDF/OCR Phase 2 算法冻结；本阶段不修改它。
- 不修改 UI 视觉、数据库 schema、Auth 权限语义、Uvicorn worker 数，不引入 Redis/Celery/RabbitMQ。
- 本文之后的生产代码修改由主 Agent 串行实施，每项都使用同一基准复测。
- 已新增的测试工具不改变业务行为：`scripts/benchmark_web_phase3.py`、`scripts/benchmark_local_web_phase3.py`、`tests/test_web_performance_phase3.py`。

## 当前普通请求数据流

```mermaid
flowchart LR
    B[浏览器 React] -->|同源 /api/*| CF[Cloudflare Worker / Vinext]
    CF --> P[App Router proxy]
    P -->|单次流式 fetch| API[FastAPI]
    API --> AUTH[Supabase JWKS\n必要时 /auth/v1/user]
    API --> DB[(PostgreSQL / SQLite)]
    API --> ST[Storage\n普通页面通常不访问]
    API --> P --> CF --> B
```

### 首次进入已登录站点

```mermaid
sequenceDiagram
    participant B as Browser
    participant A as Auth controller
    participant S as Supabase Auth (cloud only)
    participant API as FastAPI

    B->>API: GET /api/v1/auth/config
    alt local
      B->>API: GET /api/auth/status
      B->>API: GET /api/v1/session
    else Supabase
      B->>S: getSession()
      B->>API: GET /api/v1/session (Bearer JWT)
    end
    B->>API: GET /api/bootstrap
```

- 初始页面没有普遍的 `GET /api/v1/me`；资料保存才 `PATCH /me`。因此优化/测量必须覆盖 `/session` 和 `/bootstrap`，同时仍保留 `/me` 作为轻量认证 API 对照。
- `/session` 完成后才开始 `/bootstrap`，这是已确认的串行关键路径。
- 有头像或投稿权限时，头像和投稿预取会并发开始；它们不阻止首屏渲染，但会竞争单实例资源。

## Auth 调用链

云端一次受保护请求（`/me`、`/session`、`/bootstrap`、admin 等）的当前链路：

```text
Bearer JWT
  -> bind_local_account middleware
  -> 新建 SupabaseJWTAuthProvider
  -> 新建 PyJWKClient，读取 /auth/v1/.well-known/jwks.json
  -> 校验签名、exp、iss、aud、sub
  -> 仅当 JWT 无可信邮箱确认声明时，GET /auth/v1/user
  -> 业务库按 Supabase subject 映射/检查 users 状态
  -> route 自己的业务查询
```

已确认的行为：

| 情形 | Supabase 网络调用 | 业务库行为 |
|---|---:|---|
| 已确认邮箱的有效 JWT | JWKS 1 次；未知 `kid` 最多刷新为 2 次 | 映射/状态检查；`/me` 再读一次 user |
| JWT 中缺少可认可邮箱确认信息 | JWKS 1–2 次 + `/auth/v1/user` 1 次 | 同上 |
| 无效/缺失 JWT | 可能尝试 JWKS | 云端模式不完成业务身份映射 |

安全语义不能被优化破坏：签名、`exp`、issuer、audience 和 subject 必须继续验证；角色、封禁状态与管理员权限必须继续从业务 `users` 表获得，不能信任 JWT 中的前端角色。当前也没有 token denylist，因此 Supabase global sign-out 后未过期的已签名 token 仍可能有效到过期或业务账号被禁用；本轮不会通过不安全的认证结果缓存改变这一语义。

## Database / PostgreSQL 基线

- 运行时并非 SQLAlchemy ORM。`backend/app.py:505` 的 `connect()` 调用 `create_database_connection()`；PostgreSQL 路径在 `backend/catti_api/db_compat.py:203` 直接 `psycopg.connect(database_url)`。
- 未发现 `psycopg_pool`、运行时 SQLAlchemy Engine 或应用级 pool。Alembic 只在启动迁移中使用 SQLAlchemy `NullPool`，不服务 API 请求。
- 每个路由手动 `commit/rollback/close`；连接关闭时结束 PostgreSQL 默认的非 autocommit transaction。
- `DATABASE_URL` 仅从环境读取。无法从代码确认真实值、Supabase direct connection vs Supavisor、pool size、idle/lifetime、Render/Supabase 间 RTT。

### 临时 SQLite trace（不代表 PostgreSQL 耗时）

以下 SQL 数包含本地 cookie middleware 的 4 条固定 SQL（删除过期 session、读 session、读 user、更新 `last_seen_at`）并使用 1 用户、2 资料、2 译文的临时库：

| API | SQL 数 | 连接数 | 已确认路径 |
|---|---:|---:|---|
| `/api/v1/me` | 5 | 2 | middleware 已读 user，handler 再 `SELECT *` |
| `/api/bootstrap` | 33 | 2 | 资料/译文/事件随列表逐项查询 |
| `/api/materials/{id}` | 10 | 2 | 详情读取 revision、reference、AI result、segment、draft |
| `/api/translations` | 13 | 2 | `1 + 4T`，T 为译文数 |
| `/api/v1/admin/users` | 11 | 3 | `6 + 5U`，明确 N+1 |
| `/api/v1/admin/dashboard` | 9 | 3 | 4 个聚合查询 |
| `/api/v1/admin/submissions` | 6 | 3 | 全量读取后 Python 过滤 |
| `/api/v1/admin/content` | 6 | 3 | 全量读 `snapshot_json` |
| `/api/v1/admin/jobs` | 6 | 3 | 先读 payload/result JSON 再删除字段 |

特别纠正基准端点：仓库没有 `GET /api/materials` 列表 API；实际轻量材料库读取是 `GET /api/workspace?section=library`。外部基准工具已使用实际路由。

## 前端 waterfall 与并发

| 场景 | 实际请求结构 | 结论 |
|---|---|---|
| 首次已登录首页 | auth config -> session -> bootstrap | 已确认串行关键路径；没有 Navbar/Sidebar 重复 GET `/me` |
| 首页/材料库/复盘/术语/设置 | 消费 bootstrap 数据 | 不额外请求核心列表 |
| 译文库 | bootstrap 后 `GET /api/translations` | 已有 translations 后仍额外全量同步 |
| 翻译练习 | `practice-state` + `references` 并行 | 无二者之间的 waterfall |
| 管理后台首次进入 | dashboard + 至多 6 个 section 并行预取 | 没有显式串行 waterfall，但可能形成 7 路并发争用 |
| 账户中心 | sessions，投稿用户还预取 submissions | 可并发 |

没有 React Query/SWR 或全局 in-flight dedupe；只有头像、投稿、回收站等局部 Promise 去重。Admin section 在预取期间切换 tab 时理论上可重复发相同请求。

## Cloudflare / 网络基线

- Cloudflare Worker 入口只处理图片优化后交给 Vinext App Router；`/api/*` 由 `app/api/[...path]/route.ts` 一次 `fetch` 上游。
- 非 GET/HEAD 的 request body 直接流式转发，response body 直接流式返回；未发现应用层完整 buffer、重复 fetch、proxy retry 或 Cache API。
- 保留 `Authorization`、Cookie 和 CSRF 等 header，仅删除 `host`、`content-length`；response 删除 `content-encoding`、`content-length` 交由运行时重建。
- `redirect: "manual"`：Cloudflare 不自动跟随上游 3xx。
- `/api/v1/health` 本身会连接数据库并 `SELECT 1`，不能视为纯 Cloudflare/CPU ping。

待线上确认：Cloudflare `CATTI_API_ORIGIN`、Render service URL/region/instance/休眠/start command、Supabase project region、`DATABASE_URL` 实际形态。仓库中的 `railway.toml` 只证明 Railway 示例，不能证明 Render 真实命令或 worker 数。

## 统一基准和结果

### 本地真实 HTTP 基线

命令：

```powershell
.\.venv\Scripts\python.exe scripts\benchmark_local_web_phase3.py --runs 30 --warmup-runs 3 --items 30 --users 30
```

方法：临时 SQLite、临时 local owner、30 synthetic materials、30 translations、30 users；启动真实 Uvicorn，顺序 keep-alive GET，预热 3 次。临时数据会随正常脚本结束清理。

| endpoint | p50 ms | p95 ms | max ms | 30 次状态 |
|---|---:|---:|---:|---|
| health | 16.06 | 18.80 | 21.64 | 200 x30 |
| session | 15.61 | 17.19 | 19.97 | 200 x30 |
| me | 16.86 | 17.32 | 18.18 | 200 x30 |
| bootstrap | 29.81 | 33.57 | 112.12 | 200 x30 |
| materials library | 22.09 | 23.26 | 23.80 | 200 x30 |
| translations | 22.16 | 23.17 | 23.49 | 200 x30 |
| admin dashboard | 17.87 | 19.05 | 19.29 | 200 x30 |
| admin users | 23.34 | 24.62 | 26.08 | 200 x30 |

补充的 Agent A 本地测量：纯 RSA JWT claims 验证 p50 0.068 ms / p95 0.101 ms（n=1000）；SQLite `/me` p50 19.321 ms / p95 22.695 ms（n=100）。这些刻意绕过 JWKS 网络，不能替代真实云端 Auth 测量。

### Render / Cloudflare 待执行基准

```powershell
$env:PERF_API_BASE_URL = 'https://cloudflare-domain.example'
$env:PERF_COMPARE_API_BASE_URL = 'https://direct-render-api.example'
$env:PERF_ACCESS_TOKEN = 'short-lived-access-token'
.\.venv\Scripts\python.exe scripts\benchmark_web_phase3.py --runs 30 --include-admin
```

脚本默认涵盖 health、session、me、bootstrap、materials library、translations；`--include-admin` 才请求 dashboard。它禁用本机 HTTP(S) proxy 继承，不输出 token、cookie、URL query 正文、请求正文或响应正文；输出 p50/p95/max/status counts。当前未配置真实 URL/token，故没有伪造线上结果。

### 基准限制

- 本地测试证明代码路径和规模趋势，不代表 Render 冷启动、真实 PostgreSQL TLS、Supabase JWKS、Storage 或跨区域网络。
- 端到端 Cloudflare vs direct Render 差值只能说明全链路差值，不能单独归因到 Cloudflare。
- 需要在每次优化前后以同一 token role、同一 endpoint 集、相同 warmup/runs 比较。

## 已确认瓶颈与冲突裁决

| 候选 | 结论 | 依据 | 处理方式 |
|---|---|---|---|
| “`/me` 慢在 Auth” vs “慢在 DB” | 两者可同时发生，且首屏主要是 `/session`/`bootstrap` | Auth 每请求 JWKS；DB 每 `connect()` 新建连接 | 先加入分段日志，再逐项优化和复测 |
| 前端重复 `/me` | 否 | 前端初始化使用 `/session`，没有全局 `/me` GET | 不做无依据的 profile cache |
| Cloudflare response/request buffer | 否 | 代理直接转发 streams | 不重构代理；先测直连差值 |
| PostgreSQL connection pool | 无 | 代码直接 psycopg connect | 真实 URL/pooler 状态待 Dashboard 与日志确认 |
| bootstrap N+1/大载荷 | 是 | SQL trace、`material_payload` / `translation_payload` 循环 | 优先做保持 response contract 的批量化 |
| admin users N+1 | 是 | `6 + 5U` SQL、每用户五个 count | P1 聚合化，schema/分页待单独审计 |

## 建议优先级（尚未实施）

### P0

1. 复用按 Supabase 配置键控的进程内 `SupabaseJWTAuthProvider`，保留 PyJWKClient 负责未知 `kid` 刷新；不缓存 bearer 结果、角色或用户状态。
2. 将可能发起网络的 JWT/JWKS 与 `/user` 回退移出 FastAPI event loop，并记录 `jwks_ms`、`jwt_verify_ms`、`supabase_user_ms`。
3. 为核心请求加入统一可观测性：`request_id`、method、path、status、total、auth、DB acquisition、DB query、serialization、SQL count、external HTTP count。日志不得包含 token/cookie/正文/API key。
4. 保持 API contract 批量化 `bootstrap` 内部查询，优先降低 SQL 次数与不必要的全文/详情读取。

### P1

1. `/api/v1/admin/users` 将五个逐用户 `COUNT` 改为按 `owner_id` 聚合的批量查询；过滤下推 SQL。当前不改 schema。
2. 译文列表和 workspace 的逐项材料/版本读取做批量化；维持相同响应内容与权限筛选。
3. 实测 Render DB 建连后，再决定是否安全引入 pool 或改为 Supavisor transaction pooler。没有生产 URL/连接限制/并发证据前不盲目改变连接架构。
4. admin prefetch 用基准验证后再考虑限流或 in-flight dedupe，避免先牺牲切 tab 的体验。

### P2

1. 在真实 `EXPLAIN (ANALYZE, BUFFERS)` 后再决定索引。当前可疑点包括 `sessions(expires_at)`、`reference_translations` 查询组合、`submissions(owner_id)`、`attempts(owner_id)` 等，但不能仅凭代码自动建 index。
2. 生产可观测性稳定后再审计大响应 serialization 与公共库缓存策略。

## 维护者需要在 Dashboard 检查

1. Render：实际 Start Command、Python version、Uvicorn workers、region、instance plan/休眠、环境变量 `CATTI_TASK_MODE`、`CATTI_EMBEDDED_WORKER`、`DATABASE_URL` host/port、服务日志中的 cold start。
2. Cloudflare：生产 Worker route/domain、`CATTI_API_ORIGIN`、Worker Observability、上游超时和真实直连 origin。
3. Supabase：project region、Auth 与 Storage 是否同一项目、JWT signing key 类型、access token TTL、Database host 是 direct 还是 Supavisor pooler、pooler mode/connection limit。
4. 用同一维护者 token 跑本报告的双 URL benchmark；把首请求（冷启动）与预热请求分开保存。

## 下一步

下一阶段只由主 Agent 串行实施：先加统一低风险 instrumentation，再做可独立回滚的 P0 Auth 修复并复测，然后再决定 bootstrap/admin 的批量查询改动。每一步都会在本地 HTTP 夹具和可用时的真实 Render benchmark 下记录前后值。
