# Web Performance Phase 5: Bootstrap SQL and Supabase Auth Audit

日期：2026-08-11
范围：只读代码和线上 `web_request_performance` 日志审计。未修改生产代码、数据库 schema、云端配置或认证语义。

## 结论先行

线上数据支持两个彼此独立、且可以叠加的瓶颈：

1. `/api/bootstrap` 的主要时间花在数据库：一次样本为 `total_ms=5270.28`、`db_query_ms=3915.42`、`sql_query_count=51`。这不是单一慢 SQL 的已证结论，而是固定查询、批量读取、以及三个明确的逐项读取共同组成的结果。
2. 多个已认证请求会在本地 JWT 验签成功后调用 Supabase `/auth/v1/user`。在已观察的管理员请求中，这个单次外部请求为约 0.5 至 2.1 秒，是 `/api/v1/admin/dashboard` 和 `/api/v1/admin/users` 的主要认证耗时。

两项结论不矛盾：在 `/api/bootstrap` 样本中数据库查询远大于认证耗时；在两个管理员接口样本中，`supabase_user_ms` 则大于业务 SQL 时间。后续优化应分别测量、逐项实施和复测，不能把两者归因为同一个问题。

## 证据与限制

| 证据类型 | 可确认内容 | 不能确认的内容 |
| --- | --- | --- |
| 线上日志 | 路径、状态、总耗时、总 SQL 数、所有聚合 timing 字段、外部 HTTP 次数 | 单条 SQL 的文本、参数、逐条耗时、单条 p50/max |
| 源码调用链 | 每类查询由哪个函数产生、固定或随集合增长的查询数、认证 fallback 条件 | 当前线上用户的具体数据量和 JWT 私有值 |
| 浏览器会话 | 已认证页面和管理员页面可正常访问，相关日志由真实管理员会话触发 | 受控浏览器接口不导出 cookie、localStorage 或 bearer token，因此不读取 token 原文或用户隐私 |

Phase 3 的 `PerformanceConnection` 只把每次 `execute`/`fetch` 的时间累计为 `db_query_ms`，并只记录总 `sql_query_count`（`backend/app.py:257-292`）。因此，本报告不会伪造“某类 SQL 的线上 p50/max”；要得到该数据必须在一次后续、明确批准的观测改动中按安全分类采样单条语句时间，且不能记录 SQL 参数或正文。

## 线上观察值

| 路径 | 样本数 | total_ms | auth_ms | supabase_user_ms | db_acquisition_ms | db_query_ms | SQL 数 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| `/api/v1/session` | 1 | 2659.08 | 1767.79 | 912.16 | 381.96 | 443.30 | 5 |
| `/api/bootstrap` | 2，最大样本 | 5270.28 | 507.89 | 507.32 | 774.57 | 3915.42 | 51 |
| `/api/translations` | 1 | 2054.36 | 527.75 | 约 527.75 | 757.05 | 701.41 | 8 |
| `/api/v1/admin/dashboard` | 1 | 4257.11 | 2127.18 | 2126.70 | 1164.57 | 896.23 | 10 |
| `/api/v1/admin/users` | 1 | 4039.89 | 1322.30 | 1321.81 | 1576.72 | 1071.16 | 12 |

这些是线上 smoke 样本，不是稳定 p95 benchmark。`/api/bootstrap` 的两个样本总耗时为 5221.06 和 5270.28 ms；本报告引用较慢样本以对应 51 条 SQL 的审计。

## Agent A: Bootstrap SQL Profiling

### 实际调用链

```text
认证 middleware
  -> resolve_cloud_request_user()
  -> resolve_cloud_user() 的业务用户映射/状态同步
  -> bootstrap()
       -> bootstrap_material_payloads()
       -> translation_payloads()
       -> review events / subscription pending count / recent run results
```

入口为 `backend/app.py:5325-5383`。认证中与业务用户映射相关的调用位于 `backend/app.py:2248-2365`。请求内连接与查询统一计数，因此线上 `51` 包含认证阶段和 route handler，而非只有 `bootstrap()` 函数体。

### 51 条 SQL 的完整来源

对一个已经关联 Supabase identity、状态正常的用户，`resolve_cloud_user()` 每个请求仍执行约 5 条业务库 SQL：

1. 按 `(provider='supabase', subject)` 联结读取用户。
2. `INSERT ... ON CONFLICT DO NOTHING` 确保 identity 关联存在。
3. 再次联结读取已关联用户。
4. 更新本地 `users` 的最近登录时间、已验证邮箱状态和可用邮箱。
5. 读取完整本地用户作为 middleware 的结果。

对应代码在 `backend/app.py:2256-2352`。这 5 条不是按材料或 review 数量增长的 N+1，但会出现在每个已认证请求中。

在当前线上 `/api/bootstrap` 样本中，余下约 46 条来自 handler。对于“存在材料”的典型请求，其查询数可由下式完整表示：

```text
H = 14 + 2Rv + Src + Ref + T(1 + Tm) + U + R + S + K

总 SQL = 5（认证用户映射）+ H
```

变量含义如下：

| 符号 | 含义 | 查询数变化 |
| --- | --- | ---: |
| `Rv` | 至少有一个材料带 current revision | `+2`：批量 revision 和批量 segment |
| `Src` | 至少有一个材料有 source_id | `+1`：批量 source name |
| `Ref` | 至少有一个被纳入返回值的 reference | `+1`：批量 reference revision |
| `T` | 有译文记录 | `+1`：批量 translation revision |
| `Tm` | 有译文记录关联 material_id | `+1`：批量 material preload（仅在 `T=1` 时） |
| `U` | 缺少持久 source snapshot 的旧译文产生的恢复读取总数 | 每条 0 至 3 条 |
| `R` | 返回的 review item 数 | 每项 1 条 review event 查询 |
| `S` | subscription 数 | 每项 1 条 pending count 查询 |
| `K` | recent evaluation run 数，最多 8 | 每项 1 条 model result 查询 |

`14` 是该材料非空场景下的固定查询集合：owner、材料列表、所有 references、AI reference results、未应用 extraction drafts、source 列表、provider profiles、terms、译文列表、review 列表、prompts、subscriptions、pending subscription item 列表、recent evaluation run 列表。

典型的已有材料/来源/reference/译文情况下，固定部分为 `14 + 2 + 1 + 1 + 2 = 20`。线上 handler 的约 46 条 SQL 因而有约 26 条动态残差：`U + R + S + K = 26`。这完整解释了 `5 + 46 = 51` 的来源，没有未归类的 bootstrap 查询路径。

现有日志不记录 `U`、`R`、`S`、`K` 的实际值，因此不能把这 26 条再诚实地拆成确切的线上数量；上式是由源码覆盖全部路径得到的精确结构，而不是对用户数据的猜测。

### 查询分类

| 查询类别 | 调用位置 | 次数/增长方式 | 是否 N+1 | 后续可行方向 |
| --- | --- | --- | --- | --- |
| 认证用户映射 | `resolve_cloud_user()`，`backend/app.py:2256-2352` | 已关联正常用户约 5 条/请求 | 否；固定重复工作 | 单独审计，不与 Bootstrap 批处理混改 |
| 材料、current revision、segments、source name | `bootstrap_material_payloads()`，`backend/app.py:3187-3210` | 1 个材料列表查询；revision/segment/source 各最多 1 个 `IN (...)` 查询 | 否 | 查询数已批量化；返回文本/segment 行数仍随材料规模增长 |
| references 与 reference revisions | `backend/app.py:3228-3265` | references 1 条；reference revisions 最多 1 条 `IN (...)` | 否 | 已批量化；可在后续检查 payload 大小和索引，不应先改为逐项 JOIN |
| AI references 与 extraction drafts | `backend/app.py:3323-3347` | 各 1 条批量查询 | 否 | draft 会读回每材料所有未应用 draft，再在 Python 取最新，行数可随历史增长 |
| sources、provider profiles、terms、prompts | `bootstrap()`，`backend/app.py:5339-5367` | 各 1 条 | 否 | 固定查询数；`SELECT *` 和完整 prompt/term 内容会使结果大小随数据增长 |
| 译文及 version preload | `translation_payloads()`，`backend/app.py:3856-3945` | 主列表 1 条；revision 1 条；material preload 最多 1 条 | 主路径否 | 已批量化；保留现有响应结构 |
| 旧译文 source snapshot 恢复 | `recovered_translation_source_snapshot()`，`backend/app.py:3757-3803` | 每条旧译文 0 至 3 条：material、revision、evaluation snapshot | 是，限旧数据 | 新写入已经保存 snapshot；可单独处理遗留记录或批量 preload |
| review events | `bootstrap()`，`backend/app.py:5348-5351` | `1 + R` | 是 | 一次 `IN(review_ids)` 查询，再按 review id 分组；保持每组按 `created_at DESC` |
| subscription pending count | `backend/app.py:5368-5371` | `1 + S`，外加 pending item 列表 1 条 | 是 | `GROUP BY subscription_id` 一次取回所有 count |
| recent run model results | `backend/app.py:5372-5378` | `1 + K`，`K <= 8` | 是但有上界 | `IN(run_ids)` 一次读取，再按 run id 分组 |

本次真实样本只有总 `db_query_ms=3915.42`，不具备每类查询的总耗时、单条 p50 或 max。源码中的 instrumentation 也刻意不记录 SQL 文本、参数、译文、材料正文或用户数据；这项安全属性应保留。

### 对重点对象的结论

- review events：确认存在 N+1，是最小而明确的 batch 候选。
- subscription pending count：确认存在 N+1，适合在 review events 之后作为独立小改动。
- recent run results：确认存在 N+1，但最多 8 条；收益取决于实际 recent run 数。
- references：已经批量读，不是当前的查询数 N+1。
- extraction drafts：已经批量读，不是 N+1；但会随着未应用历史 drafts 增加传输/反序列化量。
- revisions 与 segments：已经批量读，不是 N+1；完整原文和 segment 数据量仍会影响查询、网络和 JSON 序列化。

## Agent B: Supabase Auth `/user` Fallback

### 实际认证路径

```text
Bearer token
  -> cached SupabaseJWTAuthProvider / PyJWKClient
  -> JWKS 取 signing key（缓存 miss 才会外网请求）
  -> 本地验证 RS256/ES256 签名、exp、iss、aud、sub
  -> _email_is_confirmed(claims)
       -> false 时：GET Supabase /auth/v1/user
  -> resolve_cloud_user(): 本地 identity 映射、is_active/status 检查
  -> route；管理员 route 另从本地 users 表检查 role
```

middleware 会对有 Bearer token 的 Supabase 模式请求执行该路径（`backend/app.py:2455-2524`），并通过 `asyncio.to_thread` 将同步认证工作放在线程中（`backend/app.py:2457-2461`）。`cloud_auth_provider()` 以 `lru_cache` 保持同一个 `PyJWKClient`，所以 JWKS 缓存可跨请求复用（`backend/app.py:2220-2245`）；它没有缓存 `/auth/v1/user` 响应。

### `/auth/v1/user` 的精确触发条件

`backend/catti_api/auth.py:105-154` 的顺序是：

1. 请求有非空 Bearer token，且当前模式有 Supabase URL。
2. JWT signing key 能从 JWKS 取得。
3. JWT 完成本地签名、`exp`、`iss`、`aud`、`sub` 验证。
4. `_email_is_confirmed(claims)` 返回 `false`。
5. 配置了 Supabase anon key，于是同步 `GET /auth/v1/user`，并记录 `supabase_user_ms`。

被认可为“邮件已确认”的 claim 仅为：

| 位置 | 被接受的值 |
| --- | --- |
| `app_metadata.email_verified` | 严格布尔值 `true` |
| `app_metadata.email_confirmed` | 严格布尔值 `true` |
| 顶层或 `app_metadata` | 非空字符串 `confirmed_at` 或 `email_confirmed_at` |

顶层 `email_verified=true` 和 `user_metadata.email_verified=true` 都不会被当前函数认可。代码位于 `backend/catti_api/auth.py:36-51`。

### 真实管理员 token 的可确认事实

本报告不读取或输出 token、用户 id、邮箱或原始 claims。以下是安全且足够的结论：

- 已认证管理员请求成功到达 route，且日志具有非零 `supabase_user_ms`。
- `/auth/v1/user` 在源码中只会发生在本地 JWT 验签之后、且 `_email_is_confirmed(claims)` 为 false 时。
- 因此，真实管理员 JWT 满足签名/`exp`/`iss`/`aud`/`sub` 验证，但其 payload 不满足当前邮件确认 claim 白名单。
- 受控浏览器不允许导出 cookie 或 token，故无法再区分“字段完全不存在”“字段在不同位置”“类型不符”或“空字符串”。不能把这一未知部分误报为已确认的具体 claim 结构。

线上样本显示 fallback 并非偶发：`/api/bootstrap` 为 507.32 ms，`/api/v1/session` 为 912.16 ms，`/api/v1/admin/users` 为 1321.81 ms，`/api/v1/admin/dashboard` 为 2126.70 ms。

### 安全边界与是否可只依赖 JWT claims

对于已经有 `user_identities` 关联的正常账户，可以安全地把经过现有签名、过期时间、issuer、audience 和 subject 验证后的 `sub` 用作身份主体；这不等于信任前端可控的角色资料。普通请求仍必须执行本地业务用户检查：

- `resolve_cloud_user()` 读取本地 identity/user，并检查 `is_active` 和 `status='active'`（`backend/app.py:2256-2352`）。
- `require_admin()` 再从本地 `users` 表读取 `role` 和 `is_active`，不会相信 JWT `role` 或 `user_metadata`（`backend/app.py:3018-3024`）。
- 因而业务封禁、账号禁用、业务角色和管理员权限继续由业务数据库决定。

仍需要向 Supabase 查询或进行等价的受控再验证的情况包括：首次 identity 关联时需要权威邮箱/确认状态、当前 token 缺少满足安全策略的邮件确认声明、或产品要求立即反映 Supabase 侧 session 撤销/封禁时。当前代码的 `/user` 调用只用于补充邮件确认和邮箱；调用失败不会使一个已本地验签的 token 自动失效，而是返回 `email_verified=false`。因此不能把它误当作完整的 Supabase 撤销检查。

不得删除 JWT 签名、`exp`、`iss`、`aud` 或 `sub` 校验，也不得把 JWT 的 role、`user_metadata` 当作管理员授权依据。

## 推荐的两个下一步修改方案（暂不实施）

### 方案 1：批量读取 Bootstrap review events

在 `bootstrap()` 已拿到 review 列表后，若 `review_ids` 非空，使用一条 `WHERE review_item_id IN (...) ORDER BY review_item_id, created_at DESC` 查询，按 review id 在 Python 分组并回填 `events`。保持空列表、事件顺序和响应 JSON 结构不变。

- 预期收益：把 `1 + R` 改为最多 2 条查询，少掉 `R-1` 次跨区数据库往返；这是当前 51 条 SQL 中最清晰、影响 Bootstrap 的 N+1。
- 风险控制：不改 schema、不改 API contract、不改权限；单独加回归测试验证每个 review 的事件顺序和空事件数组。
- 需要复测：`/api/bootstrap` 的 SQL count、`reviews_query_ms`、`db_query_ms`、总耗时。

### 方案 2：对成功的 Supabase `/auth/v1/user` 结果做极短进程内缓存

仅缓存成功的 `/auth/v1/user` profile，key 使用 bearer token 的不可逆 SHA-256 摘要，TTL 同时受一个很短的上限和 JWT `exp` 限制。每个请求仍先执行现有 JWKS 和 JWT 验签；缓存只避免重复的 `/user` 网络请求。缓存不记录 token、hash、邮箱或 profile，不缓存失败结果；`resolve_cloud_user()` 和所有业务角色/账号状态检查仍在每个请求执行。

- 预期收益：同一 Render process 的重复已认证请求，缓存命中可避开本次实测 0.5 至 2.1 秒的 `/auth/v1/user` 外部往返。
- 风险控制：不改变签名验证、不改变本地禁用/管理员权限检查；TTL 很短且不超过 token 到期时间；进程重启自动失效，不引入 Redis 或分布式共享状态。
- 需要复测：冷缓存与热缓存的 `/api/v1/session`、`/api/bootstrap`、`/api/v1/admin/dashboard`、`/api/v1/admin/users`，以及封禁用户和邮件确认保护的认证合同测试。

建议顺序：先实施方案 1 并 benchmark，再实施方案 2 并 benchmark。两者应由单一修改 Agent 串行完成，避免同时改动 SQL 与 Auth 后无法归因。

## 本轮结论

本轮只完成审计。最值得优先处理的、低风险且有明确代码依据的改动是：Bootstrap 的 review event 批量读取，以及保留完整 JWT/业务权限校验前提下的极短 `/auth/v1/user` 成功结果缓存。等待维护者确认后再开始任何生产代码修改。
