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

  assert.match(app, /request<TranslationRecord\[\]>\(\s*"\/api\/translations"/);
  assert.match(app, /const \[adminVisited, setAdminVisited\] = useState\(false\)/);
  assert.match(app, /hidden=\{view !== "admin"\}/);
  assert.match(app, /onContentVisibilityChanged=\{updateContentVisibility\}/);
  assert.match(accountAdmin, /const \[loadedSections, setLoadedSections\]/);
  assert.match(accountAdmin, /!initialLoading && active === "overview"/);
  assert.match(accountAdmin, /onContentVisibilityChanged\(/);
  assert.match(css, /\.library-sync-status\s*\{/);
  assert.match(css, /\.admin-refreshing\s*\{/);
});

test("admin submissions can be explicitly refreshed for the current review status", async () => {
  const accountAdmin = await readFile(
    new URL("../app/account-admin.tsx", import.meta.url),
    "utf8",
  );

  assert.match(
    accountAdmin,
    /onClick=\{\(\) => void load\("submissions", \{ force: true \}\)\}/,
  );
  assert.match(accountAdmin, /disabled=\{submissionsRefreshing\}/);
  assert.match(accountAdmin, /submissionsRefreshing \? "刷新中…" : "刷新"/);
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

test("admin operations reconcile locally, and the inventory excludes private workspace content", async () => {
  const accountAdmin = await readFile(
    new URL("../app/account-admin.tsx", import.meta.url),
    "utf8",
  );

  assert.match(accountAdmin, /function isPublicInventoryItem/);
  assert.match(accountAdmin, /is_public_inventory === true/);
  assert.match(accountAdmin, /approved_snapshot_current !== false/);
  assert.match(accountAdmin, /const visibleContentItems = useMemo/);
  assert.match(accountAdmin, /content\[activeContentKind\]\.filter\(isPublicInventoryItem\)/);
  assert.match(accountAdmin, /const queueSectionSync =/);
  assert.match(accountAdmin, /background: true/);
  assert.doesNotMatch(accountAdmin, /await load\(active, \{ force: true \}\)/);
  assert.match(accountAdmin, /openSubmissionDecision/);
  assert.match(accountAdmin, /openContentDeleteAction/);
  assert.match(accountAdmin, /method: "DELETE"/);
  assert.match(accountAdmin, /onStart: \(\) =>/);
});

test("publishing a public material immediately synchronizes its snapshot card into the library", async () => {
  const [app, accountAdmin] = await Promise.all([
    readFile(new URL("../app/catti-app.tsx", import.meta.url), "utf8"),
    readFile(new URL("../app/account-admin.tsx", import.meta.url), "utf8"),
  ]);

  assert.match(accountAdmin, /public_resource_id/);
  assert.match(accountAdmin, /await afterSuccess\?\.\(result\)/);
  assert.match(accountAdmin, /result as PublicContentVisibilityChange/);
  assert.match(app, /const publicResourceId = content\.public_resource_id \|\| content\.id/);
  assert.match(
    app,
    /request<Material>\(\s*`\/api\/materials\/\$\{encodeURIComponent\(publicResourceId\)\}`/,
  );
  assert.match(app, /materials: \[\s*\.\.\.current\.materials\.filter\(/);
  assert.match(app, /publicMaterial,/);
  assert.match(app, /void refresh\(true\)/);
});

test("submission inspection presents a frozen original and translation/reference side by side", async () => {
  const [accountAdmin, css] = await Promise.all([
    readFile(new URL("../app/account-admin.tsx", import.meta.url), "utf8"),
    readFile(new URL("../app/globals.css", import.meta.url), "utf8"),
  ]);

  assert.match(accountAdmin, /function SubmissionReviewPreview/);
  assert.match(accountAdmin, /"original_text"/);
  assert.match(accountAdmin, /"translation_text"/);
  assert.match(accountAdmin, /"reference_text"/);
  assert.match(accountAdmin, /<SubmissionReviewPreview item=\{item\} \/>/);
  assert.match(accountAdmin, /activeContentKind/);
  assert.match(accountAdmin, /kind !== "sources" \|\| content\.sources\.length > 0/);
  assert.match(css, /\.submission-review-grid\s*\{/);
  assert.match(css, /\.submission-review-grid\.columns-2\s*\{/);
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
  const [accountAdmin, css] = await Promise.all([
    readFile(new URL("../app/account-admin.tsx", import.meta.url), "utf8"),
    readFile(new URL("../app/globals.css", import.meta.url), "utf8"),
  ]);

  assert.match(accountAdmin, /canSubmitPublicContent\(user\.role\)/);
  assert.match(accountAdmin, /const SUBMISSIONS_PER_PAGE = 8/);
  assert.match(accountAdmin, /const submissionProgressCache = new Map/);
  assert.match(accountAdmin, /function preloadMySubmissionProgress/);
  assert.match(
    accountAdmin,
    /\/api\/v1\/submissions\/mine\?page=\$\{page\}&page_size=\$\{SUBMISSIONS_PER_PAGE\}/,
  );
  assert.match(
    accountAdmin,
    /preloadMySubmissionProgress\(userId, submissionPage, \{ force: true \}\)/,
  );
  assert.match(accountAdmin, /cachedMySubmissionProgress\(userId, submissionPage\)/);
  assert.match(accountAdmin, /total_pages/);
  assert.match(accountAdmin, /account-submission-pagination/);
  assert.match(accountAdmin, /`\/api\/v1\/submissions\/\$\{submission\.id\}\/withdraw`/);
  assert.match(accountAdmin, /<ReasonDialog/);
  assert.match(accountAdmin, /投稿进度/);
  assert.match(accountAdmin, /item\.status === "pending"/);
  assert.match(css, /\.account-submission-pagination\s*\{/);
});

test("account menu preloads one shared avatar and the first page of submission progress", async () => {
  const accountAdmin = await readFile(
    new URL("../app/account-admin.tsx", import.meta.url),
    "utf8",
  );

  assert.match(accountAdmin, /const accountAvatarCache = new Map/);
  assert.match(accountAdmin, /function preloadAccountAvatar/);
  assert.match(accountAdmin, /function invalidateAccountAvatar/);
  assert.match(accountAdmin, /function cacheUploadedAvatar/);
  assert.match(accountAdmin, /function useAccountPrefetch/);
  assert.match(accountAdmin, /preloadAccountAvatar\(cacheKey, avatarVersion\)/);
  assert.match(accountAdmin, /preloadMySubmissionProgress\(userId, 1\)/);
  assert.match(accountAdmin, /cachedAvatarUrl\(cacheKey\)/);
  assert.match(accountAdmin, /invalidateAccountAvatar\(user\.id\)/);
  assert.match(accountAdmin, /cacheUploadedAvatar\(updatedUser, avatarVersion \+ 1, file\)/);
});

test("avatar selection crops and compresses common-size images before upload", async () => {
  const [accountAdmin, css] = await Promise.all([
    readFile(new URL("../app/account-admin.tsx", import.meta.url), "utf8"),
    readFile(new URL("../app/globals.css", import.meta.url), "utf8"),
  ]);

  assert.match(accountAdmin, /const AVATAR_MAX_SOURCE_BYTES = 10 \* 1024 \* 1024/);
  assert.match(accountAdmin, /const AVATAR_TARGET_UPLOAD_BYTES = 850 \* 1024/);
  assert.match(accountAdmin, /function AvatarCropDialog/);
  assert.match(accountAdmin, /createCroppedAvatarFile/);
  assert.match(accountAdmin, /canvas\.toBlob/);
  assert.match(accountAdmin, /"image\/webp"/);
  assert.match(accountAdmin, /裁切并确认头像/);
  assert.match(accountAdmin, /重新选择照片/);
  assert.match(accountAdmin, /onConfirm=\{uploadAvatar\}/);
  assert.match(css, /\.avatar-crop-dialog\s*\{/);
  assert.match(css, /\.avatar-crop-preview\s*\{/);
});

test("owned resource surfaces submit the three public content types through the confirmation composer", async () => {
  const [app, composer] = await Promise.all([
    readFile(new URL("../app/catti-app.tsx", import.meta.url), "utf8"),
    readFile(new URL("../app/content-submission.tsx", import.meta.url), "utf8"),
  ]);

  assert.match(app, /canSubmitPublicContent\(currentUser\.role\)/);
  assert.match(app, /"\/api\/v1\/submissions"/);
  assert.match(app, /<ContentSubmissionComposer/);
  assert.match(composer, /\|\s*"material"/);
  assert.match(composer, /\|\s*"translation"/);
  assert.match(composer, /\|\s*"reference"/);
  assert.doesNotMatch(composer, /\|\s*"source"/);
  assert.match(composer, /source_text/);
  assert.match(composer, /translation_text/);
  assert.match(composer, /reference_text/);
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
