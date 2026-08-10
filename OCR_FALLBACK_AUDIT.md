# OCR fallback 判断逻辑审计

审计日期：2026 年 8 月 10 日  
范围：只检查当前代码、配置、已有 benchmark、临时 PDF fixtures 和本地真实学习材料；本轮没有修改生产算法、数据库 schema、UI 或部署架构。

## 结论先行

1. 当前 PDF OCR fallback 是“整份 PDF 一个总分”的文档级判断，不是逐页判断。
2. 32 页 benchmark 的 native 文本层并非空白，但当前 fixture 的正文位于页面顶部，且各页除数字外高度重复。`normalised_block()` 会删除数字和空白，随后这些 block 被识别为重复页眉并全部排除，`body_chars` 变成 0，最终质量分是 **0.00**。
3. 当前系统没有“只 OCR 低质量页”的路径。只要文档总分 `< 0.55`，`run_local_ocr()` 就打开整份 PDF 并遍历全部页面。
4. “31 页正常文本 + 1 页扫描图”通常不会得到 A 或 B，而是：31 页的 native block 让总分超过阈值，于是 **不 OCR 任何页，扫描页直接缺失**。如果同一份文档因为其他误判而总分 `< 0.55`，才会选择 B，即尝试 OCR 全部 32 页。
5. 真实抽样的政府工作报告和 CATTI 练习原文质量分在 **0.90–0.93**，没有因 `0.55` 阈值触发 OCR；但这不能消除 benchmark 暴露出的规则性误判。
6. page-level OCR fallback 从现有数据结构看可以安全实现，不需要改数据库 schema：native block 和 OCR block 都已有 `page_number`，`extraction_blocks` 也按页保存。真正的前置条件是先修正页内评分、重复页眉识别和“缺少 native block 的页面没有被计入质量分”这几个问题。

另外，本机实测的 `PaddleOCR 3.7.0 + PaddlePaddle 3.3.1` 在首次推理时出现：

```text
ConvertPirAttribute2RuntimeAttribute not support [pir::ArrayAttribute<pir::DoubleAttribute>]
```

因此本报告将“进入 OCR fallback”与“成功得到 OCR blocks”分开统计。当前代码仍会把 `ocr_used` 记为 true；但在该错误下没有生成 OCR blocks。

## 1. 评分公式和代码位置

### 1.1 实际使用的 PDF fallback 分数

生产 PDF 重处理路径调用：

- `backend/app.py:3312-3385`：`classify_blocks()`；
- `backend/app.py:7161-7169`：取得文档级 `quality`，当 `quality < 0.55` 时调用 `run_local_ocr()`；
- `backend/app.py:7015-7092`：OCR 打开 PDF 并逐页推理。

当前公式等价于：

```text
body_chars = 所有 included=true 且 role 为 body/title 的 block 文本长度之和

useful_chars = 所有候选 block 中满足以下条件的字符数：
               char.isalnum()
               或 U+3040–U+30FF（日文平假名/片假名范围）
               或 U+3400–U+9FFF（中日韩统一表意文字范围）

total_chars = 所有候选 block 文本长度之和；如果为 0，则取 1

useful_ratio = useful_chars / total_chars
body_factor = min(1, body_chars / 400)

quality = round(min(1, useful_ratio * body_factor), 2)
```

因此它不是加权平均，没有显式的“权重 70%/30%”。两个因子都以乘法系数 1 参与，但 `body_chars / 400` 有一个 400 字符的饱和点：正文达到 400 字符后该因子为 1。

| 评分项 | 作用 | 当前代码 |
|---|---|---|
| `useful_chars` | 统计字母、数字、日文假名和 CJK 字符 | `backend/app.py:3382` |
| `total_chars` | 统计所有候选 block 的字符，包括空白、标点和被排除 block 的文字 | `backend/app.py:3383` |
| `useful_ratio` | `useful_chars / total_chars` | `backend/app.py:3384` |
| `body_chars` | 只统计 `included=true` 且角色为 `body/title` 的文字 | `backend/app.py:3381` |
| `body_factor` | `min(1, body_chars / 400)` | `backend/app.py:3384` |
| `round(..., 2)` | 先四舍五入到两位，再与 `0.55` 比较 | `backend/app.py:3384`、`7164` |

### 1.2 评分之前的分类会改变分数

评分不是直接对 `pypdf` 的全文做统计。`classify_blocks()` 先用 PyMuPDF：

1. `page.get_text("blocks")` 取得 native text blocks（`3319-3327`）；
2. 清理行尾空白并按页面、坐标排序；
3. 把相邻 block 或跨页未结束的 block 合并（`3328-3350`）；
4. 用 `normalised_block()` 统计重复文本。该函数在 `3284-3285` 删除所有空白和所有数字；
5. 根据元数据标记、数字页码、重复边缘 block 等设置 `role` 和 `included`（`3351-3379`）；
6. 最后才计算上面的分数。

这意味着页眉/页脚规则不是单独的评分权重，但会直接改变 `body_chars`、`total_chars` 和最终分数。尤其是“正文位于顶部 + 各页内容只在数字上不同”时，正文可能被误当作重复页眉。

### 1.3 不要混淆另一个 `quality_score`

`smart_text_import_preview()` 在 `backend/app.py:3584-3588` 还有一个相似公式，使用 350 字符饱和点。它服务于文本导入预览，不是本次 PDF fallback 的触发分数；PDF fallback 使用的是 `classify_blocks()` 的 400 字符公式。

## 2. 32 页 benchmark 为什么低于 0.55

我重新使用仓库中 `tests/test_performance_phase1.py:46-63` 的 `make_pdf(32)` 生成同样的 fixture，并直接调用当前 `classify_blocks()`。结果如下：

| 指标 | 实测值 |
|---|---:|
| 页数 | 32 |
| 文件大小 | 14,633 bytes |
| pypdf 每页文本长度合计 | 25,639 |
| PyMuPDF 每页文本长度合计 | 25,671 |
| PyMuPDF 有 native 文本页 | 32/32 |
| 原始页面 text blocks | 32 |
| `classify_blocks()` 合并后的候选 blocks | 17 |
| `body_chars` | **0** |
| `useful_chars` | 3,367 |
| `total_chars` | 25,639 |
| `useful_ratio` | 0.131323 |
| `body_factor` | 0 |
| 最终 `quality` | **0.00** |
| 候选 block 角色 | 17 个全部为 `header`，全部 `included=false` |

关键原因有两层：

### 2.1 benchmark fixture 的文本位置触发了“边缘 block”规则

该 fixture 在 `(54, 72)` 写入多行文字。PyMuPDF 看到的 block 起点约为 `y0=61.25`；页面高度为 842，`page_height * 0.14 = 117.88`。所以每页都满足：

```text
is_edge = block.y0 < block.page_height * 0.14
```

### 2.2 `normalised_block()` 删除数字后，32 页变成同一段“重复文字”

每页正文的区别主要是页码和行号。`normalised_block()` 的实际实现是：

```python
re.sub(r"\s+|\d+", "", text).lower()
```

对 32 个原始页面 block 计算后，实测 unique normalized key 数量为 **1**，出现次数为 **32**。因此每页同时满足：

```text
repeated = True
is_edge = True
```

随后被 `classify_blocks()` 标记为 `header`，`included=false`。于是正文总字符没有任何贡献：

```text
quality = useful_ratio * min(1, body_chars / 400)
        = 0.131323 * 0
        = 0.00
```

这不是“pypdf/PyMuPDF 读不到文字”，而是“文字读到了，但后续版面分类把它排除掉了”。另外，当前 Windows/PyMuPDF fixture 生成方式会把测试用的部分 CJK 字形提取成非 CJK 的占位字符（在 Python 中可见为 `U+00B7` 一类字符），所以 `useful_ratio` 也被压低；但即使不考虑这一点，`body_chars=0` 仍足以把分数变成 0。

上一轮性能 benchmark 的实际上传结果也确认确实执行了 OCR fallback，而不是 mock：

| 阶段指标 | 最新一次本地 benchmark |
|---|---:|
| `ocr_used` | true |
| `ocr_pages` | 32 |
| `ocr_init_ms` | 4,393.97 ms |
| `ocr_inference_ms` | 1,671.66 ms |
| `total_ms` | 8,651.46 ms |

这里的 `ocr_pages=32` 是当前代码写入的“文档页数”，不代表 32 页都成功得到 OCR 文本；本机 Paddle 推理错误时，实际 OCR blocks 为 0。

## 3. 当前到底是文档级还是页级判断

当前是严格的文档级 fallback：

```text
process_pdf_reprocess()
    -> classify_blocks(asset_path)
    -> 得到整个 PDF 一个 quality
    -> if quality < 0.55:
           run_local_ocr(asset_path)
```

对应代码为 `backend/app.py:7161-7169`。

`run_local_ocr()` 虽然内部是逐页循环（`7040-7051`），但这只是“逐页执行 OCR”，不是“逐页决定是否 OCR”。它打开整份 PDF，设置 `ocr_pages = document.page_count`，然后从第 1 页遍历到最后一页。

当前不存在：

- 每页独立 quality score；
- 每页独立的 OCR 选择集合；
- `native blocks + OCR blocks` 的按页混合逻辑；
- `ocr_pages` 对真实成功页数的统计。

## 4. 31 页正常 + 1 页扫描时会发生什么

严格按当前代码，答案不是无条件的 A 或 B：

| 文档级总分 | 当前行为 | 结果 |
|---|---|---|
| `quality >= 0.55` | 不调用 `run_local_ocr()` | A、B 都不是；扫描页没有 native blocks，通常直接缺失 |
| `quality < 0.55` | 调用一次 `run_local_ocr()` | B：尝试 OCR 全部 32 页，不会只 OCR 1 页 |

实测的 C fixture（31 页 native + 1 页 image-only）结果：

- `quality = 0.82`；
- OCR 未触发；
- `ocr_pages = 0`；
- native 文本页为 31/32；
- 预设页标记最终找回 31/32，即 96.88%。

这说明当前评分甚至没有把“缺少第 32 页文本”作为文档质量惩罚。只要其余 31 页足够长、足够像正文，扫描页就不会触发补救。

## 5. 真实日中学习材料的风险分析

### 5.1 真实样本抽样结果

以下只记录统计量，不输出 PDF 正文。样本来自本机 `D:\资料`，使用当前生产 `classify_blocks()`，默认 `PDF_MAX_PAGES=100`。

| 样本类型 | 页数 | native 文本页 | quality | OCR 触发 | 观察 |
|---|---:|---:|---:|---|---|
| 2024 政府工作报告（中文） | 30 | 30/30 | 0.90 | 否 | 95 个正文 block，1 个 header |
| 2024 政府工作报告（日文） | 33 | 33/33 | 0.93 | 否 | 有 34 个 header 角色，但正文仍足够 |
| 2025 政府工作报告（中文） | 32 | 32/32 | 0.90 | 否 | 32 个 footer 被排除 |
| 2025 政府工作报告（日文） | 32 | 32/32 | 0.93 | 否 | 32 个 header、32 个 footer 被排除 |
| 2026 政府工作报告（日文） | 40 | 40/40 | 0.93 | 否 | 40 个 header、40 个 footer 被排除 |
| CATTI 练习原文 1 页 | 1 | 1/1 | 0.90 | 否 | metadata/footer 被排除，正文保留 |
| CATTI 练习原文 1 页 | 1 | 1/1 | 0.92 | 否 | 6 个 body + 1 个 title |
| 广外日语 MTI 蓝宝书 26 版 | 402 | 1/402 | — | — | 在评分前就因超过 100 页上限，不能用当前流程评估 |

这些样本说明：对于“有较长、可正常提取正文”的政府报告和 CATTI 原文，0.55 本身不会大量触发 OCR。真实风险集中在版面分类误判、短文档和混合 PDF，而不是长篇正常文本的普通页眉页脚。

### 5.2 各种材料的规则性风险

- **普通政府工作报告**：真实抽样分数 0.90–0.93，当前阈值没有触发 false-positive OCR。页眉/页脚较多时，只要正文 block 被保留，400 字符因子很快饱和。
- **人民网日文 PDF**：当前仓库代码有人民网网页适配器，但本次本地资料抽样没有把一个人民网日文 PDF 作为可验证样本；不能把网页适配器结果推断为 PDF 行为。对 PDF 来说，仍受同一 `classify_blocks()` 规则影响。
- **CATTI / MTI 练习材料**：实测 CATTI 原文分数 0.90/0.92。MTI 蓝宝书有 402 页，先被 `PDF_MAX_PAGES=100` 拒绝；这是页数限制问题，不是 0.55 评分问题。
- **双栏 PDF**：合成 E fixture 分数 0.83，native 文本完整，未触发 OCR。当前分数不检查阅读顺序，所以“双栏顺序错了但分数很高”是可能的；这是提取正确性盲点，不是 OCR threshold 的证明。
- **页眉页脚很多**：真实 2025/2026 日文报告虽各有 32/40 个 header 和 footer 角色，分数仍为 0.93。当前规则对真正重复的边缘块有效，但无法区分“顶部正文”和“顶部页眉”。
- **表格 PDF**：合成 F fixture 分数 0.79，未触发 OCR。表格若 native text 以字母/数字为主，`isalnum()` 会把它们视为 useful；若表格很短或包含大量空白、分隔线和标点，`body_factor` 与 `useful_ratio` 都可能下降。当前分数不验证表格列关系。
- **扫描 PDF**：新上传路径在 `extract_document()` 中先用 pypdf 提取文本；如果 `.strip()` 后为空，`upload_material()` 在 `backend/app.py:6708-6709` 返回 422。因此“扫描 PDF 自动 OCR”目前只适用于已经进入 reprocess 的路径，不能从普通新上传路径直接到达 fallback。

### 5.3 0.55 是否会造成大量 false-positive OCR

结论是：**对长篇、正常 native 文本，通常不会；对短文档和版面误判，会。**

当 `body_chars >= 400` 时，分数基本只剩 `useful_chars / total_chars`。真实报告的 useful ratio 约 0.90–0.935，距离 0.55 很远。

当正文不足 400 字符时，第二个乘数会显著降低分数。例如一个 useful ratio 约 0.84 的 80 字符 native PDF，当前实际分数只有 **0.17**；约 90 字符的同类 fixture 分数约 **0.19**，会触发 OCR。也就是说，短但完全可读的标题、通知、短练习材料可能 false-positive。

更严重的是 benchmark 这种结构性误判：不是 useful ratio 不够，而是正文全部被分类为 header，导致 `body_factor=0`。这种误判会把一个有文本层的长 PDF 送进全量 OCR。

## 6. A–F 测试集与实测结果

### 6.1 测试集定义

临时 fixtures 没有写入仓库：

- A：3 页正常单栏 native text，页面标记可验证；
- B：32 页正常布局 native text；
- B0：上一轮 Phase1 使用的原始 32 页 benchmark fixture，正文位于顶部且页间主要差异是数字；
- C：31 页 native text + 1 页 image-only；
- D：3 页完全扫描图；
- E：3 页双栏 native text；
- F：3 页带网格和单元格文本的 native table。

A、B、C、E、F 使用 ASCII-safe marker 来计算文本完整性；这样不会把测试生成器的 CJK 字体嵌入差异误认为业务算法结果。真实日文 PDF 的结果见上一节。

“处理时间”在 A–F 表中指 `classify_blocks()` 加上实际 fallback 调用的本地 wall time，不含数据库和对象存储；B0 另列真实上传 benchmark 的端到端时间。

### 6.2 当前版本实测结果

| Fixture | native 提取 | quality metrics | OCR 触发 | 当前代码记录的 OCR 页数 / 成功 OCR blocks | 最终文本完整性 | 处理时间 |
|---|---|---|---|---|---|---:|
| A 正常数字文本 3 页 | pypdf 970；3/3 页有文本 | `useful_ratio=0.8357`；`body_factor=1`；**0.84** | 否 | 0 / 0 | marker 3/3 = 100% | 16.26 ms |
| B 正常布局数字文本 32 页 | pypdf 10,388；32/32 页有文本 | `useful_ratio=0.8362`；`body_factor=1`；**0.84** | 否 | 0 / 0 | marker 32/32 = 100% | 19.67 ms |
| B0 Phase1 benchmark 32 页 | pypdf 25,639；PyMuPDF 25,671；32/32 页有文本 | `useful_chars=3,367`；`total=25,639`；`body_chars=0`；**0.00** | 是 | 32 / 0（本机 Paddle 推理错误） | native 页 32/32，但 included 正文页 0/32 | 真实上传 `total_ms=8,651.46 ms` |
| C 31 native + 1 scan | pypdf 4,461；31/32 页有文本 | `useful_ratio=0.8181`；`body_factor=1`；**0.82** | 否 | 0 / 0 | marker 31/32 = 96.88% | 23.23 ms |
| D 完全扫描 3 页 | pypdf 字符长度 2，`strip()` 后为空；PyMuPDF 0；0/3 页有文本 | **0.00** | reprocess 路径是 | 3 / 0（本机 Paddle 推理错误） | marker 0/3 = 0% | 1,348.34 ms（同进程已初始化 engine） |
| E 双栏 3 页 | pypdf 647；3/3 页有文本 | `useful_ratio=0.8318`；`body_factor=1`；**0.83** | 否 | 0 / 0 | marker 3/3 = 100% | 13.31 ms |
| F 表格 3 页 | pypdf 416；3/3 页有文本 | `useful_ratio=0.7895`；`body_factor=0.9975`；**0.79** | 否 | 0 / 0 | marker 3/3 = 100% | 14.65 ms |

### 6.3 表中结果的两个限制

1. B0 的 `ocr_pages=32` 是当前实现写入的整份 PDF 页数。由于本机 OCR 在第一轮推理就报错，不能把它解释为“32 页都成功 OCR”。生产代码目前没有成功页计数。
2. D 在普通新上传路径不会走到 OCR：`extract_document()` 返回空文本，随后 upload route 返回 422。D 表格的 OCR 结果是直接测试 reprocess fallback 的结果，用来说明 fallback 本身的行为。

## 7. page-level OCR fallback 是否可以安全实现

### 7.1 从现有代码看，技术上可行

现有结构已经具备三个必要条件：

1. native `classify_blocks()` 产生的 block 带有 `page_number`（`3319-3327`）；
2. `run_local_ocr()` 本来就按页渲染和调用 OCR（`7046-7051`）；
3. `extraction_blocks` 表有 `page_number` 字段，`process_pdf_reprocess()` 会把 block 列表逐条保存（`7179-7197`）。

因此不需要新增数据库字段，也不需要引入 Redis/Celery。安全的目标结构应是：

```text
每页 native blocks
    -> 每页质量/缺失状态
    -> 只挑选低质量页或无 native text 页
    -> OCR 选中页
    -> 保留其他页 native blocks
    -> 按 page_number + 页内顺序合并保存
```

### 7.2 直接改成页级判断前必须处理的阻碍

- **当前 `classify_blocks()` 会跨页合并**：`3328-3350` 的 `cross_page_continuation` 依赖末尾标点，并不是天然的页边界算法。页级评分应在跨页合并之前，或者强制每页独立分类。
- **当前重复检测是全文候选范围**：页级检测需要避免把“不同页面的正文”当成全局重复 header；重复 header 应只在同一页边缘区域或稳定的跨页签名中判断。
- **缺页没有惩罚**：C fixture 的第 32 页没有 native blocks，但整体分数仍为 0.82。页级方案必须显式把“无文本页”列为候选 OCR 页。
- **OCR helper 目前不接受页集合**：`run_local_ocr(pdf_path)` 会固定遍历整份 PDF，需要增加选定页参数或等价的选页渲染路径。
- **OCR block 坐标为空**：当前 OCR block 的 `x0/y0/x1/y1` 都是 `None`（`7067-7072`），页内排序依赖 OCR 返回顺序；合并 native 和 OCR 时不能假设两者坐标模型相同。
- **新上传扫描 PDF 的入口问题**：page-level fallback 即使设计正确，也不会自动修复 `upload_material()` 在空 native text 时先返回 422 的行为。是否支持扫描 PDF 新上传，需要单独决定并测试。

### 7.3 安全性结论

**可以实现，但当前不应仅把 `run_local_ocr()` 改成“传一个页码列表”就上线。** 必须同时定义：页级评分边界、无文本页判定、block 合并顺序、OCR 成功/失败的回退，以及新上传扫描 PDF 是否允许进入 reprocess。现有 schema 和 worker 体系不是阻碍；评分语义和输入入口才是阻碍。

建议把 C fixture 作为第一条验收标准：

- 31 页保留 native blocks；
- 第 32 页进入 OCR；
- `ocr_pages` 应为 1（尝试页数），成功文本页也应单独统计；
- 不能重新 OCR 31 个正常页。

## 8. 当前最值得关注的观察性问题

### `ocr_pages` 不是成功 OCR 页数

在 `run_local_ocr()` 中，代码先执行：

```python
metrics["ocr_pages"] = page_count
```

再进入页面循环。当前字段实际接近“本次 OCR 文档的总页数”，并且在第一张页面推理失败时仍可能记录 32。它不能回答：

- 实际尝试了多少页；
- 成功推理了多少页；
- 得到非空文本的页数；
- 哪些页失败。

这也是为什么本报告同时记录 `ocr_blocks` 和 OCR 错误，而不把 `ocr_pages=32` 直接当作 32 页成功识别。

## 9. P0 / P1 / P2 建议

### P0：明显错误或上线即可能造成错误结果

1. **重复顶部正文可被全部标成 header**：benchmark 已复现 `body_chars=0`、quality 0.00，并把整份有文本 PDF 送入全量 OCR。这是当前最明确的 correctness + performance bug。
2. **扫描 PDF 的产品路径不一致**：新上传的纯扫描 PDF 在 `extract_document()` 处返回 422，无法使用后面的 OCR fallback；只有已进入 reprocess 的资产才可能触发 OCR。若产品承诺“上传扫描 PDF 自动识别”，这是功能缺口。
3. **当前本机 OCR 组合推理失败**：PaddleOCR/PaddlePaddle 已初始化，但推理抛出 oneDNN PIR 错误，返回空 OCR blocks。部署环境若同样使用这组版本，OCR fallback 可能只增加耗时而没有产出文本，必须在目标环境验证。

### P1：值得优化，但可在保持架构的前提下分阶段处理

1. 实现 page-level fallback，并显式把无 native text 页列入 OCR 候选；正常页不重新 OCR。
2. 重做重复 header/footer 判定：不要只删除数字后就认为整块重复；至少结合边缘位置、短行/页眉形态、跨页稳定性和正文长度。
3. 为短文档增加保护条件。当前 400 字符因子会让 80–200 字符的完全可读 native PDF 得分约 0.17–0.19，可能误触发 OCR。
4. 把 `ocr_attempted_pages`、`ocr_success_pages`、`ocr_nonempty_pages` 分开记录，避免把文档总页数误报为成功 OCR 页数。
5. 为 B0、C、D 建立固定回归样本；同时保留真实政府报告和 CATTI 原文样本，防止只针对合成 fixture 调参。

### P2：暂时无需现在处理

1. 现在不必因为双栏或表格就更换 OCR 模型；它们当前主要是阅读顺序和表格结构问题，现有样本的 OCR threshold 没有误触发。
2. 不必立即把 0.55 调成另一个数字。先修复“正文被排除”和“缺页不计分”，再用真实语料重新校准阈值。
3. 不必为 page-level fallback 修改数据库 schema，也不必引入 Redis/Celery；现有 `page_number` 和 embedded/worker 体系足以承载第一版验证。
4. Render 2 核 2G 的最终吞吐和冷启动数字应在线上或同规格环境复测；本机 ASGI benchmark 不能替代真实部署测量。

## 10. 给维护者的一句话版本

当前系统先用 pypdf 读上传 PDF 的文本层，再在 reprocess 阶段用 PyMuPDF 按坐标整理 block。它不是逐页判断 OCR，而是给整份 PDF 算一个分数：有效字符比例乘以正文字符量因子；低于 0.55 就把整份 PDF 逐页送进 PaddleOCR。当前 benchmark 的文字确实读到了，但因为页面顶部的正文被“去数字后重复”的规则误认成页眉，正文贡献变成 0，于是 32 页全部进入 OCR。混合 PDF 则相反：如果 31 页正常文本把总分撑高，唯一的扫描页不会被 OCR，直接缺页。现有数据结构已经支持以后只 OCR 指定页面；真正需要优先修的是评分和页面选择，而不是重新设计任务架构。
