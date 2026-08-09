"use client";

import { useCallback, useMemo, useState } from "react";

/** Browser-only, per-account persistence for non-sensitive UI work in progress. */
export type DraftKind =
  | "translation"
  | "model-form"
  | "filters"
  | "reading-position";

export type TranslationDraft = {
  text: string;
  segmentTexts?: Record<string, string>;
};

export type ModelFormDraft = Record<string, unknown>;

export type FilterDraft = Record<string, string | boolean | number | null>;

export type ReadingPositionDraft = {
  materialId?: string;
  segmentId?: string;
  scrollTop?: number;
};

type StoredDraft<T> = {
  schema: "catti-local-draft";
  version: number;
  kind: DraftKind;
  scope: string;
  savedAt: number;
  expiresAt: number;
  value: T;
};

type LocalStorageLike = Pick<Storage, "getItem" | "setItem" | "removeItem">;

export type CattiDraftStoreOptions = {
  /** The authenticated account id. No store is created without one. */
  userId: string | null | undefined;
  storage?: LocalStorageLike | null;
  version?: number;
  now?: () => number;
  prefix?: string;
  defaultTtlMs?: number;
};

export type SaveDraftOptions = {
  ttlMs?: number;
};

export type CattiDraftStore = {
  readonly userId: string;
  readonly version: number;
  load<T>(kind: DraftKind, scope: string): T | null;
  save<T>(kind: DraftKind, scope: string, value: T, options?: SaveDraftOptions): boolean;
  clear(kind: DraftKind, scope: string): void;
  clearAllForCurrentVersion(): void;
  loadTranslation(scope: string): TranslationDraft | null;
  saveTranslation(scope: string, value: TranslationDraft, options?: SaveDraftOptions): boolean;
  clearTranslation(scope: string): void;
  loadModelForm(scope: string): ModelFormDraft | null;
  saveModelForm(scope: string, value: ModelFormDraft, options?: SaveDraftOptions): boolean;
  clearModelForm(scope: string): void;
  loadFilters(scope: string): FilterDraft | null;
  saveFilters(scope: string, value: FilterDraft, options?: SaveDraftOptions): boolean;
  clearFilters(scope: string): void;
  loadReadingPosition(scope: string): ReadingPositionDraft | null;
  saveReadingPosition(scope: string, value: ReadingPositionDraft, options?: SaveDraftOptions): boolean;
  clearReadingPosition(scope: string): void;
};

const DEFAULT_PREFIX = "catti:drafts";
const DEFAULT_VERSION = 1;
const DEFAULT_TTL_MS = 7 * 24 * 60 * 60 * 1000;
const SECRET_KEY = /(?:api[_-]?key|secret|token|password|authorization|credential|access[_-]?key|private[_-]?key)/i;

function browserStorage(): LocalStorageLike | null {
  try {
    return typeof window === "undefined" ? null : window.localStorage;
  } catch {
    return null;
  }
}

function normaliseScope(scope: string): string {
  return scope.trim();
}

function keyPart(value: string): string {
  return encodeURIComponent(value);
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return Boolean(value) && typeof value === "object" && !Array.isArray(value);
}

/**
 * Produces JSON-safe data and deliberately removes common secret fields at any depth.
 * Draft persistence is convenience storage, never a place for credentials.
 */
function safeDraftValue(value: unknown, seen = new WeakSet<object>()): unknown {
  if (value == null || typeof value === "string" || typeof value === "boolean") return value;
  if (typeof value === "number") return Number.isFinite(value) ? value : undefined;
  if (typeof value !== "object") return undefined;
  if (seen.has(value)) return undefined;
  seen.add(value);

  if (Array.isArray(value)) {
    const safeItems = value
      .map((item) => safeDraftValue(item, seen))
      .filter((item): item is Exclude<typeof item, undefined> => item !== undefined);
    seen.delete(value);
    return safeItems;
  }

  if (!isRecord(value)) {
    seen.delete(value);
    return undefined;
  }

  const safeObject: Record<string, unknown> = {};
  for (const [key, item] of Object.entries(value)) {
    if (SECRET_KEY.test(key)) continue;
    const safeItem = safeDraftValue(item, seen);
    if (safeItem !== undefined) safeObject[key] = safeItem;
  }
  seen.delete(value);
  return safeObject;
}

function readRecord<T>(
  storage: LocalStorageLike,
  key: string,
  kind: DraftKind,
  scope: string,
  version: number,
  now: number,
): T | null {
  try {
    const raw = storage.getItem(key);
    if (!raw) return null;
    const record: unknown = JSON.parse(raw);
    if (!isRecord(record)) return null;
    if (
      record.schema !== "catti-local-draft" ||
      record.version !== version ||
      record.kind !== kind ||
      record.scope !== scope ||
      typeof record.expiresAt !== "number" ||
      record.expiresAt <= now ||
      !("value" in record)
    ) {
      if (typeof record.expiresAt === "number" && record.expiresAt <= now) {
        storage.removeItem(key);
      }
      return null;
    }
    return record.value as T;
  } catch {
    return null;
  }
}

export function createCattiDraftStore(
  options: CattiDraftStoreOptions,
): CattiDraftStore | null {
  const userId = options.userId?.trim();
  const storage = options.storage === undefined ? browserStorage() : options.storage;
  if (!userId || !storage) return null;

  const version = options.version ?? DEFAULT_VERSION;
  const prefix = options.prefix ?? DEFAULT_PREFIX;
  const now = options.now ?? Date.now;
  const defaultTtlMs = Math.max(0, options.defaultTtlMs ?? DEFAULT_TTL_MS);
  const userPrefix = `${prefix}:v${version}:${keyPart(userId)}:`;
  const storageKey = (kind: DraftKind, scope: string) =>
    `${userPrefix}${kind}:${keyPart(normaliseScope(scope))}`;

  const load = <T,>(kind: DraftKind, scope: string): T | null => {
    const cleanScope = normaliseScope(scope);
    if (!cleanScope) return null;
    return readRecord<T>(storage, storageKey(kind, cleanScope), kind, cleanScope, version, now());
  };

  const save = <T,>(kind: DraftKind, scope: string, value: T, saveOptions?: SaveDraftOptions): boolean => {
    const cleanScope = normaliseScope(scope);
    const safeValue = safeDraftValue(value);
    if (!cleanScope || safeValue === undefined) return false;
    const savedAt = now();
    const ttlMs = Math.max(0, saveOptions?.ttlMs ?? defaultTtlMs);
    const record: StoredDraft<unknown> = {
      schema: "catti-local-draft",
      version,
      kind,
      scope: cleanScope,
      savedAt,
      expiresAt: savedAt + ttlMs,
      value: safeValue,
    };
    try {
      storage.setItem(storageKey(kind, cleanScope), JSON.stringify(record));
      return true;
    } catch {
      return false;
    }
  };

  const clear = (kind: DraftKind, scope: string) => {
    const cleanScope = normaliseScope(scope);
    if (!cleanScope) return;
    try {
      storage.removeItem(storageKey(kind, cleanScope));
    } catch {
      // Private browsing or a full quota should never break the page.
    }
  };

  const clearAllForCurrentVersion = () => {
    try {
      const keys: string[] = [];
      const candidate = storage as Storage;
      if (typeof candidate.length !== "number" || typeof candidate.key !== "function") return;
      for (let index = 0; index < candidate.length; index += 1) {
        const key = candidate.key(index);
        if (key?.startsWith(userPrefix)) keys.push(key);
      }
      keys.forEach((key) => storage.removeItem(key));
    } catch {
      // Best-effort cleanup only.
    }
  };

  return {
    userId,
    version,
    load,
    save,
    clear,
    clearAllForCurrentVersion,
    loadTranslation: (scope) => load<TranslationDraft>("translation", scope),
    saveTranslation: (scope, value, saveOptions) => save("translation", scope, value, saveOptions),
    clearTranslation: (scope) => clear("translation", scope),
    loadModelForm: (scope) => load<ModelFormDraft>("model-form", scope),
    saveModelForm: (scope, value, saveOptions) => save("model-form", scope, value, saveOptions),
    clearModelForm: (scope) => clear("model-form", scope),
    loadFilters: (scope) => load<FilterDraft>("filters", scope),
    saveFilters: (scope, value, saveOptions) => save("filters", scope, value, saveOptions),
    clearFilters: (scope) => clear("filters", scope),
    loadReadingPosition: (scope) => load<ReadingPositionDraft>("reading-position", scope),
    saveReadingPosition: (scope, value, saveOptions) => save("reading-position", scope, value, saveOptions),
    clearReadingPosition: (scope) => clear("reading-position", scope),
  };
}

export function useCattiDraft<T>({
  store,
  kind,
  scope,
  initialValue,
  enabled = true,
}: {
  store: CattiDraftStore | null | undefined;
  kind: DraftKind;
  scope: string;
  initialValue: T;
  enabled?: boolean;
}) {
  const cleanScope = scope.trim();
  const identity = `${store?.userId ?? "signed-out"}:${kind}:${cleanScope}`;
  const savedValue = useMemo(
    () => (enabled && cleanScope ? store?.load<T>(kind, cleanScope) : null),
    [cleanScope, enabled, kind, store],
  );
  const [localValue, setLocalValue] = useState<{ identity: string; value: T } | null>(null);
  const value = localValue?.identity === identity ? localValue.value : (savedValue ?? initialValue);

  const update = useCallback(
    (nextValue: T, saveOptions?: SaveDraftOptions) => {
      setLocalValue({ identity, value: nextValue });
      if (enabled && cleanScope) store?.save(kind, cleanScope, nextValue, saveOptions);
    },
    [cleanScope, enabled, identity, kind, store],
  );

  const clear = useCallback(() => {
    if (cleanScope) store?.clear(kind, cleanScope);
    setLocalValue({ identity, value: initialValue });
  }, [cleanScope, identity, initialValue, kind, store]);

  return useMemo(
    () => ({ value, setValue: update, clear, restored: true }),
    [clear, update, value],
  );
}
