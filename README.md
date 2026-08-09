# 译研台｜CATTI 日语二笔训练平台

本地优先的日译中训练工具：可靠材料导入、限时作答、真实多模型评阅、错误高亮、复盘、词条和 Anki 导出在同一闭环中完成。

## 启动

```powershell
npm install
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r backend\requirements.txt
.\start-local.ps1
```

打开 [http://localhost:3000](http://localhost:3000)。首次启动先创建本地 Owner 账号；已有资料、PDF 修订和复盘数据会归入此账号。

## 首个验收：真实 API 评审

1. 在“模型与设置”中新增 OpenAI、DeepSeek 或 OpenAI-compatible Profile。
2. 输入自己的 API Key。Key 仅保存在 Windows 凭据管理器；数据库与浏览器都不保存明文。
3. 点击“测试连接”。只有通过测试的模型才会显示在练习台并可参与评阅。
4. 选择一个或多个模型提交译文。模型独立并行评阅；调用、超时或 JSON 校验失败会明确显示失败原因，绝不生成演示分数或伪造建议。

## PDF 与 OCR

- 上传 PDF 后，在资料库点击“校准 PDF”。
- 系统按页面坐标提取候选块，识别重复页眉页脚、页码和宣传/元数据；它们保留在校准台而不会静默进入正文。
- 默认使用段落翻译单元，也可按句拆分；可手动保留、排除、编辑、调序、合并与拆分。
- 确认后只生成新的材料修订版，不覆盖原始 PDF、既有手改版本或历史评阅。
- 原生文本质量不足时会尝试本地 PaddleOCR；OCR 失败仍可进入人工校准。

## 账号、权限与运营后台

- 本地使用 Argon2 密码与 CSRF 会话；云端切换为 Supabase Auth，业务用户 ID 与既有资料所有权保持不变。
- 支持 learner、contributor、reviewer、admin、owner 五级角色，最后一个 Owner 不可降级、封禁或删除。
- 管理后台包含用户、投稿快照、公共内容、官方提示词、持久任务、审计和平台设置；管理员不能读取私人训练正文或用户 API Key。
- 未登录访客只能访问已审核发布的公共材料和已核验参考译文；未验证邮箱只能浏览和完善账号。

## 已实现的本地功能

- TXT、Markdown、DOCX、PDF、手工 URL 导入及原始文件/网页快照保存。
- 参考译文、材料修订历史、段落化练习台与可暂停的倒计时。
- CATTI 日译中结构化评阅预设、错误严重度/类别、高亮、模型共识与分歧。
- 复习卡去重：同一次作答中多个模型指出同一错误时合并为一张卡，保留模型来源；“再看／较难／掌握”均有事件历史。
- 术语与问题详情可多开、拖动、缩放；窗口布局保存在本机浏览器。
- 词条与复盘卡导出 `.apkg`；可测试本机 AnkiConnect。
- RSS/Atom 来源订阅与手动检查；新内容一律待审核，不自动公开或导入。
- 本地注册、登录、密码哈希、会话与按账号数据隔离。

## 云端部署架构

生产模式使用 Cloudflare 提供前端，并将 `/api/*` 同源转发到后端（例如 Render）。模型评阅、PDF 重处理等耗时动作会先写入 PostgreSQL 的持久任务队列，浏览器只轮询任务结果，因此不会把模型推理时间卡在 Cloudflare 的请求时限里。

推荐的生产形态是独立 API 与 Worker：二者共享同一个 `DATABASE_URL`、Supabase Storage 配置和部署 Secret（包括 `CATTI_SECRET_MASTER_KEY`），并使用 `CATTI_TASK_MODE=worker`。仓库仍提供 `railway.toml` 与 `railway.worker.toml`，两个服务启动时都先运行 `python -m alembic -c backend/alembic.ini upgrade head`，再启动 API 或 `python -m backend.worker`。如果只使用一个 Render Web Service，可保留 `CATTI_TASK_MODE=inline` 并启用默认的 `CATTI_EMBEDDED_WORKER=1`：应用会在同一进程中启动受数据库租约保护的后台执行器；未来扩容为独立 Worker 时只需改回 `worker` 并关闭嵌入式执行器。PostgreSQL 下的 custom schema、migration 和 seed initialization 使用固定 `pg_advisory_lock` 在同一数据库 session 中串行执行，完成或失败后均释放锁。

将 `.env.example` 中的 Supabase、`DATABASE_URL`、`CATTI_SECRET_MASTER_KEY`、正式域名 CORS 与 `CATTI_API_ORIGIN` 配置到对应平台，并在 API/Worker 设置 `CATTI_AUTH_MODE=supabase`、`CATTI_STORAGE_MODE=supabase`。Worker 可通过 `CATTI_WORKER_LEASE_SECONDS`、`CATTI_WORKER_HEARTBEAT_SECONDS` 和 `CATTI_WORKER_POLL_SECONDS` 调整租约与轮询；心跳间隔必须小于租约的一半。主密钥必须是 32 字节随机值的 URL-safe Base64；用户模型 Key 使用逐条数据密钥的 AES-GCM 信封加密。

## GPT 与中转站兼容

模型配置页的“其他 OpenAI-compatible”默认使用 Chat Completions；Base URL 填到版本根路径（通常以 `/v1` 结束），不要填完整的 `/chat/completions` 路径。评阅会在用户消息中明确要求一个小写 `json` 对象；遇到不支持 `response_format` 的中转时，会自动回退到普通文本 JSON 请求。GPT-5 系列会自动省略不兼容的 `temperature`，优先使用 `max_completion_tokens`，若网关只接受旧字段则自动回退。可在模型配置中显式选择 Responses 或 Chat Completions，适配只提供其中一种接口的中转站。

上线前先调用 `/api/v1/admin/migration/dry-run` 比较账号、业务表、所有权、文件数与哈希。没有 Supabase 云配置时，应用不会发起云端连接并继续使用 SQLite、本地文件、Windows 凭据库和内联任务。

## 验证

```powershell
npm test
npm run lint
.\.venv\Scripts\python.exe -m py_compile backend\app.py
```
