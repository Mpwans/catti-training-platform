# PDF 提取正确性第二阶段报告

日期：2026-08-10  
范围：只修改 PDF 提取/OCR fallback/纯扫描上传的最小生产逻辑和回归测试；没有修改数据库 schema、Auth、管理员查询、UI、AI provider、Redis/Celery 或 worker 数量。

## 1. 结论

本轮已经把 OCR fallback 从 document-level 改为 page-level：

- 每页先读取 PyMuPDF native text blocks；
- 在任何跨页合并之前完成该页质量判断；
- 只有没有可靠 native 正文、或 native 文本明显异常的页面进入 OCR candidate；
- OCR 只渲染 candidate pages；
- 最后按 `page_number` 将保留的 native blocks 和 OCR blocks 排序合并；
- OCR 候选页失败且没有可保留的 native 正文时，任务失败，不创建空的成功草稿。

上一轮 B0 问题已经消失：顶部是重复正文的 32 页 native PDF 不再被全部判为 header，也不会无理由 OCR 全文。

本机真实 PaddleOCR 回归结果：

- `paddleocr==3.7.0` + `paddlepaddle==3.3.1`；
- 原先的 `ConvertPirAttribute2RuntimeAttribute ... pir::ArrayAttribute[pir::DoubleAttribute]` 没有再出现；
- 仅增加 `enable_mkldnn=False` 后，单页真实 OCR 能得到非空文本；
- 同时修复了 PaddleOCR 3.x 返回值位于 `result.json["res"]` 时旧解析器读不到 `rec_texts` 的问题。

## 2. 新算法

### 2.1 生产代码位置

- `backend/app.py:classify_pdf_pages()`：逐页收集和分类 native blocks；
- `backend/app.py:_page_quality()`：计算单页质量和候选原因；
- `backend/app.py:_merge_native_blocks()`：质量判断完成后做最终 block 合并；
- `backend/app.py:classify_blocks()`：保留旧的 `(blocks, quality, mode)` 兼容接口；返回的 list 额外携带内部 `analysis` 属性；
- `backend/app.py:run_local_ocr()`：只处理传入的 candidate pages；
- `backend/app.py:process_pdf_reprocess()`：按页替换 native/OCR blocks，并拒绝空成功结果；
- `backend/app.py:upload_material()`：合法纯扫描 PDF 进入现有 reprocess queue/inline 兼容路径。

### 2.2 处理顺序

```text
PDF
  ↓
按页读取 PyMuPDF text blocks（此时还没有跨页 merge）
  ↓
识别短 header/footer、metadata、title、body
  ↓
逐页计算 native quality
  ↓
得到 OCR candidate page numbers
  ↓
只对 candidate pages 渲染图片并运行 PaddleOCR
  ↓
保留正常页 native blocks；用非空 OCR blocks 替换 OCR 成功页
  ↓
候选页 OCR 失败但仍有 native 正文时保留 native；两者都没有时任务失败
  ↓
按 page_number、坐标和原 sort_order 排序，写入 extraction draft
```

## 3. Page quality 规则

旧逻辑是整份文档一个分数：

```text
useful_chars / total_chars × min(1, body_chars / 400)
```

这会让短文档天然降分，也会让一个页面被误分类后拖低整份 PDF，并且无法发现“31 页正常、1 页扫描”的缺页。

新逻辑对每页计算：

```text
native_chars       = 该页 native block 的非空白字符数
useful_chars       = 可打印 native glyph 数（包含 CJK 字体 fallback glyph）
body_chars         = included 且 role 为 body/title 的非空白字符数
useful_ratio       = useful_chars / native_chars
body_ratio         = body_chars / native_chars
replacement_ratio  = 非空白 replacement/control 字符 / native_chars
page_quality      = min(useful_ratio, body_ratio)，四舍五入到 2 位
```

页面成为 OCR candidate 的条件是以下任一项：

1. 没有 native text；
2. 没有任何 included body/title；
3. `useful_ratio < 0.35`；
4. `replacement_ratio > 0.20`；
5. `body_ratio < 0.35`。

这不是把 `400` 换成另一个按字符数惩罚的常数。80–400 字符的正常短 native 页面只要确实有可打印文本并被识别为 body/title，`body_ratio` 和 `useful_ratio` 都可以接近 1，不会因为篇幅短而自动 OCR。

对于多页文档，文档级 `quality` 现在仅是按 native 字符数加权的统计值，用于 draft 展示和报告；它不再决定是否 OCR。OCR 决策只使用每页的 candidate 结果。

## 4. Header/footer 判断规则

当前规则不再使用：

```python
re.sub(r"\s+|\d+", "", text)
```

新规则同时考虑：

- 页面位置：顶部约 16% 作为 header 区，底部约 16% 作为 footer 区；
- block 长度：压缩空白后不超过 160 字符；
- block 结构：不超过 3 个非空行；
- 跨页稳定性：同一 edge signature 至少出现在 2 个不同页面；
- 页面边缘类型：top 和 bottom 分开计数；
- 数字处理：只把明确的 `Page 1 of 32`、`第 1 页`、纯页码样式归一化为 `#`；普通正文数字保持原样；
- metadata marker：只对短 block、首屏顶部或明确 edge block 应用，避免长正文被 marker 误排除。

因此：

- 长的多行顶部正文不会进入 header signature；
- 仅页码变化不会自动把正文当作重复页眉；
- 真正跨页稳定重复的短页眉/页脚仍会被排除；
- B0 fixture 的正文 block 会保留为 body。

## 5. 跨页 block merge

page quality 发生在 raw per-page blocks 阶段，绝不会在多个页面已经混成一个 block 后再判断。

为了保留原来的跨页连续性：

- 同页临近 body block 仍按原有坐标和缩进规则合并；
- 没有句末标点的段落仍可跨页连续；
- 句末英文句号也作为段落结束信号；
- 每个合并 block 内部保留不可见的 `_page_numbers` 集合；
- OCR candidate page 被作为 cross-page merge barrier，native 段落不会跨过待 OCR 页；
- 最终写库前不记录 `_page_numbers`，只写现有 extraction block 字段。

这样不会因为 page 31 的 native block 延伸到 page 32，就在替换 OCR page 32 时误保留或覆盖错误范围。

## 6. OCR metrics

日志中新增并使用以下明确计数；不记录 PDF 正文、OCR 正文或 OCR 页面文字：

| 字段 | 含义 |
|---|---|
| `ocr_candidate_pages` | page quality 判定需要 OCR 的页面数 |
| `ocr_attempted_pages` | 实际进入 `engine.predict()` 的页面数 |
| `ocr_success_pages` | `predict()` 正常返回的页面数，即使返回空文本也算 |
| `ocr_nonempty_pages` | 至少返回一条非空 `rec_texts` 的页面数 |
| `ocr_failed_pages` | 页面渲染、推理或结果解析抛异常的页面数 |

旧 `ocr_pages` 暂时保留作日志兼容字段，但现在只是 `ocr_attempted_pages` 的 alias，新的分析不再使用它来表示成功页数。

## 7. 纯扫描 PDF 上传

### 7.1 新路径

合法 PDF 的 pypdf native text 为空时，现在是：

```text
验证 PDF 可读、文件大小和 PDF_MAX_PAGES
  ↓
保存原始 PDF asset
  ↓
创建 status=processing 的材料和空的内部初始 revision
  ↓
进入现有 pdf_reprocess queue；inline 兼容模式使用现有线程路径
  ↓
OCR 成功且得到非空正文
  ↓
创建 pdf_ocr revision、更新 current_revision_id、重建 segments
  ↓
创建 ready extraction draft，材料 status=draft
```

这没有改变数据库 schema，也没有把所有 `MaterialInput.text` 的公开校验改成允许空字符串；只有上传合法纯扫描 PDF 的内部路径使用 `model_construct()` 创建 pending 初始对象。

### 7.2 失败行为

- 非 PDF 空文件仍返回 422；
- 非法、加密或页数超限 PDF 仍在保存前拒绝；
- OCR 只返回空文本时返回明确的 PDF/OCR 失败错误；
- 不会创建空正文的成功 `pdf_ocr` revision；
- pending material 会变成 `failed`；
- 现有 `processing_tasks` 会由 worker 的失败处理变成 `failed`；
- inline 模式上传直接返回 422；queue/embedded 模式先返回 processing 材料，失败状态通过现有 task API/task center 查询。

## 8. PaddleOCR 诊断和最小修复

### 8.1 本机实际版本

```text
Python       3.11.4
paddleocr    3.7.0
paddlepaddle 3.3.1
paddlex      3.7.2
numpy        2.3.5
PyMuPDF      1.28.0
```

仓库 requirements 只声明范围：

```text
paddleocr>=3.0,<4.0
paddlepaddle>=3.0,<4.0
```

所以 Render 重新安装时并不保证拿到本机同样的小版本组合。

### 8.2 原错误定位

旧构造是：

```python
PaddleOCR(lang="japan")
```

在本机 CPU 推理时出现：

```text
ConvertPirAttribute2RuntimeAttribute not support
[pir::ArrayAttribute<pir::DoubleAttribute>]
```

本轮没有更换模型，也没有升级整个依赖树。构造改为：

```python
PaddleOCR(lang="japan", enable_mkldnn=False)
```

本机 Windows + CPU 实测：

- engine 初始化约 2.65 秒（新 Python process 的冷初始化约 2.6–2.8 秒）；
- 单页 OCR 推理约 16–22 秒，取决于页面图像和是否首次初始化；
- 没有再次出现上述 PIR/oneDNN conversion error；
- 后续页面复用同一进程 engine，不再重复初始化模型。

另外，PaddleOCR 3.x 的实际 `result.json` 形状是顶层 `res` 包住 `rec_texts`。解析器现在兼容旧的顶层字段和 3.x 的 `payload["res"]`。

### 8.3 Windows/Linux/Render 注意事项

- 本机验证发生在 Windows CPU；Render 通常是 Linux CPU，不能仅凭本机结果宣称线上已验证；
- 上游 PaddleOCR issue 中存在相同 PIR/oneDNN 类错误的 CPU 讨论，目标 Linux 环境仍需部署后 smoke test；
- `enable_mkldnn=False` 是最小修复，但可能牺牲部分 CPU 性能，不能通过增加多个 PaddleOCR 进程补偿；
- 本轮保留 `OCR_INFERENCE_LOCK`，并未增加 Uvicorn worker 或 OCR 并发；
- 应继续保持 heavy task concurrency=1，并在 Render 真实环境记录 `ocr_init_ms`、`ocr_inference_ms` 和内存；
- CPU thread 数没有由项目代码显式设置，仍使用 Paddle/PaddleOCR 默认值；本仓库无法从配置确认实际线程数。

## 9. A–F 回归结果

以下是本机 2026-08-10 的合成 fixture 结果。表中只记录统计量，不记录正文内容。

| Case | PDF 页数 | native 页 | 新 quality | OCR candidate | OCR 结果 | 处理时间 | 结论 |
|---|---:|---:|---:|---|---|---:|---|
| A 正常短 native | 1 | 1/1 | 1.00 | 0 | 未调用 | layout 13.80 ms | 正文保留，不因短而 OCR |
| B 正常 32 页 native | 32 | 32/32 | 1.00 | 0 | 未调用 | layout 27.08 ms | 32/32 页 native 保留 |
| B0 顶部重复正文 | 32 | 32/32 | 1.00 | 0 | 未调用 | layout 32.06 ms | 不再把正文全标为 header |
| C 31 native + 1 scan | 32 | 31/32 | 1.00 | `[32]` | candidate 1 页 | layout 27.30 ms | 不 OCR 31 个正常页 |
| D 全扫描成功 | 1 | 0/1 | 0.00 | 1 | attempted 1 / success 1 / nonempty 1 / failed 0 | upload 17,813.76 ms | 普通 upload 成功导入 OCR revision |
| D 全扫描失败 | 1 | 0/1 | 0.00 | 1 | attempted 1 / success 1 / nonempty 0 / failed 0 | upload 16,243.55 ms | 返回 422，材料 failed，无空成功 revision |
| E 双栏 native | 1 | 1/1 | 1.00 | 0 | 未调用 | layout 13.47 ms | 两栏 native 文本均保留 |
| F 表格 native | 1 | 1/1 | 1.00 | 0 | 未调用 | layout 13.10 ms | 表格 native 文本保留 |

C 的真实上传回归也完成：

```text
pdf_pages=32
ocr_candidate_pages=1
ocr_attempted_pages=1
ocr_success_pages=1
ocr_nonempty_pages=1
ocr_failed_pages=0
total_ms=22,157.21
```

这次 C 的 31 个 native 页面没有进入 `engine.predict()`。D 成功测试在同一 Python process 中运行，因此 `ocr_init_ms=0`；同一次 process 首次初始化记录约 `2,646.17 ms`。冷启动时会额外支付模型初始化时间。

## 10. 真实材料回归

抽样材料来自本机 `D:\资料`；只记录文件名统计、页数、质量和 block 数，不输出正文。

| 材料 | 页数 | native 页 | quality | candidate | layout 时间 |
|---|---:|---:|---:|---:|---:|
| 2024 政府工作报告（中文） | 30 | 30/30 | 1.00 | 0 | 60.20 ms |
| 2024 政府工作报告（日文） | 33 | 33/33 | 0.98 | 0 | 74.41 ms |
| 2025 政府工作报告（中文） | 32 | 32/32 | 1.00 | 0 | 93.42 ms |
| 2025 政府工作报告（日文） | 32 | 32/32 | 0.99 | 0 | 74.21 ms |
| 2026 政府工作报告（日文） | 40 | 40/40 | 0.98 | 0 | 82.53 ms |
| CATTI 风格 1 页练习材料 | 1 | 1/1 | 0.86 | 0 | 16.29 ms |

真实材料验收结论：

- 普通政府工作报告没有无理由 OCR；
- 日文报告中重复的短 header/footer 可以被排除，但正文仍保留；
- CATTI 风格短材料不会因为少于 400 字符自动进入 OCR；
- 本次没有把人民网日文 PDF 作为本地可验证样本，因此不能从本次结果推断人民网 PDF 的全部版式行为。

## 11. 旧算法与新算法差异

| 项目 | 旧算法 | 新算法 |
|---|---|---|
| OCR 判断单位 | 整份文档 | 每页 |
| 质量分 | 有效字符比 × `body_chars/400` | 每页 signal/body ratio；文档分只作统计 |
| 缺一页扫描 | 可能被其他页面的高分掩盖 | 无 native text 的页面直接 candidate |
| B0 顶部正文 | 删除空白和数字后被当成重复 header | 长、多行 block 不进入短 edge signature |
| 普通数字 | 删除后参与重复判断 | 保留；只显式归一化页码样式 |
| 跨页 merge | 先 merge，再间接影响文档评分 | 先 page quality，再 merge；候选页成为 merge barrier |
| OCR 页数 | `ocr_pages` 实际写整份页数 | candidate/attempted/success/nonempty/failed 分开 |
| OCR 失败 | 仍可能写 ready draft | 无 usable 正文时任务失败 |
| 纯扫描 upload | pypdf 空文本后 422 | 合法 PDF 进入 OCR queue/inline，成功才变成 draft |

## 12. 永久回归测试

新增：`tests/test_pdf_extraction_phase2.py`

默认快速回归覆盖：

- A 正常短 native；
- B 32 页 native；
- B0 顶部重复正文；
- C 31 native + 1 scan 的 candidate 页判断；
- E 双栏；
- F 表格；
- 可选的真实材料统计测试。

真实 PaddleOCR upload 回归使用：

```powershell
$env:RUN_PDF_EXTRACTION_E2E="1"
.venv\Scripts\python.exe -m pytest -q tests/test_pdf_extraction_phase2.py::test_d_real_ocr_upload_success_and_failure -s
```

该测试不 mock 生产 OCR，实际覆盖：

- 合法纯扫描 PDF 成功导入；
- OCR 空结果明确失败；
- failed material 状态；
- 不产生空正文成功 revision；
- 新的 OCR page counters。

本轮验证结果：

```text
test_pdf_extraction_phase2.py（默认）: 9 passed
真实 PaddleOCR D 回归: 1 passed
全 Python 测试集合（含本轮新增测试，真实 OCR 单独运行）: 183 passed, 2 skipped
git diff --check: passed
```

## 13. 当前限制和后续建议

1. Render Linux 仍需一次真实 smoke test；Windows 上的 `enable_mkldnn=False` 通过不等于线上所有 CPU 指令集都通过。
2. `requirements.txt` 没有精确锁定 PaddleOCR/PaddlePaddle 小版本；若要稳定复现，应在部署层锁定已验证组合，但本轮没有扩大依赖改造。
3. OCR 仍然是单进程、单并发、逐 candidate page 推理；扫描 PDF 的 wall time 仍可能是十几秒/页。
4. native text 的阅读顺序仍取决于 PDF block 坐标；page-level fallback 解决缺页和无意义 OCR，不等于解决所有复杂双栏阅读顺序。
5. 日志只记录计数和耗时；调试时不要把 PDF 正文、OCR 正文或完整 OCR exception payload 写入日志。

优先级建议：

- P0：在 Render Linux 上用真实扫描 PDF 验证 PaddleOCR + `enable_mkldnn=False`，并确认内存不会被模型和 Web 进程同时推高；
- P1：锁定经过验证的 Paddle 版本组合，补充真实双栏/表格/混合页样本；
- P2：暂不做 Redis/Celery、数据库 schema、UI 或 OCR 模型替换。
