import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import test from "node:test";

test("API base uses the same-origin proxy unless explicitly overridden", async () => {
  const { resolveApiBase } = await import("../app/catti-api.ts");

  assert.equal(resolveApiBase({ nodeEnv: "development" }), "");
  assert.equal(resolveApiBase({ nodeEnv: "production" }), "");
  assert.equal(
    resolveApiBase({ nodeEnv: "production", explicit: "https://api.example.test/" }),
    "https://api.example.test",
  );
});

test("local same-origin API proxy falls back to the local FastAPI service", async () => {
  const { resolveApiProxyOrigin } = await import("../app/api-proxy.ts");

  assert.equal(
    resolveApiProxyOrigin({ nodeEnv: "development", requestHostname: "localhost" }),
    "http://127.0.0.1:8000",
  );
  assert.equal(
    resolveApiProxyOrigin({ nodeEnv: "production", requestHostname: "app.example.test" }),
    null,
  );
  assert.equal(
    resolveApiProxyOrigin({
      nodeEnv: "production",
      explicit: "https://api.example.test/",
    }),
    "https://api.example.test",
  );
});

test("background persistence absorbs network failures", async () => {
  const { settleBackgroundRequest } = await import("../app/catti-api.ts");
  let reported = null;

  await assert.doesNotReject(
    settleBackgroundRequest(Promise.reject(new TypeError("Failed to fetch")), (error) => {
      reported = error;
    }),
  );
  assert.equal(reported?.message, "Failed to fetch");
});

test("API client sends a mutable bearer token and reads backend field_errors", async () => {
  const { ApiError, createApiClient } = await import("../app/catti-api.ts");
  const requests = [];
  const client = createApiClient({
    baseUrl: "https://api.example.test",
    fetchImpl: async (_url, init) => {
      requests.push(init);
      if (requests.length === 1)
        return new Response(JSON.stringify({ ok: true }), {
          headers: { "Content-Type": "application/json" },
        });
      return new Response(
        JSON.stringify({
          error: {
            code: "validation_error",
            message: "提交失败",
            field_errors: [{ field: "email", message: "邮箱格式不正确" }],
          },
          request_id: "request-field-errors",
        }),
        { status: 422, headers: { "Content-Type": "application/json" } },
      );
    },
  });

  client.setAccessToken("cloud-access-token");
  await client.request("/api/v1/session");
  assert.equal(requests[0].headers.get("Authorization"), "Bearer cloud-access-token");

  await assert.rejects(client.request("/api/v1/me"), (error) => {
    assert.ok(error instanceof ApiError);
    assert.equal(error.fields[0].field, "email");
    assert.match(error.message, /邮箱格式不正确/);
    return true;
  });
});

test("authenticated avatar download keeps the cloud bearer token", async () => {
  const { createApiClient } = await import("../app/catti-api.ts");
  let authorization = null;
  const client = createApiClient({
    baseUrl: "https://api.example.test",
    fetchImpl: async (_url, init) => {
      authorization = init.headers.get("Authorization");
      return new Response(new Blob(["avatar"], { type: "image/png" }));
    },
  });
  client.setAccessToken("avatar-token");

  const avatar = await client.requestBlob("/api/v1/me/avatar");

  assert.equal(authorization, "Bearer avatar-token");
  assert.equal(avatar.type, "image/png");
});

test("auth controller restores Supabase session before requesting business session", async () => {
  const { createAuthController } = await import("../app/catti-auth-core.ts");
  const calls = [];
  let accessToken = null;
  const api = {
    setAccessToken(token) {
      accessToken = token;
    },
    setCsrfToken() {},
    async request(path) {
      calls.push({ path, accessToken });
      if (path === "/api/v1/auth/config")
        return {
          auth_mode: "supabase",
          supabase_url: "https://project.supabase.co",
          supabase_anon_key: "public-anon-key",
        };
      if (path === "/api/v1/session")
        return {
          authenticated: true,
          auth_mode: "supabase",
          user: { id: "user-1", email_verified: true },
          permissions: ["public.read"],
        };
      throw new Error(`unexpected request ${path}`);
    },
  };
  const supabase = {
    auth: {
      async getSession() {
        calls.push({ path: "supabase.getSession" });
        return { data: { session: { access_token: "restored-token" } }, error: null };
      },
      onAuthStateChange() {
        return { data: { subscription: { unsubscribe() {} } } };
      },
    },
  };

  const controller = createAuthController({ api, createSupabaseClient: () => supabase });
  const state = await controller.initialize();

  assert.equal(state.auth_mode, "supabase");
  assert.equal(state.authenticated, true);
  assert.deepEqual(
    calls.map((item) => item.path),
    ["/api/v1/auth/config", "supabase.getSession", "/api/v1/session"],
  );
  assert.equal(calls[2].accessToken, "restored-token");
  assert.equal(calls.some((item) => item.path === "/api/auth/status"), false);
});

test("auth controller keeps local auth on local endpoints only", async () => {
  const { createAuthController } = await import("../app/catti-auth-core.ts");
  const calls = [];
  const api = {
    setAccessToken() {},
    setCsrfToken() {},
    async request(path, init) {
      calls.push({ path, init });
      if (path === "/api/v1/auth/config") return { auth_mode: "local" };
      if (path === "/api/auth/status")
        return { configured: true, authenticated: false, user: null };
      if (path === "/api/auth/login") return { authenticated: true };
      if (path === "/api/v1/session")
        return { authenticated: true, auth_mode: "local", permissions: [], user: {} };
      if (path === "/api/auth/logout") return { ok: true };
      throw new Error(`unexpected request ${path}`);
    },
  };
  const controller = createAuthController({
    api,
    createSupabaseClient: () => {
      throw new Error("Supabase must not initialize in local mode");
    },
  });

  const initial = await controller.initialize();
  assert.equal(initial.configured, true);
  await controller.signIn("owner@example.test", "password-123");
  await controller.signOut();
  assert.deepEqual(
    calls.map((item) => item.path),
    [
      "/api/v1/auth/config",
      "/api/auth/status",
      "/api/auth/login",
      "/api/v1/session",
      "/api/auth/logout",
    ],
  );
});

test("Supabase signup never assigns a privileged role and reports email verification", async () => {
  const { createAuthController } = await import("../app/catti-auth-core.ts");
  let signupPayload;
  const api = {
    setAccessToken() {},
    setCsrfToken() {},
    async request(path) {
      if (path === "/api/v1/auth/config")
        return { auth_mode: "supabase", supabase_url: "https://project.supabase.co", supabase_anon_key: "anon" };
      if (path === "/api/v1/session")
        return { authenticated: false, auth_mode: "supabase", user: null, permissions: ["public.read"] };
      throw new Error(`unexpected request ${path}`);
    },
  };
  const supabase = {
    auth: {
      async getSession() { return { data: { session: null }, error: null }; },
      onAuthStateChange() { return { data: { subscription: { unsubscribe() {} } } }; },
      async signUp(payload) {
        signupPayload = payload;
        return { data: { user: { email_confirmed_at: null }, session: null }, error: null };
      },
    },
  };
  const controller = createAuthController({ api, createSupabaseClient: () => supabase });
  await controller.initialize();
  const previousWindow = globalThis.window;
  globalThis.window = { location: { origin: "https://app.example.test" } };
  let result;
  try {
    result = await controller.signUp("new@example.test", "password-123", "新用户");
  } finally {
    if (previousWindow === undefined) delete globalThis.window;
    else globalThis.window = previousWindow;
  }

  assert.deepEqual(signupPayload.options.data, { display_name: "新用户" });
  assert.equal(signupPayload.options.emailRedirectTo, "https://app.example.test/");
  assert.equal("role" in signupPayload.options.data, false);
  assert.equal(result.requiresEmailVerification, true);
});

test("Supabase confirmation resend and email changes return to the current site", async () => {
  const { createAuthController } = await import("../app/catti-auth-core.ts");
  const requests = [];
  const api = {
    setAccessToken() {},
    setCsrfToken() {},
    async request(path) {
      if (path === "/api/v1/auth/config")
        return {
          auth_mode: "supabase",
          supabase_url: "https://project.supabase.co",
          supabase_anon_key: "anon",
        };
      if (path === "/api/v1/session")
        return {
          authenticated: false,
          auth_mode: "supabase",
          user: null,
          permissions: ["public.read"],
        };
      throw new Error(`unexpected request ${path}`);
    },
  };
  const supabase = {
    auth: {
      async getSession() {
        return { data: { session: null }, error: null };
      },
      onAuthStateChange() {
        return { data: { subscription: { unsubscribe() {} } } };
      },
      async resend(payload) {
        requests.push({ kind: "resend", payload });
        return { error: null };
      },
      async updateUser(payload, options) {
        requests.push({ kind: "update", payload, options });
        return { error: null };
      },
    },
  };
  const controller = createAuthController({ api, createSupabaseClient: () => supabase });
  const previousWindow = globalThis.window;
  globalThis.window = { location: { origin: "https://app.example.test" } };
  try {
    await controller.initialize();
    await controller.resendEmailConfirmation("new@example.test");
    await controller.updateEmail("changed@example.test");
  } finally {
    if (previousWindow === undefined) delete globalThis.window;
    else globalThis.window = previousWindow;
  }

  assert.deepEqual(requests, [
    {
      kind: "resend",
      payload: {
        type: "signup",
        email: "new@example.test",
        options: { emailRedirectTo: "https://app.example.test/" },
      },
    },
    {
      kind: "update",
      payload: { email: "changed@example.test" },
      options: { emailRedirectTo: "https://app.example.test/" },
    },
  ]);
});

test("audit filters match actor action object and inclusive date bounds", async () => {
  const { filterAuditLogs } = await import("../app/account-access.ts");
  const logs = [
    { id: "1", actor_id: "owner-1", action: "job.cancelled", target_type: "processing_task", target_id: "job-1", reason: "重复", created_at: "2026-08-05T09:00:00Z" },
    { id: "2", actor_id: "reviewer-2", action: "content.published", target_type: "material", target_id: "material-1", reason: "通过", created_at: "2026-08-03T09:00:00Z" },
  ];

  assert.deepEqual(
    filterAuditLogs(logs, { actor: "owner", action: "cancel", object: "job-1", from: "2026-08-05", to: "2026-08-05" }).map((item) => item.id),
    ["1"],
  );
});

test("account, public library and admin source expose required cloud interactions", async () => {
  const [app, accountAdmin, publicLibrary] = await Promise.all([
    readFile(new URL("../app/catti-app.tsx", import.meta.url), "utf8"),
    readFile(new URL("../app/account-admin.tsx", import.meta.url), "utf8"),
    readFile(new URL("../app/public-library.tsx", import.meta.url), "utf8"),
  ]);

  assert.match(app, /authController\.initialize/);
  assert.match(app, /authController\.signIn/);
  assert.match(app, /authController\.signUp/);
  assert.match(app, /authInitializationError/);
  assert.match(app, /重试认证/);
  assert.match(app, /邮箱未验证/);
  assert.match(app, /<PublicLibrary/);
  assert.doesNotMatch(app, /request\(`\/api\/auth\/\$\{mode/);

  assert.match(accountAdmin, /\/api\/v1\/me\/sessions/);
  assert.match(accountAdmin, /\/api\/v1\/me\/password/);
  assert.match(accountAdmin, /authController\.resetPassword/);
  assert.match(accountAdmin, /authController\.updateEmail/);
  assert.match(accountAdmin, /authController\.signOutAll/);
  assert.match(accountAdmin, /apiClient\s*\.requestBlob/);
  assert.match(accountAdmin, /\/api\/v1\/admin\/jobs\/\$\{job\.id\}\/\$\{action\}/);
  assert.match(accountAdmin, /审计筛选/);

  assert.match(publicLibrary, /\/api\/v1\/public\/materials/);
  assert.match(publicLibrary, /verification_status === "verified"/);
  assert.match(publicLibrary, /返回登录/);
});

test("publication actions use audited v1 content routes and reason dialog", async () => {
  const accountAdmin = await readFile(
    new URL("../app/account-admin.tsx", import.meta.url),
    "utf8",
  );

  assert.match(accountAdmin, /\/api\/v1\/admin\/content\/\$\{item\.resource_type\}\/\$\{item\.id\}\/publish/);
  assert.match(accountAdmin, /\/api\/v1\/admin\/content\/\$\{item\.resource_type\}\/\$\{item\.id\}\/unpublish/);
  assert.match(accountAdmin, /<ReasonDialog/);
  assert.doesNotMatch(accountAdmin, /\/api\/admin\/(materials|translations)\//);
});
