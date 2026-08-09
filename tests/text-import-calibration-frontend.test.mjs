import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import test from "node:test";

test("pasted text offers explicit recognition and confirmation before import", async () => {
  const source = await readFile(
    new URL("../app/catti-app.tsx", import.meta.url),
    "utf8",
  );

  assert.match(source, /智能识别后确认/);
  assert.match(source, /AI 辅助校准后确认/);
  assert.match(source, /textImportMode/);
  assert.match(source, /"\/api\/materials\/import-text\/preview"/);
  assert.match(source, /"\/api\/materials\/import-text"/);
  assert.match(source, /确认校准并导入/);
  assert.match(source, /仅在你点击“AI 校准并进入确认”后/);
  assert.match(source, /请先选择一个已完成连接测试的模型/);
});
