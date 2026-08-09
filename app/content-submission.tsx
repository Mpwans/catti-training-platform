"use client";

import {
  type FormEvent,
  useEffect,
  useState,
} from "react";

/** The three kinds of learner content that can enter the submission review flow. */
export type ContentSubmissionResourceType =
  | "material"
  | "translation"
  | "reference";

/** The language directions already supported by the workspace API. */
export type ContentSubmissionLanguagePair = "ja-zh" | "zh-ja";

/**
 * Values copied from the caller's current resource when the composer opens.
 * They intentionally mirror UI data only; this component does not call an API
 * or assume an endpoint accepts a client-authored snapshot.
 */
export type ContentSubmissionInitialValues = Readonly<{
  title?: string | null;
  source_text?: string | null;
  translation_text?: string | null;
  reference_text?: string | null;
  topic?: string | null;
  category?: string | null;
  language_pair?: ContentSubmissionLanguagePair | null;
  source_label?: string | null;
}>;

/** Mutable local form state, exported for callers that need to pre-validate it. */
export type ContentSubmissionDraft = {
  title: string;
  source_text: string;
  translation_text: string;
  reference_text: string;
  topic: string;
  category: string;
  language_pair: ContentSubmissionLanguagePair;
  source_label: string;
};

/**
 * The immutable payload handed back to the caller after the user confirms.
 * Only the relevant target text is included for translation/reference posts.
 */
export type ContentSubmissionSnapshot = Readonly<{
  resource_type: ContentSubmissionResourceType;
  resource_id: string;
  title: string;
  source_text: string;
  translation_text?: string;
  reference_text?: string;
  topic: string;
  category: string;
  language_pair: ContentSubmissionLanguagePair;
  source_label: string;
}>;

export type ContentSubmissionComposerProps = {
  /** Set to false to keep the controlled dialog mounted but hidden. */
  open?: boolean;
  resource_type: ContentSubmissionResourceType;
  resource_id: string;
  initial: ContentSubmissionInitialValues;
  /**
   * Receives a frozen copy of the edited content.  Persistence and review
   * requests belong to the caller, so this component never publishes directly.
   */
  onSubmit: (
    snapshot: ContentSubmissionSnapshot,
  ) => void | Promise<void>;
  onClose?: () => void;
  onSubmitted?: (snapshot: ContentSubmissionSnapshot) => void;
  submitting?: boolean;
  closeOnSubmit?: boolean;
  dialogTitle?: string;
};

const RESOURCE_LABELS: Record<ContentSubmissionResourceType, string> = {
  material: "资料",
  translation: "译文",
  reference: "参考译文",
};

function asDraft(initial: ContentSubmissionInitialValues): ContentSubmissionDraft {
  return {
    title: initial.title ?? "",
    source_text: initial.source_text ?? "",
    translation_text: initial.translation_text ?? "",
    reference_text: initial.reference_text ?? "",
    topic: initial.topic ?? "未分类",
    category: initial.category ?? "未分类",
    language_pair: initial.language_pair ?? "ja-zh",
    source_label: initial.source_label ?? "",
  };
}

/** Create a shallow-frozen submission payload containing only user-confirmed text. */
export function createContentSubmissionSnapshot(
  resourceType: ContentSubmissionResourceType,
  resourceId: string,
  draft: ContentSubmissionDraft,
): ContentSubmissionSnapshot {
  const snapshot: {
    resource_type: ContentSubmissionResourceType;
    resource_id: string;
    title: string;
    source_text: string;
    translation_text?: string;
    reference_text?: string;
    topic: string;
    category: string;
    language_pair: ContentSubmissionLanguagePair;
    source_label: string;
  } = {
    resource_type: resourceType,
    resource_id: resourceId,
    title: draft.title.trim(),
    source_text: draft.source_text.trim(),
    topic: draft.topic.trim(),
    category: draft.category.trim(),
    language_pair: draft.language_pair,
    source_label: draft.source_label.trim(),
  };

  if (resourceType === "translation") {
    snapshot.translation_text = draft.translation_text.trim();
  }
  if (resourceType === "reference") {
    snapshot.reference_text = draft.reference_text.trim();
  }

  return Object.freeze(snapshot);
}

/**
 * A reusable pre-submission editor.  Its only affirmative action is to submit
 * a frozen snapshot for review; it deliberately has no publish action.
 */
export function ContentSubmissionComposer({
  open = true,
  resource_type,
  resource_id,
  initial,
  ...props
}: ContentSubmissionComposerProps) {
  if (!open) return null;

  const formKey = JSON.stringify([
    resource_type,
    resource_id,
    initial.title,
    initial.source_text,
    initial.translation_text,
    initial.reference_text,
    initial.topic,
    initial.category,
    initial.language_pair,
    initial.source_label,
  ]);

  return (
    <ContentSubmissionComposerDialog
      key={formKey}
      resource_type={resource_type}
      resource_id={resource_id}
      initial={initial}
      {...props}
    />
  );
}

function ContentSubmissionComposerDialog({
  resource_type,
  resource_id,
  initial,
  onSubmit,
  onClose,
  onSubmitted,
  submitting = false,
  closeOnSubmit = false,
  dialogTitle = "投稿内容确认",
}: ContentSubmissionComposerProps) {
  const [draft, setDraft] = useState<ContentSubmissionDraft>(() => asDraft(initial));
  const [localSubmitting, setLocalSubmitting] = useState(false);
  const [error, setError] = useState("");

  useEffect(() => {
    if (!onClose) return;
    const closeOnEscape = (event: KeyboardEvent) => {
      if (event.key === "Escape" && !localSubmitting && !submitting) onClose();
    };
    document.addEventListener("keydown", closeOnEscape);
    return () => document.removeEventListener("keydown", closeOnEscape);
  }, [localSubmitting, onClose, submitting]);

  const busy = localSubmitting || submitting;
  const targetLabel =
    resource_type === "translation" ? "译文" : "参考译文";
  const update = <Key extends keyof ContentSubmissionDraft>(
    field: Key,
    value: ContentSubmissionDraft[Key],
  ) => {
    setDraft((current) => ({ ...current, [field]: value }));
  };

  const submit = async (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    const targetText =
      resource_type === "translation"
        ? draft.translation_text.trim()
        : draft.reference_text.trim();

    if (!draft.title.trim() || !draft.source_text.trim()) {
      setError("请填写标题和原文后再提交投稿。");
      return;
    }
    if (resource_type !== "material" && !targetText) {
      setError(`请填写${targetLabel}后再提交投稿。`);
      return;
    }

    const snapshot = createContentSubmissionSnapshot(
      resource_type,
      resource_id,
      draft,
    );
    setError("");
    setLocalSubmitting(true);
    try {
      await onSubmit(snapshot);
      onSubmitted?.(snapshot);
      if (closeOnSubmit) onClose?.();
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : "投稿提交失败，请稍后重试。");
    } finally {
      setLocalSubmitting(false);
    }
  };

  return (
    <div
      className="modal-backdrop"
      role="presentation"
      onMouseDown={(event) => {
        if (event.target === event.currentTarget && !busy) onClose?.();
      }}
    >
      <section
        className="reason-dialog"
        style={{ width: "min(920px, calc(100vw - 32px))", maxHeight: "calc(100vh - 32px)", overflow: "auto" }}
        role="dialog"
        aria-modal="true"
        aria-labelledby="content-submission-title"
        aria-describedby="content-submission-note"
      >
        <header className="modal-header">
          <div>
            <p className="eyebrow">投稿审核</p>
            <h2 id="content-submission-title">{dialogTitle}</h2>
          </div>
          {onClose && (
            <button
              className="icon-close"
              type="button"
              aria-label="关闭投稿编辑窗口"
              disabled={busy}
              onClick={onClose}
            >
              ×
            </button>
          )}
        </header>
        <form className="inline-form translation-editor-form" onSubmit={submit}>
          <p className="form-note" id="content-submission-note">
            你正在投稿{RESOURCE_LABELS[resource_type]}。提交后只会进入管理员审核，不会直接公开发布。
          </p>
          <label>
            标题
            <input
              value={draft.title}
              maxLength={160}
              required
              disabled={busy}
              onChange={(event) => update("title", event.target.value)}
            />
          </label>
          <div className="form-two">
            <label>
              主题
              <input
                value={draft.topic}
                maxLength={100}
                disabled={busy}
                onChange={(event) => update("topic", event.target.value)}
              />
            </label>
            <label>
              分类
              <input
                value={draft.category}
                maxLength={100}
                disabled={busy}
                onChange={(event) => update("category", event.target.value)}
              />
            </label>
          </div>
          <div className="form-two">
            <label>
              语言方向
              <select
                value={draft.language_pair}
                disabled={busy}
                onChange={(event) =>
                  update(
                    "language_pair",
                    event.target.value as ContentSubmissionLanguagePair,
                  )
                }
              >
                <option value="ja-zh">日译中</option>
                <option value="zh-ja">中译日</option>
              </select>
            </label>
            <label>
              来源标注
              <input
                value={draft.source_label}
                maxLength={160}
                disabled={busy}
                onChange={(event) => update("source_label", event.target.value)}
              />
            </label>
          </div>
          <label>
            原文
            <textarea
              value={draft.source_text}
              required
              disabled={busy}
              onChange={(event) => update("source_text", event.target.value)}
            />
          </label>
          {resource_type !== "material" && (
            <label>
              {targetLabel}
              <textarea
                value={
                  resource_type === "translation"
                    ? draft.translation_text
                    : draft.reference_text
                }
                required
                disabled={busy}
                onChange={(event) =>
                  update(
                    resource_type === "translation"
                      ? "translation_text"
                      : "reference_text",
                    event.target.value,
                  )
                }
              />
            </label>
          )}
          {error && <p className="form-error" role="alert">{error}</p>}
          <div className="modal-actions">
            {onClose && (
              <button
                className="secondary-button"
                type="button"
                disabled={busy}
                onClick={onClose}
              >
                取消
              </button>
            )}
            <button className="primary-button" type="submit" disabled={busy}>
              {busy ? "正在提交审核…" : "提交审核"}
            </button>
          </div>
        </form>
      </section>
    </div>
  );
}
