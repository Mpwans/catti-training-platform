import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import test from "node:test";

const appFile = new URL("../app/catti-app.tsx", import.meta.url);

async function readApp() {
  return readFile(appFile, "utf8");
}

function escapeRegExp(value) {
  return value.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
}

function functionBody(source, name, kind = "const") {
  const declaration =
    kind === "function"
      ? new RegExp(`\\bfunction\\s+${escapeRegExp(name)}\\s*\\(`)
      : new RegExp(
          `\\bconst\\s+${escapeRegExp(name)}\\s*=\\s*async\\b`,
        );
  const match = declaration.exec(source);
  assert.ok(match, `expected to find ${name}`);

  const signatureEnd =
    kind === "function"
      ? (() => {
          const end = /\)\s*\{/.exec(source.slice(match.index));
          assert.ok(end, `expected ${name} to have a function signature`);
          return match.index + end.index + end[0].length - 1;
        })()
      : source.indexOf("{", match.index);
  const start = signatureEnd;
  assert.notEqual(start, -1, `expected ${name} to have a body`);

  let depth = 0;
  for (let index = start; index < source.length; index += 1) {
    if (source[index] === "{") depth += 1;
    if (source[index] !== "}") continue;
    depth -= 1;
    if (depth === 0) return source.slice(start + 1, index);
  }

  assert.fail(`expected ${name} to have a balanced body`);
}

function openingTag(source, name) {
  const start = source.indexOf(`<${name}`);
  assert.notEqual(start, -1, `expected to find <${name}>`);
  const end = source.indexOf("/>", start);
  assert.notEqual(end, -1, `expected <${name}> to be self-closing`);
  return source.slice(start, end + 2);
}

function assertVisibleUpdatePrecedesBootstrap(handler, update, label) {
  const updateIndex = handler.search(update);
  const refreshIndex = handler.search(/await\s+refresh\s*\(/);

  assert.notEqual(updateIndex, -1, `${label} needs a local visible-state update`);
  assert.ok(
    refreshIndex === -1 || updateIndex < refreshIndex,
    `${label} must not await a full bootstrap refresh before its visible update`,
  );
}

function assertOptimisticUpdatePrecedesRequest(handler, update, label) {
  const updateIndex = handler.search(update);
  const requestIndex = handler.search(/await\s+request\s*(?:<[^>]+>)?\s*\(/);

  assert.notEqual(updateIndex, -1, `${label} needs a local visible-state update`);
  assert.notEqual(requestIndex, -1, `${label} needs a network mutation`);
  assert.ok(
    updateIndex < requestIndex,
    `${label} should update the visible list before waiting for the server`,
  );
}

test("reference confirmation and archive actions reconcile visible lists before bootstrap refreshes", async () => {
  const source = await readApp();

  const confirmation = functionBody(source, "confirmAiReference");
  assertVisibleUpdatePrecedesBootstrap(
    confirmation,
    /setReferenceTranslations\s*\(/,
    "reference confirmation",
  );
  assertVisibleUpdatePrecedesBootstrap(
    confirmation,
    /setReferenceResults\s*\(/,
    "reference confirmation",
  );

  const archiveActions = [
    ["deleteMaterial", /setData\s*\(/, "material archive"],
    ["deleteSource", /setData\s*\(/, "source archive"],
    ["deleteTranslationRecord", /setData\s*\(/, "translation archive"],
    [
      "archiveReferenceTranslation",
      /setReferenceTranslations\s*\(/,
      "reference archive",
    ],
  ];

  for (const [name, update, label] of archiveActions) {
    const handler = functionBody(source, name);
    assertVisibleUpdatePrecedesBootstrap(handler, update, label);
    assertOptimisticUpdatePrecedesRequest(handler, update, label);
  }
});

test("trash navigation has a pending state and caches a successful load", async () => {
  const source = await readApp();
  const loader = functionBody(source, "loadTrash");

  const pendingState = source.match(
    /const\s+\[\s*((?:is|has)?Trash\w*(?:Loading|Pending|LoadState)|trash\w*(?:Loading|Pending|LoadState))\s*,\s*(set\w+)\s*\]\s*=\s*useState/,
  );
  assert.ok(pendingState, "trash should expose a loading or pending state");

  const [, pendingValue, setPending] = pendingState;
  assert.match(
    loader,
    new RegExp(`${escapeRegExp(setPending)}\\s*\\(\\s*(?:true|["']loading["'])\\s*\\)`),
    "loading must start while the trash request is pending",
  );
  assert.match(
    loader,
    new RegExp(
      `finally\\s*\\{[\\s\\S]*?${escapeRegExp(setPending)}\\s*\\(\\s*(?:false|["']idle["']|["']ready["'])\\s*\\)`,
    ),
    "loading must settle when the trash request finishes",
  );

  assert.match(
    openingTag(source, "TrashPage"),
    /\b(?:loading|pending)=\{[^}]*trash[^}]*\}/,
    "the trash page should receive the pending state",
  );
  const trashPage = functionBody(source, "TrashPage", "function");
  assert.match(
    trashPage,
    /\b(?:loading|pending)\b[\s\S]*?(?:&&|aria-busy)/,
    "the trash page should render a loading affordance while data is pending",
  );

  const cacheState = source.match(
    /const\s+\[\s*((?:is|has)?Trash\w*(?:Loaded|Ready|Fetched)|trash\w*(?:Loaded|Ready|Fetched))\s*,\s*(set\w+)\s*\]\s*=\s*useState/,
  );
  assert.ok(
    cacheState,
    "trash needs an explicit loaded marker so an empty trash can still be cached",
  );

  const [, cacheValue, setCache] = cacheState;
  assert.match(
    loader,
    new RegExp(
      `if\\s*\\([^)]*${escapeRegExp(cacheValue)}[^)]*\\)\\s*(?:\\{\\s*)?return`,
    ),
    "trash loader should return from the cache on ordinary navigation",
  );
  assert.match(
    loader,
    new RegExp(`${escapeRegExp(setCache)}\\s*\\(\\s*true\\s*\\)`),
    "a successful trash request should mark its cache as loaded",
  );

  assert.ok(
    pendingValue.toLowerCase().includes("trash"),
    "the pending state should be scoped to trash navigation",
  );
});
