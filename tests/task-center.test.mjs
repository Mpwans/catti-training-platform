import assert from "node:assert/strict";
import test from "node:test";
import { readFile } from "node:fs/promises";

test("task center labels known task kinds and model progress", async () => {
  const source = await readFile(
    new URL("../app/task-center.tsx", import.meta.url),
    "utf8",
  );

  assert.match(source, /evaluation: "模型评阅"/);
  assert.match(source, /pdf_reprocess: "PDF 重新识别"/);
  assert.match(source, /任务会在后台继续执行/);
  assert.match(source, /retryable/);
  assert.match(source, /progress\.total_units/);
});
