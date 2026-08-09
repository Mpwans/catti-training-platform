import assert from "node:assert/strict";
import test from "node:test";

import { createCattiDraftStore } from "../app/local-draft-store.ts";

class MemoryStorage {
  values = new Map();

  get length() {
    return this.values.size;
  }

  key(index) {
    return [...this.values.keys()][index] ?? null;
  }

  getItem(key) {
    return this.values.get(key) ?? null;
  }

  setItem(key, value) {
    this.values.set(key, value);
  }

  removeItem(key) {
    this.values.delete(key);
  }
}

test("drafts are isolated per authenticated user", () => {
  const storage = new MemoryStorage();
  const first = createCattiDraftStore({ userId: "user-a", storage });
  const second = createCattiDraftStore({ userId: "user-b", storage });

  assert.ok(first);
  assert.ok(second);
  first.saveTranslation("material-1", { text: "我的译文" });

  assert.deepEqual(first.loadTranslation("material-1"), { text: "我的译文" });
  assert.equal(second.loadTranslation("material-1"), null);
});

test("typed helpers preserve translation, model, filter and reading drafts", () => {
  const store = createCattiDraftStore({ userId: "user-a", storage: new MemoryStorage() });
  assert.ok(store);

  store.saveTranslation("material-1", { text: "译文", segmentTexts: { s1: "第一段" } });
  store.saveModelForm("provider-new", { label: "测试模型", baseUrl: "https://example.test" });
  store.saveFilters("library", { filter: "public", query: "教育", compact: true });
  store.saveReadingPosition("practice", { materialId: "m1", segmentId: "s2", scrollTop: 120 });

  assert.equal(store.loadTranslation("material-1")?.segmentTexts?.s1, "第一段");
  assert.equal(store.loadModelForm("provider-new")?.label, "测试模型");
  assert.equal(store.loadFilters("library")?.compact, true);
  assert.equal(store.loadReadingPosition("practice")?.segmentId, "s2");
});

test("records expire and expired values are removed", () => {
  const storage = new MemoryStorage();
  let currentTime = 100;
  const store = createCattiDraftStore({
    userId: "user-a",
    storage,
    now: () => currentTime,
  });
  assert.ok(store);
  store.saveFilters("library", { filter: "public" }, { ttlMs: 10 });
  currentTime = 110;

  assert.equal(store.loadFilters("library"), null);
  assert.equal(storage.length, 0);
});

test("a new schema version does not reuse old drafts", () => {
  const storage = new MemoryStorage();
  const v1 = createCattiDraftStore({ userId: "user-a", storage, version: 1 });
  const v2 = createCattiDraftStore({ userId: "user-a", storage, version: 2 });
  assert.ok(v1);
  assert.ok(v2);
  v1.saveTranslation("material-1", { text: "旧格式" });

  assert.equal(v2.loadTranslation("material-1"), null);
  assert.deepEqual(v1.loadTranslation("material-1"), { text: "旧格式" });
});

test("malformed storage and unavailable storage fail closed without breaking the UI", () => {
  const storage = new MemoryStorage();
  const store = createCattiDraftStore({ userId: "user-a", storage });
  assert.ok(store);
  storage.setItem("catti:drafts:v1:user-a:translation:material-1", "not json");

  assert.equal(store.loadTranslation("material-1"), null);
  assert.equal(createCattiDraftStore({ userId: null, storage }), null);
  assert.equal(
    createCattiDraftStore({
      userId: "user-a",
      storage: {
        getItem() {
          throw new Error("blocked");
        },
        setItem() {
          throw new Error("blocked");
        },
        removeItem() {
          throw new Error("blocked");
        },
      },
    })?.saveTranslation("material-1", { text: "草稿" }),
    false,
  );
});

test("secret-shaped fields are not persisted at any depth", () => {
  const storage = new MemoryStorage();
  const store = createCattiDraftStore({ userId: "user-a", storage });
  assert.ok(store);
  store.saveModelForm("provider-new", {
    label: "DeepSeek",
    apiKey: "must-not-persist",
    nested: { token: "must-not-persist", label: "保留" },
    providers: [{ password: "must-not-persist", name: "公开名称" }],
  });

  const saved = store.loadModelForm("provider-new");
  assert.deepEqual(saved, {
    label: "DeepSeek",
    nested: { label: "保留" },
    providers: [{ name: "公开名称" }],
  });
  assert.doesNotMatch([...storage.values.values()].join(""), /must-not-persist/);
});

test("clearing a draft only affects the requested scoped record", () => {
  const store = createCattiDraftStore({ userId: "user-a", storage: new MemoryStorage() });
  assert.ok(store);
  store.saveTranslation("material-a", { text: "A" });
  store.saveTranslation("material-b", { text: "B" });
  store.clearTranslation("material-a");

  assert.equal(store.loadTranslation("material-a"), null);
  assert.deepEqual(store.loadTranslation("material-b"), { text: "B" });
});
