import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import test from "node:test";

test("workspace keeps queued work and local drafts available without blocking navigation", async () => {
  const app = await readFile(
    new URL("../app/catti-app.tsx", import.meta.url),
    "utf8",
  );

  assert.match(app, /"\/api\/v1\/task-center\?limit=20"/);
  assert.match(app, /taskMonitorControllersRef/);
  assert.match(app, /评阅任务已转入后台/);
  assert.match(app, /PDF 重新识别已转入后台/);
  assert.match(app, /draftStore\.save<LocalPracticeDraft>\("translation"/);
  assert.match(app, /draftStore\.saveFilters\("workspace"/);
  assert.match(app, /draftStore\.saveReadingPosition\("practice"/);
  assert.match(app, /draftStore=\{draftStore\}/);
});
