# Phase 4 线上性能报告

日期：2026-08-11（Asia/Shanghai）

状态：部署和线上认证 smoke 已确认；公开 benchmark 已完成；由于内置浏览器的安全接口不允许导出会话 token，本轮没有伪造或绕过认证去生成 authenticated 30-run 结果。文中的两类数据严格分开：

- `web_request_performance`：来自真实管理员浏览器会话触发的线上请求。
- HTTP benchmark：本机脚本发出的只读 GET；没有 token 时只测 health。

本轮没有修改业务代码、数据库、Auth、Storage、RLS、域名、云端环境变量或部署配置。

## Deployment

| 项目 | 结果 |
| --- | --- |
| Git commit | `74b5c0a53362e9b0a616b2c1ccecbb6e870baace` |
| Commit message | `PDF extraction/OCR correctness + web performance optimization` |
| GitHub | `main` 已推送 |
| Render 服务 | `catti-api` |
| Render deployment | `dep-d9t13abncjis73abetkg`，`live` |
| 部署触发 | GitHub `main` 新提交自动部署 |
| 部署提交 | 与 `74b5c0a` 一致 |
| Render region | Singapore |
| Cloudflare 正式域名 | `https://mptranslateprac.dpdns.org` |
| Direct Render | `https://catti-api.onrender.com` |

Render 控制台显示当前 live deployment 对应 `74b5c0a`。没有执行手动 deploy、rollback 或配置保存。

## Infrastructure

| 项目 | 结果 |
| --- | --- |
| Render plan | Free，单实例 |
| Supabase region | Mumbai（`ap-south-1`，按当前部署记录/维护者已知信息） |
| `DATABASE_URL` | `*.pooler.supabase.com:5432` |
| 连接类型 | Supavisor Session Pooler |

判断依据是 Render 环境页中 `DATABASE_URL` 的实际 hostname 形态和端口：Supabase pooler hostname 使用 `5432`，对应 Session Pooler；不是 Direct `db.*.supabase.co:5432`，也不是 Transaction Pooler `:6543`。项目标识、用户名、密码和完整 URL 未写入本报告。

## Authentication

内置浏览器中现有账号显示为已验证的 Supabase 云端管理员账号。通过该会话完成了只读页面路径：资料库、译文库、管理员概览和管理员用户页，均正常渲染。

受控浏览器接口只提供 DOM/UI 读取，不提供读取 cookie、localStorage、session store 或任意页面 `fetch` 的能力。为避免把 Supabase bearer token 从浏览器存储导出，本轮没有设置 `PERF_ACCESS_TOKEN`。检查结果：测试前未设置，测试后也未设置。

因此，以下内容不能被称为 authenticated 30-run benchmark：

- `/api/v1/me` 的 30 次 Cloudflare/Direct 对比；
- `/api/bootstrap` 的 30 次 Cloudflare/Direct 对比；
- `/api/workspace?section=library` 的 30 次对比；
- `/api/translations` 的 30 次对比；
- 管理员接口的 30 次对比。

没有创建测试用户、刷新或撤销现有会话、修改权限，也没有把 token 写入文件或命令输出。

## Cold Start

没有执行受控的 Render Free 休眠后 cold-start 测试。Render 控制台提示 Free 实例休眠后首次请求可能增加 50 秒以上，但本轮没有把该提示当作测量值。

## Warm Public Benchmark

命令使用项目已有 `scripts/benchmark_web_phase3.py`，30 次测量、3 次预热、keep-alive、只输出状态和耗时。由于没有 token，脚本按设计跳过所有 authenticated endpoint。

| endpoint | Cloudflare p50 / p95 / max ms | Direct Render p50 / p95 / max ms | status |
| --- | ---: | ---: | --- |
| `/api/v1/health` | 944.74 / 976.82 / 1272.21 | 868.95 / 900.48 / 1277.78 | 两侧均 200×30 |

这一组样本中 Cloudflare 中位数比 Direct Render 高 75.79 ms；相对于约 0.87–0.94 秒的端到端耗时，当前不足以证明 Cloudflare proxy 是主要瓶颈。这个结论只适用于公开 health 样本，不能外推到 authenticated API。

## Real Authenticated Smoke Logs

以下是刚才管理员浏览器会话触发的 Render `web_request_performance` 日志。所有记录均为 GET、HTTP 200；没有记录请求正文或响应正文。样本量很小，所以这里只报告观察值，不把它们当作 p95 稳态 benchmark。

| path | n | total p50 / p95 / max ms | auth ms | db acquisition ms | db query ms | SQL count | external HTTP |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| `/api/v1/session` | 1 | 2659.08 / 2659.08 / 2659.08 | 1767.79 | 381.96 | 443.30 | 5 | 2 |
| `/api/bootstrap` | 2 | 5221.06 / 5265.36 / 5270.28 | 507.89 | 774.57 | 3915.42 | 51 | 1 |
| `/api/translations` | 1 | 2054.36 / 2054.36 / 2054.36 | 527.75 | 757.05 | 701.41 | 8 | 1 |
| `/api/v1/admin/dashboard` | 1 | 4257.11 / 4257.11 / 4257.11 | 2127.18 | 1164.57 | 896.23 | 10 | 1 |
| `/api/v1/admin/users` | 1 | 4039.89 / 4039.89 / 4039.89 | 1322.30 | 1576.72 | 1071.16 | 12 | 1 |

认证拆分示例：

- `/api/v1/session` 的 `jwks_ms=840.90`、`supabase_user_ms=912.16`，说明该次认证包含 JWKS 和 Supabase user 外部请求。
- `/api/bootstrap` 的主要服务端耗时在 `db_query_ms=3915.42`，并执行 51 条 SQL。
- `/api/v1/admin/dashboard` 的 `auth_ms=2127.18`，其中 `supabase_user_ms=2126.70`。
- `/api/v1/admin/users` 的 `auth_ms=1322.30`，其中 `supabase_user_ms=1321.81`；数据库获取和查询合计约 2648 ms。

当前日志窗口没有一个由前端直接发出的 GET `/api/v1/me`。前端初始化使用 `/api/v1/session`，账号设置使用 `/api/v1/me/sessions`；所以不能用别的路径冒充 `/me` 的结果。

## Server-Side Timing Fields

认证日志包含以下安全字段：`auth_ms`、`jwks_ms`、`jwt_verify_ms`、`supabase_user_ms`、`db_acquisition_ms`、`db_query_ms`、`serialization_ms`、`sql_query_count`、`external_http_request_count`。没有输出 Authorization header、JWT、API key、密码、PDF 正文或用户翻译正文。

## Current Bottlenecks Supported by Data

目前能由真实线上数据支持的判断有两项：

1. 认证请求中，`supabase_user_ms` 在多个接口占据大部分 `auth_ms`；这比单纯 JWT 本地验证更昂贵。
2. `/api/bootstrap` 的 51 条 SQL 和约 3.9 秒 `db_query_ms` 是本次观察到的最大单接口数据库开销。

不能仅凭这些少量 smoke 样本决定迁移 region、改 Auth、改 SQL schema 或升级实例规格。

## Cloudflare Overhead

公开 health 的 30-run 结果显示 Cloudflare p50 比 Direct Render 高 75.79 ms，p95 高 76.34 ms，max 低 5.57 ms。当前数据表明代理可能有小幅中位数开销，但不是约 0.5–4 秒服务端耗时的主要解释；authenticated 路径仍需同 token 的正式对比才能下结论。

## Recommendations

### P0

- 在不读取浏览器存储的前提下，通过维护者认可的短期 token 传递方式完成同角色 authenticated benchmark；token 只存在单次进程环境，结束后清除。
- 对 `/api/bootstrap` 做 SQL 级 profiling，先确认 51 条查询中最慢的查询和是否有重复调用；目前不改 schema。

### P1

- 对 `supabase_user_ms` 和 JWKS cache miss 做至少 30 次同 token 测量，区分首次认证和缓存命中。
- 在 Cloudflare 与 Direct Render 使用相同 token、相同顺序、相同预热策略后，再决定是否调查 Worker。

### P2

- 在没有受控 cold-start 和 authenticated p95 数据前，不迁移 Supabase region、不迁移 Render、不切换连接池类型、不升级到 2C2G。

## Limitations

- 本轮已完成真实 authenticated smoke 和 server timing 日志，但没有完成 authenticated 30-run benchmark；原因是当前受控浏览器不提供合规的 token 导出接口。
- 公开 benchmark 只包含 `/api/v1/health`；其余 endpoint 因无 token 按脚本设计跳过。
- 没有受控 cold-start 样本。
- `DATABASE_URL` 已确认是 Supavisor Session Pooler；Render 环境页的秘密值已恢复遮罩。
