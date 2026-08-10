# 性能优化第一阶段报告

日期：2026-08-10  
范围：PDF 上传重处理、OCR engine 生命周期、PDF 页数限制、阶段性能日志、最小并发 benchmark。  
原则：不修改 UI、数据库 schema、Auth、管理员查询、AI provider、Redis/Celery 或 worker 数量。

## 结论先行

本轮已经完成一个小范围、可验证的优化：

- PDF 上传不再在 `async def /api/materials/upload` 中直接调用同步 `reprocess_material()`。
- 有 `worker`/`embedded` 任务模式时，上传先保存材料和原文件，再写入已有 `processing_tasks` 的 `pdf_reprocess` 任务，HTTP 请求可以先返回。
- 没有可用队列的本地 inline 模式仍保持原有业务结果，但重处理通过 `asyncio.to_thread` 执行，不直接阻塞 FastAPI event loop。
- `run_local_ocr()` 现在是进程级 lazy singleton：第一次需要 OCR 时初始化，后续复用；初始化有线程锁，推理也串行保护；没有 startup 预热。
- 新增 `PDF_MAX_PAGES`，默认 100；原有 20 MiB 文件大小限制保持不变。
- PDF 日志只记录 request id、页数、大小、阶段耗时和状态，不记录 PDF 正文、文件名或 API key。

## 1. 修改前行为

| 问题 | 修改前的实际行为 |
|---|---|
| PDF 上传 | `async def upload_material()` 读完文件并保存后，直接调用同步 `reprocess_material()`。PyMuPDF、版面分析和可能的 OCR 发生在上传 async route 内。 |
| 任务队列 | 已有 `pdf_reprocess` handler 和 `/reprocess/queue`，但上传主路径没有自动使用它。 |
| OCR 初始化 | `run_local_ocr()` 每次调用都新建 `PaddleOCR(lang="japan")`，没有进程级复用，也没有初始化锁。 |
| PDF 页数 | 只有 20 MiB 文件大小限制，没有统一的 PDF 页数限制。 |
| 性能观测 | 没有一条覆盖上传、文本提取、存储、版面分析、OCR、数据库和总耗时的结构化 PDF 性能日志。 |
| 并发验证 | 没有针对“PDF 处理中同时访问 health/me”的 p50/p95/max 测试。 |

## 2. 本轮修改内容和原因

### 2.1 复用现有任务队列

上传 PDF 的重处理现在分两种模式：

1. `task_mode()` 是 `worker` 或 `embedded`：调用现有 `_enqueue_pdf_reprocess()`，写入 `processing_tasks`，上传接口不等待 PyMuPDF/OCR。
2. 没有可用队列的本地 inline 模式：通过 `asyncio.to_thread(reprocess_material, ...)` 执行原有同步兼容路径。这样 HTTP 请求仍会等待处理结果，但 event loop 可以继续处理其他请求。

没有新增队列、Redis、Celery 或第二套状态表。现有 worker 每次 `claim_next_task()` 只 claim 一个任务并同步执行 handler；本轮没有增加 worker 数量。

### 2.2 OCR lazy singleton

新增了进程级 `OCR_ENGINE`、`OCR_ENGINE_INIT_LOCK` 和 `OCR_INFERENCE_LOCK`：

- startup 不初始化 PaddleOCR；
- 第一次真正执行 OCR 时，在初始化锁内创建 `PaddleOCR(lang="japan")`；
- 同一个 Python process 后续 OCR 复用同一 engine；
- 同一进程内的 OCR inference 串行，避免同一 engine 被并发使用；
- OCR 输出块结构、页面顺序、文本清洗和置信度行为保持原样。

日志指标：`ocr_init_ms`、`ocr_inference_ms`、`ocr_pages`、`ocr_used`。

### 2.3 PDF 页数限制

新增配置：

```text
PDF_MAX_PAGES=100
```

配置位置：`backend/catti_api/config.py` 和 `.env.example`。默认值为 100，实际部署可以通过环境变量调整。

限制在两个位置检查：

- 初次上传时，pypdf 读取文本层后检查页数；
- 后续 PyMuPDF reprocess/OCR 打开 PDF 时再次检查页数。

超过上限会返回类似以下明确错误：

```text
PDF 共 101 页，超过当前上限 100 页。请拆分 PDF 后再导入。
```

现有 `MAX_IMPORT_BYTES = 20 * 1024 * 1024` 未修改。

### 2.4 PDF 阶段性能日志

`backend/app.py` 增加 `pdf_performance` 结构化日志，至少包含：

```text
request_id
pdf_pages
file_size
upload_read_ms
text_extract_ms
storage_ms
layout_analysis_ms
ocr_used
ocr_pages
ocr_init_ms
ocr_inference_ms
database_write_ms
total_ms
```

队列模式会产生上传入队阶段日志和最终 reprocess 阶段日志；任务 payload 携带的是数值型计时上下文，不携带 PDF 正文。`total_ms` 在最终任务日志中可以包含排队等待时间。

日志不会记录 PDF 正文、OCR 识别文本、文件名、provider key 或 Supabase key；错误只记录异常类型，不记录异常正文。

## 3. 32 页 PDF benchmark

### 测试方式

测试文件：`tests/test_performance_phase1.py`。benchmark 默认跳过，显式运行：

```powershell
$env:RUN_PDF_PERFORMANCE_BENCHMARK="1"
.\.venv\Scripts\python.exe -m pytest -q -s tests\test_performance_phase1.py::test_pdf_concurrency_benchmark
```

测试使用：

- 当前工作区 Windows 环境；Python 3.11.4；
- FastAPI 应用的 `httpx.ASGITransport`，不是 Render 真实网络；
- 临时 SQLite 数据库；
- 32 页由 PyMuPDF 生成的 PDF，文件大小 14,633 bytes；
- `PDF_MAX_PAGES=100`；
- 上传期间重复请求 `/api/v1/health` 和 `/api/v1/me`；
- 无 PDF 时先各测 12 次顺序请求；PDF 处理中各收集 103 次响应样本；
- 记录 p50、p95、max。

这不是 Render Free 的最终容量测试。它用于验证“重处理在线程/队列路径时，event loop 是否仍能服务普通请求”。

### 实测阶段数据（改后）

本次 benchmark 的最终 `reprocess_complete` 日志：

| 指标 | 实测值 |
|---|---:|
| `request_id` | `request_42488b91b1c2` |
| `pdf_pages` | 32 |
| `file_size` | 14,633 bytes |
| `upload_read_ms` | 0.01 ms |
| `text_extract_ms` | 61.54 ms |
| `storage_ms` | 2.44 ms |
| `layout_analysis_ms` | 36.06 ms |
| `ocr_used` | `true` |
| `ocr_pages` | 32 |
| `ocr_init_ms` | 3,630.82 ms |
| `ocr_inference_ms` | 1,538.51 ms |
| `database_write_ms` | 16.86 ms |
| `total_ms` | 7,135.07 ms |

这里 `PaddleOCR` 模型已经在第一次 benchmark 运行时下载并缓存；本次数据不是首次下载模型的冷启动数据。第一次运行还观察到模型下载过程，因此实际 Render 冷启动可能更慢。

### OCR 是否真正触发

触发了。虽然测试 PDF 有文本层，但当前版面质量启发式评分仍低于 OCR fallback 阈值，因此实际走了 32 页 OCR；不是通过 mock 假装触发。模型初始化和推理耗时来自本轮新增的生产性能日志捕获。

### 普通接口延迟

| 接口 | 场景 | 样本数 | p50 | p95 | max |
|---|---|---:|---:|---:|---:|
| `/api/v1/health` | 无 PDF | 12 | 11.25 ms | 16.68 ms | 20.82 ms |
| `/api/v1/health` | 32 页 PDF 处理中 | 103 | 24.19 ms | 66.70 ms | 421.95 ms |
| `/api/v1/me` | 无 PDF | 12 | 11.82 ms | 12.62 ms | 13.20 ms |
| `/api/v1/me` | 32 页 PDF 处理中 | 103 | 15.23 ms | 23.51 ms | 1,388.91 ms |

解释：改后 event loop 没有被同步 OCR 代码直接卡住，普通请求大多数仍能返回；但 CPU、SQLite 和线程资源竞争仍会产生延迟尖峰，尤其是 `/api/v1/me` 的 max。这正是“event loop 不阻塞”不等于“2 核 2G 下没有资源竞争”。

## 4. 修改前后对比

| 维度 | 修改前 | 修改后 |
|---|---|---|
| 上传 async route 是否直接执行重处理 | 是，直接调用同步 `reprocess_material()` | 否；队列模式入队，inline 模式 `asyncio.to_thread` |
| 队列模式上传请求 | 不自动入 PDF 队列 | 保存后入现有 `pdf_reprocess` 队列并尽快返回 |
| 同一 process 的 OCR 初始化 | 每次 OCR 都创建 | 首次需要时创建，后续复用 |
| 并发初始化 | 无锁，理论上可同时创建两份 | `OCR_ENGINE_INIT_LOCK` 防止重复初始化 |
| OCR 推理并发 | 没有显式保护 | `OCR_INFERENCE_LOCK` 保证同一 engine 串行使用 |
| PDF 页数控制 | 无统一上限 | `PDF_MAX_PAGES`，默认 100，上传和 reprocess 都检查 |
| PDF 性能可见性 | 没有阶段日志 | 有结构化 `pdf_performance` 日志 |
| Uvicorn worker 数 | 未增加 | 未增加；仍由部署命令决定，仓库没有 `--workers` |

本轮没有在改动前运行同一 benchmark，因此没有伪造“改前 p50/p95/max”数字。改前对比基于实际旧代码路径；改后数字是上面的可复现实测结果。

## 5. Render Free 阶段的剩余限制

1. **要真正达到 heavy task concurrency = 1，Render 只能运行一个有效的 PDF worker consumer。** 可以选择一个 embedded worker，或一个独立 `python -m backend.worker` 服务；不要同时为同一实例再开多个 heavy consumer。数据库 lease 可以避免同一任务重复执行，但多个 worker 仍可能同时处理不同 PDF。
2. **embedded 模式不等于进程隔离。** 单个 Render Web 服务可以保持 HTTP 响应，但 OCR 仍与 FastAPI 共享 2 核 CPU、内存和数据库连接。
3. **独立 worker 模式的隔离更清晰。** Web 只负责上传、入队和普通 API；worker 承担 PaddleOCR。若 Render Free 只允许一个服务，则使用 embedded 是部署便利方案，但要接受资源竞争。
4. **不要增加 Uvicorn worker 来解决这个问题。** 每个 Python process 都可能拥有一份 PaddleOCR engine，会增加 RAM；本轮没有改变 worker 数量。
5. **当前显式校准接口仍是同步 `def /reprocess?mode=interactive`。** 它不会阻塞 async event loop，但会占用 FastAPI 线程池；本轮主要优化的是上传后的自动重处理。若未来要求所有 PDF 入口都严格进入同一个单并发队列，需要单独设计校准页面的任务状态交互。
6. **OCR 冷启动仍然昂贵。** lazy 初始化避免 startup 强制加载，但第一次用户触发 OCR 仍要付模型初始化/下载成本；模型缓存目录必须有可写磁盘和足够空间。
7. **2 GiB 内存仍需保守配置。** 20 MiB 文件上限和 100 页上限不是内存上限；PDF bytes、文本块列表、Paddle runtime 和 Web 进程仍可能同时占用内存。
8. **本 benchmark 不是 Render 实测。** Render region、CPU 型号、网络、平台超时和实际 worker 数仍无法从仓库确认；上线后应在真实环境重新跑同一 benchmark。

## 6. 验证结果

- `pytest -q tests/test_performance_phase1.py -k "not benchmark"`：3 passed。
- 显式 32 页 benchmark：1 passed，实际 OCR 触发。
- 完整 Python 回归：174 passed，1 skipped。
- `python -m py_compile backend/app.py backend/catti_api/config.py tests/test_performance_phase1.py`：通过。
- `git diff --check`：通过。
- 本轮没有修改数据库 schema、Auth、管理员查询、UI、AI provider 或 worker 数量。
