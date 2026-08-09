import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import test from "node:test";

test("pasted text offers bilingual pairing and confirmation before import", async () => {
  const source = await readFile(
    new URL("../app/catti-app.tsx", import.meta.url),
    "utf8",
  );

  assert.match(source, /智能识别双语段落后确认/);
  assert.match(source, /AI 辅助双语配对后确认/);
  assert.match(source, /textImportMode/);
  assert.match(source, /"\/api\/materials\/import-text\/preview"/);
  assert.match(source, /"\/api\/materials\/import-text"/);
  assert.match(source, /确认双语段落并导入/);
  assert.match(source, /textPreview\.pairs/);
  assert.match(source, /原文会进入练习资料库/);
  assert.match(source, /仅在你点击“AI 配对并进入确认”后/);
  assert.match(source, /请先选择一个已完成连接测试的模型/);
});

test("PDF calibration reopens a ready draft before requesting a new interactive extraction", async () => {
  const source = await readFile(
    new URL("../app/catti-app.tsx", import.meta.url),
    "utf8",
  );

  assert.match(source, /pending_extraction\?\.status === "ready"/);
  assert.match(source, /openCalibrationDraft\(material, readyDraftId/);
  assert.match(source, /\/api\/materials\/\$\{material\.id\}\/reprocess\?mode=interactive/);
  assert.match(
    source,
    /\/api\/materials\/\$\{material\.id\}\/extraction-drafts\/\$\{draftId\}/,
  );
  assert.match(source, /继续校准 PDF/);
  assert.match(source, /PDF 校准进行中/);
  assert.doesNotMatch(
    source,
    /upsertTaskCenterTask\(queuedTaskCenterItem\(result\.task, "pdf_reprocess"\)\)/,
  );
});

test("file and text calibration keep their processing feedback in the current page", async () => {
  const source = await readFile(
    new URL("../app/catti-app.tsx", import.meta.url),
    "utf8",
  );

  assert.match(source, /const \[submitBusy, setSubmitBusy\]/);
  assert.match(source, /setSubmitBusy\("file"\)/);
  assert.match(source, /正在提取并导入文件…/);
  assert.match(source, /正在智能识别双语段落…/);
  assert.match(source, /import-processing-overlay/);
  assert.match(source, /正在处理，请勿切换页面或刷新/);
  assert.match(source, /aria-busy=\{formBusy\}/);
});
