import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import test from "node:test";

test("submission flow opens an editable composer and sends a frozen snapshot for review", async () => {
  const [app, composer] = await Promise.all([
    readFile(new URL("../app/catti-app.tsx", import.meta.url), "utf8"),
    readFile(new URL("../app/content-submission.tsx", import.meta.url), "utf8"),
  ]);

  assert.match(app, /ContentSubmissionComposer/);
  assert.match(app, /snapshot_override/);
  assert.match(app, /openSubmissionComposer\("material"/);
  assert.match(app, /openSubmissionComposer\("translation"/);
  assert.match(app, /openSubmissionComposer\("reference"/);
  assert.doesNotMatch(app, /resource_type:\s*"source"/);
  assert.match(composer, /ContentSubmissionResourceType/);
  assert.match(composer, /Object\.freeze\(snapshot\)/);
  assert.match(composer, /translation_text/);
  assert.match(composer, /reference_text/);
  assert.match(composer, /提交审核/);
  assert.doesNotMatch(composer, /onPublish/);
});

test("saved translations retain a source snapshot and remain independently viewable", async () => {
  const [app, detail] = await Promise.all([
    readFile(new URL("../app/catti-app.tsx", import.meta.url), "utf8"),
    readFile(new URL("../app/translation-detail.tsx", import.meta.url), "utf8"),
  ]);

  assert.match(app, /source_snapshot: sourceSnapshot \|\| null/);
  assert.match(app, /source_title_snapshot: sourceTitleSnapshot \|\| null/);
  assert.match(app, /TranslationDetailViewer/);
  assert.match(app, /onOpenDetail/);
  assert.match(detail, /originalTextSnapshot/);
  assert.doesNotMatch(detail, /request\(/);
});

test("public translation browsing is separate from public materials", async () => {
  const [app, library] = await Promise.all([
    readFile(new URL("../app/catti-app.tsx", import.meta.url), "utf8"),
    readFile(
      new URL("../app/public-translation-library.tsx", import.meta.url),
      "utf8",
    ),
  ]);

  assert.match(app, /PublicTranslationLibrary/);
  assert.match(app, /onBrowsePublic/);
  assert.match(library, /\/api\/v1\/public\/translations/);
  assert.match(library, /source_text/);
});
