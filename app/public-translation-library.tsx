"use client";

import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { request } from "./catti-api";

export type PublicTranslation = {
  id: string;
  title: string;
  text?: string | null;
  source_text?: string | null;
  source_title?: string | null;
  category?: string | null;
  language_pair?: "ja-zh" | "zh-ja" | string | null;
  contributor_name?: string | null;
  updated_at?: string | null;
};

const LIST_CACHE_KEY = "catti:public-translation-library:list:v1";
const DETAIL_CACHE_PREFIX = "catti:public-translation-library:detail:v1:";

function isPublicTranslation(value: unknown): value is PublicTranslation {
  return Boolean(
    value &&
      typeof value === "object" &&
      typeof (value as PublicTranslation).id === "string" &&
      typeof (value as PublicTranslation).title === "string",
  );
}

function readCache<T>(
  key: string,
  isValid: (value: unknown) => value is T,
): T | null {
  if (typeof window === "undefined") return null;
  try {
    const raw = window.localStorage.getItem(key);
    if (!raw) return null;
    const value: unknown = JSON.parse(raw);
    return isValid(value) ? value : null;
  } catch {
    return null;
  }
}

function writeCache(key: string, value: unknown) {
  if (typeof window === "undefined") return;
  try {
    window.localStorage.setItem(key, JSON.stringify(value));
  } catch {
    // A cache miss must never make the public library unavailable.
  }
}

function isAbortError(reason: unknown) {
  return reason instanceof Error && reason.name === "AbortError";
}

/**
 * Public, review-approved translations are intentionally a separate catalog
 * from reference translations.  The API only returns frozen source snapshots,
 * never the contributor's private workspace or unreviewed records.
 */
export function PublicTranslationLibrary({
  onBack,
}: {
  onBack: () => void;
}) {
  const [cachedItems] = useState<PublicTranslation[] | null>(() =>
    readCache(
      LIST_CACHE_KEY,
      (value): value is PublicTranslation[] =>
        Array.isArray(value) && value.every(isPublicTranslation),
    ),
  );
  const [items, setItems] = useState<PublicTranslation[]>(
    () => cachedItems ?? [],
  );
  const [selected, setSelected] = useState<PublicTranslation | null>(null);
  const [query, setQuery] = useState("");
  const [loading, setLoading] = useState(() => cachedItems === null);
  const [hasListData, setHasListData] = useState(() => cachedItems !== null);
  const [error, setError] = useState("");
  const listAbortRef = useRef<AbortController | null>(null);
  const detailAbortRef = useRef<AbortController | null>(null);
  const listRequestRef = useRef(0);
  const detailRequestRef = useRef(0);

  const refreshList = useCallback(async () => {
    const requestId = ++listRequestRef.current;
    listAbortRef.current?.abort();
    const controller = new AbortController();
    listAbortRef.current = controller;
    setLoading(true);
    try {
      const result = await request<{ items: PublicTranslation[] }>(
        "/api/v1/public/translations",
        { signal: controller.signal },
      );
      if (requestId !== listRequestRef.current || controller.signal.aborted)
        return;
      const next = (result.items ?? []).filter(isPublicTranslation);
      setItems(next);
      setHasListData(true);
      writeCache(LIST_CACHE_KEY, next);
      setError("");
    } catch (reason) {
      if (requestId !== listRequestRef.current || isAbortError(reason)) return;
      setError(
        reason instanceof Error
          ? reason.message
          : "公共译文刷新失败，正在显示可用的缓存内容。",
      );
    } finally {
      if (requestId === listRequestRef.current) setLoading(false);
    }
  }, []);

  const openTranslation = useCallback(async (item: PublicTranslation) => {
    const cached = readCache(
      `${DETAIL_CACHE_PREFIX}${item.id}`,
      isPublicTranslation,
    );
    setSelected(cached ?? item);
    setError("");
    const requestId = ++detailRequestRef.current;
    detailAbortRef.current?.abort();
    const controller = new AbortController();
    detailAbortRef.current = controller;
    try {
      const next = await request<PublicTranslation>(
        `/api/v1/public/translations/${item.id}`,
        { signal: controller.signal },
      );
      if (requestId !== detailRequestRef.current || controller.signal.aborted)
        return;
      if (!isPublicTranslation(next)) throw new Error("公共译文详情格式无效");
      setSelected(next);
      writeCache(`${DETAIL_CACHE_PREFIX}${item.id}`, next);
    } catch (reason) {
      if (requestId !== detailRequestRef.current || isAbortError(reason)) return;
      setError(
        reason instanceof Error
          ? reason.message
          : "公共译文详情刷新失败，正在显示可用内容。",
      );
    }
  }, []);

  useEffect(() => {
    const handle = window.setTimeout(() => void refreshList(), 0);
    return () => {
      window.clearTimeout(handle);
      listRequestRef.current += 1;
      detailRequestRef.current += 1;
      listAbortRef.current?.abort();
      detailAbortRef.current?.abort();
    };
  }, [refreshList]);

  const filtered = useMemo(() => {
    const needle = query.trim().toLocaleLowerCase();
    if (!needle) return items;
    return items.filter((item) =>
      `${item.title} ${item.source_title ?? ""} ${item.category ?? ""}`
        .toLocaleLowerCase()
        .includes(needle),
    );
  }, [items, query]);

  if (selected) {
    return (
      <main className="public-library-shell">
        <header className="public-library-header">
          <button
            className="text-button"
            type="button"
            onClick={() => {
              detailRequestRef.current += 1;
              detailAbortRef.current?.abort();
              setSelected(null);
            }}
          >
            返回公共译文列表
          </button>
          <button className="secondary-button" type="button" onClick={onBack}>
            返回上一页
          </button>
        </header>
        {error && <p className="auth-error" role="alert">{error}</p>}
        <article className="public-material-detail public-translation-detail">
          <div className="public-material-title">
            <div>
              <p className="eyebrow">已审核发布的用户译文</p>
              <h1>{selected.title}</h1>
              <p>
                {selected.category || "未分类"} ·{" "}
                {selected.language_pair === "zh-ja" ? "中译日" : "日译中"}
                {selected.contributor_name ? ` · 投稿者：${selected.contributor_name}` : ""}
              </p>
            </div>
          </div>
          <div className="public-translation-columns">
            <section className="public-text-panel">
              <h2>{selected.source_title || "原文快照"}</h2>
              <div>{selected.source_text || "该译文未保留可展示的原文快照。"}</div>
            </section>
            <section className="public-text-panel">
              <h2>投稿译文</h2>
              <div>{selected.text || "当前版本暂无译文。"}</div>
            </section>
          </div>
        </article>
      </main>
    );
  }

  return (
    <main className="public-library-shell">
      <header className="public-library-header">
        <div>
          <p className="eyebrow">CATTI 公共译文库</p>
          <h1>已审核发布的投稿译文</h1>
          <p>每篇记录都保留投稿时冻结的原文和译文；个人草稿与未审核内容不会出现在这里。</p>
        </div>
        <button className="secondary-button" type="button" onClick={onBack}>
          返回上一页
        </button>
      </header>
      <div className="public-library-toolbar">
        <input
          aria-label="搜索公共译文"
          placeholder="搜索译文标题、原文标题或分类"
          value={query}
          onChange={(event) => setQuery(event.target.value)}
        />
        <span>{filtered.length} 篇译文</span>
      </div>
      {error && <p className="auth-error" role="alert">{error}</p>}
      {loading && !hasListData ? (
        <p className="public-library-empty" role="status">正在加载公共译文…</p>
      ) : (
        <section className="public-material-list">
          {filtered.map((item) => (
            <button
              type="button"
              key={item.id}
              onClick={() => void openTranslation(item)}
            >
              <span>{item.language_pair === "zh-ja" ? "中译日" : "日译中"}</span>
              <b>{item.title}</b>
              <small>{item.source_title || item.category || "投稿译文"}</small>
            </button>
          ))}
          {!filtered.length && (
            <p className="public-library-empty">还没有已发布的公共译文。</p>
          )}
        </section>
      )}
    </main>
  );
}
