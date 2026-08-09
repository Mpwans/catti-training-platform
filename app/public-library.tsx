"use client";

import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { request } from "./catti-api";

type PublicReference = {
  id: string;
  source_label: string;
  text: string;
  verification_status: string;
  updated_at?: string | null;
};

type PublicMaterial = {
  id: string;
  title: string;
  topic?: string | null;
  difficulty?: string | null;
  catti_type?: string | null;
  language_pair?: "ja-zh" | "zh-ja" | string;
  source_url?: string | null;
  updated_at?: string | null;
  revision?: { text?: string | null; version?: number } | null;
  references?: PublicReference[];
};

const PUBLIC_LIST_CACHE_KEY = "catti:public-library:list:v1";
const PUBLIC_DETAIL_CACHE_PREFIX = "catti:public-library:detail:v1:";
const PUBLIC_REVALIDATE_INTERVAL_MS = 45_000;

function isPublicMaterial(value: unknown): value is PublicMaterial {
  return Boolean(
    value &&
      typeof value === "object" &&
      typeof (value as PublicMaterial).id === "string" &&
      typeof (value as PublicMaterial).title === "string",
  );
}

function readPublicCache<T>(key: string, isValid: (value: unknown) => value is T): T | null {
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

function writePublicCache(key: string, value: unknown) {
  if (typeof window === "undefined") return;
  try {
    window.localStorage.setItem(key, JSON.stringify(value));
  } catch {
    // Private mode and full storage should never interrupt the public library.
  }
}

function readPublicMaterialList(): PublicMaterial[] | null {
  return readPublicCache(PUBLIC_LIST_CACHE_KEY, (value): value is PublicMaterial[] =>
    Array.isArray(value) && value.every(isPublicMaterial),
  );
}

function readPublicMaterialDetail(materialId: string): PublicMaterial | null {
  return readPublicCache(
    `${PUBLIC_DETAIL_CACHE_PREFIX}${materialId}`,
    isPublicMaterial,
  );
}

function isAbortError(reason: unknown) {
  return reason instanceof Error && reason.name === "AbortError";
}

export function PublicLibrary({ onBack }: { onBack: () => void }) {
  const [cachedItems] = useState<PublicMaterial[] | null>(() => readPublicMaterialList());
  const [items, setItems] = useState<PublicMaterial[]>(() => cachedItems ?? []);
  const [selected, setSelected] = useState<PublicMaterial | null>(null);
  const [query, setQuery] = useState("");
  const [hasListData, setHasListData] = useState(() => cachedItems !== null);
  const [loading, setLoading] = useState(() => cachedItems === null);
  const [error, setError] = useState("");
  const listRequestRef = useRef(0);
  const detailRequestRef = useRef(0);
  const listAbortRef = useRef<AbortController | null>(null);
  const detailAbortRef = useRef<AbortController | null>(null);
  const selectedRef = useRef<PublicMaterial | null>(null);

  useEffect(() => {
    selectedRef.current = selected;
  }, [selected]);

  const refreshList = useCallback(async () => {
    const requestId = ++listRequestRef.current;
    listAbortRef.current?.abort();
    const controller = new AbortController();
    listAbortRef.current = controller;
    setLoading(true);
    try {
      const result = await request<{ items: PublicMaterial[] }>(
        "/api/v1/public/materials",
        { signal: controller.signal },
      );
      if (requestId !== listRequestRef.current || controller.signal.aborted) return;
      const nextItems = result.items ?? [];
      setItems(nextItems);
      setHasListData(true);
      writePublicCache(PUBLIC_LIST_CACHE_KEY, nextItems);
      setError("");
    } catch (reason) {
      if (requestId !== listRequestRef.current || isAbortError(reason)) return;
      setError(
        reason instanceof Error
          ? reason.message
          : "公共资料刷新失败，正在显示可用的缓存内容。",
      );
    } finally {
      if (requestId === listRequestRef.current) setLoading(false);
    }
  }, []);

  const refreshMaterial = useCallback(
    async (materialId: string, fallback?: PublicMaterial) => {
      const cached = readPublicMaterialDetail(materialId);
      if (fallback || cached) setSelected(cached ?? fallback ?? null);

      const requestId = ++detailRequestRef.current;
      detailAbortRef.current?.abort();
      const controller = new AbortController();
      detailAbortRef.current = controller;
      try {
        const next = await request<PublicMaterial>(
          `/api/v1/public/materials/${materialId}`,
          { signal: controller.signal },
        );
        if (requestId !== detailRequestRef.current || controller.signal.aborted) return;
        setSelected(next);
        writePublicCache(`${PUBLIC_DETAIL_CACHE_PREFIX}${materialId}`, next);
        setError("");
      } catch (reason) {
        if (requestId !== detailRequestRef.current || isAbortError(reason)) return;
        setError(
          reason instanceof Error
            ? reason.message
            : "材料详情刷新失败，正在显示可用的缓存内容。",
        );
      }
    },
    [],
  );

  useEffect(() => {
    const initialRefresh = window.setTimeout(() => void refreshList(), 0);
    return () => {
      window.clearTimeout(initialRefresh);
      listRequestRef.current += 1;
      detailRequestRef.current += 1;
      listAbortRef.current?.abort();
      detailAbortRef.current?.abort();
    };
  }, [refreshList]);

  useEffect(() => {
    const revalidateVisibleContent = () => {
      if (document.visibilityState === "hidden") return;
      const material = selectedRef.current;
      if (material) {
        void refreshMaterial(material.id);
      } else {
        void refreshList();
      }
    };
    const handleVisibilityChange = () => revalidateVisibleContent();
    window.addEventListener("focus", revalidateVisibleContent);
    document.addEventListener("visibilitychange", handleVisibilityChange);
    const interval = window.setInterval(
      revalidateVisibleContent,
      PUBLIC_REVALIDATE_INTERVAL_MS,
    );
    return () => {
      window.removeEventListener("focus", revalidateVisibleContent);
      document.removeEventListener("visibilitychange", handleVisibilityChange);
      window.clearInterval(interval);
    };
  }, [refreshList, refreshMaterial]);

  const filtered = useMemo(() => {
    const needle = query.trim().toLocaleLowerCase();
    if (!needle) return items;
    return items.filter((item) =>
      `${item.title} ${item.topic ?? ""} ${item.catti_type ?? ""}`
        .toLocaleLowerCase()
        .includes(needle),
    );
  }, [items, query]);

  const openMaterial = (material: PublicMaterial) => {
    setError("");
    void refreshMaterial(material.id, material);
  };

  const returnToList = () => {
    detailRequestRef.current += 1;
    detailAbortRef.current?.abort();
    setSelected(null);
    void refreshList();
  };

  if (selected) {
    const verifiedReferences = (selected.references ?? []).filter(
      (reference) => reference.verification_status === "verified",
    );
    return (
      <main className="public-library-shell">
        <header className="public-library-header">
          <button className="text-button" type="button" onClick={returnToList}>
            返回列表
          </button>
          <button className="secondary-button" type="button" onClick={onBack}>
            返回登录
          </button>
        </header>
        {error && <p className="auth-error" role="alert">{error}</p>}
        <article className="public-material-detail">
          <div className="public-material-title">
            <div>
              <p className="eyebrow">已发布公共材料</p>
              <h1>{selected.title}</h1>
              <p>{selected.topic || "未分类"} · {selected.language_pair === "zh-ja" ? "中译日" : "日译中"} · {selected.catti_type || "CATTI 训练"}</p>
            </div>
            {selected.source_url && <a href={selected.source_url} target="_blank" rel="noreferrer">查看来源</a>}
          </div>
          <section className="public-text-panel">
            <h2>原文</h2>
            <div>{selected.revision?.text || "当前版本暂无正文。"}</div>
          </section>
          <section className="public-reference-list">
            <h2>已核验参考译文</h2>
            {verifiedReferences.map((reference) => (
              <article key={reference.id}>
                <b>{reference.source_label}</b>
                <div>{reference.text}</div>
              </article>
            ))}
            {!verifiedReferences.length && <p>该材料暂未发布已核验参考译文。</p>}
          </section>
        </article>
      </main>
    );
  }

  return (
    <main className="public-library-shell">
      <header className="public-library-header">
        <div>
          <p className="eyebrow">CATTI 公共资料库</p>
          <h1>已审核发布的训练材料</h1>
          <p>访客可阅读公开原文与已核验参考译文，个人训练记录需登录后保存。</p>
        </div>
        <button className="secondary-button" type="button" onClick={onBack}>
          返回登录
        </button>
      </header>
      <div className="public-library-toolbar">
        <input
          aria-label="搜索公共材料"
          placeholder="搜索标题、主题或 CATTI 类型"
          value={query}
          onChange={(event) => setQuery(event.target.value)}
        />
        <span>{filtered.length} 篇材料</span>
      </div>
      {error && <p className="auth-error" role="alert">{error}</p>}
      {loading && !hasListData ? (
        <p className="public-library-empty" role="status">正在加载公共资料…</p>
      ) : (
        <section className="public-material-list">
          {filtered.map((material) => (
            <button type="button" key={material.id} onClick={() => openMaterial(material)}>
              <span>{material.language_pair === "zh-ja" ? "中译日" : "日译中"}</span>
              <b>{material.title}</b>
              <small>{material.topic || "未分类"} · {material.difficulty || "未标难度"}</small>
            </button>
          ))}
          {!filtered.length && <p className="public-library-empty">没有符合条件的公共材料。</p>}
        </section>
      )}
    </main>
  );
}
