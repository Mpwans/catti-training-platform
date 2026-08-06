"use client";

import { useEffect, useMemo, useState } from "react";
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

export function PublicLibrary({ onBack }: { onBack: () => void }) {
  const [items, setItems] = useState<PublicMaterial[]>([]);
  const [selected, setSelected] = useState<PublicMaterial | null>(null);
  const [query, setQuery] = useState("");
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState("");

  useEffect(() => {
    let active = true;
    request<{ items: PublicMaterial[] }>("/api/v1/public/materials")
      .then((result) => {
        if (active) setItems(result.items ?? []);
      })
      .catch((reason) => {
        if (active)
          setError(reason instanceof Error ? reason.message : "公共资料加载失败");
      })
      .finally(() => {
        if (active) setLoading(false);
      });
    return () => {
      active = false;
    };
  }, []);

  const filtered = useMemo(() => {
    const needle = query.trim().toLocaleLowerCase();
    if (!needle) return items;
    return items.filter((item) =>
      `${item.title} ${item.topic ?? ""} ${item.catti_type ?? ""}`
        .toLocaleLowerCase()
        .includes(needle),
    );
  }, [items, query]);

  const openMaterial = async (material: PublicMaterial) => {
    setError("");
    try {
      setSelected(
        await request<PublicMaterial>(`/api/v1/public/materials/${material.id}`),
      );
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : "材料详情加载失败");
    }
  };

  if (selected) {
    const verifiedReferences = (selected.references ?? []).filter(
      (reference) => reference.verification_status === "verified",
    );
    return (
      <main className="public-library-shell">
        <header className="public-library-header">
          <button className="text-button" type="button" onClick={() => setSelected(null)}>
            返回列表
          </button>
          <button className="secondary-button" type="button" onClick={onBack}>
            返回登录
          </button>
        </header>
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
      {loading ? (
        <p className="public-library-empty" role="status">正在加载公共资料…</p>
      ) : (
        <section className="public-material-list">
          {filtered.map((material) => (
            <button type="button" key={material.id} onClick={() => void openMaterial(material)}>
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
