import assert from "node:assert/strict";
import { access, readFile, readdir } from "node:fs/promises";
import test from "node:test";

const templateRoot = new URL("../", import.meta.url);

async function render() {
  const workerUrl = new URL("../dist/server/index.js", import.meta.url);
  workerUrl.searchParams.set("test", `${process.pid}-${Date.now()}`);
  const { default: worker } = await import(workerUrl.href);

  return worker.fetch(
    new Request("http://localhost/", { headers: { accept: "text/html" } }),
    { ASSETS: { fetch: async () => new Response("Not found", { status: 404 }) } },
    { waitUntil() {}, passThroughOnException() {} },
  );
}

test("server-renders the CATTI training workbench", async () => {
  const response = await render();
  assert.equal(response.status, 200);
  assert.match(response.headers.get("content-type") ?? "", /^text\/html\b/i);

  const html = await response.text();
  assert.match(html, /<html lang="zh-CN">/);
  assert.match(html, /<title>译研台｜CATTI 日语二笔训练<\/title>/);
  assert.match(html, /云端账号/);
  assert.match(html, /资料库/);
  assert.match(html, /翻译练习/);
  assert.match(html, /复盘中心/);
  assert.doesNotMatch(html, /codex-preview|Your site is taking shape|react-loading-skeleton/i);
});

test("keeps the application shell free of starter preview code", async () => {
  const [page, app, layout, css, packageJson] = await Promise.all([
    readFile(new URL("../app/page.tsx", import.meta.url), "utf8"),
    readFile(new URL("../app/catti-app.tsx", import.meta.url), "utf8"),
    readFile(new URL("../app/layout.tsx", import.meta.url), "utf8"),
    readFile(new URL("../app/globals.css", import.meta.url), "utf8"),
    readFile(new URL("../package.json", import.meta.url), "utf8"),
  ]);

  assert.match(page, /CattiApp/);
  assert.match(app, /\/api\/evaluations/);
  assert.match(app, /独立评阅同一版本/);
  assert.match(app, /保存原文新版本/);
  assert.match(app, /AI 练习评估/);
  assert.match(layout, /译研台｜CATTI 日语二笔训练/);
  assert.match(css, /\.practice-layout/);
  assert.match(css, /\.mark-critical/);
  assert.match(css, /\.review-panel/);
  assert.doesNotMatch(packageJson, /react-loading-skeleton/);
  const previewEntries = await readdir(new URL("../app/_sites-preview", import.meta.url)).catch(() => []);
  assert.deepEqual(previewEntries, []);
  await assert.rejects(access(new URL("public/_sites-preview", templateRoot)));
});

test("workspace libraries stay bounded and the training timer is global", async () => {
  const [app, css] = await Promise.all([
    readFile(new URL("../app/catti-app.tsx", import.meta.url), "utf8"),
    readFile(new URL("../app/globals.css", import.meta.url), "utf8"),
  ]);

  assert.equal((app.match(/<Pagination/g) || []).length, 5);
  assert.equal((app.match(/最新导入优先/g) || []).length, 3);
  assert.match(app, /className={`global-timer/);
  assert.match(app, /value={prettyTime\(todayTrainingSeconds\)}/);
  assert.match(app, /\/api\/v1\/training\/state\/sync/);
  assert.match(app, /catti-training-server-migrated:/);
  assert.match(app, /legacy_timer_default_seconds: legacyDuration/);
  assert.match(app, /rotateTrainingClientSession\(\)/);
  assert.doesNotMatch(app, /catti-training:\$\{timerOwnerKey\}/);
  assert.match(app, /function ConfirmationDialog/);
  assert.match(app, /setTrashConfirmation\(\{ action: "delete"/);
  assert.match(css, /\.sidebar\s*\{[^}]*position:fixed/);
  assert.match(css, /\.workspace\s*\{[^}]*margin-left:232px/);
  assert.match(css, /\.pagination\s*\{/);
  assert.match(css, /\.review-overview \.metric-card\s*\{[^}]*min-height:72px/);
});

test("remounts the provider editor when switching model profiles", async () => {
  const app = await readFile(
    new URL("../app/catti-app.tsx", import.meta.url),
    "utf8",
  );

  assert.match(
    app,
    /<ProviderProfileEditor\s+key=\{editing\.id\}\s+provider=\{editing\}/,
  );
});

test("incremental model review sends the previous successful run as its base", async () => {
  const app = await readFile(
    new URL("../app/catti-app.tsx", import.meta.url),
    "utf8",
  );

  assert.match(app, /base_run_id:\s*latestEvaluation\?\.run\.id/);
});

test("review highlights remain inline when a quoted issue wraps across lines", async () => {
  const [app, css] = await Promise.all([
    readFile(new URL("../app/catti-app.tsx", import.meta.url), "utf8"),
    readFile(new URL("../app/globals.css", import.meta.url), "utf8"),
  ]);

  const highlightedText = app.slice(
    app.indexOf("function HighlightedText"),
    app.indexOf("export function CattiApp"),
  );
  assert.match(highlightedText, /<span\s+[\s\S]*?className=\{`mark /);
  assert.doesNotMatch(highlightedText, /<button\s+[\s\S]*?className=\{`mark /);
  assert.match(highlightedText, /role="button"/);
  assert.match(highlightedText, /tabIndex=\{0\}/);
  assert.match(highlightedText, /onKeyDown=/);

  const markRules = [...css.matchAll(/\.mark\s*\{[^}]+\}/g)]
    .map(([rule]) => rule)
    .join("\n");
  assert.match(markRules, /display:\s*inline/);
  assert.match(markRules, /text-align:\s*inherit/);
  assert.match(markRules, /box-decoration-break:\s*clone/);
});

test("web calibration identifies WeChat bilingual article previews", async () => {
  const app = await readFile(
    new URL("../app/catti-app.tsx", import.meta.url),
    "utf8",
  );

  assert.match(app, /webPreview\.adapter === "wechat_bilingual"/);
  assert.match(app, /微信公众号双语正文适配器/);
});

test("WeChat captcha failures offer captured-text calibration", async () => {
  const app = await readFile(
    new URL("../app/catti-app.tsx", import.meta.url),
    "utf8",
  );

  assert.match(app, /wechat_verification_required/);
  assert.match(app, /粘贴公众号正文/);
  assert.match(app, /captured_content/);
});
