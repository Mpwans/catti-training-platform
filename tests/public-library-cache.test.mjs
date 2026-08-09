import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import test from "node:test";

test("public library uses public-only stale-while-revalidate caching", async () => {
  const source = await readFile(
    new URL("../app/public-library.tsx", import.meta.url),
    "utf8",
  );

  assert.match(source, /catti:public-library:list:v1/);
  assert.match(source, /catti:public-library:detail:v1:/);
  assert.match(source, /window\.localStorage\.getItem/);
  assert.match(source, /window\.localStorage\.setItem/);
  assert.match(source, /"\/api\/v1\/public\/materials"/);
  assert.match(source, /window\.addEventListener\("focus", revalidateVisibleContent\)/);
  assert.match(source, /document\.addEventListener\("visibilitychange", handleVisibilityChange\)/);
  assert.match(source, /PUBLIC_REVALIDATE_INTERVAL_MS/);
  assert.match(source, /AbortController/);
  assert.match(source, /requestId !== listRequestRef\.current/);
  assert.match(source, /requestId !== detailRequestRef\.current/);
  assert.doesNotMatch(source, /\/api\/v1\/(?:me|admin|materials|translations)/);
});
