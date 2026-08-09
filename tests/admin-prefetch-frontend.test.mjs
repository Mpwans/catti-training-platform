import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import test from "node:test";

test("admin overview silently prefetches authorized review and public-content data", async () => {
  const source = await readFile(
    new URL("../app/account-admin.tsx", import.meta.url),
    "utf8",
  );

  assert.match(source, /const prefetchMostUsedSections = \(skipSection\?: AdminSectionId\) =>/);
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

test("admin warms every permitted operations section and only blocks the initial overview", async () => {
  const source = await readFile(
    new URL("../app/account-admin.tsx", import.meta.url),
    "utf8",
  );

  assert.match(source, /section\.id === "users"/);
  assert.match(source, /section\.id === "jobs"/);
  assert.match(source, /section\.id === "audit"/);
  assert.match(source, /section\.id === "settings"/);
  assert.match(source, /request<\{ items: AdminUser\[\] \}>\("\/api\/v1\/admin\/users\?"\)/);
  assert.match(source, /request<\{ items: AdminJob\[\] \}>\("\/api\/v1\/admin\/jobs"\)/);
  assert.match(source, /request<\{ items: AuditLog\[\] \}>\("\/api\/v1\/admin\/audit"\)/);
  assert.match(source, /request<PlatformSettings>\("\/api\/v1\/admin\/settings"\)/);
  assert.match(
    source,
    /active === "overview" && !dashboard && loadingSection === "overview"/,
  );
  assert.match(source, /正在准备“\{activeSectionLabel\}”的数据/);
});
