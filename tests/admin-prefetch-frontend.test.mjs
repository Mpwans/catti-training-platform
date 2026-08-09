import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import test from "node:test";

test("admin overview silently prefetches authorized review and public-content data", async () => {
  const source = await readFile(
    new URL("../app/account-admin.tsx", import.meta.url),
    "utf8",
  );

  assert.match(source, /const prefetchMostUsedSections = \(\) =>/);
  assert.match(source, /section\.id === "submissions"/);
  assert.match(source, /section\.id === "content"/);
  assert.match(source, /request<\{ items: Submission\[\] \}>\("\/api\/v1\/admin\/submissions\?status=pending"\)/);
  assert.match(source, /request<AdminContentResponse>\("\/api\/v1\/admin\/content"\)/);
  assert.match(source, /if \(section === "overview"\) \{[\s\S]*?prefetchMostUsedSections\(\)/);
});

test("admin prefetch is non-blocking and keeps existing data on failures", async () => {
  const source = await readFile(
    new URL("../app/account-admin.tsx", import.meta.url),
    "utf8",
  );

  assert.match(source, /adminPrefetchStartedRef/);
  assert.match(source, /\.catch\(\(\) => \{\s*\/\/ Prefetching is opportunistic: preserve the visible cache on failure\./);
  assert.match(source, /void Promise\.all\(prefetches\)/);
  assert.doesNotMatch(source, /setLoadingSection\("submissions"\)/);
  assert.doesNotMatch(source, /setLoadingSection\("content"\)/);
});
