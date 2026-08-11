import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import test from "node:test";

async function adminSource() {
  return readFile(new URL("../app/account-admin.tsx", import.meta.url), "utf8");
}

function sectionLoader(source) {
  const start = source.indexOf("  const load = (");
  const end = source.indexOf("  const queueSectionSync =", start);
  assert.notEqual(start, -1, "admin section loader should exist");
  assert.notEqual(end, -1, "admin section loader boundary should exist");
  return source.slice(start, end);
}

test("admin mount loads only the visible tab and does not prefetch hidden tabs", async () => {
  const source = await adminSource();
  const loader = sectionLoader(source);

  assert.doesNotMatch(source, /prefetchMostUsedSections|adminPrefetchStartedRef/);
  assert.doesNotMatch(source, /Promise\.all\(prefetches\)/);
  assert.match(
    loader,
    /if \(section === "overview"\) \{[\s\S]*?request<Dashboard>\("\/api\/v1\/admin\/dashboard"\)/,
  );
  assert.match(
    source,
    /const handle = window\.setTimeout\(\(\) => \{\s*void load\(active, \{ force \}\);/,
  );
});

test("admin sections request their own endpoint only after their tab becomes active", async () => {
  const loader = sectionLoader(await adminSource());
  const cases = [
    ["users", "/api/v1/admin/users"],
    ["submissions", "/api/v1/admin/submissions"],
    ["content", "/api/v1/admin/content"],
    ["jobs", "/api/v1/admin/jobs"],
    ["audit", "/api/v1/admin/audit"],
    ["settings", "/api/v1/admin/settings"],
  ];

  for (const [section, endpoint] of cases) {
    const escapedEndpoint = endpoint.replaceAll("/", "\\/");
    assert.match(
      loader,
      new RegExp(`if \\(section === "${section}"\\) \\{[\\s\\S]*?${escapedEndpoint}`),
      `${section} should be loaded only by its own section branch`,
    );
  }
});

test("admin preserves loaded tab data and coalesces fast repeated tab loads", async () => {
  const loader = sectionLoader(await adminSource());

  assert.match(
    loader,
    /if \(!force && loadedSectionsRef\.current\.has\(section\)\) return Promise\.resolve\(\);/,
  );
  assert.match(loader, /loadedSectionsRef\.current\.add\(section\);/);
  assert.match(loader, /const inFlight = sectionLoadRequestsRef\.current\.get\(section\);/);
  assert.match(loader, /if \(inFlight\?\.version === requestVersion\) return inFlight\.promise;/);
  assert.match(
    loader,
    /sectionLoadRequestsRef\.current\.set\(section, \{ version: requestVersion, promise \}\);/,
  );
  assert.match(
    loader,
    /if \(current\?\.promise === promise\) sectionLoadRequestsRef\.current\.delete\(section\);/,
  );
});

test("admin never loads a tab outside the current permission set and retains loading/error states", async () => {
  const [source, loader] = await adminSource().then((value) => [value, sectionLoader(value)]);

  assert.match(
    loader,
    /if \(!sections\.some\(\(candidate\) => candidate\.id === section\)\) \{\s*return Promise\.resolve\(\);/,
  );
  assert.match(source, /\{sections\.map\(\(section\) => \(/);
  assert.match(loader, /setLoadingSection\(section\);/);
  assert.match(loader, /setError\(reason instanceof Error \? reason\.message : "管理员数据加载失败"\);/);
  assert.match(loader, /setLoadingSection\(\(current\) =>\s*current === section \? null : current,/);
});
