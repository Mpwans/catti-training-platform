import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import test from "node:test";

test("public translations use a dedicated, review-safe catalog API", async () => {
  const source = await readFile(
    new URL("../app/public-translation-library.tsx", import.meta.url),
    "utf8",
  );

  assert.match(source, /\/api\/v1\/public\/translations/);
  assert.match(source, /source_text/);
  assert.match(source, /投稿译文/);
  assert.match(source, /个人草稿与未审核内容不会出现在这里/);
  assert.match(source, /LIST_CACHE_KEY/);
});
