"use client";

/**
 * The subset of the existing translation-record payload needed by the viewer.
 * `text`, `material_id`, and `material_title` already exist in the workspace
 * response; the component never fetches or dereferences the material itself.
 */
export type SavedTranslationDetailRecord = Readonly<{
  id?: string;
  title?: string | null;
  text?: string | null;
  category?: string | null;
  source_label?: string | null;
  material_id?: string | null;
  material_title?: string | null;
  created_at?: string | null;
  updated_at?: string | null;
}>;

export type TranslationDetailViewerProps = {
  translation: SavedTranslationDetailRecord;
  /**
   * A caller-owned copy of the original text at save time.  It is deliberately
   * a prop rather than an assumed backend field, so this viewer still works if
   * the linked material has been archived or deleted.
   */
  originalTextSnapshot?: string | null;
  originalTitle?: string | null;
  emptyOriginalMessage?: string;
  emptyTranslationMessage?: string;
  className?: string;
};

function displayText(value?: string | null) {
  return value?.trim() ?? "";
}

/**
 * Render an independently saved translation beside the source text copied when
 * it was saved.  No material lookup occurs, preventing a deleted material from
 * blocking access to the saved translation.
 */
export function TranslationDetailViewer({
  translation,
  originalTextSnapshot,
  originalTitle,
  emptyOriginalMessage = "这份保存译文没有可用的原文快照。即使关联资料已被删除，你仍可查看右侧的保存译文。",
  emptyTranslationMessage = "这份保存译文暂时没有可显示的文本。",
  className,
}: TranslationDetailViewerProps) {
  const sourceText = displayText(originalTextSnapshot);
  const translationText = displayText(translation.text);
  const title = displayText(translation.title) || "保存译文";
  const sourceHeading =
    displayText(originalTitle) ||
    displayText(translation.material_title) ||
    "原文快照";
  const detailClassName = ["translation-annotation", className]
    .filter(Boolean)
    .join(" ");

  return (
    <section className={detailClassName} aria-label={`${title}详情`}>
      <header className="form-heading">
        <div>
          <p className="eyebrow">译文详情</p>
          <h2>{title}</h2>
        </div>
        <span className="version-tag">保存译文</span>
      </header>
      <div className="form-two">
        <article className="editor-panel source-panel" aria-label="原文快照">
          <header>
            <div>
              <p className="eyebrow">原文快照</p>
              <h2>{sourceHeading}</h2>
            </div>
          </header>
          {sourceText ? (
            <div className="document-text">{sourceText}</div>
          ) : (
            <p className="editor-note" role="status">
              {emptyOriginalMessage}
            </p>
          )}
          <footer className="document-footer">
            <span>{sourceText ? "保存时的原文副本" : "原文快照不可用"}</span>
            {translation.material_id && <span>关联资料：{translation.material_id}</span>}
          </footer>
        </article>
        <article className="editor-panel target-panel" aria-label="保存译文">
          <header>
            <div>
              <p className="eyebrow">保存译文</p>
              <h2>{translation.category || "未分类"}</h2>
            </div>
            {translation.source_label && (
              <span className="version-tag">{translation.source_label}</span>
            )}
          </header>
          {translationText ? (
            <div className="document-text">{translationText}</div>
          ) : (
            <p className="editor-note" role="status">
              {emptyTranslationMessage}
            </p>
          )}
          <footer className="document-footer">
            <span>{translation.id ? `译文记录：${translation.id}` : "独立保存的译文"}</span>
            <span>{translationText ? "可独立查看" : "等待补充译文"}</span>
          </footer>
        </article>
      </div>
    </section>
  );
}
