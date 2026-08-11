# PERFORMANCE_PHASE9_POOL_AB

日期：2026-08-11

## 结论

保留 PostgreSQL application pool `max_size=4`。

在相同 Cloudflare 正式入口、相同 `scripts/benchmark_web_phase8.py`、相同并发档位和只读 health workload 下，max=4 在并发 5/10/20 降低了连接池 checkout 尾延迟。两次完整的 60-request 并发 20 服务端样本均没有显示 `db_query_ms` 的系统性明显恶化，也没有新增 HTTP 错误、客户端 timeout、pool checkout timeout 或 Render error-level 日志。

## 变更范围

| 项目 | A 基线 | B 候选/生产 |
| --- | --- | --- |
| Git commit | `0b004a2` | `8ad0979ae7588a0765634a88cc8cfadd769daa1d` |
| 修改 | Phase 8 后的现有实现 | 仅 `POSTGRES_POOL_MAX_SIZE: 2 -> 4`，并更新配置断言 |
| `min_size` | 1 | 1 |
| checkout timeout | 10 秒 | 10 秒 |
| 其他代码/配置 | 未改动 | SQL、Auth、frontend、Supavisor、Render region、worker、schema 和其他配置均未改动 |

本次提交：`8ad0979 Increase PostgreSQL pool max size to four`。

Render 自动部署：`dep-d9til7u7bikc7393isk0`，由 GitHub 新 commit 触发；开始 `2026-08-11T13:58:55.359Z`，live `2026-08-11T14:01:40.485Z`，部署 commit 与上述 B 完整 hash 一致。

## 本地验证

- Python 完整回归：`220 passed, 2 skipped`。
- Python compile check：`python -m compileall -q backend scripts` 通过。
- 前端 lint：通过。
- 前端 build：通过。
- `npm test`：`83 passed`。
- 连接池配置测试确认 `min_size=1`、`max_size=4`、`num_workers=1`、`open=False` 和 `open(wait=False)`。

第一次并行执行 `npm test` 与独立 build 时，Windows 对 `dist/.openai/hosting.json` 发生了 `EBUSY` 文件锁；随后在没有并发 build 的情况下串行重跑 `npm test` 成功。这不是应用或测试断言失败。

## 测试约束

- 目标：`https://mptranslateprac.dpdns.org`，即与 Phase 8 相同的 Cloudflare 正式入口和测试位置。
- 工具：完全复用 `scripts/benchmark_web_phase8.py`；仅 GET。
- 并发：1、2、5、10、20；每档 1 批预热、3 批实测。
- 部署后首个 health 请求为 HTTP 200、`2811.80 ms`。此前请求可能已影响服务预热状态，不能将它与 Phase 8 严格作为 cold-start A/B。
- 当前测试进程没有 `PHASE8_ACCESS_TOKEN`。因此没有读取浏览器 token、cookie 或会话，且没有伪造认证；bootstrap、library、translations 和 mixed workload 均明确未测试。

## 客户端 A/B

主 benchmark 每档 1 批预热、3 批实测。A/B 均全部 HTTP 200、无 client timeout。

| 并发 | A client p50/p95/max ms | B client p50/p95/max ms | 观察 |
| ---: | ---: | ---: | --- |
| 1 | 648.45 / 913.80 / 943.28 | 643.69 / 941.27 / 974.34 | 无排队档，网络波动范围内 |
| 2 | 663.60 / 1400.97 / 1567.24 | 933.15 / 1590.76 / 1696.70 | 无排队档，样本很小，不据此归因 |
| 5 | 937.85 / 1766.00 / 1838.92 | 630.58 / 1373.81 / 2184.21 | p50/p95 改善，单个 max 仍受网络影响 |
| 10 | 1310.09 / 1965.44 / 2048.23 | 816.68 / 1950.90 / 2031.44 | p50 改善约 38% |
| 20 | 1724.37 / 3245.65 / 6300.23 | 1164.36 / 1706.36 / 2253.39 | p50/p95/max 分别改善约 32% / 47% / 64% |

## 服务端 A/B

`/api/v1/health` 每次稳定执行 1 条 SQL，`auth_ms` 约 0.003-0.007 ms，`external_http_request_count=0`。因此该 workload 可以直接观察 application pool checkout，不会混入 Auth 或外部请求开销。

为处理 Render 日志相对客户端的异步写入延迟，低并发档使用了每档独立预热 + 实测并留出空窗的隔离样本；每个窗口的性能事件数都与预期相符。并发 20 另有两次完整 60-request 样本用于决定保留与否。

| 并发 | 样本 | A total p50/p95 ms | B total p50/p95 ms | A acquisition p50/p95 ms | B acquisition p50/p95 ms | A query p50/p95 ms | B query p50/p95 ms |
| ---: | --- | ---: | ---: | ---: | ---: | ---: | ---: |
| 1 | 隔离，1 request | 249.244 / 249.244 | 192.835 / 192.835 | 0.027 / 0.027 | 0.029 / 0.029 | 123.887 / 123.887 | 127.766 / 127.766 |
| 2 | 隔离，2 requests | 187.660 / 187.683 | 218.243 / 245.002 | 0.028 / 0.029 | 0.035 / 0.039 | 124.194 / 124.201 | 123.897 / 124.968 |
| 5 | 隔离，5 requests | 188.059 / 313.612 | 191.993 / 288.114 | 0.025 / 126.093 | 0.033 / 101.299 | 123.980 / 124.455 | 126.995 / 127.335 |
| 10 | 隔离，10 requests | 541.031 / 790.014 | 193.582 / 333.803 | 352.449 / 601.055 | 2.719 / 147.555 | 123.897 / 124.625 | 124.545 / 127.871 |
| 20 | 完整，60 requests | 911.793 / 1641.201 | 546.229 / 883.302 | 723.546 / 1453.174 | 355.550 / 692.996 | 124.071 / 124.922 | 126.719 / 139.679 |
| 20 | B 重复完整，60 requests | - | 530.256 / 863.575 | - | 341.769 / 659.768 | - | 126.380 / 127.601 |

并发 20 的两次完整 B 样本分别将 acquisition p95 降低约 52% 和 55%，同时 query p95 分别只比 A 高约 12% 和 2%。这不构成明显的 query 尾延迟恶化；SQL query count 始终为 1。

### 小样本异常的处理

一次仅 20-request 的隔离 B 样本曾出现 `db_query_ms p95=668.858 ms`。因此没有立即保留，而是回读了 A 的完整 60-request 基线，并额外运行第二次完整 60-request B 复测。两次完整 B 样本的 query p95 为 `139.679 ms` 和 `127.601 ms`，均未重现该异常。该异常记录保留在此报告中，后续仍应监控高并发 query 尾延迟。

## 错误与稳定性

- 主 benchmark、隔离样本和完整复测的 health 请求均为 HTTP 200。
- client timeout：0。
- pool checkout timeout：0；当前 10 秒 timeout 未触及。
- Render 在 `2026-08-11T14:02:30Z` 至 `14:10:00Z` 的 error-level 日志查询为空。
- Supavisor 没有单独暴露给本次 CLI 的 provider 级日志或指标；因此不能声称已直接审计其内部日志。应用侧没有观察到 psycopg/pool 错误、HTTP 失败或超时，这仅证明本次请求链路未暴露 Supavisor 错误。

## 决策与停止点

满足批准的保留条件：max=4 对 5/10/20 并发的 acquisition 尾延迟有明确改善，尤其 10/20；完整 20 并发复测没有显示明显 query 尾延迟恶化，也没有新增错误或 timeout。因此不回退，保留 `min_size=1` / `max_size=4`。

认证 workload 仍未测试。下一步只有在维护者安全提供单次进程环境中的短期 token 后，才应以同一脚本运行认证和 mixed workload；本阶段到此停止，不继续任何其他优化。
