# PERFORMANCE_PHASE8_CAPACITY

日期：2026-08-11

## 范围与保护措施

本阶段只进行了线上只读容量测试，未修改 Render、Cloudflare、Supabase、数据库、连接池、Auth 或业务代码。生产基线保持：Render Free 单实例、`WEB_CONCURRENCY=1`、Supavisor Session Pooler、PostgreSQL 进程内连接池 `min_size=1` / `max_size=2`，以及 Phase 7 的管理员 tab 按需加载。

新增的本地工具：`scripts/benchmark_web_phase8.py`。

- 使用 `asyncio` 和现有的 `httpx.AsyncClient`，没有新增依赖。
- 只发送 GET；没有上传、OCR、AI、创建、更新、删除或任何数据库写入。
- 默认并发档位为 1、2、5、10、20；每档先预热，再运行多轮短测。
- mixed workload 使用一个交错的 10-request 周期；每完整周期严格为 40% bootstrap、30% library、20% translations、10% session，较短批次也优先覆盖不同 endpoint。
- bearer token 只从测试进程的 `PHASE8_ACCESS_TOKEN` 环境变量读取，不接受命令行 token，不写文件、不输出 token、digest、响应正文或异常正文。
- `health` workload 即使该环境变量存在也绝不会发送 `Authorization`；客户端明确使用 `trust_env=False`，避免 bearer token 经由环境代理。
- 单元测试和 compile check：`7 passed`；`python -m py_compile scripts/benchmark_web_phase8.py` 通过。

## Token 与测试范围

本测试进程中没有 `PHASE8_ACCESS_TOKEN`。因此没有读取浏览器 cookie、localStorage、会话或 token，也没有伪造认证结果。

已执行：公开 `/api/v1/health`。

安全跳过：`/api/bootstrap`、`/api/workspace?section=library`、`/api/translations` 以及 mixed workload（40% bootstrap / 30% library / 20% translations / 10% session）。因此本报告不能用 health 结果代替认证接口的 Auth 或重 SQL 容量结论。

## 公开 Health 多轮压测

目标：`https://mptranslateprac.dpdns.org`（Cloudflare 正式域名）。每档 1 轮预热、3 轮实测；所有 152 个请求均为 HTTP 200，无 timeout。

| 并发 | 实测请求数 | 成功 | 客户端 p50 ms | p95 ms | max ms | timeout |
| ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 1 | 3 | 3 | 648.45 | 913.80 | 943.28 | 0 |
| 2 | 6 | 6 | 663.60 | 1400.97 | 1567.24 | 0 |
| 5 | 15 | 15 | 937.85 | 1766.00 | 1838.92 | 0 |
| 10 | 30 | 30 | 1310.09 | 1965.44 | 2048.23 | 0 |
| 20 | 60 | 60 | 1724.37 | 3245.65 | 6300.23 | 0 |

网络预检查曾同时遇到 Cloudflare 与 Direct Render 的 read timeout；服务随后恢复。随后首个成功 health 请求为 1317.14 ms，但此前探测可能已经唤醒服务，不能把它严谨地标为 Render cold start。

## 服务端日志采样

`web_request_performance` 日志异步进入 Render 后相对客户端时间有可见延迟。为避免相邻多轮混合，额外执行了隔离验证：每档 1 批预热 + 1 批实测，档位之间留出 8 秒空窗。每个 Render 日志窗口均恰好匹配预热加实测的预期事件数；下表只统计该窗口中按时间顺序最后一批实测事件。

`/api/v1/health` 不是无数据库接口：每次请求稳定执行 1 条 SQL。所有服务端样本 HTTP 200，`auth_ms` 约 0.003-0.006 ms，`external_http_request_count=0`。

| 并发 | 服务端样本 | total p50/p95/max ms | acquisition p50/p95/max ms | query p50/p95/max ms | SQL | pool timeout |
| ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 1 | 1/1 | 249.244 / 249.244 / 249.244 | 0.027 / 0.027 / 0.027 | 123.887 / 123.887 / 123.887 | 1 | 0 |
| 2 | 2/2 | 187.660 / 187.683 / 187.686 | 0.028 / 0.029 / 0.029 | 124.194 / 124.201 / 124.202 | 1 | 0 |
| 5 | 5/5 | 188.059 / 313.612 / 344.998 | 0.025 / 126.093 / 157.609 | 123.980 / 124.455 / 124.520 | 1 | 0 |
| 10 | 10/10 | 541.031 / 790.014 / 871.588 | 352.449 / 601.055 / 682.117 | 123.897 / 124.625 / 124.717 | 1 | 0 |
| 20 | 20/20 | 978.750 / 1510.906 / 1515.545 | 789.184 / 1323.418 / 1327.271 | 124.213 / 124.677 / 127.335 | 1 | 0 |

## 结论

1. `max_size=2` 在并发大于 2 时确实形成等待队列。`db_acquisition_ms` 从并发 1/2 的约 0.03 ms，在并发 5 的 p95 上升至 126.093 ms，并在并发 10/20 上升至 p50 352.449/789.184 ms、p95 601.055/1323.418 ms。
2. 这组 health 证据中，SQL 本身没有明显并发退化：`db_query_ms` 的 p50 约 124 ms、p95 不超过 124.677 ms，SQL 数始终为 1。高并发时增加的服务器总耗时主要由 pool checkout 等待构成。
3. 本次没有观察到 pool checkout timeout、非 2xx 或客户端 timeout。当前 10 秒 pool checkout timeout 尚未被触及；这不表示更高并发或更重的认证请求不会触及。
4. 客户端经 Cloudflare 的端到端尾延迟还包含公网、Cloudflare 和 Render 调度。它与服务端 acquisition 的趋势一致，但不能仅凭这组数据量化 Cloudflare 开销。
5. 因为认证 workload 未运行，尚不能判断 `/api/bootstrap`、library、translations 或 mixed workload 在 5/10/20 并发下的 `auth_ms`、`supabase_user_ms`、`db_query_ms` 和数据库池等待。不得把 health 结果外推为这些接口的容量上限。

## 认证组的后续执行方式

只有维护者通过单次测试进程环境变量安全提供短期 access token 后，才运行：

```powershell
$env:PHASE8_ACCESS_TOKEN = "<短期测试 token>"
& .\.venv\Scripts\python.exe scripts\benchmark_web_phase8.py --mode authenticated
& .\.venv\Scripts\python.exe scripts\benchmark_web_phase8.py --mode mixed
Remove-Item Env:PHASE8_ACCESS_TOKEN
```

运行后按工具输出的 UTC 窗口读取 Render `web_request_performance`，按 endpoint 和并发汇总：`total_ms`、`db_acquisition_ms`、`db_query_ms`、`sql_query_count`、`auth_ms`、`external_http_request_count`、status distribution 和 timeout。token 不进入命令历史、文件、Git、日志或报告。

## 建议但未执行：max_size=4 独立 A/B

当前证据满足“连接池排队是 health 容量测试的主要瓶颈”，因此值得提出独立、可回退的 A/B，而不是直接扩大生产池。

1. 保持当前 `0b004a2` 和 `max_size=2` 为 A；用相同版本、同一测试位置、同一短期 token、相同并发/轮次分别测 health、bootstrap、library、translations 和 mixed。
2. 仅在单独批准后创建 B：将 `backend/catti_api/db_compat.py` 的 `POSTGRES_POOL_MAX_SIZE` 从 2 改为 4。该值当前是源码常量，不是可在 Render Dashboard 无代码切换的环境变量。
3. B 必须使用相同脚本和 Render 日志格式；比较各 endpoint 的状态、timeout、`db_acquisition_ms`、`db_query_ms`、`total_ms`、SQL 数和 Supabase 外部调用数，同时检查 Supavisor/Render 的连接或资源错误。
4. 只有在 B 明显降低 acquisition 尾延迟，且不引入错误、timeout、数据库 query 尾延迟恶化或 Supavisor 会话压力时，才考虑保留。否则维持 2，优先处理 SQL 或请求调度。

本阶段没有执行该 A/B，没有改动 `max_size`，并在本报告生成后停止。
