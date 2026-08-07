import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import test from "node:test";

test("shared API client stores the session CSRF token and sends it on mutations", async () => {
  const { createApiClient } = await import("../app/catti-api.ts");
  const requests = [];
  const client = createApiClient({
    baseUrl: "http://api.test",
    fetchImpl: async (url, init) => {
      requests.push({ url, init });
      return new Response(
        JSON.stringify({ authenticated: true, csrf_token: "csrf-123" }),
        { status: 200, headers: { "Content-Type": "application/json" } },
      );
    },
  });

  await client.request("/api/v1/session");
  await client.request("/api/v1/me", {
    method: "PATCH",
    body: JSON.stringify({ display_name: "译者", username: "translator" }),
  });

  assert.equal(client.getCsrfToken(), "csrf-123");
  assert.equal(requests[1].init.headers.get("X-CSRF-Token"), "csrf-123");
  assert.equal(requests[1].init.headers.get("Content-Type"), "application/json");
});

test("shared API client keeps multipart boundaries and adds CSRF for avatar upload", async () => {
  const { createApiClient } = await import("../app/catti-api.ts");
  let captured;
  const client = createApiClient({
    baseUrl: "http://api.test",
    fetchImpl: async (_url, init) => {
      captured = init;
      return new Response(JSON.stringify({ avatar_key: "avatars/test.png" }), {
        status: 200,
        headers: { "Content-Type": "application/json" },
      });
    },
  });
  client.setCsrfToken("csrf-upload");
  const form = new FormData();
  form.set("file", new Blob(["avatar"], { type: "image/png" }), "avatar.png");

  await client.request("/api/v1/me/avatar", { method: "POST", body: form });

  assert.equal(captured.headers.get("X-CSRF-Token"), "csrf-upload");
  assert.equal(captured.headers.has("Content-Type"), false);
});

test("shared API client exposes readable v1 errors with request id and fields", async () => {
  const { ApiError, createApiClient } = await import("../app/catti-api.ts");
  const client = createApiClient({
    baseUrl: "http://api.test",
    fetchImpl: async () =>
      new Response(
        JSON.stringify({
          error: {
            code: "validation_error",
            message: "提交的数据不符合要求",
            fields: [{ field: "username", message: "用户名格式不正确" }],
          },
          request_id: "request-42",
        }),
        { status: 422, headers: { "Content-Type": "application/json" } },
      ),
  });

  await assert.rejects(
    client.request("/api/v1/me", { method: "PATCH", body: "{}" }),
    (error) => {
      assert.ok(error instanceof ApiError);
      assert.equal(error.code, "validation_error");
      assert.equal(error.requestId, "request-42");
      assert.match(error.message, /用户名格式不正确/);
      return true;
    },
  );
});

test("role helpers expose Chinese labels and permission-scoped admin sections", async () => {
  const {
    ROLE_LABELS,
    STATUS_LABELS,
    adminSectionsForPermissions,
    assignableRoles,
    canSubmitPublicContent,
  } = await import("../app/account-access.ts");

  assert.equal(ROLE_LABELS.owner, "所有者");
  assert.equal(ROLE_LABELS.reviewer, "审核员");
  assert.equal(STATUS_LABELS.suspended, "已封禁");
  assert.deepEqual(assignableRoles("admin"), ["learner", "contributor", "reviewer"]);
  assert.deepEqual(assignableRoles("owner"), [
    "learner",
    "contributor",
    "reviewer",
    "admin",
    "owner",
  ]);
  assert.equal(canSubmitPublicContent("learner"), false);
  assert.equal(canSubmitPublicContent("contributor"), true);
  assert.equal(canSubmitPublicContent("reviewer"), true);
  assert.equal(canSubmitPublicContent("admin"), true);
  assert.equal(canSubmitPublicContent("owner"), true);

  const reviewerTabs = adminSectionsForPermissions([
    "moderation.review",
    "content.publish",
  ]).map((item) => item.id);
  assert.deepEqual(reviewerTabs, ["submissions", "content"]);

  const ownerTabs = adminSectionsForPermissions([
    "users.read_metadata",
    "moderation.review",
    "content.publish",
    "prompts.manage_official",
    "jobs.manage",
    "audit.read",
    "settings.manage",
  ]).map((item) => item.id);
  assert.deepEqual(ownerTabs, [
    "overview",
    "users",
    "submissions",
    "content",
    "prompts",
    "jobs",
    "audit",
    "settings",
  ]);
});

test("application shell delegates account and admin UI to dedicated components", async () => {
  const [app, accountAdmin] = await Promise.all([
    readFile(new URL("../app/catti-app.tsx", import.meta.url), "utf8"),
    readFile(new URL("../app/account-admin.tsx", import.meta.url), "utf8"),
  ]);

  assert.match(app, /<AccountMenu/);
  assert.match(app, /<AccountCenter/);
  assert.match(app, /<AdminWorkspace/);
  assert.match(accountAdmin, /className="admin-section admin-content-inventory"/);
  assert.doesNotMatch(app, /className="page-content admin-page"/);
  assert.doesNotMatch(app, /title="退出本地账号"/);
  assert.match(accountAdmin, /\/api\/v1\/admin\/dashboard/);
  assert.match(accountAdmin, /\/api\/v1\/admin\/users/);
  assert.match(accountAdmin, /\/api\/v1\/admin\/submissions/);
  assert.match(accountAdmin, /\/api\/v1\/admin\/jobs/);
  assert.match(accountAdmin, /\/api\/v1\/admin\/audit/);
  assert.match(accountAdmin, /\/api\/v1\/admin\/settings/);
  assert.match(accountAdmin, /账号设置/);
  assert.match(accountAdmin, /退出全部设备/);
  assert.match(accountAdmin, /修改本地密码/);
  assert.match(accountAdmin, /密码重置邮件/);
  assert.match(accountAdmin, /操作原因/);
  assert.match(accountAdmin, /aria-modal="true"/);
  assert.match(accountAdmin, /user-access-dialog/);
  assert.doesNotMatch(accountAdmin, /window\.prompt/);
  assert.doesNotMatch(app, /\/api\/admin\/(materials|translations|references|sources)/);
  assert.doesNotMatch(app, /\/api\/v1\/admin\/content\//);
  assert.match(accountAdmin, /\/api\/v1\/admin\/content\//);
});

test("translation and admin views keep useful data visible while they synchronize", async () => {
  const [app, accountAdmin, css] = await Promise.all([
    readFile(new URL("../app/catti-app.tsx", import.meta.url), "utf8"),
    readFile(new URL("../app/account-admin.tsx", import.meta.url), "utf8"),
    readFile(new URL("../app/globals.css", import.meta.url), "utf8"),
  ]);

  assert.match(app, /type WorkspaceSection/);
  assert.match(app, /`\/api\/workspace\?section=\$\{section\}`/);
  assert.match(app, /mergeWorkspacePayload/);
  assert.match(app, /const \[adminVisited, setAdminVisited\] = useState\(false\)/);
  assert.match(app, /hidden=\{view !== "admin"\}/);
  assert.match(app, /onContentVisibilityChanged=\{updateContentVisibility\}/);
  assert.match(accountAdmin, /const \[loadedSections, setLoadedSections\]/);
  assert.match(accountAdmin, /!initialLoading && active === "overview"/);
  assert.match(accountAdmin, /onContentVisibilityChanged\(/);
  assert.match(css, /\.library-sync-status\s*\{/);
  assert.match(css, /\.admin-refreshing\s*\{/);
});

test("workspace actions update the visible list before background confirmation", async () => {
  const app = await readFile(
    new URL("../app/catti-app.tsx", import.meta.url),
    "utf8",
  );

  assert.match(app, /pending-translation-\$\{Date\.now\(\)\}/);
  assert.match(app, /正在保存译文/);
  assert.match(app, /pending-review-event-\$\{Date\.now\(\)\}/);
  assert.match(app, /is_syncing: true/);
  assert.match(app, /正在载入材料正文、分段和参考译文/);
});

test("account and admin surfaces include responsive, bounded interaction styles", async () => {
  const css = await readFile(new URL("../app/globals.css", import.meta.url), "utf8");

  assert.match(css, /\.account-popover\s*\{/);
  assert.match(css, /\.account-center\s*\{/);
  assert.match(css, /\.admin-tabs\s*\{/);
  assert.match(css, /\.admin-table-wrap\s*\{/);
  assert.match(css, /\.reason-dialog\s*\{/);
  assert.match(css, /@media\s*\(max-width:\s*800px\)[^{]*\{[^}]*\.account-center/s);
});

test("mobile application shell keeps page overflow bounded behind a bottom navigation", async () => {
  const css = await readFile(new URL("../app/globals.css", import.meta.url), "utf8");

  assert.match(css, /html\s*,\s*body\s*\{[^}]*overflow-x\s*:\s*hidden/s);
  assert.match(
    css,
    /@media\s*\(max-width:\s*800px\)[\s\S]*?\.sidebar\s*\{[^}]*position\s*:\s*fixed[^}]*bottom\s*:\s*0[^}]*width\s*:\s*100%/,
  );
  assert.match(
    css,
    /@media\s*\(max-width:\s*800px\)[\s\S]*?\.sidebar\s+nav\s*\{[^}]*overflow-x\s*:\s*auto/,
  );
  assert.match(
    css,
    /@media\s*\(max-width:\s*800px\)[\s\S]*?\.workspace\s*\{[^}]*padding-bottom\s*:\s*var\(--mobile-nav-height\)/,
  );
});

test("admin public content uses the safe v1 inventory instead of the current user's library", async () => {
  const [app, accountAdmin] = await Promise.all([
    readFile(new URL("../app/catti-app.tsx", import.meta.url), "utf8"),
    readFile(new URL("../app/account-admin.tsx", import.meta.url), "utf8"),
  ]);

  assert.match(accountAdmin, /request<AdminContentResponse>\("\/api\/v1\/admin\/content"\)/);
  assert.match(accountAdmin, /materials:\s*result\.materials/);
  assert.match(accountAdmin, /translations:\s*result\.translations/);
  assert.match(accountAdmin, /references:\s*result\.references/);
  assert.match(accountAdmin, /sources:\s*result\.sources/);
  assert.match(accountAdmin, /approved_submission/);
  assert.match(accountAdmin, /`\/api\/v1\/admin\/content\/\$\{item\.resource_type\}\/\$\{item\.id\}\/publish`/);
  assert.match(accountAdmin, /`\/api\/v1\/admin\/content\/\$\{item\.resource_type\}\/\$\{item\.id\}\/unpublish`/);
  assert.doesNotMatch(accountAdmin, /contentPanel:\s*ReactNode/);
  assert.doesNotMatch(app, /contentPanel=\{/);
  assert.doesNotMatch(app, /<AdminPanel/);
});

test("admin publication blocks unreviewed and stale approved snapshots", async () => {
  const { contentPublicationState } = await import("../app/account-access.ts");
  assert.deepEqual(
    contentPublicationState({
      approved_submission: false,
      approved_snapshot_current: false,
    }),
    {
      allowed: false,
      label: "尚无批准投稿",
      message: "必须先批准投稿快照",
    },
  );
  assert.deepEqual(
    contentPublicationState({
      approved_submission: true,
      approved_snapshot_current: false,
    }),
    {
      allowed: false,
      label: "审核后已变更",
      message: "内容在审核后已变更，请重新投稿审核",
    },
  );
  assert.deepEqual(
    contentPublicationState({
      approved_submission: { id: "submission-1", status: "approved" },
      approved_snapshot_current: true,
    }),
    {
      allowed: true,
      label: "投稿已批准",
      message: "发布已审核内容",
    },
  );

  const accountAdmin = await readFile(
    new URL("../app/account-admin.tsx", import.meta.url),
    "utf8",
  );
  assert.match(accountAdmin, /approved_snapshot_current/);
  assert.match(accountAdmin, /审核后已变更/);
  assert.match(accountAdmin, /\{publication\.message\}/);
  assert.match(accountAdmin, /disabled=\{!publication\.allowed\}/);
});

test("submission review expands only the returned frozen snapshot", async () => {
  const accountAdmin = await readFile(
    new URL("../app/account-admin.tsx", import.meta.url),
    "utf8",
  );

  assert.match(accountAdmin, /expandedSubmissionId/);
  assert.match(accountAdmin, /JSON\.stringify\(item\.snapshot, null, 2\)/);
  assert.match(accountAdmin, /完整投稿快照/);
  assert.doesNotMatch(accountAdmin, /request\(`\/api\/(materials|translations|references|sources)\/\$\{item\.resource_id\}/);
});

test("eligible accounts can track and withdraw their own submissions", async () => {
  const accountAdmin = await readFile(
    new URL("../app/account-admin.tsx", import.meta.url),
    "utf8",
  );

  assert.match(accountAdmin, /canSubmitPublicContent\(user\.role\)/);
  assert.match(accountAdmin, /request<\{ items: MySubmission\[\] \}>\("\/api\/v1\/submissions\/mine"\)/);
  assert.match(accountAdmin, /`\/api\/v1\/submissions\/\$\{submission\.id\}\/withdraw`/);
  assert.match(accountAdmin, /<ReasonDialog/);
  assert.match(accountAdmin, /投稿进度/);
  assert.match(accountAdmin, /item\.status === "pending"/);
});

test("owned resource surfaces submit all four supported resource types", async () => {
  const app = await readFile(
    new URL("../app/catti-app.tsx", import.meta.url),
    "utf8",
  );

  assert.match(app, /canSubmitPublicContent\(currentUser\.role\)/);
  assert.match(app, /"\/api\/v1\/submissions"/);
  assert.match(app, /resource_type:\s*"material"/);
  assert.match(app, /resource_type:\s*"translation"/);
  assert.match(app, /resource_type:\s*"reference"/);
  assert.match(app, /resource_type:\s*"source"/);
  assert.match(app, /投稿公共库/);
});

test("official prompt updates require and submit an audit reason", async () => {
  const app = await readFile(
    new URL("../app/catti-app.tsx", import.meta.url),
    "utf8",
  );

  assert.match(app, /reason:\s*prompt\.change_reason\?\.trim\(\)\s*\|\|\s*undefined/);
  assert.match(app, /prompt\.scope\s*===\s*"official"[\s\S]*操作原因/);
  assert.match(app, /change_reason:\s*event\.target\.value/);
});
