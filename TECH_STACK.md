# CATTI 项目技术栈与运行方式

> 检查依据：当前仓库中的源代码、`package.json`、`package-lock.json`、Python 依赖文件、迁移文件、`railway*.toml`、Vite/Worker 配置和本地 `.venv` 的已安装版本。
>
> 本文只记录现状，不修改业务代码。凡是仓库中没有配置或无法从代码证明的部署事实，明确写为“无法从代码确认”。依赖文件使用版本范围而非完整锁定版本；下文的本地版本仅代表本次检查所见的工作区 `.venv`/`package-lock.json`，不等于线上一定使用这些版本。

## 1. 总体架构

当前项目是“Cloudflare 前端壳 + FastAPI 业务 API + 业务数据库/对象存储 + 可选外部 AI”的架构。Cloudflare Worker 负责前端和 `/api/*` 反向代理；真正的 PDF、OCR、数据库和 AI 逻辑在 FastAPI 进程或独立任务进程中执行。

```mermaid
flowchart LR
    B[浏览器] --> CF[Cloudflare Worker / Vinext]
    CF --> FE[React 前端页面]
    CF --> P[FastAPI API 代理]
    P --> DB[(SQLite 或 PostgreSQL)]
    P --> AUTH[Supabase Auth JWKS / User API]
    P --> ST[本地文件或 Supabase Storage]
    P --> AI[OpenAI / DeepSeek / OpenAI-compatible API]
    P --> URL[用户指定的公开 URL]
    Q[可选独立 worker.py] --> DB
    Q --> ST
    Q --> AI
```

各类工作实际在哪里执行：

| 工作 | 实际执行位置 |
|---|---|
| 浏览器界面、页面状态、表单 | 浏览器中的 React 客户端组件 |
| Cloudflare 静态/页面服务 | Cloudflare Worker 的 Vinext 运行时；Worker 入口是 `worker/index.ts` |
| `/api/*` 转发 | Cloudflare Worker 中的 `app/api/[...path]/route.ts`，转发到 `CATTI_API_ORIGIN` |
| 业务 API、权限、数据库读写 | FastAPI 的 `backend/app.py` 及 `backend/catti_api/*` |
| PDF 文本层提取、版面块分析 | pypdf 在 FastAPI 上传请求中读取文本层；重处理优先交给现有 queue/embedded worker，inline 本地兼容路径放入线程 |
| OCR | PaddleOCR 在现有 queue/embedded worker 或 inline 线程中执行；不在 FastAPI async event loop 中直接执行 |
| URL 导入 | FastAPI 通过 `aiohttp` 抓取，BeautifulSoup 和 Python 规则解析 |
| AI 评阅 | FastAPI 调用外部 AI HTTP API；不是浏览器直接调用 |
| 可选后台队列 | 独立 `python -m backend.worker` 进程，或同一个 FastAPI 进程中的 embedded worker |

仓库同时保留了一套 Cloudflare D1/Drizzle 的 starter 代码，但 `.openai/hosting.json` 中 `d1`、`r2` 都是 `null`，业务 API 也没有使用这套 D1 作为当前业务数据库。因此，不能把 D1 误认为当前项目的主数据库。

## 2. 前端

### 技术组成

- 框架：React 19；页面文件采用 Next App Router 约定（`app/layout.tsx`、`app/page.tsx`），但实际构建/运行使用 Vinext，而不是标准的 `next dev/build/start`。
- 构建工具：Vite 8 + Vinext 0.0.50；Cloudflare Vite 插件负责 Worker 环境集成。脚本是 `vinext dev`、`vinext build`、`vinext start`。
- 运行平台：Cloudflare Workers。`worker/index.ts` 是 Worker 入口，使用 `nodejs_compat`，并处理 Vinext 的图片优化。
- UI/CSS：Tailwind CSS 4 通过 `@tailwindcss/postcss` 和 `app/globals.css` 引入；实际界面大量使用该文件中的自定义 CSS 类和 CSS 变量。可拖动/调整大小的浮窗使用 `react-rnd`。
- 路由：实际只有根页面和 API catch-all 是主要入口。`app/page.tsx` 渲染一个大的客户端应用 `CattiApp`；`home`、`library`、`translations`、`practice`、`review`、`settings`、`admin`、`trash` 等是 React 状态切换的内部视图，不是独立的浏览器 URL 路由。代码没有找到 React Router，也没有找到用 `window.history` 或 `useRouter` 做这些视图的 URL 路由。
- 状态管理：React 自带的 `useState`、`useEffect`、`useMemo`、`useCallback`、`useRef`；没有 Redux、Zustand 等全局状态库。部分草稿、筛选条件和阅读位置使用按用户隔离的 `localStorage`，并设置了 7 天 TTL。
- HTTP 请求：原生 `fetch`，封装在 `app/catti-api.ts`；没有 Axios。请求会带 `Authorization: Bearer ...`（若有 Supabase access token）、CSRF 头和 `credentials: include`。

### 登录状态如何保存

`app/catti-auth.ts` 使用 `@supabase/supabase-js` 创建客户端，配置了：

- `persistSession: true`：Supabase 会在浏览器端持久化 session；
- `autoRefreshToken: true`；
- `detectSessionInUrl: true`；
- `flowType: "implicit"`。

云端模式下，前端通过 Supabase Auth 登录，再把 access token 放入 API 请求的内存客户端配置中并发送给 FastAPI。仓库中没有前端直接读 Supabase Database 或 Storage 的代码。

本地模式不同：FastAPI 设置 HttpOnly 的 `catti_session` cookie，并配合 CSRF token；前端不能直接读取 HttpOnly cookie。这两套模式由 `/api/v1/auth/config` 和 `CATTI_AUTH_MODE` 决定。

### Cloudflare 具体部署内容

代码可以确认的是：

1. Cloudflare Worker 承载 Vinext 页面和 API 代理。
2. `app/api/[...path]/route.ts` 把 `/api/<path>` 转发到 `CATTI_API_ORIGIN`；本地开发时回退到 `127.0.0.1:8000`。
3. Worker 入口期待 `ASSETS`，并对 `/_vinext/image` 使用 `IMAGES` 做图片转换。
4. `.openai/hosting.json` 只显示项目标识，没有 D1/R2 绑定；`d1`、`r2` 明确为 `null`。

仓库没有足够信息确认 Cloudflare 控制台是否已经配置了 `ASSETS`、`IMAGES`、环境变量或自定义域，也没有 region 字段。不能从代码确认 Cloudflare 的实际部署 region。

## 3. 后端

### 运行时和启动方式

- Python：依赖声明没有固定 Python 版本；本次工作区 `.venv` 是 Python 3.11.4。仓库没有发现 `.python-version`、Dockerfile 或 Render 配置来锁定线上版本。
- FastAPI：声明 `>=0.115,<1.0`；本地已安装 0.141.1。
- ASGI Server：Uvicorn；声明 `>=0.30,<1.0`，本地已安装 0.52.1。
- 应用入口：`backend.app:app`。
- 仓库内可见的 Web 启动命令（实际写在 Railway 配置中）：

  ```text
  python -m alembic -c backend/alembic.ini upgrade head && python -m uvicorn backend.app:app --host 0.0.0.0 --port $PORT
  ```

- 仓库没有 `render.yaml`，也没有 Render dashboard 配置，因此“Render 实际启动命令”无法从代码确认。上面是 Railway 配置中的启动命令，不能直接证明线上 Render 使用了它。
- 启动命令没有 `--workers`，也没有 Gunicorn/Hypercorn 配置。若线上实际使用这条 Uvicorn 命令，则 Uvicorn 默认是 1 个 worker process；实际 Render worker 数仍无法从仓库确认。
- `railway.toml` 还设置了健康检查 `/api/v1/health`、120 秒超时和失败重启最多 5 次；这是 Railway 配置，不是 Render 配置。

### async/sync 使用方式

FastAPI 路由同时存在 `async def` 和普通 `def`：

- 普通 `def` 路由由 FastAPI 放入线程池执行。
- `async def` 路由使用 `aiohttp`/`httpx` 时有异步 I/O。
- PDF 上传的 `async def` 路由不再直接调用同步的 `reprocess_material()`：有可用任务队列时写入 `processing_tasks`，本地 inline 兼容模式用 `asyncio.to_thread` 执行。这样重处理不会直接占用 FastAPI event loop；inline 模式的 HTTP 请求仍会等待任务完成。
- `/reprocess` 的普通 `def` 版本会占用 FastAPI 线程池；embedded worker 会用 `asyncio.to_thread(worker.run_once, ...)` 把队列工作放到线程中，但它仍与 Web 进程共享 CPU、内存和数据库。

### 主要目录和模块职责

- `backend/app.py`：当前业务核心大文件。包括 FastAPI 路由、Pydantic schema、认证接入、材料导入、PDF 处理、OCR 调用、AI provider 调用、评阅流程和大量 SQL。
- `backend/worker.py`：持久化任务表的队列消费者；处理 `pdf_reprocess` 和 `evaluation` 任务。
- `backend/catti_api/config.py`：环境变量、认证模式、存储模式、任务模式和超时等配置。
- `backend/catti_api/auth.py`：本地 session、云端 Supabase JWT 验证及用户映射。
- `backend/catti_api/storage.py`：本地文件存储和 Supabase Storage REST 存储。
- `backend/catti_api/db_compat.py`：SQLite/PostgreSQL 兼容连接层和 SQL 占位符适配。
- `backend/catti_api/migration.py`、`backend/alembic/`：初始化、迁移、PostgreSQL 安全设置。
- `backend/catti_api/tasks.py`：任务入队、抢占、租约、完成/失败/重试。
- `backend/catti_api/permissions.py`、`repositories.py`、`rate_limit.py`：权限、数据访问封装和限流辅助。

## 4. 数据库和用户系统

### Supabase 负责什么

Supabase 在当前代码中不是由浏览器直接使用的“一整套 BaaS”。它被后端按需使用：

- Auth：云端登录身份的 JWT/JWKS 校验，必要时请求 `/auth/v1/user`。
- Storage：云端材料原文件、头像等对象的保存和读取。
- Database：如果 `DATABASE_URL` 指向 Supabase PostgreSQL，那么 Supabase Postgres 是业务数据库；后端通过 `psycopg`/SQLAlchemy 兼容层直接连 PostgreSQL。

### Database

业务数据表由 `backend/app.py` 的 schema/初始化逻辑和 Alembic 维护，包括用户、session、材料、版本、素材文件、提取草稿/块、segments、翻译、provider、评阅、任务、审核、订阅、审计等。

- 没有 `DATABASE_URL` 或使用 SQLite scheme：默认是 `data/catti.db`。
- 使用 PostgreSQL URL：后端通过 `psycopg` 连接；Alembic 在 PostgreSQL 上使用迁移和 advisory lock。
- `drizzle.config.ts` 指向的是 Cloudflare D1/SQLite starter，`db/schema.ts` 为空，当前业务 API 没有使用 Drizzle/D1。

### Auth、Storage 与密钥

- 前端只直接访问 Supabase Auth SDK；没有直接访问 Supabase DB/Storage 的前端代码。
- 后端业务数据访问 `DATABASE_URL`；后端以服务端方式访问 Supabase Auth 和 Storage。
- Supabase Storage REST 请求使用 `SUPABASE_SERVICE_ROLE_KEY`，代码中同时放入 `Authorization: Bearer ...` 和 `apikey` 请求头。该 key 只在后端配置/运行时使用，不应出现在前端。
- 云端对象 key 类似 `materials/{owner}/{material}/{asset}`、`avatars/{owner}-{hash}{ext}`；本地模式则放在 `data/material-assets`。
- API provider key：本地模式通过 Windows `keyring`；云端模式通过 `CATTI_SECRET_MASTER_KEY` 保护的 AES-GCM 加密存储，密文在业务数据库的 `encrypted_secrets` 等表中，provider profile 通过 `secret_ref` 引用。文档不输出任何真实 key。

### RLS 和管理员权限

`backend/catti_api/migration.py` 在 PostgreSQL 上会：

- 检查业务表所有权；
- 对表启用 Row Level Security；
- 撤销 `anon`、`authenticated` 对表和 sequence 的直接权限；
- 加入不可变审计日志触发器。

但仓库搜索不到 `CREATE POLICY`。因此，当前代码能证明的是“RLS 被开启，直接匿名/普通 Supabase 角色权限被收紧”，不能证明仓库定义了按用户隔离的 RLS policy。实际访问隔离主要由后端的 owner/admin SQL 条件和 `require_permission` 应用层权限完成。Supabase 控制台中可能另有 policy，但无法从本仓库确认。

管理员页面由前端视图展示，真正的保护在后端权限检查；管理员角色/权限存在于业务数据库。未来新增接口必须继续调用权限检查，不能只依赖前端隐藏菜单或只依赖 RLS。

## 5. PDF 处理

### 当前真实流程

```mermaid
flowchart TD
    A[浏览器上传 PDF] --> B[FastAPI 读取整个上传体]
    B --> C[pypdf 读取 BytesIO 文本层]
    C --> D{提取到可用文本?}
    D -- 否 --> E[返回 422；当前上传流程不会进入 OCR]
    D -- 是 --> F[写入 materials / revision / segments]
    F --> G[保存原始 PDF 到本地或 Supabase Storage]
    G --> H{任务模式}
    H -- worker/embedded --> I[写入 processing_tasks，HTTP 尽快返回]
    H -- inline 本地 --> J[asyncio.to_thread 执行兼容重处理]
    I --> K[现有 worker claim pdf_reprocess]
    J --> L[PyMuPDF 按页读取 text blocks]
    K --> L
    L --> M{质量 < 0.55?}
    M -- 否 --> N[保存 native extraction draft / blocks]
    M -- 是 --> O[按页渲染图片并运行 PaddleOCR]
    O --> P[保存 OCR extraction draft / blocks]
    N --> Q[任务完成]
    P --> Q
```

具体行为：

1. 支持扩展名包括 `.txt`、`.md`、`.markdown`、`.docx`、`.pdf`；上传大小上限是 20 MiB，PDF 页数上限由 `PDF_MAX_PAGES` 配置，默认 100。上传代码执行 `await file.read(MAX_IMPORT_BYTES + 1)`，所以先把整个上传文件读入内存。
2. PDF 的初次导入使用 `pypdf.PdfReader(io.BytesIO(content))`，逐页调用 `page.extract_text()`。也就是说，优先读取 PDF 已有文本层，不先 OCR。
3. 如果最终没有可用文本，接口返回 422。当前这条“上传并导入”路径不会因此自动启动 OCR；扫描型、完全没有文本层的 PDF 会在保存材料前被拒绝。代码中的 OCR fallback 主要用于后续 `reprocess`，因此“无文本扫描 PDF 上传后自动 OCR”不是当前实际行为。
4. 初次有文本时，先创建 material、revision、segments，并把原始 PDF 写入本地文件或 Supabase Storage。
5. 对 PDF，上传接口保存初始材料后会安排 `pdf_reprocess`。worker/embedded 模式写入现有任务表并由已有 worker 消费；没有队列的本地 inline 模式仍执行同一重处理函数，但放入 `asyncio.to_thread`。任务取回原始 asset；云端模式会把 Storage 响应的完整 bytes 写入临时目录，随后用 PyMuPDF `fitz.open`。
6. `classify_blocks` 逐页调用 `page.get_text("blocks")`，根据位置、重复块、页眉页脚、标题和正文等启发式规则分类，并将 extraction draft 和 extraction blocks 写回数据库。
7. 当版面质量分数低于 0.55 且能得到 OCR 结果时，OCR blocks 替代 native blocks；否则保留 native 结果或记录 OCR 不可用。

### 32 页是否一次加载全部页面

答案需要拆成两部分：

- **不是把 32 页的渲染图片一次性放在内存里。** PyMuPDF 和 OCR 循环都是逐页打开/渲染/预测；代码没有建立一个包含 32 张图片的列表。
- **但整个 PDF 文件会一次性在内存中出现。** 上传阶段完整读取到 `content`，pypdf 用 `BytesIO(content)` 读取；云端 reprocess 还会完整读取 Storage 响应。所有页的文本/块元数据会累积到 Python 列表中，直到写入数据库。因此大文件、复杂页面或很多文本仍会产生明显内存压力。

## 6. OCR

- 框架：PaddleOCR。
- 推理运行库：PaddlePaddle。
- 代码调用：`PaddleOCR(lang="japan")`，没有指定 GPU、device、模型路径或 OCR 版本。
- 本次本地环境：PaddleOCR 3.7.0、PaddlePaddle 3.3.1、PyMuPDF 1.28.0、NumPy 2.3.5；Paddle 运行时报告设备为 `cpu`。
- 模型名称：在本次本地 PaddleOCR 3.7.0 的语言映射中，`lang="japan"` 对应 `PP-OCRv6_medium_det` 检测模型和 `PP-OCRv6_medium_rec` 识别模型。但源代码只写了语言，不固定这两个模型名；requirements 也是 `paddleocr>=3.0,<4.0`，所以线上解析到其他 3.x 版本时不能保证模型完全相同。
- 初始化：`run_local_ocr()` 第一次真正需要 OCR 时，在 `OCR_ENGINE_INIT_LOCK` 保护下 lazy 创建一个进程级 engine；后续调用复用同一实例。不在 FastAPI startup 强制预热。另有推理锁保证同一进程不会并发使用同一个 engine。
- 常驻内存：engine 保存在进程级变量中，进程生命周期内复用；进程退出才释放。模型文件仍由 Paddle 自己缓存到本地模型目录。
- CPU thread 数：代码和 `.env.example` 没有设置 Paddle/PaddlePaddle 的 CPU 线程数，也没有 `OMP_NUM_THREADS` 等配置；实际使用 Paddle 默认值，具体数目无法从仓库确认。
- OCR 任务位置：上传后的自动 reprocess 优先进入现有 `processing_tasks`，由独立 worker/embedded worker 执行；本地 inline 兼容路径在 `asyncio.to_thread` 中执行。
- 是否阻塞普通请求：重处理不再直接阻塞 FastAPI async event loop。embedded 模式仍与 Web 进程共享 CPU/RAM；独立 worker process 才能提供进程级资源隔离。

## 7. “智能识别原文和译文”

### 文本粘贴/URL 导入的实际算法

当前主路径不是 NLP 模型，也不是 OCR：它是项目自写的 Python 文本清洗、语言判断和配对启发式。

流程如下：

1. 文本通过 `/api/materials/import-text/preview` 进入预览，不立即保存。
2. 代码规范化换行，按段落（无段落时按行）切分，去标题/元信息标记、微信噪声和重复块。
3. `detect_web_language` 用字符规则判断：包含日文假名倾向判为日文，否则倾向中文；这不是 NLP 模型。
4. `best_alternating_bilingual_run` 寻找相邻的“源语言块 + 目标语言块”交替序列；允许一定长度比和最多 3 个块的间隔。
5. `best_grouped_bilingual_run` 处理一组源文后跟一组译文的情况，按块数和长度比打分。
6. 选择得分/长度较好的连续双语区间，组成 source/reference pairs，展示给用户确认；确认后才持久化。

URL 导入 `/api/materials/import-url/preview` 先由 FastAPI 的 `aiohttp` 抓取，再用 BeautifulSoup 和站点适配器（代码中有微信公众号、人民网日文等处理）抽取正文，随后复用语言判断和配对启发式。抓 URL 本身不等于调用 AI。

### AI 文本导入是另一条可选路径

如果粘贴导入选择 `mode: "ai"` 并提供 provider，后端才把文本发给配置的外部 AI，请模型返回原文/译文配对，再验证返回内容确实是输入中的子串并限制输出结构。它仍要求用户确认后才保存。

### PDF 的结论

PDF 当前没有自动把原文和译文做智能双语配对。PDF 先提取/识别文本并形成 segments；用户可提供 reference text 或在后续界面编辑。PDF 里的“原文/译文智能识别”不能被理解成调用了 NLP 或 AI。

## 8. 校正功能

界面中点击“校准 PDF”后，当前实现大致是：

1. 如果没有可用的 extraction draft，前端调用 `POST /api/materials/{material_id}/reprocess?mode=interactive`；已有 ready draft 时会先读取 draft。
2. FastAPI 读取原始 asset，调用 PyMuPDF 重新获得每页 text blocks，重新做标题/正文/页眉页脚等版面启发式分类；质量低时会进入 PaddleOCR。
3. 这一步不调用外部 AI，不做翻译模型推理，但会访问存储和业务数据库。
4. 用户在校准界面保存时，前端调用 `POST /api/materials/{id}/extraction-drafts/{draft_id}/apply`；后端创建 `layout_calibrated` 新 revision，重新生成 segments，更新当前 revision。
5. 如果是手工修改原文，接口是 `POST /api/materials/{id}/revisions`，创建 `manual_correction` revision；同样不调用 AI。

所以校正可能需要数秒，主要原因是重新读取/复制 PDF、逐页版面解析、可能的 OCR 模型初始化和 CPU 推理，以及把所有 blocks/segments 写入数据库。仓库另有 `/reprocess/queue` 兼容接口，但当前“校准”按钮使用的是 interactive 路径，不会自动调用它。

## 9. AI 评阅

### 支持的 provider/API

代码支持的 provider 类型：

- `openai`；默认 API host 是 OpenAI 官方 `/v1`；
- `deepseek`；默认 host 是 DeepSeek；
- `openai_compatible`；可配置兼容 OpenAI Chat Completions 的服务和 base URL。

API style 支持 `responses`、`chat_completions`、`auto`。`auto` 只有在 provider 类型为 OpenAI 且 host 是官方 OpenAI host 时倾向 Responses，其余倾向 Chat Completions。具体 model 名称来自数据库中的 provider profile；仓库不能确认当前线上实际选中了哪个模型。

### 调用位置、返回方式和重试

- AI 调用在 FastAPI 完成，浏览器不接触 provider API key。
- 使用 `httpx.AsyncClient`；provider timeout 默认 45 秒，可配置范围是 10–180 秒。
- 没有 `stream=True`，评阅等待完整 JSON 响应后才解析和写库。
- `perform_evaluation` 会按选中的 provider 顺序逐个调用，而不是并行调用；之后保存 `model_results`、问题卡片、共识/分歧和评阅报告。
- `/api/evaluations` 在 `worker`/`embedded` 任务模式下会入持久化队列；inline 模式则直接在 HTTP 请求中 `await perform_evaluation`。
- 代码有针对兼容性错误的降级重试：移除不支持的参数、Responses 降级 Chat Completions、网关 502/503/504 的一次精简重试、JSON structured output 不兼容时改用提示词 JSON。它不是一个对所有 timeout 都做指数退避的通用重试器；provider 超时主要由 timeout 控制。
- 参考译文生成接口还会用 `asyncio.gather` 并行访问多个 provider，这一条与正式评阅的顺序调用不同。

### API Key 保存位置

本地使用系统 keyring；云端使用 `CATTI_SECRET_MASTER_KEY` 对数据库中的密文做 AES-GCM 保护。真实 key 不在本文、源码或 `.env.example` 中输出。主密钥一旦被运行中的后端进程取得，理论上可以解密 provider keys，这是服务端密钥管理的信任边界。

## 10. 后台任务

`backend/worker.py` 不是定时器，也不是 FastAPI `BackgroundTasks`。它现在的真实结构是：

- 一个独立、长时间运行的 Python process（命令为 `python -m backend.worker`）；
- 每约 1.5 秒轮询任务表；
- 以数据库事务原子 claim 一个 `queued` 任务，使用 lease token 和 heartbeat 防止任务被重复抢占；PostgreSQL 使用 `FOR UPDATE SKIP LOCKED`；
- 同步执行 handler；现有 handler 包括 `pdf_reprocess` 和 `evaluation`；
- 成功/失败写回任务状态，失败按最大尝试次数重试；
- 每个运行中任务有一个用于续租的短生命周期 heartbeat thread。

因此它的分类是“独立 process + 数据库队列 consumer”，不是 asyncio task、不是 scheduler、也不是普通 FastAPI 后台回调。

应用还支持：

- `CATTI_TASK_MODE=worker`：期望有独立 worker process；
- `embedded`：FastAPI lifespan 中创建一个 asyncio task，循环通过 `asyncio.to_thread` 调用 worker 的一次轮询逻辑；这是同进程 embedded consumer；
- `inline`：直接在 Web 请求中做工作。没有 `DATABASE_URL` 时默认更接近 inline；有数据库时，配置逻辑还可能按 `CATTI_EMBEDDED_WORKER` 启用 embedded。

### “以前所谓后台 PDF 提取”实际上是什么

代码确实保留了 `pdf_reprocess` 队列 handler 和 `/reprocess/queue` 旧接口，所以旧调用方可以把 PDF reprocess 放到任务表，由独立 worker/embedded worker 消费。

现在上传接口在保存初次文本后优先把 `pdf_reprocess` 写入任务表；Render/云端若使用 worker 或 embedded 模式，会由已有消费者执行。没有可用队列的本地 inline 模式才在 `asyncio.to_thread` 中兼容执行。当前前端校准按钮仍使用 `mode=interactive`，其显式校准请求保持同步 `def` 路由语义；不能只根据 `worker.py` 文件名推断所有 PDF 操作都由独立 process 执行。

## 11. 一次 32 页 PDF 到底经历了什么

以下是当前前端点击“提取并导入”时的实际顺序：

```mermaid
sequenceDiagram
    participant U as 浏览器
    participant C as Cloudflare Worker
    participant F as FastAPI
    participant S as Storage
    participant D as 业务数据库
    participant O as PyMuPDF/PaddleOCR
    participant Q as processing_tasks/worker

    U->>C: POST /api/materials/upload (multipart)
    C->>F: 转发同一个 HTTP 请求
    F->>F: 读取完整上传 bytes
    F->>O: pypdf 逐页读取文本层
    alt 没有可用文本
        O-->>F: 空结果
        F-->>C: 422
        C-->>U: 导入失败，不会自动 OCR
    else 有可用文本
        F->>D: 创建 material/revision/segments
        F->>S: 保存原始 PDF
        F->>Q: worker/embedded 模式写入 pdf_reprocess
        Q->>O: worker 逐页分析 blocks
        alt 质量低于 0.55
            F->>O: 每页渲染并 PaddleOCR
        end
        Q->>D: 保存 extraction draft/blocks
        F-->>C: 返回材料结果（队列模式）
        C-->>U: 刷新 bootstrap，显示完成
    end
```

对一个有文本层的 32 页 PDF，步骤可以概括为：

1. 浏览器上传 multipart；Cloudflare Worker 转发到 FastAPI。
2. FastAPI 一次性把文件读入内存，超过 20 MiB+1 才拒绝。
3. pypdf 逐页尝试读取文本层；文本为空则直接 422。
4. 创建数据库材料、第一版 revision 和 segments。
5. 保存原 PDF 到本地或 Supabase Storage。
6. 队列模式把 `pdf_reprocess` 写入任务表并返回；worker 重新打开原文件，用 PyMuPDF 逐页提取 blocks。没有队列的本地 inline 模式在 `asyncio.to_thread` 中完成同一流程后再返回。
7. 质量低于 0.55 才为每页生成 2 倍矩阵的图片并调用 PaddleOCR；质量足够则不 OCR。
8. 把 draft 和每页 blocks 写回数据库。
9. 队列模式下 FastAPI 先返回材料结果，任务完成后 draft 才可读取；前端已有任务中心/校准轮询兼容。inline 模式则在重处理结束后返回。

### 请求什么时候返回？

队列/embedded 模式下，上传 HTTP 请求在初始文本提取、材料/原文件保存和任务入队后返回，不再等待 PyMuPDF/OCR。没有队列的本地 inline 兼容模式仍会等待重处理结束，但重处理运行在线程中，不直接阻塞 event loop。

如果 Render 使用 `worker`/`embedded`，30 多秒主要发生在任务 consumer 中，上传请求不必保持到 OCR 结束；任务状态通过现有 processing task 接口查询。若设置为无数据库的 inline 本地模式，原始请求仍会保持到线程任务结束。代码不能确认 Cloudflare/实际托管平台的额外超时上限。

### 会不会影响别的用户？

仓库没有 `--workers` 配置；若按仓库中的 Uvicorn 命令运行，默认是 1 个 Web worker process。队列/embedded 模式下上传请求本身不再同步执行 PDF/OCR，但 embedded worker 仍与 Web 进程共享 CPU/RAM；inline 模式的线程任务也会争用资源。因此另一个用户访问 `/me`、材料库或管理员接口仍可能变慢，但不应再因为上传 route 直接执行 OCR 而卡住 event loop。

这不等于“所有请求一定完全不可用”：部分普通 `def` 路由可使用 FastAPI 线程池，数据库/存储也可能继续工作。但它们会与 PDF/OCR 争抢同一 CPU、内存、线程池和数据库连接，实际延迟和失败率可能明显上升。只有把 PDF 明确放进独立 worker process，才能实现进程级隔离。

## 12. 依赖列表（按用途分类）

以下按用途归类，而不是机械复制 requirements；版本是声明范围，括号中列出本地工作区观察到的版本（前端以 lockfile 为准）。

| 类别 | 依赖/作用 | 资源备注 |
|---|---|---|
| Web | FastAPI `>=0.115,<1`（本地 0.141.1）、Uvicorn `>=0.30,<1`（0.52.1）、Pydantic 2、`python-multipart` | Web 基础；单独不算重 |
| 前端构建/UI | React 19、Next 16（App Router 约定）、Vinext 0.0.50、Vite 8、TypeScript、Tailwind CSS 4、`react-rnd` | 构建依赖不进入 Python 服务器；Node 要求 `>=22.13.0` |
| 数据库 | SQLAlchemy 2、Alembic、psycopg 3（二进制）、SQLite 内置兼容层 | 主要用于业务 DB 和迁移；Drizzle/D1 是未接入业务的 starter |
| PDF/文档 | PyMuPDF `>=1.24,<2`（本地 1.28.0）、pypdf `>=5,<7`、python-docx、BeautifulSoup4 | PyMuPDF 在 PDF 解析/渲染时消耗明显 CPU/内存 |
| OCR/ML | PaddleOCR `>=3,<4`（本地 3.7.0）、PaddlePaddle `>=3,<4`（本地 3.3.1）、NumPy（本地 2.3.5） | 最大的 CPU/RAM 组件；模型文件还会占磁盘/缓存 |
| HTTP | httpx、aiohttp | AI、Supabase Storage/Auth、URL 导入；连接数和超时会影响并发 |
| AI | 没有 OpenAI/DeepSeek 官方 Python SDK；直接用 httpx 调 Responses/Chat Completions HTTP API | 外部 AI 响应时间和输出大小受 provider 影响 |
| 文档/业务扩展 | genanki、feedparser | Anki 导出、订阅/feed 相关能力；不属于 PDF OCR 主链路 |
| 安全/认证 | cryptography、argon2-cffi、PyJWT[crypto]、keyring | 加密、密码哈希、Supabase JWT 和本地密钥存储 |
| 开发/测试 | pytest、ESLint、`eslint-config-next`、`drizzle-kit`、Wrangler | 开发/迁移工具；不应全部算生产运行负载 |
| 声明但当前主路径未发现使用 | APScheduler | requirements 中存在；当前 `backend/worker.py` 是 DB queue poller，不是 APScheduler 定时器 |

依赖文件没有把所有版本精确锁死，部署时重新解析可能得到不同的小版本；尤其 PaddleOCR 的模型映射不能仅凭 requirements 认为恒定。

## 13. 部署

### Cloudflare

- 部署内容：`worker/index.ts` 的 Cloudflare Worker、Vinext/React 页面、`/api/*` 代理和图片优化路径。
- API 不在 Cloudflare Worker 内实现；Worker 通过 `CATTI_API_ORIGIN` 转发到 FastAPI。
- 代码期待 `ASSETS` 和 `IMAGES` 运行时绑定。
- D1/R2：仓库配置的 `.openai/hosting.json` 中两者均为 `null`；当前业务 API 也未使用 Drizzle D1/R2。
- 实际域名、环境变量、绑定是否已在 Cloudflare 控制台配置：无法从代码确认。
- region：无法从代码确认。

### Render

- 仓库没有 `render.yaml`、Render service 文件、Dockerfile 或 Render dashboard 导出。
- 因此 Render 实际启动命令和 Web worker 数无法确认。
- 仅能看到 Railway 的 Web 命令和 Railway worker 命令，分别是 Uvicorn Web 进程和 `python -m backend.worker`。如果某个平台手动复用了 Web 命令且未增加 `--workers`，Uvicorn 默认是一个 worker process；这只是条件推论，不是 Render 的已确认配置。
- region：无法从代码确认。

### Supabase

- 使用方式：可作为 Auth、Storage；若 `DATABASE_URL` 指向它，也作为 PostgreSQL 业务数据库。
- 配置入口是 `SUPABASE_URL`、`SUPABASE_ANON_KEY`、`SUPABASE_SERVICE_ROLE_KEY`、`DATABASE_URL` 等环境变量；`.env.example` 不包含真实值。
- 仓库没有 Supabase project region、项目设置导出或部署脚本。
- 实际数据库/Storage/Auth 是否都在同一个 Supabase project，以及 region：无法从代码确认。

## 14. 当前最值得关注的 5 个性能风险

1. **OCR 仍会消耗 Web/embedded 进程资源。** 队列模式能让上传请求快速返回，但 embedded/inline 模式仍与 Web 进程竞争 CPU、RAM 和线程。
2. **OCR 逐页 2 倍渲染仍然昂贵。** 现在 engine 在进程内复用，但没有 GPU 配置或线程数配置；首次加载模型和 32 页逐页推理仍可能造成明显 CPU、RAM 和延迟峰值。
3. **文件和中间结果的内存峰值偏高。** 上传完整 bytes、pypdf `BytesIO`、云端 Storage 完整响应、所有页的 blocks/文本列表可能同时存在；虽然图片逐页处理，但大文件/复杂扫描件仍会放大内存压力。
4. **Inline AI 评阅会串行等待多个 provider。** 每个 provider 默认最多 45 秒、可配置到 180 秒；inline 模式下 HTTP 请求保持打开。兼容性降级还可能增加调用次数。
5. **Web、embedded worker 和数据库共享资源。** embedded 模式不是独立进程；队列任务与 Web 共享 CPU、内存和数据库连接。另有代码路径没有显式关闭每次 `fitz.open` 的 Document，长时间高并发处理时应关注文件句柄/资源回收。

## 15. 当前最值得关注的 5 个安全/稳定性风险

这里的“风险”是基于现有代码的维护重点，不等同于已经确认存在可利用漏洞。

1. **文件处理资源耗尽。** 上传限制了 20 MiB，并新增了可配置的 `PDF_MAX_PAGES`（默认 100），但仍没有从代码看到解压后尺寸、超大图片尺寸或复杂 PDF 对 CPU/内存的更细粒度上限；DOCX/Anki 等压缩格式也要关注解压膨胀。恶意或极端文件可能拖垮单 Web/worker process。
2. **URL 导入是服务端抓取器。** 代码有私网 IP/DNS/重定向/20 秒/20 MiB 等防护，但用户仍可让服务器请求任意公开 URL；没有看到域名白名单。DNS 解析、IPv6、代理环境和重定向变体需要在部署环境继续验证，避免 SSRF 绕过。
3. **授权主要依赖后端应用层，不是已定义的按行 RLS policy。** 代码有 owner/admin 作用域和 `require_permission`，PostgreSQL 会启用 RLS，但仓库没有 `CREATE POLICY`。新接口若漏掉权限检查，数据库层不会自动补上预期的用户隔离；管理员权限必须以后端检查为准。
4. **服务端密钥是高价值单点。** `SUPABASE_SERVICE_ROLE_KEY` 可操作 Storage，`CATTI_SECRET_MASTER_KEY` 可解密 provider keys；二者若泄露影响面大。主密钥丢失也会使已保存的 provider key 无法解密。实际部署必须避免把这些变量下发到 Cloudflare 前端或日志。
5. **用户内容和临时文件的隐私/生命周期边界需要持续管理。** AI 评阅和 AI 文本导入会把用户原文、译文、参考文本发送给外部 provider；代码未显示通用脱敏或统一留存清理策略。临时目录通常用 `TemporaryDirectory` 清理，但原始材料和业务数据库中的快照会长期保留，需明确备份、删除和合规策略。

## 给非程序员维护者看的项目说明

这个网站不是一个单体网页，而是三层：浏览器负责界面，Cloudflare 负责把网页送给用户并转发 `/api` 请求，FastAPI 负责真正的业务。数据库保存用户、材料、翻译和评阅结果；PDF 原文件放本地磁盘或 Supabase Storage；Supabase Auth 负责云端登录；AI 评阅由 FastAPI 代替浏览器调用外部 AI。

普通请求通常是：浏览器请求 Cloudflare，Cloudflare 把 API 请求转给 FastAPI，FastAPI 验证登录、访问数据库并返回 JSON，浏览器更新画面。登录 token 不应交给 AI 或前端以外的第三方；provider key 留在后端。

PDF 请求更重：浏览器上传后，FastAPI 先把整个文件读进内存，优先读 PDF 自带文字层，保存材料和原文件，再把重处理交给现有任务队列；版面质量不足时逐页调用 PaddleOCR。Render Free 阶段应使用一个 Web/embedded worker 或一个独立 worker，并保持重任务并发为 1；上传请求可先返回，任务完成后再打开识别草稿。

最吃服务器资源的是 PaddleOCR/PaddlePaddle，其次是 PDF 渲染和大文件内存；AI 主要吃等待时间、网络连接和 provider 配额。迁移到 2 核 2G 时，至少要迁移 FastAPI、数据库、材料存储、OCR 模型缓存和（若启用队列）独立 worker；Cloudflare 前端仍可保留。2G 内存下尤其要避免 Web 进程和 OCR worker 同时抢资源，最好让 PDF/OCR 进入独立队列，并限制并发、文件大小、页数和模型内存。

## 主要证据文件

- 前端入口/代理：`app/page.tsx`、`app/catti-app.tsx`、`app/catti-api.ts`、`app/catti-auth.ts`、`app/api/[...path]/route.ts`、`worker/index.ts`、`vite.config.ts`。
- 后端与 PDF/OCR/AI：`backend/app.py`。
- 队列：`backend/worker.py`、`backend/catti_api/tasks.py`。
- 数据库/安全/存储：`backend/catti_api/db_compat.py`、`backend/catti_api/migration.py`、`backend/catti_api/auth.py`、`backend/catti_api/storage.py`、`backend/catti_api/config.py`。
- 依赖/启动：`package.json`、`package-lock.json`、`backend/requirements.txt`、`railway.toml`、`railway.worker.toml`、`.openai/hosting.json`。
