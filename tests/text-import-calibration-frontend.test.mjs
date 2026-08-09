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
