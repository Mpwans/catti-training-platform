"use client";

import {
  FormEvent,
  useCallback,
  useEffect,
  useMemo,
  useRef,
  useState,
} from "react";
import { createPortal } from "react-dom";
import { Rnd } from "react-rnd";
import {
  alignReferenceSegments,
  completeReportGroups,
  dedupeReferences,
  issuesShareLocation,
  isActiveBackgroundTask,
  materialMatchesLibraryFilter,
  mergeTaskCenterItems,
  mergeIssuesByLocation,
  nextEvaluationState,
  paginateItems,
  parseModelReviewPayload,
  promptDefaultState,
  sortByTimestamp,
  swapBilingualPairs,
} from "./catti-state";
import {
  AccountCenter,
  AccountMenu,
  AdminWorkspace,
  SessionState,
  type PublicContentVisibilityChange,
} from "./account-admin";
import { canOpenAdmin, canSubmitPublicContent } from "./account-access";
import {
  ApiError,
  apiClient,
  apiUrl,
  formRequest,
  request,
  settleBackgroundRequest,
} from "./catti-api";
import { authController } from "./catti-auth";
import {
  ContentSubmissionComposer,
  type ContentSubmissionInitialValues,
  type ContentSubmissionResourceType,
  type ContentSubmissionSnapshot,
} from "./content-submission";
import { PublicLibrary } from "./public-library";
import { PublicTranslationLibrary } from "./public-translation-library";
import { PollableTask, TaskPollingError, pollTaskResult } from "./task-polling";
import { TaskCenter, TaskCenterItem, taskStatusLabel } from "./task-center";
import { TranslationDetailViewer } from "./translation-detail";
import {
  createCattiDraftStore,
  type CattiDraftStore,
} from "./local-draft-store";
import {
  browserTrainingTimezone,
  createOptimisticTrainingState,
  createTrainingPreferenceSaveCoordinator,
  createTrainingClientSessionId,
  createTrainingMutationGate,
  commitTrainingMinutesDraft,
  normalizeTrainingState,
  reconcileTrainingMutationResponse,
  trainingMonotonicNow,
  trainingSnapshotBaselineMonotonicMs,
  trainingTimerDisplay,
  type TrainingStateSnapshot,
} from "./training-timer";

type View =
  | "home"
  | "library"
  | "translations"
  | "practice"
  | "review"
  | "terms"
  | "settings"
  | "admin"
  | "trash";
type PublicContentResourceType =
  | "materials"
  | "translations"
  | "references"
  | "sources";
type Panel = "models" | "reference" | "terms";
type Severity = "critical" | "major" | "minor" | "uncertain";

type Issue = {
  severity: Severity;
  category: string;
  segment_id?: string | null;
  source_quote: string;
  target_quote: string;
  reason: string;
  suggestion: string;
  confidence: number;
  is_manual?: boolean;
  raw_category?: string;
  source_start?: number | null;
  source_end?: number | null;
  target_start?: number | null;
  target_end?: number | null;
  location_status?: "located" | "partial" | "unlocated";
  provider_label?: string;
  provider_evidence?: { provider: string; issue: Issue }[];
};

type Material = {
  id: string;
  source_id?: string;
  title: string;
  topic: string;
  difficulty: string;
  catti_type: string;
  language_pair: "ja-zh" | "zh-ja";
  is_owner?: boolean;
  can_edit?: boolean;
  visibility: string;
  status: string;
  source_url?: string;
  source_name?: string | null;
  current_text: string;
  current_revision_id: string;
  created_at?: string;
  updated_at?: string;
  revision?: { version: number; created_at: string };
  references: ReferenceTranslation[];
  ai_references?: AiReference[];
  segments: Segment[];
  pending_extraction?: {
    id: string;
    status: string;
    extraction_mode: string;
    quality_score: number;
    note: string;
    created_at: string;
  } | null;
};

type Segment = {
  id: string;
  sort_order: number;
  text: string;
  unit: "paragraph" | "sentence";
};
type ExtractionBlock = {
  id: string;
  page_number: number;
  sort_order: number;
  text: string;
  role: "title" | "body" | "header" | "footer" | "metadata";
  included: boolean;
  confidence: number;
};
type ExtractionDraft = {
  id: string;
  status: string;
  extraction_mode: string;
  quality_score: number;
  note: string;
  created_at: string;
};
type Calibration = {
  material: Material;
  draft: ExtractionDraft;
  blocks: ExtractionBlock[];
};

type PdfReprocessTaskResult = {
  draft_id?: string;
  draft?: ExtractionDraft;
  blocks?: ExtractionBlock[];
};

type PdfCalibrationProgress = {
  materialId: string;
  materialTitle: string;
  phase: "opening" | "processing" | "waiting";
};

type WebImportPair = {
  id: string;
  source_text: string;
  reference_text: string;
  source_language: "ja" | "zh";
  target_language: "ja" | "zh";
  included: boolean;
};

type WebImportPreview = {
  adapter: string;
  language_pair: "ja-zh" | "zh-ja";
  detected_title: string;
  reference_label: string;
  pairs: WebImportPair[];
  warnings: string[];
};

type TextImportPreview = {
  mode: "smart" | "ai";
  language_pair: "ja-zh" | "zh-ja";
  detected_title: string;
  reference_label: string;
  pairs: WebImportPair[];
  warnings: string[];
  provider_label?: string;
};

type Provider = {
  id: string;
  label: string;
  provider_type: string;
  model: string;
  base_url?: string;
  key_present: number;
  is_demo: number;
  enabled: number;
  timeout_seconds: number;
  thinking_mode: "disabled" | "enabled" | "auto";
  reasoning_effort: "standard" | "low" | "high" | "max";
  api_style: "auto" | "responses" | "chat_completions";
  connection_status: "unverified" | "verified" | "failed" | "disabled";
  last_test_at?: string;
  last_error?: string;
};

type Source = {
  id: string;
  name: string;
  kind: string;
  trust_level: string;
  fetch_mode: string;
  rights_status: string;
  visibility: string;
  status: string;
  base_url?: string;
  notes?: string;
  is_owner?: boolean;
};
type MaterialDraft = {
  id?: string;
  title: string;
  source_id?: string;
  source_url?: string;
  topic: string;
  difficulty: string;
  catti_type: string;
  language_pair: "ja-zh" | "zh-ja";
};
type SourceDraft = {
  id?: string;
  name: string;
  kind: string;
  base_url?: string;
  trust_level: string;
  fetch_mode: string;
  rights_status: string;
  visibility?: string;
  notes?: string;
};
type TranslationRecord = {
  id: string;
  title: string;
  text: string;
  category: string;
  tags_json?: string;
  material_id?: string | null;
  material_title?: string | null;
  revision_id?: string | null;
  attempt_id?: string | null;
  source_label?: string;
  source_snapshot?: string | null;
  source_title_snapshot?: string | null;
  source_available?: boolean;
  visibility: string;
  status: string;
  created_at: string;
  updated_at: string;
  answer_mode?: "full" | "segment";
  segment_translations_json?: string;
  version_count?: number;
  is_owner?: boolean;
  is_syncing?: boolean;
};
type SubmissionComposerState = {
  resource_type: ContentSubmissionResourceType;
  resource_id: string;
  initial: ContentSubmissionInitialValues;
};
type TranslationDraft = Omit<
  TranslationRecord,
  | "id"
  | "visibility"
  | "status"
  | "created_at"
  | "updated_at"
  | "tags_json"
  | "material_title"
> & { id?: string; tags?: string[] };
type Subscription = {
  id: string;
  name: string;
  feed_url: string;
  interval_hours: number;
  last_checked_at?: string;
  pending_count?: number;
  enabled: number;
};
type SubscriptionItem = {
  id: string;
  subscription_id: string;
  title: string;
  url: string;
  summary?: string;
  published_at?: string;
};
type Term = {
  id: string;
  japanese: string;
  chinese: string;
  category?: string;
  note?: string;
  material_id?: string;
  segment_quote?: string;
  next_review_at?: string;
  status: "new" | "learning" | "mastered";
  term_type?: "word" | "phrase" | "grammar" | "proverb" | "usage" | "note";
  tags_json?: string;
  created_at?: string;
  updated_at?: string;
  attempt_id?: string;
  issue_json?: Issue | null;
};
type TermDraft = Omit<Term, "id" | "next_review_at" | "updated_at"> & {
  id?: string;
  tags?: string[];
  attempt_id?: string;
  issue_json?: Issue | null;
};
type ReviewEvent = {
  id: string;
  action: string;
  previous_status?: string;
  next_review_at?: string;
  created_at: string;
};
type ReviewItem = {
  id: string;
  title: string;
  body?: string;
  severity: Severity;
  category?: string;
  status: "new" | "learning" | "mastered" | "merged";
  next_review_at: string;
  occurrence_count?: number;
  provider_labels_json?: string;
  events?: ReviewEvent[];
  issue_json?: string;
  source_snapshot?: string;
  target_snapshot?: string;
  material_id?: string;
  attempt_id?: string;
  is_syncing?: boolean;
};
type PromptPurpose =
  "review" | "reference_translation" | "report_summary" | "document_cleanup";
type Prompt = {
  id: string;
  name: string;
  version: string;
  body: string;
  is_system: number;
  purpose: PromptPurpose;
  parent_id?: string | null;
  is_default: number;
  scope: "official" | "custom";
  language_pair: "ja-zh" | "zh-ja" | "any";
  status: "current" | "history";
  supersedes_id?: string | null;
  change_reason?: string;
};
type AiReference = {
  id: string;
  provider_label: string;
  model_name: string;
  status: string;
  text?: string | null;
  warnings_json?: string;
  checks_json?: string;
  verification_status: string;
  error?: string | null;
  is_synthesis?: number;
  generation_result_id?: string | null;
  segments?: ReferenceSegment[];
  input_mode?: string;
};
type ReferenceSegment = {
  segment_id: string | null;
  sort_order: number;
  text: string;
  matched: boolean;
};
type ReferenceTranslation = {
  id: string;
  text: string;
  source_label: string;
  verification_status: string;
  generation_result_id?: string | null;
  version?: number;
  segments?: ReferenceSegment[];
  visibility?: string;
  status?: string;
  archived?: number;
  owner_id?: string | null;
};
type WorkspaceReference = {
  id: string;
  workspace_kind: "reference" | "generated";
  text?: string | null;
  source_label?: string;
  provider_label: string;
  model_name: string;
  status?: string;
  verification_status: string;
  is_synthesis?: number;
  warnings_json?: string;
  error?: string | null;
  version?: number;
  segments: ReferenceSegment[];
  generation_result_id?: string | null;
  owner_id?: string | null;
};
type FloatingIssue = { issue: Issue; anchor?: DOMRect };
type TrashItem = {
  id: string;
  kind: "material" | "translation" | "term" | "source" | "reference" | "review";
  name: string;
  trashed_at?: string;
};
type TrashPendingAction = "restore" | "delete" | "empty";
type TrashConfirmation =
  | { action: "delete"; item: TrashItem; dependencySummary?: string }
  | { action: "empty" };

const trashItemKey = (item: Pick<TrashItem, "id" | "kind">) =>
  `${item.kind}:${item.id}`;

type ModelResult = {
  id: string;
  provider_id: string;
  provider_label: string;
  model_name: string;
  status: string;
  total_score: number | null;
  dimensions_json: string;
  issues_json: string;
  strengths_json: string;
  summary: string;
};

type Evaluation = {
  run: {
    id: string;
    attempt_id: string;
    status: string;
    created_at?: string;
    carried_provider_ids?: string[];
    carry_status?: string;
  };
  results: ModelResult[];
  report: {
    status: "completed" | "failed";
    total: number | null;
    range: number[] | null;
    dimensions: Record<string, number>;
    consensus: { issue: Issue; providers: string[]; count: number }[];
    disagreements: { issue: Issue; providers: string[] }[];
    summary: string;
  };
};

type QueuedTaskResponse<T = Evaluation> = {
  queued: true;
  task: PollableTask<T> & {
    kind?: string;
    created_at?: string;
    updated_at?: string;
  };
};

function queuedTaskCenterItem(
  task: QueuedTaskResponse["task"],
  fallbackKind: string,
  context?: TaskCenterItem["context"],
): TaskCenterItem {
  return {
    id: task.id,
    kind: task.kind || fallbackKind,
    status: task.status,
    created_at: task.created_at,
    updated_at: task.updated_at,
    context,
    progress: {
      phase: task.status === "running" ? "processing" : task.status,
      percent: task.status === "running" ? 15 : 0,
    },
  };
}

type PracticeDraft = {
  answer_mode: "full" | "segment";
  text: string;
  segment_translations_json?: string;
  selected_provider_ids?: string;
  duration_seconds: number;
  timer_seconds: number;
  updated_at?: string;
  context_key?: string;
  save_sequence?: number;
};
type LocalPracticeDraft = {
  text: string;
  segmentTexts: Record<string, string>;
  answerMode: "full" | "segment";
  providerIds: string[];
  timerSeconds: number;
  savedAt: number;
};
type PracticeState = {
  draft: PracticeDraft | null;
  evaluation: Evaluation | null;
  latest_run: Evaluation | null;
  translation?: TranslationRecord | null;
  context_key: string;
  revision_id: string;
};

type Bootstrap = {
  owner: { id: string; display_name: string; role: string };
  materials: Material[];
  sources: Source[];
  providers: Provider[];
  terms: Term[];
  translations: TranslationRecord[];
  reviewItems: ReviewItem[];
  prompts: Prompt[];
  subscriptions?: Subscription[];
  subscriptionItems?: SubscriptionItem[];
};
const severityName: Record<Severity, string> = {
  critical: "严重",
  major: "主要",
  minor: "轻微",
  uncertain: "待判断",
};
const dimensionName: Record<string, string> = {
  accuracy: "准确性",
  completeness: "完整性",
  expression: "中文表达",
  style: "语法与风格",
  terminology: "术语一致性",
};

function decode<T>(value: string, fallback: T): T {
  try {
    return JSON.parse(value) as T;
  } catch {
    return fallback;
  }
}

function prettyTime(value: number) {
  const minutes = Math.floor(value / 60)
    .toString()
    .padStart(2, "0");
  const seconds = Math.max(0, value % 60)
    .toString()
    .padStart(2, "0");
  return `${minutes}:${seconds}`;
}

function dateLabel(value?: string) {
  if (!value) return "未安排";
  return new Intl.DateTimeFormat("zh-CN", {
    month: "short",
    day: "numeric",
  }).format(new Date(value));
}

type TimeSort = "newest" | "oldest";

function Pagination({
  page,
  total,
  pageSize,
  label,
  onPageChange,
}: {
  page: number;
  total: number;
  pageSize: number;
  label: string;
  onPageChange: (page: number) => void;
}) {
  const totalPages = Math.max(1, Math.ceil(total / pageSize));
  if (total <= pageSize) return null;
  return (
    <nav className="pagination" aria-label={`${label}分页`}>
      <span>
        第 {page} / {totalPages} 页 · 共 {total} 条
      </span>
      <div>
        <button
          className="secondary-button"
          type="button"
          disabled={page <= 1}
          onClick={() => onPageChange(Math.max(1, page - 1))}
        >
          上一页
        </button>
        <button
          className="secondary-button"
          type="button"
          disabled={page >= totalPages}
          onClick={() => onPageChange(Math.min(totalPages, page + 1))}
        >
          下一页
        </button>
      </div>
    </nav>
  );
}

// Render's free instance can take more than 50 seconds to wake from sleep.
const AUTH_INITIALIZATION_TIMEOUT_MS = 90_000;

function withTimeout<T>(promise: Promise<T>, timeoutMs: number): Promise<T> {
  return new Promise((resolve, reject) => {
    const timer = setTimeout(
      () =>
        reject(
          new Error(
            "账号服务正在唤醒，首次连接可能需要一分钟，请稍后点击重试。",
          ),
        ),
      timeoutMs,
    );
    promise.then(
      (value) => {
        clearTimeout(timer);
        resolve(value);
      },
      (error) => {
        clearTimeout(timer);
        reject(error);
      },
    );
  });
}

async function loadAccountSession(): Promise<SessionState> {
  return (await withTimeout(
    authController.initialize(),
    AUTH_INITIALIZATION_TIMEOUT_MS,
  )) as SessionState;
}

function HighlightedText({
  text,
  issues,
  side,
  enabled,
  activeIssue,
  onHover,
  onIssue,
}: {
  text: string;
  issues: Issue[];
  side: "source" | "target";
  enabled: boolean;
  activeIssue?: Issue | null;
  onHover?: (issue: Issue | null) => void;
  onIssue: (issue: Issue, anchor?: DOMRect) => void;
}) {
  const quoteKey = side === "source" ? "source_quote" : "target_quote";
  const startKey = side === "source" ? "source_start" : "target_start";
  const endKey = side === "source" ? "source_end" : "target_end";
  const marks = enabled
    ? issues
        .map((issue) => {
          const quote = issue[quoteKey];
          const explicitStart = issue[startKey];
          const explicitEnd = issue[endKey];
          const explicitValid =
            typeof explicitStart === "number" &&
            typeof explicitEnd === "number" &&
            explicitStart >= 0 &&
            explicitEnd <= text.length &&
            text.slice(explicitStart, explicitEnd) === quote;
          return {
            issue,
            quote,
            index: explicitValid
              ? explicitStart
              : quote
                ? text.indexOf(quote)
                : -1,
          };
        })
        .filter((item) => item.quote && item.index >= 0)
        .sort((a, b) => a.index - b.index || b.quote.length - a.quote.length)
    : [];
  const parts: React.ReactNode[] = [];
  let cursor = 0;
  for (const mark of marks) {
    if (mark.index < cursor) continue;
    if (mark.index > cursor) parts.push(text.slice(cursor, mark.index));
    parts.push(
      <span
        role="button"
        tabIndex={0}
        data-issue-key={`${mark.issue.segment_id ?? "full"}-${mark.issue.category}-${mark.issue.source_quote}-${mark.issue.target_quote}`}
        className={`mark mark-${mark.issue.severity} ${activeIssue && issuesShareLocation(activeIssue, mark.issue) ? "mark-active" : ""}`}
        onMouseEnter={() => onHover?.(mark.issue)}
        onMouseLeave={() => onHover?.(null)}
        onClick={(event) =>
          onIssue(mark.issue, event.currentTarget.getBoundingClientRect())
        }
        onKeyDown={(event) => {
          if (event.key !== "Enter" && event.key !== " ") return;
          event.preventDefault();
          onIssue(mark.issue, event.currentTarget.getBoundingClientRect());
        }}
        key={`${mark.index}-${mark.quote}-${mark.issue.category}`}
        title={`${severityName[mark.issue.severity]}｜${mark.issue.category}`}
      >
        {mark.quote}
      </span>,
    );
    cursor = mark.index + mark.quote.length;
  }
  if (cursor < text.length) parts.push(text.slice(cursor));
  return <p className="document-text">{parts.length ? parts : text}</p>;
}

export function CattiApp() {
  const [view, setView] = useState<View>("home");
  const [adminVisited, setAdminVisited] = useState(false);
  const [data, setData] = useState<Bootstrap>({
    owner: { id: "", display_name: "", role: "learner" },
    materials: [],
    sources: [],
    providers: [],
    terms: [],
    translations: [],
    reviewItems: [],
    prompts: [],
    subscriptions: [],
    subscriptionItems: [],
  });
  const [translationsSyncing, setTranslationsSyncing] = useState(false);
  const [selectedMaterialId, setSelectedMaterialId] = useState("");
  const [activeTranslationId, setActiveTranslationId] = useState<string | null>(
    null,
  );
  const [translation, setTranslation] = useState("");
  const [answerMode, setAnswerMode] = useState<"full" | "segment">("full");
  const [segmentTranslations, setSegmentTranslations] = useState<
    Record<string, string>
  >({});
  const [sourceDraft, setSourceDraft] = useState("");
  const [sourceEditing, setSourceEditing] = useState(false);
  const [panel, setPanel] = useState<Panel>("models");
  const [selectedProviders, setSelectedProviders] = useState<string[]>([]);
  const [showHighlights, setShowHighlights] = useState(true);
  const [latestEvaluation, setLatestEvaluation] = useState<Evaluation | null>(
    null,
  );
  const [latestEvaluationRun, setLatestEvaluationRun] =
    useState<Evaluation | null>(null);
  const [issuePanels, setIssuePanels] = useState<FloatingIssue[]>([]);
  const [activeIssue, setActiveIssue] = useState<Issue | null>(null);
  const [annotationMode, setAnnotationMode] = useState(false);
  const [timer, setTimer] = useState(60 * 60);
  const [timerDuration, setTimerDuration] = useState(60 * 60);
  const [timerRunning, setTimerRunning] = useState(false);
  const [timerMinutesDraft, setTimerMinutesDraft] = useState("60");
  const [todayTrainingSeconds, setTodayTrainingSeconds] = useState(0);
  const [trainingStateReady, setTrainingStateReady] = useState(false);
  const [timerActionPending, setTimerActionPending] = useState(false);
  const [, setTrainingPreferenceSavePending] = useState(false);
  const [message, setMessage] = useState("正在连接本地资料库…");
  const [busy, setBusy] = useState(false);
  const [showAddMaterial, setShowAddMaterial] = useState(false);
  const [showAddSource, setShowAddSource] = useState(false);
  const [showAddProvider, setShowAddProvider] = useState(false);
  const [showAddSubscription, setShowAddSubscription] = useState(false);
  const [auth, setAuth] = useState<SessionState | null>(null);
  const [authInitializationError, setAuthInitializationError] = useState("");
  const [authRetryKey, setAuthRetryKey] = useState(0);
  const authAttemptRef = useRef(0);
  const [accountCenterOpen, setAccountCenterOpen] = useState(false);
  const [avatarVersion, setAvatarVersion] = useState(0);
  const [termPanels, setTermPanels] = useState<Term[]>([]);
  const [termEditor, setTermEditor] = useState<TermDraft | null>(null);
  const [materialEditor, setMaterialEditor] = useState<MaterialDraft | null>(
    null,
  );
  const [sourceEditor, setSourceEditor] = useState<SourceDraft | null>(null);
  const [translationEditor, setTranslationEditor] =
    useState<TranslationDraft | null>(null);
  const [translationDetail, setTranslationDetail] =
    useState<TranslationRecord | null>(null);
  const [submissionComposer, setSubmissionComposer] =
    useState<SubmissionComposerState | null>(null);
  const [submittingPublicContent, setSubmittingPublicContent] = useState(false);
  const [showPublicTranslationLibrary, setShowPublicTranslationLibrary] =
    useState(false);
  const [calibration, setCalibration] = useState<Calibration | null>(null);
  const [pdfCalibrationProgress, setPdfCalibrationProgress] =
    useState<PdfCalibrationProgress | null>(null);
  const [reviewScope, setReviewScope] = useState<
    "due" | "learning" | "mastered" | "history"
  >("due");
  const [reviewCategory, setReviewCategory] = useState("all");
  const [reviewPage, setReviewPage] = useState(1);
  const [reviewTermPage, setReviewTermPage] = useState(1);
  const [practiceLoadedKey, setPracticeLoadedKey] = useState("");
  const [draftStatus, setDraftStatus] = useState<
    "idle" | "saving" | "saved" | "failed"
  >("idle");
  const [draftSavedAt, setDraftSavedAt] = useState<string | null>(null);
  const [draftError, setDraftError] = useState<string | null>(null);
  const [practiceContextKey, setPracticeContextKey] = useState("material");
  const saveSequenceRef = useRef(0);
  const saveQueueRef = useRef<Promise<unknown>>(Promise.resolve());
  const evaluationTaskControllerRef = useRef<AbortController | null>(null);
  const pdfCalibrationControllerRef = useRef<AbortController | null>(null);
  const taskMonitorControllersRef = useRef<Set<AbortController>>(new Set());
  const restoredFiltersForUserRef = useRef("");
  const restoredReadingForUserRef = useRef("");
  const timerRef = useRef(timer);
  const timerDurationRef = useRef(timerDuration);
  const timerDefaultSecondsRef = useRef(60 * 60);
  const timerMinutesDraftRef = useRef("60");
  const timerMinutesEditingRef = useRef(false);
  const timerDurationDirtyRef = useRef(false);
  const trainingStateRef = useRef<TrainingStateSnapshot | null>(null);
  const trainingStateBaselineMonotonicRef = useRef(0);
  const trainingMutationGateRef = useRef(createTrainingMutationGate());
  const trainingSyncPromiseRef = useRef<Promise<void> | null>(null);
  const trainingSyncSequenceRef = useRef(0);
  const trainingHydratedOwnerRef = useRef("");
  const trainingLegacyMigrationOwnerRef = useRef("");
  const trainingClientSessionIdRef = useRef(createTrainingClientSessionId());
  const trainingPreferenceSaveRef = useRef<ReturnType<
    typeof createTrainingPreferenceSaveCoordinator
  > | null>(null);
  useEffect(() => {
    trainingPreferenceSaveRef.current = createTrainingPreferenceSaveCoordinator({
      save: async (durationSeconds) => {
        await request("/api/v1/me/training-preferences", {
          method: "PATCH",
          body: JSON.stringify({ timer_default_seconds: durationSeconds }),
        });
      },
      onSaved: (durationSeconds) => {
        timerDefaultSecondsRef.current = durationSeconds;
        setTrainingPreferenceSavePending(false);
      },
      onError: () => {
        setTrainingPreferenceSavePending(false);
        setMessage("默认计时时长保存失败，本轮计时不受影响。");
      },
    });
    return () => {
      trainingPreferenceSaveRef.current = null;
    };
  }, []);
  const [promptEditor, setPromptEditor] = useState<Prompt | null>(null);
  const [referenceBusy, setReferenceBusy] = useState(false);
  const [referenceMode, setReferenceMode] = useState<
    "blind" | "use_current_translation"
  >("blind");
  const [referenceResults, setReferenceResults] = useState<AiReference[]>([]);
  const [referenceTranslations, setReferenceTranslations] = useState<
    ReferenceTranslation[]
  >([]);
  const [referenceWindowOpen, setReferenceWindowOpen] = useState(false);
  const [referenceEditor, setReferenceEditor] =
    useState<ReferenceTranslation | null>(null);
  const [activeReferenceId, setActiveReferenceId] = useState("");
  const [activeSegmentId, setActiveSegmentId] = useState<string | null>(null);
  const [libraryFilter, setLibraryFilter] = useState("all");
  const [libraryQuery, setLibraryQuery] = useState("");
  const [librarySort, setLibrarySort] = useState<TimeSort>("newest");
  const [libraryPage, setLibraryPage] = useState(1);
  const [trashItems, setTrashItems] = useState<TrashItem[]>([]);
  const [trashLoaded, setTrashLoaded] = useState(false);
  const [trashLoading, setTrashLoading] = useState(false);
  const [trashPendingAction, setTrashPendingAction] =
    useState<{ action: TrashPendingAction; itemKey?: string } | null>(null);
  const [trashConfirmation, setTrashConfirmation] =
    useState<TrashConfirmation | null>(null);
  const [reviewDetail, setReviewDetail] = useState<ReviewItem | null>(null);
  const [modelDetail, setModelDetail] = useState<ModelResult | null>(null);
  const [taskCenterOpen, setTaskCenterOpen] = useState(false);
  const [taskCenterReady, setTaskCenterReady] = useState(false);
  const [taskCenterLoading, setTaskCenterLoading] = useState(false);
  const [taskCenterTasks, setTaskCenterTasks] = useState<TaskCenterItem[]>([]);
  const [taskCenterStorageReadyFor, setTaskCenterStorageReadyFor] = useState("");
  const [referenceAction, setReferenceAction] = useState<
    "confirm" | "archive" | "delete" | null
  >(null);
  const trashLoadPromiseRef = useRef<Promise<void> | null>(null);
  const trashCacheGenerationRef = useRef(0);
  const trashMutationVersionRef = useRef(0);
  const workspaceMutationVersionRef = useRef(0);
  const workspaceReconciliationTimerRef = useRef<number | null>(null);
  const workspaceReconciliationRunningRef = useRef(false);
  const workspaceReconciliationQueuedRef = useRef(false);
  const activeEvaluationTaskIdsRef = useRef<Set<string>>(new Set());
  const activePracticeScopeRef = useRef("");
  const evaluationUpdateVersionRef = useRef(0);
  const evaluationResultHandlerRef = useRef<
    (evaluation: Evaluation, expectedPracticeScope?: string) => Promise<void>
  >(async () => {});
  const draftStore = useMemo(
    () => createCattiDraftStore({ userId: auth?.user?.id }),
    [auth?.user?.id],
  );
  const taskCenterStorageKey = auth?.user?.id
    ? `catti-active-tasks:${auth.user.id}`
    : "";

  const resetUserScopedState = () => {
    evaluationTaskControllerRef.current?.abort();
    evaluationTaskControllerRef.current = null;
    pdfCalibrationControllerRef.current?.abort();
    pdfCalibrationControllerRef.current = null;
    setBusy(false);
    taskMonitorControllersRef.current.forEach((controller) => controller.abort());
    taskMonitorControllersRef.current.clear();
    setView("home");
    setAdminVisited(false);
    setTranslationsSyncing(false);
    setTaskCenterOpen(false);
    setTaskCenterReady(false);
    setTaskCenterLoading(false);
    setTaskCenterTasks([]);
    setTaskCenterStorageReadyFor("");
    activeEvaluationTaskIdsRef.current.clear();
    activePracticeScopeRef.current = "";
    evaluationUpdateVersionRef.current += 1;
    setSelectedMaterialId("");
    setActiveTranslationId(null);
    setTranslationDetail(null);
    setSubmissionComposer(null);
    setSubmittingPublicContent(false);
    setShowPublicTranslationLibrary(false);
    setTranslation("");
    setSegmentTranslations({});
    setSourceDraft("");
    setSourceEditing(false);
    setSelectedProviders([]);
    setLatestEvaluation(null);
    setLatestEvaluationRun(null);
    setAnnotationMode(false);
    setIssuePanels([]);
    setActiveIssue(null);
    setTermPanels([]);
    setTermEditor(null);
    setReviewDetail(null);
    setModelDetail(null);
    setReferenceResults([]);
    setReferenceTranslations([]);
    setReferenceWindowOpen(false);
    setReferenceEditor(null);
    setActiveReferenceId("");
    setReferenceAction(null);
    setPdfCalibrationProgress(null);
    setActiveSegmentId(null);
    setTimer(60 * 60);
    setTimerDuration(60 * 60);
    setTimerMinutesDraft("60");
    setTimerRunning(false);
    setTodayTrainingSeconds(0);
    setTrainingStateReady(false);
    setTimerActionPending(false);
    setTrainingPreferenceSavePending(false);
    timerDefaultSecondsRef.current = 60 * 60;
    timerMinutesDraftRef.current = "60";
    timerMinutesEditingRef.current = false;
    timerDurationDirtyRef.current = false;
    trainingStateRef.current = null;
    trainingStateBaselineMonotonicRef.current = 0;
    trainingMutationGateRef.current = createTrainingMutationGate();
    trainingSyncPromiseRef.current = null;
    trainingSyncSequenceRef.current = 0;
    trainingHydratedOwnerRef.current = "";
    trainingLegacyMigrationOwnerRef.current = "";
    trainingClientSessionIdRef.current = createTrainingClientSessionId();
    setPracticeLoadedKey("");
    setPracticeContextKey("material");
    setDraftStatus("idle");
    setDraftSavedAt(null);
    setDraftError(null);
    setAccountCenterOpen(false);
    trashCacheGenerationRef.current += 1;
    trashLoadPromiseRef.current = null;
    trashMutationVersionRef.current += 1;
    setTrashItems([]);
    setTrashLoaded(false);
    setTrashLoading(false);
    setTrashPendingAction(null);
    setTrashConfirmation(null);
    workspaceMutationVersionRef.current += 1;
    workspaceReconciliationQueuedRef.current = false;
    if (workspaceReconciliationTimerRef.current !== null) {
      window.clearTimeout(workspaceReconciliationTimerRef.current);
      workspaceReconciliationTimerRef.current = null;
    }
    saveSequenceRef.current = 0;
    saveQueueRef.current = Promise.resolve();
    restoredFiltersForUserRef.current = "";
    restoredReadingForUserRef.current = "";
  };

  const upsertTaskCenterTask = useCallback((task: TaskCenterItem) => {
    setTaskCenterTasks((current) => {
      const existing = current.find((item) => item.id === task.id);
      const next = existing
        ? current.map((item) => (item.id === task.id ? { ...item, ...task } : item))
        : [task, ...current];
      return next.sort((first, second) => {
        const firstActive = ["queued", "running"].includes(first.status);
        const secondActive = ["queued", "running"].includes(second.status);
        if (firstActive !== secondActive) return firstActive ? -1 : 1;
        return String(second.updated_at || second.created_at || "").localeCompare(
          String(first.updated_at || first.created_at || ""),
        );
      });
    });
  }, []);

  const refreshTaskCenter = useCallback(async () => {
    if (!auth?.authenticated || !taskCenterReady) return;
    setTaskCenterLoading(true);
    try {
      const result = await request<{ items: TaskCenterItem[] }>(
        "/api/v1/task-center?limit=20",
      );
      setTaskCenterTasks((current) =>
        mergeTaskCenterItems(current, result.items ?? []),
      );
    } catch {
      // The task center is supplemental: leave its last known status visible.
    } finally {
      setTaskCenterLoading(false);
    }
  }, [auth?.authenticated, taskCenterReady]);

  const monitorEvaluationTask = useCallback(
    (task: TaskCenterItem, expectedPracticeScope?: string) => {
      if (task.kind !== "evaluation" || activeEvaluationTaskIdsRef.current.has(task.id))
        return;
      activeEvaluationTaskIdsRef.current.add(task.id);
      const monitor = new AbortController();
      taskMonitorControllersRef.current.add(monitor);
      void pollTaskResult<Evaluation>({
        taskId: task.id,
        loadTask: (taskId, signal) =>
          request<PollableTask<Evaluation>>(`/api/v1/tasks/${taskId}`, {
            signal,
          }),
        signal: monitor.signal,
        onStatus: (status) => {
          upsertTaskCenterTask({
            ...task,
            id: status.id,
            kind: status.kind || "evaluation",
            status: status.status,
            error: status.error,
            progress: status.progress ?? {
              phase: status.status === "running" ? "processing" : status.status,
              percent: status.status === "running" ? 15 : 0,
            },
            context: status.context ?? task.context,
          });
          void refreshTaskCenter();
        },
      })
        .then(async (evaluation) => {
          if (expectedPracticeScope) {
            await evaluationResultHandlerRef.current(
              evaluation,
              expectedPracticeScope,
            );
            return;
          }
          setMessage("后台评阅已完成；请打开对应材料查看结果。");
        })
        .catch((error) => {
          if (
            !monitor.signal.aborted &&
            !(error instanceof TaskPollingError && error.code === "aborted")
          ) {
            setMessage(
              error instanceof Error
                ? `后台评阅未完成：${error.message}`
                : "后台评阅未完成，请在任务中心查看状态。",
            );
          }
        })
        .finally(() => {
          taskMonitorControllersRef.current.delete(monitor);
          activeEvaluationTaskIdsRef.current.delete(task.id);
          void refreshTaskCenter();
        });
    },
    [refreshTaskCenter, upsertTaskCenterTask],
  );

  const retryTaskCenterTask = async (task: TaskCenterItem) => {
    const optimistic: TaskCenterItem = {
      ...task,
      status: "queued",
      error: null,
      retryable: false,
      progress: { phase: "queued", percent: 0 },
    };
    upsertTaskCenterTask(optimistic);
    try {
      const saved = await request<TaskCenterItem>(
        `/api/v1/task-center/${task.id}/retry`,
        { method: "POST" },
      );
      upsertTaskCenterTask(saved);
      setMessage("任务已重新排队，可继续使用其他功能。");
    } catch (error) {
      upsertTaskCenterTask(task);
      setMessage(error instanceof Error ? error.message : "任务重试失败");
    }
  };

  useEffect(
    () => () => {
      evaluationTaskControllerRef.current?.abort();
      taskMonitorControllersRef.current.forEach((controller) => controller.abort());
      taskMonitorControllersRef.current.clear();
      activeEvaluationTaskIdsRef.current.clear();
      pdfCalibrationControllerRef.current?.abort();
    },
    [],
  );

  useEffect(() => {
    let restoreTimer: number | null = null;
    if (!auth?.authenticated || !taskCenterStorageKey) {
      restoreTimer = window.setTimeout(
        () => setTaskCenterStorageReadyFor(""),
        0,
      );
      return () => {
        if (restoreTimer !== null) window.clearTimeout(restoreTimer);
      };
    }
    let saved: unknown = [];
    try {
      saved = JSON.parse(window.sessionStorage.getItem(taskCenterStorageKey) || "[]");
    } catch {
      window.sessionStorage.removeItem(taskCenterStorageKey);
    }
    const activeTasks = Array.isArray(saved)
      ? saved.filter(
          (task): task is TaskCenterItem =>
            Boolean(task) &&
            typeof task === "object" &&
            typeof task.id === "string" &&
            typeof task.status === "string" &&
            isActiveBackgroundTask(task as TaskCenterItem),
        )
      : [];
    restoreTimer = window.setTimeout(() => {
      if (activeTasks.length) {
        setTaskCenterTasks((current) => mergeTaskCenterItems(current, activeTasks));
      }
      setTaskCenterStorageReadyFor(taskCenterStorageKey);
    }, 0);
    return () => {
      if (restoreTimer !== null) window.clearTimeout(restoreTimer);
    };
  }, [auth?.authenticated, taskCenterStorageKey]);

  useEffect(() => {
    if (!taskCenterStorageKey || taskCenterStorageReadyFor !== taskCenterStorageKey)
      return;
    const activeTasks = taskCenterTasks.filter(isActiveBackgroundTask);
    try {
      if (activeTasks.length) {
        window.sessionStorage.setItem(taskCenterStorageKey, JSON.stringify(activeTasks));
      } else {
        window.sessionStorage.removeItem(taskCenterStorageKey);
      }
    } catch {
      // Session storage is only a recovery aid; the durable task record stays on the server.
    }
  }, [taskCenterStorageKey, taskCenterStorageReadyFor, taskCenterTasks]);

  useEffect(() => {
    if (!auth?.authenticated || !taskCenterReady) return;
    const initial = window.setTimeout(() => void refreshTaskCenter(), 0);
    return () => window.clearTimeout(initial);
  }, [auth?.authenticated, refreshTaskCenter, taskCenterReady]);

  const hasActiveTask = taskCenterTasks.some((task) =>
    ["queued", "running"].includes(task.status),
  );

  useEffect(() => {
    if (!auth?.authenticated || !taskCenterReady || (!taskCenterOpen && !hasActiveTask))
      return;
    const handle = window.setInterval(() => {
      if (document.visibilityState === "visible") void refreshTaskCenter();
    }, 15_000);
    return () => window.clearInterval(handle);
  }, [
    auth?.authenticated,
    hasActiveTask,
    refreshTaskCenter,
    taskCenterOpen,
    taskCenterReady,
  ]);

  const selectedMaterial = useMemo(
    () =>
      data.materials.find((material) => material.id === selectedMaterialId) ??
      data.materials[0],
    [data.materials, selectedMaterialId],
  );
  const practiceMaterialId = selectedMaterial?.id ?? "";
  const practiceRevisionId = selectedMaterial?.current_revision_id ?? "";
  const activeEvaluationTask = useMemo(
    () =>
      taskCenterTasks.find(
        (task) =>
          task.kind === "evaluation" &&
          isActiveBackgroundTask(task) &&
          task.context?.material_id === practiceMaterialId &&
          (task.context?.translation_record_id ?? null) === activeTranslationId,
      ) ?? null,
    [activeTranslationId, practiceMaterialId, taskCenterTasks],
  );
  const evaluationInProgress =
    Boolean(activeEvaluationTask) || latestEvaluationRun?.run.status === "running";
  const evaluationProgressLabel = activeEvaluationTask
    ? taskStatusLabel(activeEvaluationTask)
    : "正在后台处理";
  useEffect(() => {
    if (!auth?.authenticated || !taskCenterReady) return;
    const currentPracticeScope =
      view === "practice" && practiceMaterialId
        ? `${practiceMaterialId}:${practiceRevisionId}:${activeTranslationId || "material"}`
        : undefined;
    for (const task of taskCenterTasks) {
      if (task.kind !== "evaluation" || !isActiveBackgroundTask(task)) continue;
      const belongsToCurrentPractice =
        Boolean(currentPracticeScope) &&
        task.context?.material_id === practiceMaterialId &&
        (task.context?.translation_record_id ?? null) === activeTranslationId;
      monitorEvaluationTask(
        task,
        belongsToCurrentPractice ? currentPracticeScope : undefined,
      );
    }
  }, [
    activeTranslationId,
    auth?.authenticated,
    monitorEvaluationTask,
    practiceMaterialId,
    practiceRevisionId,
    taskCenterReady,
    taskCenterTasks,
    view,
  ]);

  const practiceSegments = useMemo(
    () => selectedMaterial?.segments ?? [],
    [selectedMaterial?.segments],
  );
  const verifiedProviderIds = useMemo(
    () =>
      new Set(
        data.providers
          .filter((provider) => provider.connection_status === "verified")
          .map((provider) => provider.id),
      ),
    [data.providers],
  );
  const latestIssues = useMemo(
    () => {
      const issues =
        latestEvaluation?.results.flatMap((result) =>
          decode<Issue[]>(result.issues_json, []).map((issue) => ({
            ...issue,
            provider_label: result.provider_label,
          })),
        ) ?? [];
      return mergeIssuesByLocation(issues);
    },
    [latestEvaluation],
  );
  const retainedSuccessfulModelCount = useMemo(
    () =>
      latestEvaluation?.results.filter(
        (result) =>
          result.status === "completed" &&
          !selectedProviders.includes(result.provider_id),
      ).length ?? 0,
    [latestEvaluation, selectedProviders],
  );
  const latestFailedResults = useMemo(
    () =>
      latestEvaluationRun?.results.filter(
        (result) => result.status === "failed",
      ) ?? [],
    [latestEvaluationRun],
  );
  const dueItems = useMemo(
    () =>
      data.reviewItems.filter(
        (item) =>
          (new Date(item.next_review_at) <= new Date() ||
            item.status === "new") &&
          item.status !== "mastered",
      ),
    [data.reviewItems],
  );
  const reviewCategories = useMemo(
    () =>
      Array.from(
        new Set(data.reviewItems.map((item) => item.category || "未分类")),
      ).sort(),
    [data.reviewItems],
  );
  const reviewSummary = useMemo(
    () => ({
      total: data.reviewItems.length,
      due: dueItems.length,
      critical: data.reviewItems.filter((item) => item.severity === "critical")
        .length,
      mastered: data.reviewItems.filter((item) => item.status === "mastered")
        .length,
    }),
    [data.reviewItems, dueItems],
  );
  const reviewItems = useMemo(() => {
    const scoped =
      reviewScope === "due"
        ? dueItems
        : reviewScope === "learning"
          ? data.reviewItems.filter((item) => item.status === "learning")
          : reviewScope === "mastered"
            ? data.reviewItems.filter((item) => item.status === "mastered")
            : data.reviewItems.filter((item) => (item.events?.length ?? 0) > 0);
    return reviewCategory === "all"
      ? scoped
      : scoped.filter((item) => (item.category || "未分类") === reviewCategory);
  }, [data.reviewItems, dueItems, reviewCategory, reviewScope]);
  const filteredMaterials = useMemo(
    () =>
      sortByTimestamp(
        data.materials.filter((material) =>
          materialMatchesLibraryFilter(material, libraryFilter, libraryQuery),
        ),
        librarySort,
        (material) => material.created_at || material.updated_at,
      ),
    [data.materials, libraryFilter, libraryQuery, librarySort],
  );
  const materialPagination = useMemo(
    () => paginateItems(filteredMaterials, libraryPage, 8),
    [filteredMaterials, libraryPage],
  );
  const reviewPagination = useMemo(
    () => paginateItems(reviewItems, reviewPage, 6),
    [reviewItems, reviewPage],
  );
  const reviewTermPagination = useMemo(
    () => paginateItems(data.terms, reviewTermPage, 6),
    [data.terms, reviewTermPage],
  );

  useEffect(() => {
    const userId = auth?.user?.id;
    if (!auth?.authenticated || !draftStore || !userId) return;
    if (restoredFiltersForUserRef.current === userId) return;
    restoredFiltersForUserRef.current = `${userId}:pending`;
    const handle = window.setTimeout(() => {
      const saved = draftStore.loadFilters("workspace");
      if (saved) {
        if (typeof saved.libraryFilter === "string") setLibraryFilter(saved.libraryFilter);
        if (typeof saved.libraryQuery === "string") setLibraryQuery(saved.libraryQuery);
        if (
          saved.reviewScope === "due" ||
          saved.reviewScope === "learning" ||
          saved.reviewScope === "mastered" ||
          saved.reviewScope === "history"
        )
          setReviewScope(saved.reviewScope);
        if (typeof saved.reviewCategory === "string")
          setReviewCategory(saved.reviewCategory);
      }
      restoredFiltersForUserRef.current = userId;
    }, 0);
    return () => window.clearTimeout(handle);
  }, [auth?.authenticated, auth?.user?.id, draftStore]);

  useEffect(() => {
    const userId = auth?.user?.id;
    if (
      !auth?.authenticated ||
      !draftStore ||
      !userId ||
      restoredFiltersForUserRef.current !== userId
    )
      return;
    draftStore.saveFilters("workspace", {
      libraryFilter,
      libraryQuery,
      reviewScope,
      reviewCategory,
    });
  }, [
    auth?.authenticated,
    auth?.user?.id,
    draftStore,
    libraryFilter,
    libraryQuery,
    reviewCategory,
    reviewScope,
  ]);

  useEffect(() => {
    const userId = auth?.user?.id;
    if (
      !auth?.authenticated ||
      !draftStore ||
      !userId ||
      !data.materials.length ||
      restoredReadingForUserRef.current === userId
    )
      return;
    restoredReadingForUserRef.current = `${userId}:pending`;
    const handle = window.setTimeout(() => {
      const saved = draftStore.loadReadingPosition("practice");
      if (saved?.materialId && data.materials.some((item) => item.id === saved.materialId))
        setSelectedMaterialId(saved.materialId);
      if (saved?.segmentId) setActiveSegmentId(saved.segmentId);
      restoredReadingForUserRef.current = userId;
    }, 0);
    return () => window.clearTimeout(handle);
  }, [auth?.authenticated, auth?.user?.id, data.materials, draftStore]);

  useEffect(() => {
    if (!auth?.authenticated || !draftStore || view !== "practice" || !practiceMaterialId)
      return;
    const savePosition = () =>
      draftStore.saveReadingPosition("practice", {
        materialId: practiceMaterialId,
        segmentId: activeSegmentId || undefined,
        scrollTop: window.scrollY,
      });
    savePosition();
    window.addEventListener("scroll", savePosition, { passive: true });
    return () => {
      savePosition();
      window.removeEventListener("scroll", savePosition);
    };
  }, [
    activeSegmentId,
    auth?.authenticated,
    draftStore,
    practiceMaterialId,
    view,
  ]);

  useEffect(() => {
    if (!auth?.authenticated || !draftStore || view !== "practice") return;
    const saved = draftStore.loadReadingPosition("practice");
    if (saved?.materialId !== practiceMaterialId || typeof saved.scrollTop !== "number")
      return;
    const handle = window.requestAnimationFrame(() =>
      window.scrollTo({ top: saved.scrollTop, behavior: "auto" }),
    );
    return () => window.cancelAnimationFrame(handle);
  }, [auth?.authenticated, draftStore, practiceMaterialId, view]);

  const referenceWorkspaceItems = useMemo<WorkspaceReference[]>(() => {
    const confirmedResultIds = new Set(
      referenceTranslations
        .map((item) => item.generation_result_id)
        .filter(Boolean),
    );
    return [
      ...referenceTranslations.map((item) => ({
        ...item,
        workspace_kind: "reference" as const,
        provider_label: item.source_label,
        model_name: `正式版本 v${item.version ?? 1}`,
        segments: alignReferenceSegments(
          item.segments,
          item.text,
          selectedMaterial?.segments || [],
        ),
      })),
      ...referenceResults
        .filter((item) => !confirmedResultIds.has(item.id))
        .map((item) => ({
          ...item,
          workspace_kind: "generated" as const,
          segments: alignReferenceSegments(
            item.segments,
            item.text || "",
            selectedMaterial?.segments || [],
          ),
        })),
    ];
  }, [referenceResults, referenceTranslations, selectedMaterial?.segments]);

  const exportTermsToAnki = async () => {
    setBusy(true);
    try {
      const exported = await request<{ download_url: string; count: number }>(
        "/api/anki/export",
        {
          method: "POST",
          body: JSON.stringify({ term_ids: data.terms.map((term) => term.id) }),
        },
      );
      window.open(
        apiUrl(exported.download_url),
        "_blank",
        "noopener,noreferrer",
      );
      setMessage(`已导出 ${exported.count} 张 Anki 卡片。`);
    } catch (error) {
      setMessage(error instanceof Error ? error.message : "Anki 导出失败");
    } finally {
      setBusy(false);
    }
  };

  const importTermsFromAnki = async (file: File, category: string) => {
    setBusy(true);
    try {
      const form = new FormData();
      form.append("file", file);
      form.append("category", category || "Anki 导入");
      const result = await formRequest<{ imported: number; skipped: number }>(
        "/api/anki/import",
        form,
      );
      await refresh(true);
      setMessage(
        `已从 Anki 导入 ${result.imported} 条；跳过重复 ${result.skipped} 条。`,
      );
    } catch (error) {
      setMessage(error instanceof Error ? error.message : "Anki 导入失败");
    } finally {
      setBusy(false);
    }
  };

  const testAnkiConnect = async () => {
    setBusy(true);
    try {
      const result = await request<{
        connected: boolean;
        version?: number;
        message: string;
        steps?: string[];
      }>("/api/anki/connect/test", { method: "POST" });
      setMessage(
        result.connected
          ? `AnkiConnect 已连接（v${result.version}）。`
          : `${result.message}${result.steps?.length ? ` 操作：${result.steps.join(" → ")}` : ""}`,
      );
    } catch (error) {
      setMessage(
        error instanceof Error ? error.message : "无法连接 AnkiConnect",
      );
    } finally {
      setBusy(false);
    }
  };

  const checkSubscription = async (subscription: Subscription) => {
    setBusy(true);
    try {
      const result = await request<{ added: number; pending_count: number }>(
        `/api/subscriptions/${subscription.id}/check`,
        { method: "POST" },
      );
      await refresh(true);
      setMessage(
        `${subscription.name} 已检查：新增 ${result.added} 条，待确认 ${result.pending_count} 条。`,
      );
    } catch (error) {
      setMessage(error instanceof Error ? error.message : "订阅检查失败");
    } finally {
      setBusy(false);
    }
  };

  const importSubscriptionItem = async (item: SubscriptionItem) => {
    setBusy(true);
    try {
      const material = await request<Material>(
        `/api/subscriptions/items/${item.id}/import`,
        { method: "POST" },
      );
      await refresh(true);
      setSelectedMaterialId(material.id);
      setMessage(`已确认并导入“${material.title}”到私有资料库。`);
    } catch (error) {
      setMessage(error instanceof Error ? error.message : "订阅内容导入失败");
    } finally {
      setBusy(false);
    }
  };

  const saveMaterialMetadata = async (draft: MaterialDraft) => {
    if (!draft.id) return;
    setBusy(true);
    try {
      const updated = await request<Material>(`/api/materials/${draft.id}`, {
        method: "PUT",
        body: JSON.stringify({
          title: draft.title,
          source_id: draft.source_id || null,
          source_url: draft.source_url || null,
          topic: draft.topic,
          difficulty: draft.difficulty,
          catti_type: draft.catti_type,
          language_pair: draft.language_pair,
        }),
      });
      setData((current) => ({
        ...current,
        materials: current.materials.map((item) =>
          item.id === updated.id ? updated : item,
        ),
      }));
      markWorkspaceChanged();
      setMaterialEditor(null);
      setMessage("材料信息和分类已保存；原文及其历史版本没有被覆盖。 ");
    } catch (error) {
      setMessage(error instanceof Error ? error.message : "材料信息保存失败");
    } finally {
      setBusy(false);
    }
  };
  const deleteMaterial = async (material: Material) => {
    if (
      !window.confirm(
        `归档材料“${material.title}”吗？它会从活跃资料库隐藏，但原文版本、草稿和评阅历史会保留。`,
      )
    )
      return;
    const originalIndex = data.materials.findIndex(
      (item) => item.id === material.id,
    );
    const previousSelectedMaterialId = selectedMaterialId;
    const replacementMaterialId =
      selectedMaterialId === material.id
        ? data.materials.find((item) => item.id !== material.id)?.id ?? ""
        : null;
    setBusy(true);
    setData((current) => ({
      ...current,
      materials: current.materials.filter((item) => item.id !== material.id),
    }));
    if (replacementMaterialId !== null)
      setSelectedMaterialId(replacementMaterialId);
    setMessage("正在归档材料…");
    try {
      await request<{ ok: boolean }>(`/api/materials/${material.id}`, {
        method: "DELETE",
      });
      addTrashItem({
        id: material.id,
        kind: "material",
        name: material.title,
        trashed_at: new Date().toISOString(),
      });
      markWorkspaceChanged();
      setMessage("材料已归档，可保留历史记录并避免误删。 ");
    } catch (error) {
      setData((current) => {
        if (current.materials.some((item) => item.id === material.id))
          return current;
        const materials = [...current.materials];
        materials.splice(Math.max(0, originalIndex), 0, material);
        return { ...current, materials };
      });
      if (replacementMaterialId !== null)
        setSelectedMaterialId((current) =>
          current === replacementMaterialId ? previousSelectedMaterialId : current,
        );
      setMessage(error instanceof Error ? error.message : "材料归档失败");
    } finally {
      setBusy(false);
    }
  };
  const saveSourceMetadata = async (draft: SourceDraft) => {
    if (!draft.id) return;
    setBusy(true);
    try {
      const updated = await request<Source>(`/api/sources/${draft.id}`, {
        method: "PUT",
        body: JSON.stringify({
          name: draft.name,
          kind: draft.kind,
          base_url: draft.base_url || null,
          trust_level: draft.trust_level,
          fetch_mode: draft.fetch_mode,
          rights_status: draft.rights_status,
          visibility: "private",
          notes: draft.notes || null,
        }),
      });
      setData((current) => ({
        ...current,
        sources: current.sources.map((item) =>
          item.id === updated.id ? updated : item,
        ),
        materials: current.materials.map((item) =>
          item.source_id === updated.id
            ? { ...item, source_name: updated.name }
            : item,
        ),
      }));
      markWorkspaceChanged();
      setSourceEditor(null);
      setMessage("来源配置已更新。 ");
    } catch (error) {
      setMessage(error instanceof Error ? error.message : "来源保存失败");
    } finally {
      setBusy(false);
    }
  };
  const deleteSource = async (source: Source) => {
    if (
      !window.confirm(
        `归档来源“${source.name}”吗？已关联材料仍会保留原有来源记录。`,
      )
    )
      return;
    const originalIndex = data.sources.findIndex((item) => item.id === source.id);
    setBusy(true);
    setData((current) => ({
      ...current,
      sources: current.sources.filter((item) => item.id !== source.id),
    }));
    setMessage("正在归档来源…");
    try {
      await request<{ ok: boolean }>(`/api/sources/${source.id}`, {
        method: "DELETE",
      });
      addTrashItem({
        id: source.id,
        kind: "source",
        name: source.name,
        trashed_at: new Date().toISOString(),
      });
      markWorkspaceChanged();
      setMessage("来源已归档。 ");
    } catch (error) {
      setData((current) => {
        if (current.sources.some((item) => item.id === source.id))
          return current;
        const sources = [...current.sources];
        sources.splice(Math.max(0, originalIndex), 0, source);
        return { ...current, sources };
      });
      setMessage(error instanceof Error ? error.message : "来源归档失败");
    } finally {
      setBusy(false);
    }
  };
  const saveTranslationRecord = async (draft: TranslationDraft) => {
    const existing = draft.id
      ? data.translations.find((item) => item.id === draft.id)
      : undefined;
    const optimisticId = draft.id ?? `pending-translation-${Date.now()}`;
    const timestamp = new Date().toISOString();
    const linkedMaterial = data.materials.find(
      (item) => item.id === draft.material_id,
    );
    const sourceSnapshot =
      draft.source_snapshot?.trim() ||
      linkedMaterial?.current_text ||
      existing?.source_snapshot ||
      "";
    const sourceTitleSnapshot =
      draft.source_title_snapshot?.trim() ||
      linkedMaterial?.title ||
      existing?.source_title_snapshot ||
      "";
    const payload = {
      title: draft.title,
      text: draft.text,
      category: draft.category || "未分类",
      tags: draft.tags || [],
      material_id: draft.material_id || null,
      revision_id: draft.revision_id || null,
      attempt_id: draft.attempt_id || null,
      source_label: draft.source_label || "手动保存译文",
      source_snapshot: sourceSnapshot || null,
      source_title_snapshot: sourceTitleSnapshot || null,
      answer_mode: draft.answer_mode || "full",
      segment_translations: decode<{ segment_id: string; text: string }[]>(
        draft.segment_translations_json || "[]",
        [],
      ),
      reason: draft.id ? "从练习台更新译文库" : "从练习台存入译文库",
    };
    const optimistic: TranslationRecord = {
      id: optimisticId,
      title: payload.title,
      text: payload.text,
      category: payload.category,
      tags_json: JSON.stringify(payload.tags),
      material_id: payload.material_id,
      material_title: linkedMaterial?.title ?? sourceTitleSnapshot ?? null,
      revision_id: payload.revision_id,
      attempt_id: payload.attempt_id,
      source_label: payload.source_label,
      source_snapshot: payload.source_snapshot,
      source_title_snapshot: payload.source_title_snapshot,
      source_available: Boolean(payload.source_snapshot),
      visibility: existing?.visibility ?? "private",
      status: existing?.status ?? "draft",
      created_at: existing?.created_at ?? timestamp,
      updated_at: timestamp,
      answer_mode: payload.answer_mode,
      segment_translations_json: JSON.stringify(payload.segment_translations),
      version_count: existing?.version_count ?? 1,
      is_owner: existing?.is_owner ?? true,
      is_syncing: true,
    };
    setData((current) => ({
      ...current,
      translations: draft.id
        ? current.translations.map((item) =>
            item.id === draft.id ? optimistic : item,
          )
        : [optimistic, ...current.translations],
    }));
    setTranslationEditor(null);
    setActiveTranslationId(optimisticId);
    setMessage(draft.id ? "正在保存译文修改…" : "正在保存译文…");
    try {
      const saved = await request<TranslationRecord>(
        draft.id ? `/api/translations/${draft.id}` : "/api/translations",
        { method: draft.id ? "PUT" : "POST", body: JSON.stringify(payload) },
      );
      setData((current) => ({
        ...current,
        translations: current.translations.map((item) =>
          item.id === optimisticId ? { ...saved, is_syncing: false } : item,
        ),
      }));
      setActiveTranslationId(saved.id);
      setMessage(
        draft.id
          ? "译文库已创建新的修订版本，旧版本仍保留。"
          : "译文已保存到独立译文库。",
      );
    } catch (error) {
      setData((current) => ({
        ...current,
        translations: draft.id
          ? current.translations.map((item) =>
              item.id === optimisticId ? (existing ?? item) : item,
            )
          : current.translations.filter((item) => item.id !== optimisticId),
      }));
      setActiveTranslationId(draft.id ?? null);
      setTranslationEditor(draft);
      setMessage(error instanceof Error ? error.message : "译文保存失败");
    }
  };
  const deleteTranslationRecord = async (
    translationRecord: TranslationRecord,
  ) => {
    if (!window.confirm(`归档译文“${translationRecord.title}”吗？`)) return;
    const originalIndex = data.translations.findIndex(
      (item) => item.id === translationRecord.id,
    );
    const wasActive = activeTranslationId === translationRecord.id;
    setData((current) => ({
      ...current,
      translations: current.translations.filter(
        (item) => item.id !== translationRecord.id,
      ),
    }));
    if (wasActive) setActiveTranslationId(null);
    setMessage("译文已移入回收站，正在同步…");
    try {
      await request<{ ok: boolean }>(
        `/api/translations/${translationRecord.id}`,
        { method: "DELETE" },
      );
      addTrashItem({
        id: translationRecord.id,
        kind: "translation",
        name: translationRecord.title,
        trashed_at: new Date().toISOString(),
      });
      setMessage("译文已从活跃译文库归档。");
    } catch (error) {
      setData((current) => {
        if (current.translations.some((item) => item.id === translationRecord.id))
          return current;
        const translations = [...current.translations];
        translations.splice(
          Math.max(0, originalIndex),
          0,
          translationRecord,
        );
        return { ...current, translations };
      });
      if (wasActive) setActiveTranslationId(translationRecord.id);
      setMessage(error instanceof Error ? error.message : "译文归档失败");
    }
  };
  const saveCurrentTranslationToLibrary = () => {
    if (!selectedMaterial) return;
    const text =
      answerMode === "full"
        ? translation
        : selectedMaterial.segments
            .map((segment) => segmentTranslations[segment.id] || "")
            .filter((item) => item.trim())
            .join("\n\n");
    if (!text.trim()) {
      setMessage("请先完成至少一段译文，再存入译文库。 ");
      return;
    }
    const existing = activeTranslationId
      ? data.translations.find((item) => item.id === activeTranslationId)
      : null;
    setTranslationEditor({
      id: existing?.id,
      title: existing?.title || `${selectedMaterial.title} · 我的译文`,
      text,
      category: existing?.category || selectedMaterial.topic || "未分类",
      tags: decode<string[]>(existing?.tags_json || "[]", []),
      material_id: selectedMaterial.id,
      revision_id: selectedMaterial.current_revision_id,
      attempt_id:
        latestEvaluation?.run.attempt_id || existing?.attempt_id || null,
      source_label: "练习台手动保存",
      source_snapshot: selectedMaterial.current_text,
      source_title_snapshot: selectedMaterial.title,
      answer_mode: answerMode,
      segment_translations_json: JSON.stringify(
        selectedMaterial.segments.map((segment) => ({
          segment_id: segment.id,
          text: segmentTranslations[segment.id] || "",
        })),
      ),
    });
  };
  const timerOwnerKey = auth?.user?.id || "";
  const timing = timerRunning && timer > 0;
  const rotateTrainingClientSession = () => {
    trainingClientSessionIdRef.current = createTrainingClientSessionId();
  };

  const applyTrainingState = useCallback(
    (payload: unknown, requestStartedAtMonotonicMs?: number) => {
      const state = normalizeTrainingState(payload);
      const receivedAtMonotonicMs = trainingMonotonicNow();
      const baselineMonotonicMs = trainingSnapshotBaselineMonotonicMs(
        state,
        receivedAtMonotonicMs,
        Date.now(),
        requestStartedAtMonotonicMs,
      );
      const display = trainingTimerDisplay(
        state,
        baselineMonotonicMs,
        receivedAtMonotonicMs,
      );
      const durationSeconds =
        !state.timer?.id && trainingPreferenceSaveRef.current?.isPending()
          ? timerDurationRef.current
          : state.timer?.duration_seconds ?? state.default_duration_seconds;
      const remainingSeconds = Math.ceil(display.remainingMs / 1000);

      trainingStateRef.current = state;
      trainingStateBaselineMonotonicRef.current = baselineMonotonicMs;
      timerDefaultSecondsRef.current = state.default_duration_seconds;
      timerDurationRef.current = durationSeconds;
      timerRef.current = !state.timer?.id && trainingPreferenceSaveRef.current?.isPending()
        ? durationSeconds
        : remainingSeconds;
      setTimerDuration(durationSeconds);
      setTimer(timerRef.current);
      if (!timerMinutesEditingRef.current) {
        const nextDraft = String(Math.round(durationSeconds / 60));
        timerMinutesDraftRef.current = nextDraft;
        setTimerMinutesDraft(nextDraft);
      }
      setTodayTrainingSeconds(display.todayTrainingSeconds);
      setTimerRunning(display.running);
      setTrainingStateReady(true);
      return state;
    },
    [],
  );

  const applyOptimisticTrainingState = useCallback(
    (action: "start" | "resume" | "pause" | "reset") => {
      const current =
        trainingStateRef.current ??
        normalizeTrainingState({
          timezone: browserTrainingTimezone(),
          today_training_seconds: 0,
          timer: null,
        });
      const nowMonotonicMs = trainingMonotonicNow();
      const optimistic = createOptimisticTrainingState(current, action, {
        baselineMonotonicMs: trainingStateBaselineMonotonicRef.current || nowMonotonicMs,
        nowMonotonicMs,
        nowWallClockMs: Date.now(),
        durationSeconds: timerDurationRef.current,
      });
      const display = trainingTimerDisplay(
        optimistic,
        nowMonotonicMs,
        nowMonotonicMs,
      );
      const durationSeconds =
        optimistic.timer?.duration_seconds ?? timerDefaultSecondsRef.current;
      const remainingSeconds = Math.ceil(display.remainingMs / 1000);

      trainingStateRef.current = optimistic;
      trainingStateBaselineMonotonicRef.current = nowMonotonicMs;
      timerDurationRef.current = durationSeconds;
      timerRef.current = remainingSeconds;
      setTimerDuration(durationSeconds);
      setTimer(remainingSeconds);
      setTodayTrainingSeconds(display.todayTrainingSeconds);
      setTimerRunning(display.running);
    },
    [],
  );

  const applyReconciledTrainingState = useCallback(
    (
      payload: unknown,
      action: "start" | "resume" | "pause" | "reset",
      requestStartedAtMonotonicMs: number,
      frozenRemainingSeconds?: number,
    ) => {
      const receivedAtMonotonicMs = trainingMonotonicNow();
      const reconciled = reconcileTrainingMutationResponse(
        payload,
        trainingStateRef.current ?? normalizeTrainingState(payload),
        trainingStateBaselineMonotonicRef.current || receivedAtMonotonicMs,
        action,
        {
          requestStartedAtMonotonicMs,
          receivedAtMonotonicMs,
          receivedAtWallClockMs: Date.now(),
          frozenRemainingSeconds,
          committedDurationSeconds: timerDurationRef.current,
        },
      );
      const display = trainingTimerDisplay(
        reconciled.state,
        reconciled.baselineMonotonicMs,
        receivedAtMonotonicMs,
      );
      const durationSeconds = reconciled.state.timer?.duration_seconds
        ?? timerDurationRef.current;
      const remainingSeconds = Math.ceil(display.remainingMs / 1000);
      trainingStateRef.current = reconciled.state;
      trainingStateBaselineMonotonicRef.current = reconciled.baselineMonotonicMs;
      timerDefaultSecondsRef.current = reconciled.state.default_duration_seconds;
      timerDurationRef.current = durationSeconds;
      timerRef.current = remainingSeconds;
      setTimerDuration(durationSeconds);
      setTimer(remainingSeconds);
      setTodayTrainingSeconds(display.todayTrainingSeconds);
      setTimerRunning(display.running);
      setTrainingStateReady(true);
    },
    [],
  );

  const commitGlobalTimerMinutes = useCallback(() => {
    const committed = commitTrainingMinutesDraft(
      timerMinutesDraftRef.current,
      timerDurationRef.current,
    );
    timerMinutesDraftRef.current = committed.draftMinutes;
    setTimerMinutesDraft(committed.draftMinutes);
    if (!committed.valid) return timerDurationRef.current;

    const durationSeconds = committed.durationSeconds;
    if (durationSeconds === timerDurationRef.current) return durationSeconds;
    timerDurationRef.current = durationSeconds;
    timerDefaultSecondsRef.current = durationSeconds;
    timerRef.current = durationSeconds;
    timerDurationDirtyRef.current =
      Boolean(trainingStateRef.current?.timer?.id) &&
      trainingStateRef.current?.timer?.duration_seconds !== durationSeconds;
    setTimerDuration(durationSeconds);
    setTimer(durationSeconds);
    setTrainingPreferenceSavePending(true);
    trainingPreferenceSaveRef.current?.enqueue(durationSeconds);
    return durationSeconds;
  }, []);

  const syncTrainingState = useCallback(async (force = false): Promise<void> => {
    if (!auth?.authenticated || !timerOwnerKey) return;
    if (!force && trainingMutationGateRef.current.isPending()) return;
    if (!force && trainingSyncPromiseRef.current)
      return trainingSyncPromiseRef.current;
    const ownerKey = timerOwnerKey;
    const requestSequence = ++trainingSyncSequenceRef.current;
    const mutationGeneration = trainingMutationGateRef.current.generation();
    const requestStartedAtMonotonicMs = trainingMonotonicNow();

    const pending = request<unknown>("/api/v1/training/state/sync", {
      method: "POST",
      body: JSON.stringify({
        client_session_id: trainingClientSessionIdRef.current,
      }),
    })
      .then((state) => {
        if (
          trainingHydratedOwnerRef.current === ownerKey &&
          trainingSyncSequenceRef.current === requestSequence &&
          trainingMutationGateRef.current.canApplySync(mutationGeneration)
        )
          applyTrainingState(state, requestStartedAtMonotonicMs);
      })
      .finally(() => {
        if (trainingSyncPromiseRef.current === pending)
          trainingSyncPromiseRef.current = null;
      });
    trainingSyncPromiseRef.current = pending;
    return pending;
  }, [applyTrainingState, auth?.authenticated, timerOwnerKey]);

  const recoverTrainingTimer = useCallback(
    async (error: unknown) => {
      try {
        await syncTrainingState(true);
      } catch {
        // Keep the last server snapshot on screen when reconnection also fails.
      }
      if (error instanceof ApiError && error.status === 409) {
        setMessage("计时器已在其他窗口更新，已重新同步服务器状态。");
        return;
      }
      setMessage(error instanceof Error ? error.message : "训练计时操作失败，请稍后重试。");
    },
    [syncTrainingState],
  );

  const toggleGlobalTimer = async () => {
    if (
      !auth?.authenticated ||
      !trainingStateReady ||
      (timerActionPending && !trainingMutationGateRef.current.isPending())
    )
      return;
    const mutationGeneration = trainingMutationGateRef.current.begin();
    if (mutationGeneration === null) return;
    setTimerActionPending(true);
    const currentTimer = trainingStateRef.current?.timer;
    const currentDisplay = trainingStateRef.current
      ? trainingTimerDisplay(
          trainingStateRef.current,
          trainingStateBaselineMonotonicRef.current,
          trainingMonotonicNow(),
        )
      : null;
    const committedDurationSeconds = timing
      ? timerDurationRef.current
      : commitGlobalTimerMinutes();
    const startsNewDuration = timerDurationDirtyRef.current;
    const action =
      currentTimer?.id &&
      !startsNewDuration &&
      currentTimer.status === "running" &&
      currentDisplay?.running
        ? "pause"
        : currentTimer?.id &&
            !startsNewDuration &&
            currentTimer.remaining_ms > 0 &&
            (currentTimer.status === "paused" ||
              (currentTimer.status === "running" && !currentDisplay?.running))
          ? "resume"
          : "start";
    const requestStartedAtMonotonicMs = trainingMonotonicNow();
    const frozenRemainingSeconds =
      action === "pause" && currentDisplay
        ? Math.ceil(currentDisplay.remainingMs / 1000)
        : undefined;
    if (action === "start") {
      timerDurationRef.current = committedDurationSeconds;
      timerRef.current = committedDurationSeconds;
      setTimerDuration(committedDurationSeconds);
      setTimer(committedDurationSeconds);
    }
    applyOptimisticTrainingState(action);
    try {
      if (action === "pause" && currentTimer?.id) {
        const response = await request<unknown>(`/api/v1/training/sessions/${encodeURIComponent(currentTimer.id)}/pause`, {
          method: "POST",
          body: JSON.stringify({ expected_version: currentTimer.version }),
        });
        applyReconciledTrainingState(
          response,
          "pause",
          requestStartedAtMonotonicMs,
          frozenRemainingSeconds,
        );
      } else if (action === "resume" && currentTimer?.id) {
        const response = await request<unknown>(`/api/v1/training/sessions/${encodeURIComponent(currentTimer.id)}/resume`, {
          method: "POST",
          body: JSON.stringify({ expected_version: currentTimer.version }),
        });
        applyReconciledTrainingState(response, "resume", requestStartedAtMonotonicMs);
      } else {
        if (
          currentTimer?.id &&
          (startsNewDuration ||
            currentTimer.remaining_ms <= 0 ||
            currentDisplay?.remainingMs === 0)
        ) {
          await request(
            `/api/v1/training/sessions/${encodeURIComponent(currentTimer.id)}/reset`,
            {
              method: "POST",
              body: JSON.stringify({ expected_version: currentTimer.version }),
            },
          );
          rotateTrainingClientSession();
        }
        const response = await request<unknown>("/api/v1/training/sessions", {
          method: "POST",
          body: JSON.stringify({
            duration_seconds: committedDurationSeconds,
            client_session_id: trainingClientSessionIdRef.current,
            ...(currentTimer ? { expected_version: currentTimer.version } : {}),
          }),
        });
        applyReconciledTrainingState(response, "start", requestStartedAtMonotonicMs);
        timerDurationDirtyRef.current = false;
      }
    } catch (error) {
      trainingMutationGateRef.current.finish(mutationGeneration);
      try {
        await recoverTrainingTimer(error);
      } finally {
        setTimerActionPending(false);
      }
      return;
    }
    trainingMutationGateRef.current.finish(mutationGeneration);
    setTimerActionPending(false);
  };

  const resetGlobalTimer = async () => {
    if (
      !auth?.authenticated ||
      !trainingStateReady ||
      (timerActionPending && !trainingMutationGateRef.current.isPending())
    )
      return;
    const mutationGeneration = trainingMutationGateRef.current.begin();
    if (mutationGeneration === null) return;
    setTimerActionPending(true);
    const currentTimer = trainingStateRef.current?.timer;
    const requestStartedAtMonotonicMs = trainingMonotonicNow();
    applyOptimisticTrainingState("reset");
    if (!currentTimer?.id) {
      rotateTrainingClientSession();
      try {
        trainingMutationGateRef.current.finish(mutationGeneration);
        await syncTrainingState(true);
      } catch (error) {
        await recoverTrainingTimer(error);
      } finally {
        setTimerActionPending(false);
      }
      return;
    }
    try {
      const response = await request<unknown>(
        `/api/v1/training/sessions/${encodeURIComponent(currentTimer.id)}/reset`,
        {
          method: "POST",
          body: JSON.stringify({ expected_version: currentTimer.version }),
        },
      );
      rotateTrainingClientSession();
      applyReconciledTrainingState(response, "reset", requestStartedAtMonotonicMs);
    } catch (error) {
      trainingMutationGateRef.current.finish(mutationGeneration);
      try {
        await recoverTrainingTimer(error);
      } finally {
        setTimerActionPending(false);
      }
      return;
    }
    trainingMutationGateRef.current.finish(mutationGeneration);
    setTimerActionPending(false);
  };

  const issuePanelId = (issue: Issue) =>
    `issue-${issue.segment_id ?? "full"}-${issue.category}-${issue.source_quote}-${issue.target_quote}`;
  const openIssue = (issue: Issue, anchor?: DOMRect) => {
    if (issue.is_manual || issue.category === "自定义") {
      setTermEditor({
        japanese: "",
        chinese: "",
        category: "当前语境",
        note: "",
        material_id: selectedMaterial?.id,
        segment_quote: "",
        status: "learning",
        term_type: "word",
        tags: [],
      });
      return;
    }
    setActiveIssue(issue);
    setIssuePanels((current) =>
      current.some((item) => issuePanelId(item.issue) === issuePanelId(issue))
        ? current.map((item) =>
            issuePanelId(item.issue) === issuePanelId(issue)
              ? { ...item, anchor: anchor || item.anchor }
              : item,
          )
        : [...current, { issue, anchor }],
    );
  };
  const openTerm = (term: Term) =>
    setTermPanels((current) =>
      current.some((item) => item.id === term.id)
        ? current
        : [...current, term],
    );

  const refresh = async (
    quiet = false,
    expectedMutationVersion?: number,
  ): Promise<boolean> => {
    try {
      const next = await request<Bootstrap>("/api/bootstrap");
      if (
        expectedMutationVersion !== undefined &&
        expectedMutationVersion !== workspaceMutationVersionRef.current
      )
        return false;
      setData(next);
      // A delayed reconciliation must not overwrite a selection the learner
      // changed after the local mutation was already rendered.  Initial and
      // explicit full refreshes retain the original selection repair logic.
      if (expectedMutationVersion === undefined) {
        if (!next.materials.some((item) => item.id === selectedMaterialId))
          setSelectedMaterialId(next.materials[0]?.id ?? "");
        if (!selectedProviders.length)
          setSelectedProviders(
            next.providers
              .filter(
                (item) => item.enabled && item.connection_status === "verified",
              )
              .slice(0, 2)
              .map((item) => item.id),
          );
      }
      if (!quiet) setMessage("本地资料库已就绪");
      return true;
    } catch {
      if (!quiet)
        setMessage("本地 API 尚未启动。界面已加载，启动后端后即可保存与评阅。");
      return false;
    }
  };

  const applyEvaluationResult = async (
    evaluation: Evaluation,
    expectedPracticeScope?: string,
  ) => {
    if (
      expectedPracticeScope &&
      activePracticeScopeRef.current &&
      activePracticeScopeRef.current !== expectedPracticeScope
    ) {
      setMessage("后台评阅已完成；请打开对应材料查看结果。");
      await refresh(true);
      return;
    }
    evaluationUpdateVersionRef.current += 1;
    const transition = nextEvaluationState(latestEvaluation, evaluation);
    setLatestEvaluation(transition.evaluation);
    setLatestEvaluationRun(transition.latestRun);
    setAnnotationMode(transition.annotationMode);
    setPanel("models");
    const carriedCount = evaluation.run.carried_provider_ids?.length ?? 0;
    const failedCount = evaluation.results.filter(
      (result) => result.status === "failed",
    ).length;
    if (!transition.completed) {
      setMessage(
        "本次评阅全部失败，旧的成功评阅仍保留；请在评阅栏查看各模型失败原因。",
      );
    } else if (evaluation.run.carry_status === "snapshot_changed") {
      setMessage(
        "评阅完成；由于译文、参考译文或提示词已经变化，旧模型结果未合并。",
      );
    } else if (carriedCount || failedCount) {
      setMessage(
        `补充评阅完成：保留 ${carriedCount} 个已有成功结果${failedCount ? `，本次仍有 ${failedCount} 个模型失败` : ""}。`,
      );
    } else {
      setMessage("评阅完成：各模型结果已保留，综合报告不会掩盖分歧。");
    }
    await refresh(true);
  };

  useEffect(() => {
    if (!auth?.authenticated) return;
    evaluationResultHandlerRef.current = applyEvaluationResult;
  });

  const queueWorkspaceReconciliation = () => {
    workspaceReconciliationQueuedRef.current = true;
    if (
      workspaceReconciliationTimerRef.current !== null ||
      workspaceReconciliationRunningRef.current
    )
      return;
    workspaceReconciliationTimerRef.current = window.setTimeout(() => {
      workspaceReconciliationTimerRef.current = null;
      const reconcile = async () => {
        workspaceReconciliationRunningRef.current = true;
        workspaceReconciliationQueuedRef.current = false;
        const version = workspaceMutationVersionRef.current;
        await refresh(true, version);
        workspaceReconciliationRunningRef.current = false;
        if (workspaceReconciliationQueuedRef.current)
          queueWorkspaceReconciliation();
      };
      void reconcile();
    }, 600);
  };

  const markWorkspaceChanged = () => {
    workspaceMutationVersionRef.current += 1;
    queueWorkspaceReconciliation();
  };

  const addTrashItem = (item: TrashItem) => {
    trashMutationVersionRef.current += 1;
    setTrashItems((current) => [
      item,
      ...current.filter((currentItem) => trashItemKey(currentItem) !== trashItemKey(item)),
    ]);
  };

  const removeTrashItem = (item: TrashItem) => {
    trashMutationVersionRef.current += 1;
    setTrashItems((current) =>
      current.filter((currentItem) => trashItemKey(currentItem) !== trashItemKey(item)),
    );
  };

  const loadTrash = async (force = false): Promise<void> => {
    if (!force && trashLoaded) return;
    if (trashLoadPromiseRef.current) return trashLoadPromiseRef.current;

    const cacheGeneration = trashCacheGenerationRef.current;
    const mutationVersion = trashMutationVersionRef.current;
    let shouldReload = false;
    let pending: Promise<void> | null = null;
    setTrashLoading(true);
    const run = async () => {
      try {
        const result = await request<{ items: TrashItem[] }>("/api/trash");
        if (cacheGeneration !== trashCacheGenerationRef.current) return;
        if (mutationVersion !== trashMutationVersionRef.current) {
          shouldReload = true;
          return;
        }
        setTrashItems(result.items || []);
        setTrashLoaded(true);
      } catch (error) {
        if (cacheGeneration !== trashCacheGenerationRef.current) return;
        setTrashLoaded(false);
        setMessage(error instanceof Error ? error.message : "读取回收站失败");
      } finally {
        if (trashLoadPromiseRef.current === pending)
          trashLoadPromiseRef.current = null;
        if (cacheGeneration !== trashCacheGenerationRef.current) return;
        setTrashLoading(false);
        if (shouldReload) void loadTrash(true);
      }
    };
    pending = run();
    trashLoadPromiseRef.current = pending;
    return pending;
  };

  const refreshTranslationLibrary = useCallback(async () => {
    setTranslationsSyncing(true);
    try {
      const translations = await request<TranslationRecord[]>(
        "/api/translations",
      );
      setData((current) => ({ ...current, translations }));
    } catch {
      // Keep the last successful library view visible if a background sync fails.
    } finally {
      setTranslationsSyncing(false);
    }
  }, []);

  const updateContentVisibility = async (
    content: PublicContentVisibilityChange,
    published: boolean,
  ) => {
    const resourceType = content.resource_type as PublicContentResourceType;
    const publicResourceId = content.public_resource_id || content.id;
    const visibility = published ? "public" : "private";
    const status = published
      ? "published"
      : resourceType === "sources"
        ? "verified"
        : "draft";
    const updateItems = <
      T extends { id: string; visibility?: string; status?: string },
    >(
      items: T[],
    ) =>
      items.map((item) =>
        item.id === publicResourceId || item.id === content.id
          ? { ...item, visibility, status }
          : item,
      );

    // A publication creates a separate public snapshot rather than changing
    // the submitter's private material. Fetch that one new card so the
    // library updates immediately without reloading the whole workspace.
    if (resourceType === "materials") {
      if (!published) {
        setData((current) => ({
          ...current,
          materials: current.materials.filter(
            (item) => item.id !== publicResourceId,
          ),
        }));
        return;
      }
      try {
        const publicMaterial = await request<Material>(
          `/api/materials/${encodeURIComponent(publicResourceId)}`,
        );
        setData((current) => ({
          ...current,
          materials: [
            ...current.materials.filter(
              (item) => item.id !== publicMaterial.id,
            ),
            publicMaterial,
          ],
        }));
      } catch {
        // The publication itself has succeeded. Fall back to the existing
        // quiet reconciliation only if the targeted card fetch is interrupted.
        void refresh(true);
      }
      return;
    }

    setData((current) => {
      if (resourceType === "translations")
        return {
          ...current,
          translations: updateItems(current.translations),
        };
      if (resourceType === "sources")
        return { ...current, sources: updateItems(current.sources) };
      return {
        ...current,
        materials: current.materials.map((material) => ({
          ...material,
          references: updateItems(material.references),
        })),
      };
    });
  };

  useEffect(() => {
    if (view !== "translations" || !auth?.authenticated) return;
    const handle = window.setTimeout(
      () => void refreshTranslationLibrary(),
      0,
    );
    return () => window.clearTimeout(handle);
  }, [auth?.authenticated, refreshTranslationLibrary, view]);

  const completeAuth = async () => {
    const status = await loadAccountSession();
    resetUserScopedState();
    setAuth(status);
    await refresh(true);
    setTaskCenterReady(true);
    setMessage(
      status.auth_mode === "supabase"
        ? "已登录云端账号，数据按账号隔离保存。"
        : "已登录本地账号，数据按账号隔离保存。",
    );
  };

  const logout = async () => {
    await authController.signOut();
    apiClient.setAccessToken(null);
    apiClient.setCsrfToken(null);
    resetUserScopedState();
    setAuth((current) =>
      current
        ? {
            ...current,
            authenticated: false,
            user: null,
            permissions: ["public.read"],
            csrf_token: null,
            session: null,
          }
        : current,
    );
    setData({
      owner: { id: "", display_name: "", role: "learner" },
      materials: [],
      sources: [],
      providers: [],
      terms: [],
      translations: [],
      reviewItems: [],
      prompts: [],
      subscriptions: [],
      subscriptionItems: [],
    });
  };

  useEffect(() => {
    let active = true;
    const attempt = ++authAttemptRef.current;
    let sessionLoaded = false;
    const loadInitialData = async () => {
      try {
        const status = await loadAccountSession();
        if (!active || attempt !== authAttemptRef.current) return;
        sessionLoaded = true;
        setAuthInitializationError("");
        setAuth(status);
        if (!status.authenticated) {
          setMessage(
            status.auth_mode === "supabase"
              ? "请登录云端账号"
              : status.configured
                ? "请登录本地账号"
                : "请先创建本地 Owner 账号",
          );
          return;
        }
        const next = await request<Bootstrap>("/api/bootstrap");
        if (!active || attempt !== authAttemptRef.current) return;
        setData(next);
        if (next.materials[0]) setSelectedMaterialId(next.materials[0].id);
        setSelectedProviders(
          next.providers
            .filter(
              (item) =>
                item.enabled && item.connection_status === "verified",
            )
            .slice(0, 2)
            .map((item) => item.id),
        );
        setTaskCenterReady(true);
        setMessage("本地资料库已就绪");
      } catch (reason) {
        if (!active || attempt !== authAttemptRef.current) return;
        if (!sessionLoaded) {
          setAuthInitializationError(
            reason instanceof Error && reason.message
              ? reason.message
              : "账号服务暂时无法连接，请稍后重试。",
          );
          return;
        }
        if (active)
          setMessage(
            "本地 API 尚未启动。界面已加载，启动后端后即可保存与评阅。",
          );
      }
    };
    void loadInitialData();
    return () => {
      active = false;
      authController.dispose();
    };
  }, [authRetryKey]);

  useEffect(() => {
    if (!timerRunning) return;
    const tick = () => {
      const state = trainingStateRef.current;
      if (!state) return;
      const display = trainingTimerDisplay(
        state,
        trainingStateBaselineMonotonicRef.current,
        trainingMonotonicNow(),
      );
      const remainingSeconds = Math.ceil(display.remainingMs / 1000);
      timerRef.current = remainingSeconds;
      setTimer(remainingSeconds);
      setTodayTrainingSeconds(display.todayTrainingSeconds);
      if (!display.running) {
        setTimerRunning(false);
        void syncTrainingState().catch(() => undefined);
      }
    };
    tick();
    const handle = window.setInterval(tick, 1000);
    return () => window.clearInterval(handle);
  }, [syncTrainingState, timerRunning]);

  useEffect(() => {
    timerRef.current = timer;
  }, [timer]);

  useEffect(() => {
    timerDurationRef.current = timerDuration;
  }, [timerDuration]);

  useEffect(() => {
    if (!auth?.authenticated || !timerOwnerKey) return;
    if (trainingHydratedOwnerRef.current === timerOwnerKey) return;
    trainingHydratedOwnerRef.current = timerOwnerKey;
    setTrainingStateReady(false);
    let active = true;
    void (async () => {
      const timezone = browserTrainingTimezone();
      if (timezone) {
        try {
          await request("/api/v1/me/training-preferences", {
            method: "PATCH",
            body: JSON.stringify({ timezone }),
          });
        } catch {
          // A failed preference update must not stop timer state hydration.
        }
      }
      try {
        await syncTrainingState();
      } catch (error) {
        if (active)
          setMessage(
            error instanceof Error
              ? `训练计时同步失败：${error.message}`
              : "训练计时同步失败，请稍后重试。",
          );
      }
    })();
    return () => {
      active = false;
    };
  }, [auth?.authenticated, syncTrainingState, timerOwnerKey]);

  useEffect(() => {
    if (
      !auth?.authenticated ||
      !timerOwnerKey ||
      !trainingStateReady ||
      trainingLegacyMigrationOwnerRef.current === timerOwnerKey
    )
      return;
    trainingLegacyMigrationOwnerRef.current = timerOwnerKey;

    let legacyDuration: number | null = null;
    const legacyTimerStorageKey = `catti-global-timer:${timerOwnerKey}`;
    const legacyMigrationMarker = `catti-training-server-migrated:${timerOwnerKey}:v1`;
    try {
      if (window.localStorage.getItem(legacyMigrationMarker)) return;
      const rawLegacySetting = window.localStorage.getItem(legacyTimerStorageKey);
      const saved = JSON.parse(rawLegacySetting || "null") as {
        duration?: number;
      } | null;
      const candidate = Math.round(Number(saved?.duration));
      if (Number.isFinite(candidate) && candidate >= 60)
        legacyDuration = Math.min(240 * 60, candidate);
    } catch {
      // The legacy setting is optional and never controls elapsed training time.
    }
    if (legacyDuration === null) return;

    let active = true;
    void request<{ timer_default_seconds?: number }>(
      "/api/v1/me/training-preferences",
      {
        method: "PATCH",
        body: JSON.stringify({ legacy_timer_default_seconds: legacyDuration }),
      },
    )
      .then((preferences) => {
        if (!active) return;
        timerDefaultSecondsRef.current = Math.max(
          60,
          Number(preferences?.timer_default_seconds) || legacyDuration || 60 * 60,
        );
        window.localStorage.setItem(legacyMigrationMarker, "1");
        window.localStorage.removeItem(legacyTimerStorageKey);
        return syncTrainingState();
      })
      .catch(() => {
        // Keep the server default if legacy migration cannot be persisted.
      });
    return () => {
      active = false;
    };
  }, [
    auth?.authenticated,
    syncTrainingState,
    timerOwnerKey,
    trainingStateReady,
  ]);

  useEffect(() => {
    if (!auth?.authenticated || !timerRunning) return;
    const handle = window.setInterval(() => {
      void syncTrainingState().catch(() => undefined);
    }, 30_000);
    return () => window.clearInterval(handle);
  }, [auth?.authenticated, syncTrainingState, timerRunning]);

  useEffect(() => {
    if (!auth?.authenticated) return;
    const syncWhenActive = () => {
      if (document.visibilityState !== "hidden")
        void syncTrainingState().catch(() => undefined);
    };
    window.addEventListener("focus", syncWhenActive);
    window.addEventListener("online", syncWhenActive);
    document.addEventListener("visibilitychange", syncWhenActive);
    return () => {
      window.removeEventListener("focus", syncWhenActive);
      window.removeEventListener("online", syncWhenActive);
      document.removeEventListener("visibilitychange", syncWhenActive);
    };
  }, [auth?.authenticated, syncTrainingState]);

  useEffect(() => {
    if (view !== "practice" || !practiceMaterialId || !auth?.authenticated)
      return;
    const materialId = practiceMaterialId;
    const revisionId = practiceRevisionId;
    const key = `${materialId}:${revisionId}:${activeTranslationId || "material"}`;
    activePracticeScopeRef.current = key;
    const evaluationUpdateAtLoad = evaluationUpdateVersionRef.current;
    let active = true;
    void Promise.resolve().then(async () => {
      if (!active) return;
      setPracticeLoadedKey("");
      setDraftStatus("idle");
      setDraftError(null);
      setTranslation("");
      setSegmentTranslations({});
      setLatestEvaluation(null);
      setLatestEvaluationRun(null);
      setAnnotationMode(false);
      const localDraft = draftStore?.load<LocalPracticeDraft>("translation", key);
      if (localDraft) {
        setAnswerMode(localDraft.answerMode);
        setTranslation(localDraft.text || "");
        setSegmentTranslations(localDraft.segmentTexts || {});
        setSelectedProviders(
          localDraft.providerIds.filter((id) => verifiedProviderIds.has(id)),
        );
        setDraftStatus("saved");
        setDraftSavedAt(new Date(localDraft.savedAt).toISOString());
        setMessage("已恢复此设备上的草稿，正在同步云端记录…");
      }
      try {
        const state = await request<PracticeState>(
          `/api/materials/${materialId}/practice-state${activeTranslationId ? `?translation_id=${encodeURIComponent(activeTranslationId)}` : ""}`,
        );
        if (!active) return;
        const draft = state.draft;
        const freshestLocalDraft = draftStore?.load<LocalPracticeDraft>(
          "translation",
          key,
        );
        const localIsNewer = Boolean(
          freshestLocalDraft &&
            (!draft ||
              freshestLocalDraft.savedAt >
                Date.parse(draft.updated_at || "1970-01-01T00:00:00.000Z")),
        );
        if (draft && !localIsNewer) {
          setAnswerMode(draft.answer_mode);
          setTranslation(draft.text || "");
          setSegmentTranslations(
            Object.fromEntries(
              decode<{ segment_id: string; text: string }[]>(
                draft.segment_translations_json || "[]",
                [],
              ).map((item) => [item.segment_id, item.text]),
            ),
          );
          setSelectedProviders(
            decode<string[]>(draft.selected_provider_ids || "[]", []).filter(
              (id) =>
                verifiedProviderIds.has(id),
            ),
          );
          setDraftStatus("saved");
          setDraftSavedAt(draft.updated_at || null);
        }
        const evaluationUpdatedWhileLoading =
          evaluationUpdateVersionRef.current !== evaluationUpdateAtLoad;
        if (!evaluationUpdatedWhileLoading) {
          setLatestEvaluation(state.evaluation);
          setLatestEvaluationRun(state.latest_run);
          setAnnotationMode(Boolean(state.evaluation));
        }
        setPracticeContextKey(
          state.context_key ||
            (activeTranslationId
              ? `translation:${activeTranslationId}`
              : "material"),
        );
        saveSequenceRef.current = state.draft?.save_sequence || 0;
        if (state.translation) setActiveTranslationId(state.translation.id);
        setPracticeLoadedKey(key);
        if (evaluationUpdatedWhileLoading) return;
        setMessage(
          localIsNewer
            ? "已恢复此设备草稿，正在同步到云端。"
            : state.draft || state.translation || state.evaluation
            ? "练习记录已恢复。"
            : "已载入材料，可以开始翻译。",
        );
      } catch {
        if (!active) return;
        setPracticeLoadedKey(key);
        setDraftStatus("failed");
        if (evaluationUpdateVersionRef.current !== evaluationUpdateAtLoad) return;
        if (localDraft)
          setMessage("已恢复此设备草稿；云端暂时不可用，网络恢复后会自动同步。");
      }
    });
    return () => {
      active = false;
    };
  }, [
    practiceMaterialId,
    practiceRevisionId,
    activeTranslationId,
    auth?.authenticated,
    draftStore,
    verifiedProviderIds,
    view,
  ]);

  useEffect(() => {
    if (!auth?.authenticated || !draftStore || view !== "practice" || !practiceMaterialId)
      return;
    const scope = `${practiceMaterialId}:${practiceRevisionId}:${activeTranslationId || "material"}`;
    const hasLocalText =
      Boolean(translation.trim()) ||
      Object.values(segmentTranslations).some((text) => Boolean(text.trim()));
    if (practiceLoadedKey !== scope && !hasLocalText) return;
    const handle = window.setTimeout(() => {
      draftStore.save<LocalPracticeDraft>("translation", scope, {
        text: translation,
        segmentTexts: segmentTranslations,
        answerMode,
        providerIds: selectedProviders,
        timerSeconds: timerRef.current,
        savedAt: Date.now(),
      });
    }, 180);
    return () => window.clearTimeout(handle);
  }, [
    activeTranslationId,
    answerMode,
    auth?.authenticated,
    draftStore,
    practiceMaterialId,
    practiceRevisionId,
    practiceLoadedKey,
    segmentTranslations,
    selectedProviders,
    translation,
    view,
  ]);

  useEffect(() => {
    if (view !== "practice" || !practiceMaterialId || !auth?.authenticated)
      return;
    const materialId = practiceMaterialId;
    let active = true;
    void Promise.resolve()
      .then(() => {
        if (!active) return null;
        setReferenceResults([]);
        setReferenceTranslations([]);
        setActiveReferenceId("");
        return request<{
          references: ReferenceTranslation[];
          generation_results: AiReference[];
        }>(`/api/materials/${materialId}/references`);
      })
      .then((result) => {
        if (!active || !result) return;
        const references = result.references || [];
        const generated = result.generation_results || [];
        setReferenceTranslations(references);
        setReferenceResults(generated);
        setActiveReferenceId(references[0]?.id || generated[0]?.id || "");
      })
      .catch((error) => {
        if (active)
          setMessage(
            error instanceof Error ? error.message : "参考译文加载失败",
          );
      });
    return () => {
      active = false;
    };
  }, [
    auth?.user?.id,
    auth?.authenticated,
    practiceMaterialId,
    practiceRevisionId,
    view,
  ]);

  useEffect(() => {
    if (
      !practiceMaterialId ||
      !practiceLoadedKey ||
      practiceLoadedKey !==
        `${practiceMaterialId}:${practiceRevisionId}:${activeTranslationId || "material"}`
    )
      return;
    const handle = window.setTimeout(() => {
      const segmentTranslationsPayload = practiceSegments.map(
        (segment) => ({
          segment_id: segment.id,
          text: segmentTranslations[segment.id] ?? "",
        }),
      );
      const sequence = ++saveSequenceRef.current;
      setDraftStatus("saving");
      saveQueueRef.current = saveQueueRef.current
        .catch(() => undefined)
        .then(() =>
          request<PracticeDraft>(
            `/api/materials/${practiceMaterialId}/practice-draft`,
            {
              method: "PUT",
              body: JSON.stringify({
                answer_mode: answerMode,
                text: translation,
                segment_translations: segmentTranslationsPayload,
                provider_ids: selectedProviders,
                duration_seconds:
                  timerDurationRef.current - timerRef.current,
                timer_seconds: timerRef.current,
                context_key: practiceContextKey,
                translation_record_id: activeTranslationId,
                save_sequence: sequence,
                client_version: "web-v2",
              }),
            },
          ),
        )
        .then((saved) => {
          setDraftStatus("saved");
          setDraftError(null);
          setDraftSavedAt(saved.updated_at || new Date().toISOString());
        })
        .catch((error) => {
          setDraftStatus("failed");
          setDraftError(error instanceof Error ? error.message : "未知错误");
        });
    }, 800);
    return () => window.clearTimeout(handle);
  }, [
    answerMode,
    practiceLoadedKey,
    practiceContextKey,
    activeTranslationId,
    practiceMaterialId,
    practiceRevisionId,
    practiceSegments,
    selectedProviders,
    segmentTranslations,
    translation,
  ]);

  useEffect(() => {
    if (
      !practiceMaterialId ||
      !practiceLoadedKey ||
      practiceLoadedKey !==
        `${practiceMaterialId}:${practiceRevisionId}:${activeTranslationId || "material"}`
    )
      return;
    const persistOnExit = () => {
      const segmentTranslationsPayload = practiceSegments.map(
        (segment) => ({
          segment_id: segment.id,
          text: segmentTranslations[segment.id] ?? "",
        }),
      );
      const sequence = ++saveSequenceRef.current;
      void settleBackgroundRequest(fetch(apiUrl(`/api/materials/${practiceMaterialId}/practice-draft`), {
        method: "PUT",
        credentials: "include",
        keepalive: true,
        headers: {
          "Content-Type": "application/json",
          ...(apiClient.getCsrfToken()
            ? { "X-CSRF-Token": apiClient.getCsrfToken() as string }
            : {}),
        },
        body: JSON.stringify({
          answer_mode: answerMode,
          text: translation,
          segment_translations: segmentTranslationsPayload,
          provider_ids: selectedProviders,
          duration_seconds: timerDurationRef.current - timerRef.current,
          timer_seconds: timerRef.current,
          context_key: practiceContextKey,
          translation_record_id: activeTranslationId,
          save_sequence: sequence,
          client_version: "web-v2-exit",
        }),
      }));
    };
    const onVisibilityChange = () => {
      if (document.visibilityState === "hidden") persistOnExit();
    };
    document.addEventListener("visibilitychange", onVisibilityChange);
    window.addEventListener("pagehide", persistOnExit);
    return () => {
      document.removeEventListener("visibilitychange", onVisibilityChange);
      window.removeEventListener("pagehide", persistOnExit);
    };
  }, [
    answerMode,
    practiceLoadedKey,
    practiceContextKey,
    activeTranslationId,
    practiceMaterialId,
    practiceRevisionId,
    practiceSegments,
    selectedProviders,
    segmentTranslations,
    translation,
  ]);

  if (showPublicTranslationLibrary)
    return (
      <PublicTranslationLibrary
        onBack={() => setShowPublicTranslationLibrary(false)}
      />
    );

  if (!auth) {
    if (authInitializationError)
      return (
        <main className="auth-shell">
          <div className="auth-card">
            <p className="eyebrow">CATTI 日语二笔</p>
            <h1>账号服务暂时不可用</h1>
            <p className="auth-error" role="alert">
              {authInitializationError}
            </p>
            <button
              className="primary-button full"
              type="button"
              onClick={() => {
                setAuthInitializationError("");
                setAuthRetryKey((value) => value + 1);
              }}
            >
              重试认证
            </button>
          </div>
        </main>
      );
    return (
      <main className="auth-shell">
        <div className="auth-card">
          <p className="eyebrow">CATTI 日语二笔</p>
          <h1>正在检查账号…</h1>
          <span className="auth-test-copy">
            云端账号 · 资料库 · 翻译练习 · 复盘中心
          </span>
        </div>
      </main>
    );
  }
  if (!auth.authenticated || !auth.user)
    return (
      <AuthGate
        configured={auth.configured}
        authMode={auth.auth_mode === "supabase" ? "supabase" : "local"}
        onComplete={completeAuth}
        onBrowsePublicTranslations={() => setShowPublicTranslationLibrary(true)}
      />
    );

  const currentUser = auth.user;
  const hasAdminAccess = canOpenAdmin(auth.permissions);
  const canSubmit = canSubmitPublicContent(currentUser.role);

  const openSubmissionComposer = (
    resource_type: ContentSubmissionResourceType,
    resource_id: string,
    initial: ContentSubmissionInitialValues,
  ) => {
    setSubmissionComposer({ resource_type, resource_id, initial });
  };

  const submitPublicContent = async (snapshot: ContentSubmissionSnapshot) => {
    setSubmittingPublicContent(true);
    try {
      await request("/api/v1/submissions", {
        method: "POST",
        body: JSON.stringify({
          resource_type: snapshot.resource_type,
          resource_id: snapshot.resource_id,
          snapshot_override: {
            title: snapshot.title,
            source_text: snapshot.source_text,
            ...(snapshot.resource_type === "material"
              ? { text: snapshot.source_text }
              : {}),
            ...(snapshot.resource_type === "translation"
              ? {
                  text: snapshot.translation_text,
                  translation_text: snapshot.translation_text,
                }
              : {}),
            ...(snapshot.resource_type === "reference"
              ? {
                  text: snapshot.reference_text,
                  reference_text: snapshot.reference_text,
                }
              : {}),
            topic: snapshot.topic,
            category: snapshot.category,
            language_pair: snapshot.language_pair,
            source_label: snapshot.source_label,
          },
        }),
      });
      setSubmissionComposer(null);
      setMessage(`“${snapshot.title}”已提交审核，可在账号中心查看进度。`);
    } catch (error) {
      const message = error instanceof Error ? error.message : "投稿提交失败";
      setMessage(message);
      throw error;
    } finally {
      setSubmittingPublicContent(false);
    }
  };

  const chooseMaterial = (material: Material) => {
    setActiveTranslationId(null);
    setSelectedMaterialId(material.id);
    setSourceDraft(material.current_text);
    setSourceEditing(false);
    setLatestEvaluation(null);
    setIssuePanels([]);
    setMessage("正在加载该材料的草稿、评阅和参考译文…");
    setView("practice");
  };

  const savePracticeDraft = async (announce = true) => {
    if (!selectedMaterial) return;
    const segmentTranslationsPayload = selectedMaterial.segments.map(
      (segment) => ({
        segment_id: segment.id,
        text: segmentTranslations[segment.id] ?? "",
      }),
    );
    setDraftStatus("saving");
    try {
      const sequence = ++saveSequenceRef.current;
      const saved = await request<PracticeDraft>(
        `/api/materials/${selectedMaterial.id}/practice-draft`,
        {
          method: "PUT",
          body: JSON.stringify({
            answer_mode: answerMode,
            text: translation,
            segment_translations: segmentTranslationsPayload,
            provider_ids: selectedProviders,
            duration_seconds: timerDuration - timer,
            timer_seconds: timer,
            context_key: practiceContextKey,
            translation_record_id: activeTranslationId,
            save_sequence: sequence,
            client_version: "web-v2-manual",
          }),
        },
      );
      setDraftStatus("saved");
      setDraftError(null);
      setDraftSavedAt(saved.updated_at || new Date().toISOString());
      if (announce)
        setMessage("练习草稿已保存；下次进入同一原文版本会自动恢复。 ");
    } catch (error) {
      setDraftStatus("failed");
      setDraftError(error instanceof Error ? error.message : "未知错误");
      if (announce)
        setMessage(error instanceof Error ? error.message : "练习草稿保存失败");
    }
  };

  const testProvider = async (provider: Provider) => {
    setBusy(true);
    setMessage(`正在测试 ${provider.label} 的真实 API 连接…`);
    try {
      await request<Provider>(`/api/providers/${provider.id}/test`, {
        method: "POST",
      });
      await refresh(true);
      setMessage(`${provider.label} 已通过连接测试，可用于真实评阅。`);
    } catch (error) {
      await refresh(true);
      setMessage(error instanceof Error ? error.message : "连接测试失败");
    } finally {
      setBusy(false);
    }
  };

  const updateProvider = async (
    provider: Provider,
    payload: Record<string, string | number>,
  ) => {
    setBusy(true);
    try {
      await request<Provider>(`/api/providers/${provider.id}`, {
        method: "PUT",
        body: JSON.stringify(payload),
      });
      await refresh(true);
      setSelectedProviders((current) =>
        current.filter((id) => id !== provider.id),
      );
      setMessage(`已更新 ${provider.label}；请重新测试连接后再用于评阅。`);
    } catch (error) {
      setMessage(error instanceof Error ? error.message : "模型配置更新失败");
    } finally {
      setBusy(false);
    }
  };

  const deleteProvider = async (provider: Provider) => {
    if (
      !window.confirm(
        `删除“${provider.label}”的模型配置吗？已保存的对应 API Key 也会一并移除。`,
      )
    )
      return;
    setBusy(true);
    try {
      await request<{ ok: boolean }>(`/api/providers/${provider.id}`, {
        method: "DELETE",
      });
      setSelectedProviders((current) =>
        current.filter((id) => id !== provider.id),
      );
      await refresh(true);
      setMessage(`已删除 ${provider.label}，其本机 API Key 也已清除。`);
    } catch (error) {
      setMessage(error instanceof Error ? error.message : "删除模型配置失败");
    } finally {
      setBusy(false);
    }
  };

  const rememberPendingExtraction = (
    material: Material,
    draft: ExtractionDraft,
  ): Material => {
    const pending_extraction = {
      id: draft.id,
      status: draft.status,
      extraction_mode: draft.extraction_mode,
      quality_score: draft.quality_score,
      note: draft.note,
      created_at: draft.created_at,
    };
    const materialWithDraft = { ...material, pending_extraction };
    setData((current) => ({
      ...current,
      materials: current.materials.map((item) =>
        item.id === material.id ? { ...item, pending_extraction } : item,
      ),
    }));
    return materialWithDraft;
  };

  const openCalibrationDraft = async (
    material: Material,
    draftId: string,
    signal?: AbortSignal,
  ) => {
    const result = await request<{
      draft: ExtractionDraft;
      blocks: ExtractionBlock[];
    }>(
      `/api/materials/${material.id}/extraction-drafts/${draftId}`,
      { signal },
    );
    const materialWithDraft = rememberPendingExtraction(material, result.draft);
    setCalibration({ material: materialWithDraft, ...result });
  };

  const reprocessMaterial = async (material: Material) => {
    if (pdfCalibrationControllerRef.current) return;
    const readyDraftId =
      material.pending_extraction?.status === "ready"
        ? material.pending_extraction.id
        : "";
    const controller = new AbortController();
    pdfCalibrationControllerRef.current = controller;
    setBusy(true);
    setPdfCalibrationProgress({
      materialId: material.id,
      materialTitle: material.title,
      phase: readyDraftId ? "opening" : "processing",
    });
    setMessage(
      readyDraftId
        ? "正在打开已完成的 PDF 识别草稿…"
        : "正在按页面版面识别 PDF；请勿切换页面…",
    );
    try {
      if (readyDraftId) {
        await openCalibrationDraft(material, readyDraftId, controller.signal);
        setMessage("已重新打开待校准的 PDF 识别草稿。请确认正文块后再保存为新版本。");
        return;
      }

      const result = await request<
        | { draft: ExtractionDraft; blocks: ExtractionBlock[] }
        | QueuedTaskResponse<PdfReprocessTaskResult>
      >(`/api/materials/${material.id}/reprocess?mode=interactive`, {
        method: "POST",
        signal: controller.signal,
      });
      if ("queued" in result && result.queued) {
        // Older deployments describe this as “PDF 重新识别已转入后台”; keep
        // that compatibility wait in this page instead of moving the user to
        // the task center.
        setPdfCalibrationProgress((current) =>
          current?.materialId === material.id
            ? { ...current, phase: "waiting" }
            : current,
        );
        const taskResult = await pollTaskResult<PdfReprocessTaskResult>({
          taskId: result.task.id,
          loadTask: (taskId, signal) =>
            request<PollableTask<PdfReprocessTaskResult>>(
              `/api/v1/tasks/${taskId}`,
              { signal },
            ),
          signal: controller.signal,
        });
        if (taskResult.draft && taskResult.blocks) {
          const materialWithDraft = rememberPendingExtraction(
            material,
            taskResult.draft,
          );
          setCalibration({
            material: materialWithDraft,
            draft: taskResult.draft,
            blocks: taskResult.blocks,
          });
        } else if (taskResult.draft_id) {
          await openCalibrationDraft(
            material,
            taskResult.draft_id,
            controller.signal,
          );
        } else {
          throw new Error("PDF 识别已完成，但未返回可打开的校准草稿。");
        }
      } else {
        const materialWithDraft = rememberPendingExtraction(
          material,
          result.draft,
        );
        setCalibration({ material: materialWithDraft, ...result });
      }
      setMessage("已生成识别草稿。请确认正文块后再保存为新版本。");
    } catch (error) {
      if (!controller.signal.aborted) {
        setMessage(error instanceof Error ? error.message : "PDF 重新识别失败");
      }
    } finally {
      if (pdfCalibrationControllerRef.current === controller) {
        pdfCalibrationControllerRef.current = null;
        setPdfCalibrationProgress(null);
        setBusy(false);
      }
    }
  };

  const applyCalibration = async (
    blocks: ExtractionBlock[],
    unit: "paragraph" | "sentence",
  ) => {
    if (!calibration) return;
    setBusy(true);
    try {
      const material = await request<Material>(
        `/api/materials/${calibration.material.id}/extraction-drafts/${calibration.draft.id}/apply`,
        { method: "POST", body: JSON.stringify({ blocks, unit }) },
      );
      setData((current) => ({
        ...current,
        materials: current.materials.map((item) =>
          item.id === material.id ? material : item,
        ),
      }));
      setSelectedMaterialId(material.id);
      setCalibration(null);
      setMessage("已保存为新的校准版本；旧版和历史评阅仍被保留。");
    } catch (error) {
      setMessage(error instanceof Error ? error.message : "保存校准版本失败");
    } finally {
      setBusy(false);
    }
  };

  const saveSource = async () => {
    if (!selectedMaterial) return;
    setBusy(true);
    try {
      const updated = await request<Material>(
        `/api/materials/${selectedMaterial.id}/revisions`,
        {
          method: "POST",
          body: JSON.stringify({
            text: sourceDraft,
            reason: "练习前人工校正原文",
          }),
        },
      );
      setData((current) => ({
        ...current,
        materials: current.materials.map((item) =>
          item.id === updated.id ? updated : item,
        ),
      }));
      setSourceEditing(false);
      setLatestEvaluation(null);
      setIssuePanels([]);
      setMessage("已保存原文新版本；旧评分会保留，下一次评阅将基于当前版本。 ");
    } catch (error) {
      setMessage(error instanceof Error ? error.message : "保存失败");
    } finally {
      setBusy(false);
    }
  };

  const evaluate = async () => {
    if (!selectedMaterial) return;
    const evaluationPracticeScope = `${selectedMaterial.id}:${selectedMaterial.current_revision_id}:${activeTranslationId || "material"}`;
    const segmentAnswers = selectedMaterial.segments.map((segment) => ({
      segment_id: segment.id,
      text: (segmentTranslations[segment.id] ?? "").trim(),
    }));
    const missingSegments = segmentAnswers.filter((answer) => !answer.text);
    if (answerMode === "full" && !translation.trim()) {
      setMessage("请先完成全文译文，再提交评阅。");
      return;
    }
    if (answerMode === "segment" && missingSegments.length) {
      setMessage(
        `请先完成第 ${selectedMaterial.segments.findIndex((segment) => segment.id === missingSegments[0].segment_id) + 1} 段译文，再提交评阅。`,
      );
      return;
    }
    setBusy(true);
    setMessage(
      answerMode === "segment"
        ? "正在让所选模型逐段对照并给出全文综合评阅…"
        : "正在让所选模型独立评阅全文…",
    );
    let evaluationController: AbortController | null = null;
    try {
      evaluationTaskControllerRef.current?.abort();
      const controller = new AbortController();
      evaluationController = controller;
      evaluationTaskControllerRef.current = controller;
      const response = await request<Evaluation | QueuedTaskResponse>("/api/evaluations", {
        method: "POST",
        signal: controller.signal,
        body: JSON.stringify({
          material_id: selectedMaterial.id,
          text:
            answerMode === "segment"
              ? segmentAnswers.map((answer) => answer.text).join("\n\n")
              : translation,
          duration_seconds: timerDuration - timer,
          provider_ids: selectedProviders,
          answer_mode: answerMode,
          segment_translations: answerMode === "segment" ? segmentAnswers : [],
          translation_record_id: activeTranslationId,
          base_run_id: latestEvaluation?.run.id,
        }),
      });
      if ("queued" in response && response.queued) {
        upsertTaskCenterTask(
          queuedTaskCenterItem(response.task, "evaluation", {
            material_id: selectedMaterial.id,
            translation_record_id: activeTranslationId,
          }),
        );
        setMessage("评阅任务已转入后台，可继续编辑或浏览；完成后会自动显示结果。");
        if (activeEvaluationTaskIdsRef.current.has(response.task.id)) {
          void refreshTaskCenter();
          return;
        }
        activeEvaluationTaskIdsRef.current.add(response.task.id);
        const monitor = new AbortController();
        taskMonitorControllersRef.current.add(monitor);
        void pollTaskResult<Evaluation>({
          taskId: response.task.id,
          loadTask: (taskId, signal) =>
            request<PollableTask<Evaluation>>(`/api/v1/tasks/${taskId}`, {
              signal,
            }),
          signal: monitor.signal,
          onStatus: (task) => {
            upsertTaskCenterTask({
              id: task.id,
              kind: "evaluation",
              status: task.status,
              error: task.error,
              progress: task.progress ?? {
                phase: task.status === "running" ? "processing" : task.status,
                percent: task.status === "running" ? 15 : 0,
              },
            });
            void refreshTaskCenter();
          },
        })
          .then((evaluation) =>
            applyEvaluationResult(evaluation, evaluationPracticeScope),
          )
          .catch((error) => {
            if (
              !monitor.signal.aborted &&
              !(error instanceof TaskPollingError && error.code === "aborted")
            ) {
              setMessage(
                error instanceof Error
                  ? `后台评阅未完成：${error.message}`
                  : "后台评阅未完成，请在任务中心查看状态。",
              );
            }
          })
          .finally(() => {
            taskMonitorControllersRef.current.delete(monitor);
            activeEvaluationTaskIdsRef.current.delete(response.task.id);
            void refreshTaskCenter();
          });
        return;
      }
      const evaluation = response;
      if (evaluationTaskControllerRef.current === controller) {
        evaluationTaskControllerRef.current = null;
      }
      await applyEvaluationResult(evaluation, evaluationPracticeScope);
    } catch (error) {
      setMessage(error instanceof Error ? error.message : "评阅失败");
    } finally {
      if (evaluationTaskControllerRef.current === evaluationController) {
        evaluationTaskControllerRef.current = null;
      }
      setBusy(false);
    }
  };

  const gradeReview = async (
    item: ReviewItem,
    action: "again" | "hard" | "mastered",
  ) => {
    const intervalDays = { again: 1, hard: 3, mastered: 30 }[action];
    const timestamp = new Date().toISOString();
    const nextReviewAt = new Date(
      Date.now() + intervalDays * 24 * 60 * 60 * 1000,
    ).toISOString();
    const optimistic: ReviewItem = {
      ...item,
      status: action === "mastered" ? "mastered" : "learning",
      next_review_at: nextReviewAt,
      events: [
        {
          id: `pending-review-event-${Date.now()}`,
          action,
          previous_status: item.status,
          next_review_at: nextReviewAt,
          created_at: timestamp,
        },
        ...(item.events ?? []),
      ],
      is_syncing: true,
    };
    setData((current) => ({
      ...current,
      reviewItems: current.reviewItems.map((currentItem) =>
        currentItem.id === item.id ? optimistic : currentItem,
      ),
    }));
    setReviewDetail((current) =>
      current?.id === item.id ? optimistic : current,
    );
    setMessage("复习进度已更新，正在同步…");
    try {
      const saved = await request<ReviewItem>(`/api/review-items/${item.id}/grade`, {
        method: "POST",
        body: JSON.stringify({ action }),
      });
      const confirmed = { ...saved, is_syncing: false };
      setData((current) => ({
        ...current,
        reviewItems: current.reviewItems.map((currentItem) =>
          currentItem.id === item.id ? confirmed : currentItem,
        ),
      }));
      setReviewDetail((current) =>
        current?.id === item.id ? confirmed : current,
      );
      setMessage("复习进度已保存。");
    } catch (error) {
      setData((current) => ({
        ...current,
        reviewItems: current.reviewItems.map((currentItem) =>
          currentItem.id === item.id ? item : currentItem,
        ),
      }));
      setReviewDetail((current) => (current?.id === item.id ? item : current));
      setMessage(error instanceof Error ? error.message : "保存复习状态失败");
    }
  };

  const deleteReview = async (item: ReviewItem) => {
    if (!window.confirm(`将复盘项“${item.title}”移入回收站吗？`)) return;
    const originalIndex = data.reviewItems.findIndex(
      (currentItem) => currentItem.id === item.id,
    );
    const previousDetail = reviewDetail;
    setData((current) => ({
      ...current,
      reviewItems: current.reviewItems.filter(
        (currentItem) => currentItem.id !== item.id,
      ),
    }));
    setReviewDetail(null);
    setMessage("复盘项已移入回收站，正在同步…");
    try {
      await request(`/api/review-items/${item.id}`, { method: "DELETE" });
      addTrashItem({
        id: item.id,
        kind: "review",
        name: item.title,
        trashed_at: new Date().toISOString(),
      });
      setMessage("复盘项已移入回收站，可恢复或永久删除。");
    } catch (error) {
      setData((current) => {
        if (current.reviewItems.some((currentItem) => currentItem.id === item.id))
          return current;
        const reviewItems = [...current.reviewItems];
        reviewItems.splice(Math.max(0, originalIndex), 0, item);
        return { ...current, reviewItems };
      });
      setReviewDetail(previousDetail);
      setMessage(error instanceof Error ? error.message : "删除复盘项失败");
    }
  };

  const generateAiReferences = async (synthesize = false) => {
    if (!selectedMaterial || !selectedProviders.length) return;
    setReferenceBusy(true);
    setMessage(
      "正在让所选模型独立生成参考译文并执行数字、专名、否定与漏译自检…",
    );
    try {
      const currentText =
        answerMode === "full"
          ? translation
          : selectedMaterial.segments
              .map((segment) => segmentTranslations[segment.id] || "")
              .join("\n\n");
      const result = await request<{ results: AiReference[] }>(
        "/api/reference-generations",
        {
          method: "POST",
          body: JSON.stringify({
            material_id: selectedMaterial.id,
            provider_ids: selectedProviders,
            input_mode: referenceMode,
            user_translation:
              referenceMode === "use_current_translation" ? currentText : "",
            synthesize,
          }),
        },
      );
      setReferenceResults((current) =>
        dedupeReferences([...(result.results || []), ...current]),
      );
      setActiveReferenceId(result.results?.[0]?.id || "");
      setReferenceWindowOpen(true);
      setPanel("reference");
      setMessage(
        "AI 参考译文已生成；自检警告会明确显示，人工确认前不会进入核验参考库。",
      );
    } catch (error) {
      setMessage(
        error instanceof Error ? error.message : "生成 AI 参考译文失败",
      );
    } finally {
      setReferenceBusy(false);
    }
  };

  const confirmAiReference = async (reference: AiReference) => {
    if (referenceBusy || referenceAction) return;
    setReferenceAction("confirm");
    try {
      const confirmed = await request<ReferenceTranslation>(
        `/api/reference-generations/results/${reference.id}/confirm`,
        { method: "POST" },
      );
      setReferenceTranslations((current) =>
        dedupeReferences([confirmed, ...current]),
      );
      setReferenceResults((current) =>
        current.filter((item) => item.id !== reference.id),
      );
      setData((current) => ({
        ...current,
        materials: current.materials.map((material) =>
          material.id === selectedMaterial?.id
            ? {
                ...material,
                references: dedupeReferences([
                  confirmed,
                  ...material.references,
                ]),
                ai_references: (material.ai_references || []).filter(
                  (item) => item.id !== reference.id,
                ),
              }
            : material,
        ),
      }));
      markWorkspaceChanged();
      setActiveReferenceId(confirmed.id);
      setMessage("已人工确认并加入参考译文库；原模型版本仍保留。");
    } catch (error) {
      setMessage(error instanceof Error ? error.message : "确认参考译文失败");
    } finally {
      setReferenceAction(null);
    }
  };

  const saveReferenceTranslation = async (
    reference: ReferenceTranslation,
    text: string,
    sourceLabel: string,
  ) => {
    try {
      const updated = await request<ReferenceTranslation>(
        `/api/references/${reference.id}`,
        {
          method: "PUT",
          body: JSON.stringify({
            text,
            source_label: sourceLabel,
            reason: "在参考译文工作区人工修订",
          }),
        },
      );
      setReferenceTranslations((current) =>
        current.map((item) => (item.id === updated.id ? updated : item)),
      );
      setData((current) => ({
        ...current,
        materials: current.materials.map((material) => ({
          ...material,
          references: material.references.map((item) =>
            item.id === updated.id ? updated : item,
          ),
        })),
      }));
      markWorkspaceChanged();
      setReferenceEditor(null);
      setMessage(`参考译文已保存为 v${updated.version ?? 1}，旧版本仍保留。`);
    } catch (error) {
      setMessage(error instanceof Error ? error.message : "参考译文保存失败");
    }
  };

  const archiveReferenceTranslation = async (
    reference: ReferenceTranslation,
  ) => {
    if (!window.confirm(`归档参考译文“${reference.source_label}”吗？`)) return;
    if (referenceBusy || referenceAction) return;
    const originalIndex = referenceTranslations.findIndex(
      (item) => item.id === reference.id,
    );
    const previousActiveReferenceId = activeReferenceId;
    const referenceMaterialIds = new Set(
      data.materials
        .filter((material) =>
          material.references.some((item) => item.id === reference.id),
        )
        .map((material) => material.id),
    );
    setReferenceAction("archive");
    setReferenceTranslations((current) =>
      current.filter((item) => item.id !== reference.id),
    );
    setData((current) => ({
      ...current,
      materials: current.materials.map((material) => ({
        ...material,
        references: material.references.filter((item) => item.id !== reference.id),
      })),
    }));
    setActiveReferenceId("");
    setMessage("正在归档参考译文…");
    try {
      await request(`/api/references/${reference.id}`, { method: "DELETE" });
      addTrashItem({
        id: reference.id,
        kind: "reference",
        name: reference.source_label || "参考译文",
        trashed_at: new Date().toISOString(),
      });
      markWorkspaceChanged();
      setActiveReferenceId("");
      setMessage("参考译文已移入回收站。");
    } catch (error) {
      setReferenceTranslations((current) => {
        if (current.some((item) => item.id === reference.id)) return current;
        const references = [...current];
        references.splice(Math.max(0, originalIndex), 0, reference);
        return references;
      });
      setData((current) => ({
        ...current,
        materials: current.materials.map((material) => ({
          ...material,
          references:
            !referenceMaterialIds.has(material.id) ||
            material.references.some((item) => item.id === reference.id)
            ? material.references
            : [reference, ...material.references],
        })),
      }));
      setActiveReferenceId(previousActiveReferenceId);
      setMessage(error instanceof Error ? error.message : "参考译文归档失败");
    } finally {
      setReferenceAction(null);
    }
  };

  const deleteGeneratedReference = async (reference: AiReference) => {
    if (!window.confirm("删除这个尚未确认的模型生成结果吗？")) return;
    if (referenceBusy || referenceAction) return;
    setReferenceAction("delete");
    try {
      await request(`/api/reference-generations/results/${reference.id}`, {
        method: "DELETE",
      });
      setReferenceResults((current) =>
        current.filter((item) => item.id !== reference.id),
      );
      setData((current) => ({
        ...current,
        materials: current.materials.map((material) => ({
          ...material,
          ai_references: (material.ai_references || []).filter(
            (item) => item.id !== reference.id,
          ),
        })),
      }));
      markWorkspaceChanged();
      setActiveReferenceId("");
      setMessage("未确认的模型参考译文已删除。");
    } catch (error) {
      setMessage(error instanceof Error ? error.message : "删除生成结果失败");
    } finally {
      setReferenceAction(null);
    }
  };

  const copyPrompt = async (prompt: Prompt) => {
    try {
      const copied = await request<Prompt>(`/api/prompts/${prompt.id}/copy`, {
        method: "POST",
      });
      await refresh(true);
      setPromptEditor(copied);
      setMessage("已复制为可编辑提示词。");
    } catch (error) {
      setMessage(error instanceof Error ? error.message : "复制提示词失败");
    }
  };
  const savePrompt = async (prompt: Prompt) => {
    try {
      await request(prompt.id === "new" ? "/api/prompts" : `/api/prompts/${prompt.id}`, {
        method: prompt.id === "new" ? "POST" : "PUT",
        body: JSON.stringify({
          name: prompt.name,
          version: prompt.version,
          body: prompt.body,
          purpose: prompt.purpose,
          language_pair: prompt.language_pair,
          is_default: Boolean(prompt.is_default),
          parent_id: prompt.parent_id || null,
          reason: prompt.change_reason?.trim() || undefined,
        }),
      });
      await refresh(true);
      setPromptEditor(null);
      setMessage(
        prompt.scope === "official"
          ? "已创建新的官方提示词版本，旧版保留为历史。"
          : "自定义提示词版本已保存。",
      );
    } catch (error) {
      setMessage(error instanceof Error ? error.message : "提示词保存失败");
    }
  };
  const setDefaultPrompt = async (prompt: Prompt) => {
    try {
      await request(`/api/prompts/${prompt.id}/default`, { method: "POST" });
      await refresh(true);
      setMessage(
        prompt.scope === "official"
          ? "已恢复使用该用途和语言方向的官方提示词。"
          : "已设为该用途和语言方向的个人默认提示词。",
      );
    } catch (error) {
      setMessage(error instanceof Error ? error.message : "设置默认提示词失败");
    }
  };
  const deletePrompt = async (prompt: Prompt) => {
    if (
      !window.confirm(
        `删除自定义提示词“${prompt.name}”吗？历史任务快照仍会保留。`,
      )
    )
      return;
    try {
      await request(`/api/prompts/${prompt.id}`, { method: "DELETE" });
      await refresh(true);
      setPromptEditor(null);
      setMessage("自定义提示词已删除。");
    } catch (error) {
      setMessage(error instanceof Error ? error.message : "删除提示词失败");
    }
  };

  const restoreTrash = async (item: TrashItem) => {
    if (trashPendingAction) return;
    setTrashPendingAction({
      action: "restore",
      itemKey: trashItemKey(item),
    });
    try {
      await request(`/api/trash/${item.kind}/${item.id}/restore`, {
        method: "POST",
      });
      removeTrashItem(item);
      markWorkspaceChanged();
      setMessage(`已恢复“${item.name}”。`);
    } catch (error) {
      setMessage(error instanceof Error ? error.message : "恢复回收站项目失败");
    } finally {
      setTrashPendingAction(null);
    }
  };
  const deleteTrash = async (item: TrashItem) => {
    if (trashPendingAction) return;
    setTrashPendingAction({
      action: "delete",
      itemKey: trashItemKey(item),
    });
    try {
      const dependencies =
        item.kind === "material"
          ? await request<Record<string, number>>(
              `/api/trash/material/${item.id}/dependencies`,
            )
          : null;
      const suffix = dependencies
        ? `关联作答 ${dependencies.attempts}、译文 ${dependencies.translations}、词条 ${dependencies.terms}、复盘 ${dependencies.reviews}。默认保留学习资产并解除关联。`
        : undefined;
      setTrashConfirmation({ action: "delete", item, dependencySummary: suffix });
    } catch (error) {
      setMessage(error instanceof Error ? error.message : "读取项目依赖失败");
    } finally {
      setTrashPendingAction(null);
    }
  };

  const emptyTrash = async () => {
    if (trashPendingAction) return;
    setTrashConfirmation({ action: "empty" });
  };

  const confirmTrashAction = async () => {
    const confirmation = trashConfirmation;
    if (!confirmation || trashPendingAction) return;
    setTrashConfirmation(null);
    if (confirmation.action === "delete") {
      const item = confirmation.item;
      setTrashPendingAction({
        action: "delete",
        itemKey: trashItemKey(item),
      });
      try {
        await request(`/api/trash/${item.kind}/${item.id}`, {
          method: "DELETE",
          body: JSON.stringify({
            delete_attempts: false,
            delete_translations: false,
            delete_terms: false,
            delete_reviews: false,
          }),
        });
        removeTrashItem(item);
        markWorkspaceChanged();
        setMessage("已永久删除；默认保留的学习资产已解除材料关联。");
      } catch (error) {
        setMessage(error instanceof Error ? error.message : "永久删除回收站项目失败");
      } finally {
        setTrashPendingAction(null);
      }
      return;
    }
    const kinds: TrashItem["kind"][] = [
      "translation",
      "reference",
      "term",
      "review",
      "source",
    ];
    setTrashPendingAction({ action: "empty" });
    try {
      await request("/api/trash/empty", {
        method: "POST",
        body: JSON.stringify({ kinds, delete_dependencies: false }),
      });
      const removedKinds = new Set(kinds);
      trashMutationVersionRef.current += 1;
      setTrashItems((current) =>
        current.filter((item) => !removedKinds.has(item.kind)),
      );
      markWorkspaceChanged();
      setMessage("回收站已清理；材料仍需逐项确认永久删除。");
    } catch (error) {
      setMessage(error instanceof Error ? error.message : "清理回收站失败");
    } finally {
      setTrashPendingAction(null);
    }
  };

  const openTermEditor = (draft?: Partial<TermDraft>) => {
    setTermEditor({
      japanese: "",
      chinese: "",
      category: "未分类",
      note: "",
      material_id: selectedMaterial?.id,
      segment_quote: "",
      status: "learning",
      term_type: "word",
      tags: [],
      ...draft,
    });
  };

  const addTermFromIssue = (focusedIssue: Issue) => {
    openTermEditor({
      japanese: focusedIssue.source_quote || "",
      chinese: focusedIssue.suggestion || focusedIssue.target_quote || "",
      category: focusedIssue.category || "评阅问题",
      note: focusedIssue.reason || "",
      material_id: selectedMaterial?.id,
      segment_quote: focusedIssue.source_quote || "",
      issue_json: focusedIssue,
      term_type:
        focusedIssue.source_quote && focusedIssue.source_quote.length > 18
          ? "phrase"
          : "word",
    });
  };

  const saveTerm = async (draft: TermDraft) => {
    setBusy(true);
    const payload = {
      japanese: draft.japanese,
      chinese: draft.chinese,
      category: draft.category || "未分类",
      note: draft.note || "",
      material_id: draft.material_id || null,
      segment_quote: draft.segment_quote || null,
      attempt_id: draft.attempt_id || null,
      issue_json: draft.issue_json || null,
      term_type: draft.term_type || "word",
      tags: draft.tags || [],
      status: draft.status || "learning",
    };
    try {
      const term = await request<Term>(
        draft.id ? `/api/terms/${draft.id}` : "/api/terms",
        { method: draft.id ? "PUT" : "POST", body: JSON.stringify(payload) },
      );
      setData((current) => ({
        ...current,
        terms: draft.id
          ? current.terms.map((item) => (item.id === term.id ? term : item))
          : [term, ...current.terms],
      }));
      setTermPanels((current) =>
        current.map((item) => (item.id === term.id ? term : item)),
      );
      setTermEditor(null);
      setMessage(draft.id ? "词条已更新。" : "词条已录入术语库。 ");
    } catch (error) {
      setMessage(error instanceof Error ? error.message : "词条保存失败");
    } finally {
      setBusy(false);
    }
  };

  const deleteTerm = async (term: Term) => {
    if (
      !window.confirm(
        `删除“${term.japanese}”吗？这会从术语库和后续导出中移除该词条。`,
      )
    )
      return;
    setBusy(true);
    try {
      await request<{ ok: boolean }>(`/api/terms/${term.id}`, {
        method: "DELETE",
      });
      setData((current) => ({
        ...current,
        terms: current.terms.filter((item) => item.id !== term.id),
      }));
      setTermPanels((current) => current.filter((item) => item.id !== term.id));
      addTrashItem({
        id: term.id,
        kind: "term",
        name: term.japanese || term.chinese,
        trashed_at: new Date().toISOString(),
      });
      setMessage("词条已删除。 ");
    } catch (error) {
      setMessage(error instanceof Error ? error.message : "词条删除失败");
    } finally {
      setBusy(false);
    }
  };

  const nav = [
    ["home", "概览", "◈"],
    ["library", "资料库", "▤"],
    ["translations", "译文库", "文"],
    ["practice", "翻译练习", "✎"],
    ["review", "复盘中心", "◎"],
    ["terms", "术语库", "◇"],
    ["settings", "模型与设置", "⚙"],
    ...(hasAdminAccess ? ([['admin', '管理后台', '◇']] as const) : []),
    ["trash", "回收站", "♲"],
  ] as const;
  const interactionLocked = Boolean(pdfCalibrationProgress);
  const workspaceIsSyncing =
    busy ||
    interactionLocked ||
    referenceBusy ||
    Boolean(referenceAction) ||
    trashLoading ||
    Boolean(trashPendingAction);

  return (
    <main className="app-shell" aria-busy={interactionLocked}>
      <aside className="sidebar">
        <div className="brand">
          <span className="brand-glyph">译</span>
          <span>
            <b>译研台</b>
            <small>CATTI 日语二笔</small>
          </span>
        </div>
        <nav aria-label="主导航">
          {nav.map(([id, label, icon]) => (
            <button
              key={id}
              className={`nav-item ${view === id ? "active" : ""}`}
              disabled={interactionLocked}
              onClick={() => {
                if (interactionLocked) return;
                setView(id);
                if (id === "admin") setAdminVisited(true);
                if (id === "trash") void loadTrash();
              }}
            >
              <span>{icon}</span>
              {label}
            </button>
          ))}
        </nav>
        <div className="sidebar-footer">
          <span className="online-dot" />
          本地工作区
          <br />
          <small>单用户 · 云端可迁移</small>
        </div>
      </aside>

      <section className="workspace">
        <header className="topbar">
          <div>
            <p className="eyebrow">本地优先翻译工作台</p>
            <h1>
              {view === "practice"
                ? (selectedMaterial?.title ?? "翻译练习")
                : {
                    home: "今日训练",
                    library: "资料库",
                    translations: "译文库",
                    review: "复盘中心",
                    terms: "术语库",
                    settings: "模型与提示词",
                    admin: "管理员后台",
                    trash: "回收站",
                  }[view]}
            </h1>
          </div>
          <div className="topbar-actions">
            <div className={`global-timer ${timing ? "running" : ""}`}>
              <span className="timer-dot" aria-hidden="true" />
              <b>{prettyTime(timer)}</b>
              <label title="设置本轮训练时长">
                <input
                  type="number"
                  min="1"
                  max="240"
                  value={timerMinutesDraft}
                  disabled={
                    timing ||
                    !trainingStateReady
                  }
                  onFocus={() => {
                    timerMinutesEditingRef.current = true;
                  }}
                  onChange={(event) => {
                    timerMinutesDraftRef.current = event.target.value;
                    setTimerMinutesDraft(event.target.value);
                  }}
                  onBlur={() => {
                    timerMinutesEditingRef.current = false;
                    commitGlobalTimerMinutes();
                  }}
                  onKeyDown={(event) => {
                    if (event.key === "Enter") {
                      commitGlobalTimerMinutes();
                      event.currentTarget.blur();
                    }
                  }}
                  aria-label="计时分钟数"
                />
                分钟
              </label>
              <button
                className="timer-primary"
                type="button"
                onClick={toggleGlobalTimer}
                disabled={
                  !trainingStateReady ||
                  timerActionPending
                }
              >
                {timing ? "暂停" : "开始"}
              </button>
              <button
                type="button"
                onClick={resetGlobalTimer}
                disabled={
                  !trainingStateReady ||
                  timerActionPending
                }
              >
                重置
              </button>
            </div>
            <span
              className={`status-message${workspaceIsSyncing ? " is-pending" : ""}`}
              role="status"
              aria-live="polite"
            >
              {workspaceIsSyncing && <i aria-hidden="true" />}
              {message}
            </span>
            {auth?.authenticated && (
              <TaskCenter
                tasks={taskCenterTasks}
                loading={taskCenterLoading}
                open={taskCenterOpen}
                onToggle={() => setTaskCenterOpen((value) => !value)}
                onRefresh={() => void refreshTaskCenter()}
                onRetry={(task) => void retryTaskCenterTask(task)}
              />
            )}
            <AccountMenu
              session={auth}
              avatarVersion={avatarVersion}
              onOpenAccount={() => setAccountCenterOpen(true)}
              onLogout={logout}
            />
          </div>
        </header>

        {view === "home" && (
          <section className="page-content home-page">
            <div className="hero-card">
              <div>
                <p className="eyebrow">今天的目标</p>
                <h2>用一篇短译文，换一次真正的复盘。</h2>
                <p>
                  从可信材料开始，在限时状态下完成翻译；让不同模型各自审校，再把结论变成你自己的词条与经验。
                </p>
                <button
                  className="primary-button"
                  onClick={() => {
                    if (selectedMaterial) chooseMaterial(selectedMaterial);
                  }}
                >
                  开始今日训练 <span>→</span>
                </button>
              </div>
              <div className="hero-orbit">
                <span>日</span>
                <i>中</i>
                <em>评</em>
              </div>
            </div>
            <div className="metric-grid">
              <Metric
                label="待复习"
                value={String(dueItems.length)}
                note="优先处理主要与严重问题"
                tone="rose"
              />
              <Metric
                label="今日训练"
                value={prettyTime(todayTrainingSeconds)}
                note="每次暂停后自动累计"
                tone="blue"
              />
              <Metric
                label="资料库"
                value={String(data.materials.length)}
                note="私有材料与待审核来源"
                tone="gold"
              />
              <Metric
                label="可用模型"
                value={String(
                  data.providers.filter(
                    (item) =>
                      item.enabled && item.connection_status === "verified",
                  ).length,
                )}
                note="仅显示已测试的真实模型"
                tone="lavender"
              />
            </div>
            <div className="home-columns">
              <section className="surface-card">
                <div className="section-title">
                  <div>
                    <p className="eyebrow">下一步</p>
                    <h2>待复习的问题</h2>
                  </div>
                  <button
                    className="text-button"
                    onClick={() => setView("review")}
                  >
                    打开复盘中心
                  </button>
                </div>
                {dueItems.length ? (
                  dueItems
                    .slice(0, 3)
                    .map((item) => (
                      <ReviewRow
                        item={item}
                        onGrade={gradeReview}
                        onOpen={setReviewDetail}
                        onDelete={deleteReview}
                        key={item.id}
                      />
                    ))
                ) : (
                  <Empty label="还没有待复习项；完成一次评阅后，主要问题会自动进入这里。" />
                )}
              </section>
              <section className="surface-card">
                <div className="section-title">
                  <div>
                    <p className="eyebrow">材料状态</p>
                    <h2>继续练习</h2>
                  </div>
                  <button
                    className="text-button"
                    onClick={() => setView("library")}
                  >
                    查看全部
                  </button>
                </div>
                {data.materials.slice(0, 3).map((item) => (
                  <button
                    className="material-compact"
                    key={item.id}
                    onClick={() => chooseMaterial(item)}
                  >
                    <span className="source-dot">日</span>
                    <span>
                      <b>{item.title}</b>
                      <small>
                        {item.topic} · {item.difficulty} · 原文版本{" "}
                        {item.revision?.version ?? 1}
                      </small>
                    </span>
                    <i>→</i>
                  </button>
                ))}
              </section>
            </div>
          </section>
        )}

        {view === "library" && (
          <section className="page-content">
            <div className="toolbar">
              <div className="filter-group">
                {[
                  ["all", "全部"],
                  ["mine", "我的"],
                  ["public", "公共"],
                  ["reference", "有参考译文"],
                  ["ja-zh", "日译中"],
                  ["zh-ja", "中译日"],
                ].map(([value, label]) => (
                  <button
                    className={`filter ${libraryFilter === value ? "selected" : ""}`}
                    key={value}
                    onClick={() => {
                      setLibraryFilter(value);
                      setLibraryPage(1);
                    }}
                  >
                    {label}
                  </button>
                ))}
              </div>
              <div>
                <select
                  className="time-sort-select"
                  value={librarySort}
                  onChange={(event) => {
                    setLibrarySort(event.target.value as TimeSort);
                    setLibraryPage(1);
                  }}
                  aria-label="按导入时间排序材料"
                >
                  <option value="newest">最新导入优先</option>
                  <option value="oldest">最早导入优先</option>
                </select>
                <input
                  className="library-search"
                  value={libraryQuery}
                  onChange={(event) => {
                    setLibraryQuery(event.target.value);
                    setLibraryPage(1);
                  }}
                  placeholder="搜索标题、主题或来源"
                  aria-label="搜索材料"
                />
                <button
                  className="secondary-button"
                  onClick={() => setShowAddSource((value) => !value)}
                >
                  ＋ 配置来源
                </button>
                <button
                  className="primary-button compact"
                  onClick={() => setShowAddMaterial((value) => !value)}
                >
                  ＋ 导入材料
                </button>
              </div>
            </div>
            {showAddSource && (
              <SourceForm
                onClose={() => setShowAddSource(false)}
                onCreate={async (payload) => {
                  await request("/api/sources", {
                    method: "POST",
                    body: JSON.stringify(payload),
                  });
                  await refresh(true);
                  setShowAddSource(false);
                  setMessage("来源已加入配置清单，默认处于草稿审核状态。 ");
                }}
              />
            )}
            {showAddMaterial && (
              <MaterialForm
                sources={data.sources}
                providers={data.providers}
                onClose={() => setShowAddMaterial(false)}
                onCreate={async (payload) => {
                  const material = await request<Material>("/api/materials", {
                    method: "POST",
                    body: JSON.stringify(payload),
                  });
                  await refresh(true);
                  setShowAddMaterial(false);
                  setSelectedMaterialId(material.id);
                  setMessage("材料已导入私人资料库，可先校正原文后开始训练。 ");
                }}
                onUpload={async (form) => {
                  const material = await formRequest<Material>(
                    "/api/materials/upload",
                    form,
                  );
                  await refresh(true);
                  setShowAddMaterial(false);
                  setSelectedMaterialId(material.id);
                  setMessage(
                    "文件已提取并保存原始副本，可先校正原文后开始训练。 ",
                  );
                }}
                onPreviewUrl={(payload) =>
                  request<WebImportPreview>("/api/materials/import-url/preview", {
                    method: "POST",
                    body: JSON.stringify(payload),
                  })
                }
                onImportUrl={async (payload) => {
                  const material = await request<Material>(
                    "/api/materials/import-url",
                    { method: "POST", body: JSON.stringify(payload) },
                  );
                  await refresh(true);
                  setShowAddMaterial(false);
                  setSelectedMaterialId(material.id);
                  setMessage(
                    "校准后的网页原文、对齐参考译文与原始快照已导入私人资料库。",
                  );
                }}
                onPreviewText={(payload) =>
                  request<TextImportPreview>("/api/materials/import-text/preview", {
                    method: "POST",
                    body: JSON.stringify(payload),
                  })
                }
                onImportText={async (payload) => {
                  const material = await request<Material>(
                    "/api/materials/import-text",
                    { method: "POST", body: JSON.stringify(payload) },
                  );
                  await refresh(true);
                  setShowAddMaterial(false);
                  setSelectedMaterialId(material.id);
                  setMessage("已按确认后的双语段落导入资料库，参考译文已同步保存。 ");
                }}
              />
            )}
            {calibration && (
              <CalibrationPanel
                calibration={calibration}
                busy={busy}
                onClose={() => setCalibration(null)}
                onApply={applyCalibration}
              />
            )}
            <div className="library-layout">
              <div className="library-results">
                <div className="material-list">
                {materialPagination.items.map((item) => (
                  <article
                    className={`material-card ${selectedMaterial?.id === item.id ? "selected" : ""}`}
                    key={item.id}
                  >
                    <div className="material-top">
                      <span className="pill">
                        {item.is_owner === false ? "公共只读" : "我的材料"}
                      </span>
                      <span className={`status status-${item.status}`}>
                        {item.status === "published"
                          ? "已发布"
                          : item.status === "verified"
                            ? "已核验"
                            : "草稿"}
                      </span>
                    </div>
                    <h2>{item.title}</h2>
                    <p>
                      {item.current_text.slice(0, 85)}
                      {item.current_text.length > 85 ? "…" : ""}
                    </p>
                    <div className="metadata">
                      <span>{item.topic}</span>
                      <span>{item.difficulty}</span>
                      <span>{item.language_pair === "zh-ja" ? "中译日" : "日译中"}</span>
                      <span>
                        {item.segments.length} 个翻译段
                      </span>
                    </div>
                    <footer>
                      <span>原文版本 {item.revision?.version ?? 1}</span>
                      <span>
                        {item.can_edit !== false && (
                          <>
                            <button
                              className="text-button"
                              onClick={() =>
                                setMaterialEditor({
                                  id: item.id,
                                  title: item.title,
                                  source_id: item.source_id || "",
                                  source_url: item.source_url || "",
                                  topic: item.topic || "未分类",
                                  difficulty: item.difficulty || "二级",
                                  catti_type: item.catti_type || "日译中",
                                  language_pair: item.language_pair || "ja-zh",
                                })
                              }
                            >
                              编辑
                            </button>
                            <button
                              className="text-button danger-text"
                              disabled={busy}
                              onClick={() => void deleteMaterial(item)}
                            >
                              归档
                            </button>
                          </>
                        )}
                        {canSubmit &&
                          item.is_owner !== false &&
                          item.can_edit !== false &&
                          item.visibility !== "public" && (
                            <button
                              className="text-button"
                              disabled={busy}
                              onClick={() =>
                                openSubmissionComposer("material", item.id, {
                                  title: item.title,
                                  source_text: item.current_text,
                                  topic: item.topic,
                                  category: item.topic,
                                  language_pair: item.language_pair,
                                  source_label: item.source_name || "资料库投稿",
                                })
                              }
                            >
                              投稿公共库
                            </button>
                          )}
                        <button
                          className="text-button"
                          disabled={busy || interactionLocked || item.can_edit === false}
                          onClick={() => reprocessMaterial(item)}
                        >
                          {item.pending_extraction?.status === "ready"
                            ? "继续校准 PDF"
                            : "校准 PDF"}
                        </button>
                        <button
                          className="text-button"
                          onClick={() => chooseMaterial(item)}
                        >
                          进入练习 →
                        </button>
                      </span>
                    </footer>
                  </article>
                ))}
                {!filteredMaterials.length && (
                  <Empty label="当前筛选条件下没有材料。" />
                )}
                </div>
                <Pagination
                  page={materialPagination.page}
                  total={filteredMaterials.length}
                  pageSize={8}
                  label="资料库"
                  onPageChange={setLibraryPage}
                />
              </div>
              <aside className="source-registry">
                <div className="section-title">
                  <div>
                    <p className="eyebrow">前期配置</p>
                    <h2>来源注册表</h2>
                  </div>
                  <span className="count-chip">{data.sources.length}</span>
                </div>
                {data.sources.map((source) => (
                  <div className="source-card" key={source.id}>
                    <div>
                      <b>{source.name}</b>
                      <small>
                        {source.kind} · 可信等级 {source.trust_level}
                      </small>
                    </div>
                    <span className={`rights rights-${source.rights_status}`}>
                      {source.rights_status === "approved"
                        ? "已核验"
                        : "需审核"}
                    </span>
                    <div className="source-card-actions">
                      <button className="text-button" onClick={() => setSourceEditor({ ...source })}>编辑</button>
                      <button className="text-button danger-text" disabled={busy} onClick={() => void deleteSource(source)}>归档</button>
                    </div>
                  </div>
                ))}
                <p className="registry-note">
                  公共发布前需由管理员核验来源、抓取规则与发布范围；用户导入材料默认保持私有。
                </p>
              </aside>
            </div>
          </section>
        )}

        {view === "translations" && (
          <TranslationLibraryPage
            translations={data.translations ?? []}
            materials={data.materials}
            busy={busy}
            syncing={translationsSyncing}
            canSubmit={canSubmit}
            onAdd={() =>
              setTranslationEditor({
                title: "",
                text: "",
                category: "未分类",
                tags: [],
                material_id: null,
                revision_id: null,
                attempt_id: null,
                source_label: "手动录入译文",
                answer_mode: "full",
                segment_translations_json: "[]",
              })
            }
            onEdit={(translationRecord) =>
              setTranslationEditor({
                ...translationRecord,
                tags: decode<string[]>(translationRecord.tags_json || "[]", []),
              })
            }
            onDelete={deleteTranslationRecord}
            onSubmit={(translationRecord) => {
              const linkedMaterial = data.materials.find(
                (material) => material.id === translationRecord.material_id,
              );
              openSubmissionComposer("translation", translationRecord.id, {
                title: translationRecord.title,
                source_text:
                  translationRecord.source_snapshot ||
                  linkedMaterial?.current_text ||
                  "",
                translation_text: translationRecord.text,
                topic: linkedMaterial?.topic || translationRecord.category,
                category: translationRecord.category,
                language_pair: linkedMaterial?.language_pair || "ja-zh",
                source_label:
                  translationRecord.source_label || "译文库投稿",
              });
            }}
            onOpenPractice={(translationRecord) => {
              if (translationRecord.material_id) {
                setActiveTranslationId(translationRecord.id);
                setSelectedMaterialId(translationRecord.material_id);
                setSourceDraft(
                  data.materials.find(
                    (material) => material.id === translationRecord.material_id,
                  )?.current_text || "",
                );
                setView("practice");
              }
            }}
            onOpenDetail={setTranslationDetail}
            onBrowsePublic={() => setShowPublicTranslationLibrary(true)}
          />
        )}

        {view === "practice" && (
          <section className="practice-shell">
            <div className="practice-toolbar">
              <div className="crumb">
                {activeTranslationId ? "译文库" : "资料库"} <span>›</span>{" "}
                {selectedMaterial?.title ?? "请选择材料"}
              </div>
              <div className="practice-toolbar-actions">
                <button
                  className={`draft-save-button ${draftStatus}`}
                  disabled={!selectedMaterial || draftStatus === "saving"}
                  onClick={() => void savePracticeDraft()}
                >
                  {draftStatus === "saving"
                    ? "保存中…"
                    : draftStatus === "saved"
                      ? `已保存${draftSavedAt ? ` ${new Date(draftSavedAt).toLocaleTimeString("zh-CN", { hour: "2-digit", minute: "2-digit" })}` : ""}`
                      : draftStatus === "failed"
                        ? `保存失败：${draftError || "请重试"}`
                        : "保存草稿"}
                </button>
                <button
                  className="secondary-button compact"
                  disabled={!selectedMaterial}
                  onClick={saveCurrentTranslationToLibrary}
                >
                  {activeTranslationId ? "更新译文库" : "存入译文库"}
                </button>
              </div>
            </div>
            {selectedMaterial ? (
              <div className="practice-layout">
                <article className="editor-panel source-panel">
                  <header>
                    <div>
                      <p className="eyebrow">
                        {selectedMaterial.language_pair === "zh-ja"
                          ? "中文原文"
                          : "日文原文"}
                      </p>
                      <h2>
                        {answerMode === "segment"
                          ? "按段原文与上下文"
                          : "全文原文与上下文"}
                      </h2>
                    </div>
                    <div>
                      <span className="version-tag">
                        v{selectedMaterial.revision?.version ?? 1}
                      </span>
                      <button
                        className="text-button"
                        onClick={() => {
                          if (!sourceEditing)
                            setSourceDraft(selectedMaterial.current_text);
                          setSourceEditing((value) => !value);
                        }}
                      >
                        {sourceEditing ? "取消编辑" : "编辑原文"}
                      </button>
                    </div>
                  </header>
                  {sourceEditing ? (
                    <>
                      <textarea
                        className="source-editor"
                        value={sourceDraft}
                        onChange={(event) => setSourceDraft(event.target.value)}
                        aria-label="编辑原文"
                      />
                      <div className="editor-note">
                        保存会创建新的原文版本；已有评阅保留并标记为过期。
                      </div>
                      <button
                        className="secondary-button"
                        disabled={busy}
                        onClick={saveSource}
                      >
                        保存原文
                      </button>
                    </>
                  ) : answerMode === "full" ? (
                    <div className="full-source">
                      <HighlightedText
                        text={selectedMaterial.current_text}
                        issues={latestIssues}
                        side="source"
                        enabled={showHighlights}
                        activeIssue={activeIssue}
                        onHover={setActiveIssue}
                        onIssue={openIssue}
                      />
                    </div>
                  ) : (
                    <div className="segment-source">
                      {selectedMaterial.segments.length ? (
                        selectedMaterial.segments.map((segment, index) => (
                          <div
                            className={`source-segment ${activeSegmentId === segment.id ? "linked-segment-active" : ""}`}
                            key={segment.id}
                            onMouseEnter={() => setActiveSegmentId(segment.id)}
                            onMouseLeave={() => setActiveSegmentId(null)}
                          >
                            <span>第 {index + 1} 段</span>
                            <HighlightedText
                              text={segment.text}
                              issues={latestIssues.filter(
                                (issue) =>
                                  !issue.segment_id ||
                                  issue.segment_id === segment.id,
                              )}
                              side="source"
                              enabled={showHighlights}
                              activeIssue={activeIssue}
                              onHover={setActiveIssue}
                              onIssue={openIssue}
                            />
                          </div>
                        ))
                      ) : (
                        <HighlightedText
                          text={selectedMaterial.current_text}
                          issues={latestIssues}
                          side="source"
                          enabled={showHighlights}
                          activeIssue={activeIssue}
                          onHover={setActiveIssue}
                          onIssue={openIssue}
                        />
                      )}
                    </div>
                  )}
                  <footer className="document-footer">
                    <span>
                      来源：
                      {selectedMaterial.source_name ||
                        data.sources.find(
                          (item) => item.id === selectedMaterial.source_id,
                        )?.name ||
                        "手动导入"}
                    </span>
                    <span>
                      {selectedMaterial.status === "verified"
                        ? "已人工核验"
                        : "待核验"}
                    </span>
                  </footer>
                </article>
                <article className="editor-panel target-panel">
                  <header>
                    <div>
                      <p className="eyebrow">你的译文</p>
                      <h2>
                        {annotationMode
                          ? "评阅批注视图"
                          : answerMode === "segment"
                            ? "逐段作答"
                            : "全文作答"}
                      </h2>
                    </div>
                    <div className="model-selector">
                      {data.providers
                        .filter(
                          (item) =>
                            item.enabled &&
                            item.connection_status === "verified",
                        )
                        .map((provider) => (
                          <label key={provider.id}>
                            <input
                              type="checkbox"
                              checked={selectedProviders.includes(provider.id)}
                              onChange={() =>
                                setSelectedProviders((current) =>
                                  current.includes(provider.id)
                                    ? current.filter((id) => id !== provider.id)
                                    : [...current, provider.id],
                                )
                              }
                            />
                            {provider.label}
                          </label>
                        ))}
                      {!data.providers.some(
                        (item) =>
                          item.enabled && item.connection_status === "verified",
                      ) && (
                        <button
                          className="text-button"
                          onClick={() => setView("settings")}
                        >
                          先配置并测试真实模型
                        </button>
                      )}
                    </div>
                  </header>
                  <div
                    className="answer-mode-switch"
                    role="tablist"
                    aria-label="作答方式"
                  >
                    <button
                      type="button"
                      disabled={annotationMode}
                      className={answerMode === "full" ? "active" : ""}
                      onClick={() => setAnswerMode("full")}
                    >
                      全文显示 · 整体翻译
                    </button>
                    <button
                      type="button"
                      disabled={annotationMode}
                      className={answerMode === "segment" ? "active" : ""}
                      onClick={() => setAnswerMode("segment")}
                    >
                      分段显示 · 分段作答
                    </button>
                  </div>
                  {annotationMode ? (
                    <div className="translation-annotation">
                      {answerMode === "full" ? (
                        <HighlightedText
                          text={translation}
                          issues={latestIssues}
                          side="target"
                          enabled={showHighlights}
                          activeIssue={activeIssue}
                          onHover={setActiveIssue}
                          onIssue={openIssue}
                        />
                      ) : (
                        selectedMaterial.segments.map((segment, index) => {
                          const issues = latestIssues.filter(
                            (issue) => issue.segment_id === segment.id,
                          );
                          return (
                            <section
                              className={`annotated-segment ${activeSegmentId === segment.id ? "linked-segment-active" : ""}`}
                              key={segment.id}
                              onMouseEnter={() => setActiveSegmentId(segment.id)}
                              onMouseLeave={() => setActiveSegmentId(null)}
                            >
                              <b>第 {index + 1} 段译文</b>
                              <HighlightedText
                                text={segmentTranslations[segment.id] || ""}
                                issues={issues}
                                side="target"
                                enabled={showHighlights}
                                activeIssue={activeIssue}
                                onHover={setActiveIssue}
                                onIssue={openIssue}
                              />
                            </section>
                          );
                        })
                      )}
                      <button
                        className="secondary-button"
                        onClick={() => {
                          setAnnotationMode(false);
                          setActiveIssue(null);
                          setMessage(
                            "已生成可继续修改的草稿；旧评阅保持冻结并可随时查看。",
                          );
                        }}
                      >
                        继续修改
                      </button>
                    </div>
                  ) : answerMode === "full" ? (
                    <textarea
                      className="translation-editor"
                      value={translation}
                      onChange={(event) => setTranslation(event.target.value)}
                      placeholder={`在这里完成${selectedMaterial.language_pair === "zh-ja" ? "中译日" : "日译中"}…`}
                      aria-label="全文译文编辑器"
                    />
                  ) : (
                    <div className="segment-answer-list">
                      {selectedMaterial.segments.map((segment, index) => (
                        <label
                          className={`segment-answer ${activeSegmentId === segment.id ? "linked-segment-active" : ""}`}
                          key={segment.id}
                          onMouseEnter={() => setActiveSegmentId(segment.id)}
                          onMouseLeave={() => setActiveSegmentId(null)}
                        >
                          <span>
                            <b>第 {index + 1} 段译文</b>
                          </span>
                          <textarea
                            value={segmentTranslations[segment.id] ?? ""}
                            onChange={(event) =>
                              setSegmentTranslations((current) => ({
                                ...current,
                                [segment.id]: event.target.value,
                              }))
                            }
                            placeholder={`翻译第 ${index + 1} 段…`}
                            aria-label={`第 ${index + 1} 段译文`}
                          />
                        </label>
                      ))}
                    </div>
                  )}
                  <div className="editor-actions">
                    <span>
                      {answerMode === "full"
                        ? `${translation.length} 字`
                        : `已完成 ${selectedMaterial.segments.filter((segment) => (segmentTranslations[segment.id] ?? "").trim()).length}/${selectedMaterial.segments.length} 段`}
                    </span>
                    <div>
                      <button
                        className={`highlight-toggle ${showHighlights ? "on" : ""}`}
                        onClick={() => setShowHighlights((value) => !value)}
                      >
                        {showHighlights ? "隐藏评级" : "显示评级"}
                      </button>
                      <button
                        className="primary-button"
                        disabled={
                          busy ||
                          evaluationInProgress ||
                          selectedProviders.length === 0
                        }
                        onClick={evaluate}
                      >
                        {busy || evaluationInProgress
                          ? "评阅中…"
                          : selectedProviders.length
                            ? latestEvaluation && retainedSuccessfulModelCount
                              ? `补评 ${selectedProviders.length} 个模型 · 保留 ${retainedSuccessfulModelCount} 个`
                              : `${latestEvaluation ? "重新" : ""}交给 ${selectedProviders.length} 个真实模型评阅`
                            : "请选择已验证模型"}
                      </button>
                    </div>
                  </div>
                  {evaluationInProgress && (
                    <p className="background-evaluation-status" role="status">
                      后台评阅中 · {evaluationProgressLabel}
                    </p>
                  )}
                  <p className="answer-mode-note">
                    {answerMode === "segment"
                      ? "分段模式逐段对应原文；每段可独立保存，评阅后双栏同步高亮。"
                      : "全文模式按完整译文的连贯性、衔接与整体表达进行评阅。"}
                  </p>
                </article>
                <aside className="review-panel">
                  <div className="panel-tabs">
                    {(["models", "reference", "terms"] as Panel[]).map(
                      (item) => (
                        <button
                          key={item}
                          className={panel === item ? "active" : ""}
                          onClick={() => setPanel(item)}
                        >
                          {item === "models"
                            ? "评阅"
                            : item === "reference"
                              ? "参考"
                              : "术语"}
                        </button>
                      ),
                    )}
                  </div>
                  {panel === "models" && (
                    <>
                      {latestFailedResults.length > 0 && (
                        <div className="evaluation-failure">
                          <b>
                            {latestEvaluationRun?.report.status === "failed"
                              ? "最近一次评阅未成功"
                              : "部分模型评阅未成功"}
                          </b>
                          <p>
                            {latestEvaluationRun?.report.status === "failed"
                              ? "旧的成功报告仍在下方保留。"
                              : "其他成功模型结果及综合报告仍会保留。"}
                          </p>
                          {latestFailedResults.map((result) => (
                            <small key={result.id}>
                              {result.provider_label}：{result.summary || "模型调用失败"}
                            </small>
                          ))}
                        </div>
                      )}
                      <ModelPanel
                        evaluation={latestEvaluation}
                        onFocus={openIssue}
                        onHover={setActiveIssue}
                        onOpenDetails={setModelDetail}
                      />
                    </>
                  )}
                  {panel === "reference" && (
                    <div className="reference-panel">
                      <div className="reference-generator">
                        <b>生成 AI 参考译文</b>
                        <label>
                          <input
                            type="radio"
                            checked={referenceMode === "blind"}
                            onChange={() => setReferenceMode("blind")}
                          />
                          盲译（不看你的译文）
                        </label>
                        <label>
                          <input
                            type="radio"
                            checked={
                              referenceMode === "use_current_translation"
                            }
                            onChange={() =>
                              setReferenceMode("use_current_translation")
                            }
                          />
                          参考当前译文
                        </label>
                        <div>
                          <button
                            className="secondary-button compact"
                            disabled={
                              referenceBusy || !selectedProviders.length
                            }
                            onClick={() => void generateAiReferences(false)}
                          >
                            生成独立版本
                          </button>
                          <button
                            className="secondary-button compact"
                            disabled={
                              referenceBusy || selectedProviders.length < 2
                            }
                            onClick={() => void generateAiReferences(true)}
                          >
                            生成并综合
                          </button>
                        </div>
                        <small>
                          均标记为“待人工确认”，不能保证绝对零错误。
                        </small>
                      </div>
                      <button
                        className="secondary-button full reference-workspace-button"
                        onClick={() => setReferenceWindowOpen(true)}
                      >
                        打开参考译文工作区
                        <span>{referenceWorkspaceItems.length}</span>
                      </button>
                      <p className="form-note">
                        参考译文在独立窗口按段显示，并与原文、个人译文联动；不会挤压练习栏。
                      </p>
                    </div>
                  )}
                  {panel === "terms" && (
                    <div className="term-list">
                      {data.terms
                        .filter(
                          (term) =>
                            term.material_id === selectedMaterial.id,
                        )
                        .map((term) => (
                          <button
                            className="term-row"
                            key={term.id}
                            onClick={() => openTerm(term)}
                          >
                            <span>{term.japanese}</span>
                            <b>{term.chinese}</b>
                            <small>{term.category}</small>
                          </button>
                        ))}
                      <button
                        className="add-inline"
                        onClick={() =>
                          openIssue({
                            severity: "minor",
                            category: "自定义",
                            source_quote: "",
                            target_quote: "",
                            reason: "",
                            suggestion: "",
                            confidence: 0.5,
                          })
                        }
                      >
                        ＋ 从当前语境录入词条
                      </button>
                    </div>
                  )}
                </aside>
              </div>
            ) : (
              <Empty label="请先在资料库导入一份材料。" />
            )}
            {latestEvaluation && (
              <Report evaluation={latestEvaluation} languagePair={selectedMaterial.language_pair} onFocus={openIssue} onHover={setActiveIssue} />
            )}
          </section>
        )}

        {view === "review" && (
          <section className="page-content review-page">
            <div className="review-heading">
              <div>
                <p className="eyebrow">把模型建议变成你的语言资产</p>
                <h2>复盘队列</h2>
              </div>
              <div className="review-filters">
                <button
                  className={`filter ${reviewScope === "due" ? "selected" : ""}`}
                  onClick={() => {
                    setReviewScope("due");
                    setReviewPage(1);
                  }}
                >
                  待复习 {dueItems.length}
                </button>
                <button
                  className={`filter ${reviewScope === "learning" ? "selected" : ""}`}
                  onClick={() => {
                    setReviewScope("learning");
                    setReviewPage(1);
                  }}
                >
                  学习中
                </button>
                <button
                  className={`filter ${reviewScope === "mastered" ? "selected" : ""}`}
                  onClick={() => {
                    setReviewScope("mastered");
                    setReviewPage(1);
                  }}
                >
                  已掌握
                </button>
                <button
                  className={`filter ${reviewScope === "history" ? "selected" : ""}`}
                  onClick={() => {
                    setReviewScope("history");
                    setReviewPage(1);
                  }}
                >
                  复习历史
                </button>
              </div>
            </div>
            <ReviewOverview summary={reviewSummary} categories={reviewCategories} selectedCategory={reviewCategory} onSelectCategory={(category) => {
              setReviewCategory(category);
              setReviewPage(1);
            }} />
            <div className="review-grid">
              <section className="surface-card">
                <div className="section-title">
                  <div>
                    <p className="eyebrow">间隔复习</p>
                    <h2>
                      {reviewScope === "due"
                        ? "下一轮该看什么"
                        : reviewScope === "learning"
                          ? "正在巩固"
                          : reviewScope === "mastered"
                            ? "已掌握条目"
                            : "每次操作都有记录"}
                    </h2>
                  </div>
                  <span className="count-chip">{reviewItems.length}</span>
                </div>
                {reviewItems.length ? (
                  reviewPagination.items.map((item) => (
                    <ReviewRow
                      item={item}
                      onGrade={gradeReview}
                      onOpen={setReviewDetail}
                      onDelete={deleteReview}
                      key={item.id}
                    />
                  ))
                ) : (
                  <Empty label="这个分组暂时没有复习项。完成真实模型评阅后，主要和严重问题会自动生成一张可追溯的复习卡。" />
                )}
                <Pagination
                  page={reviewPagination.page}
                  total={reviewItems.length}
                  pageSize={6}
                  label="复盘条目"
                  onPageChange={setReviewPage}
                />
              </section>
              <section className="surface-card">
                <div className="section-title">
                  <div>
                    <p className="eyebrow">个人术语库</p>
                    <h2>词条与语境</h2>
                  </div>
                  <div>
                    <button
                      className="text-button"
                      disabled={busy}
                      onClick={() => void exportTermsToAnki()}
                    >
                      导出 Anki
                    </button>
                    <button
                      className="text-button"
                      onClick={() => setView("practice")}
                    >
                      从练习录入
                    </button>
                  </div>
                </div>
                {reviewTermPagination.items.map((term) => (
                  <button
                    className="term-card"
                    key={term.id}
                    onClick={() => openTerm(term)}
                  >
                    <span className="term-ja">{term.japanese}</span>
                    <b>{term.chinese}</b>
                    <small>{term.note || "未添加笔记"}</small>
                    <i>查看语境 →</i>
                  </button>
                ))}
                <Pagination
                  page={reviewTermPagination.page}
                  total={data.terms.length}
                  pageSize={6}
                  label="个人术语库"
                  onPageChange={setReviewTermPage}
                />
              </section>
            </div>
          </section>
        )}

        {view === "settings" && (
          <section className="page-content settings-page">
            <div className="settings-intro">
              <p className="eyebrow">真实模型，真实失败提示</p>
              <h2>模型、密钥与评阅预设</h2>
              <p>
                API Key 只会保存到受保护的密钥存储中，不会返回浏览器。新配置必须先通过“测试连接”，才能参与评阅；失败时不会制造评分或建议。
              </p>
            </div>
            <section className="surface-card">
              <div className="section-title">
                <div>
                  <p className="eyebrow">API Profiles</p>
                  <h2>真实模型配置</h2>
                </div>
                <button
                  type="button"
                  className="secondary-button"
                  onClick={() => setShowAddProvider((value) => !value)}
                >
                  ＋ 添加模型
                </button>
              </div>
              {showAddProvider && (
                <ProviderForm
                  draftStore={draftStore}
                  onClose={() => setShowAddProvider(false)}
                  onCreate={async (payload) => {
                    await request("/api/providers", {
                      method: "POST",
                      body: JSON.stringify(payload),
                    });
                    await refresh(true);
                    setShowAddProvider(false);
                    setMessage(
                      auth.auth_mode === "supabase"
                        ? "模型配置已加密保存到云端；请先点击测试连接。"
                        : "模型配置已保存；请先点击测试连接。",
                    );
                  }}
                />
              )}
              {data.providers.length ? (
                data.providers.map((provider) => (
                  <div className="provider-row" key={provider.id}>
                    <div className="provider-logo">
                      {provider.label.slice(0, 1)}
                    </div>
                    <div>
                      <b>{provider.label}</b>
                      <small>
                        {provider.model} · {provider.base_url}
                      </small>
                      {provider.last_error && (
                        <small className="provider-error">
                          {provider.last_error}
                        </small>
                      )}
                    </div>
                    <div className="provider-actions">
                      <span
                        className={`provider-status status-${provider.connection_status}`}
                      >
                        {provider.connection_status === "verified"
                          ? "已通过测试"
                          : provider.connection_status === "failed"
                            ? "连接失败"
                            : "待测试"}
                      </span>
                      <button
                        className="secondary-button"
                        disabled={busy}
                        onClick={() => testProvider(provider)}
                      >
                        测试连接
                      </button>
                    </div>
                  </div>
                ))
              ) : (
                <Empty label="尚未配置真实模型。添加 OpenAI 或 DeepSeek 的 API Key 后，先完成连接测试。" />
              )}
            </section>
            <section className="surface-card prompt-section">
              <div className="section-title">
                <div>
                  <p className="eyebrow">版本化提示词</p>
                  <h2>CATTI 评阅预设</h2>
                </div>
                <button
                  className="secondary-button compact"
                  onClick={() =>
                    setPromptEditor({
                      id: "new",
                      name: "我的提示词",
                      version: "v1.0",
                      body: "请在这里填写至少二十个字符的完整任务要求、输入规则和输出格式。",
                      is_system: 0,
                      purpose: "review",
                      parent_id: null,
                      is_default: 0,
                      scope: "custom",
                      language_pair: "ja-zh",
                      status: "current",
                      supersedes_id: null,
                    })
                  }
                >
                  ＋ 新建自定义提示词
                </button>
              </div>
              <p className="form-note">
                每种用途和语言方向只会实际使用一个提示词。个人默认优先于官方默认；评阅提示词只用于译文评阅，参考译文提示词只用于生成 AI 参考译文。
              </p>
              {data.prompts.map((prompt) => (
                <article className="prompt-card" key={prompt.id}>
                  <div>
                    <b>{prompt.name}</b>
                    <small>
                      {prompt.version} · {prompt.scope === "official" ? "官方预设" : "自定义副本"} · {prompt.language_pair === "ja-zh" ? "日译中" : prompt.language_pair === "zh-ja" ? "中译日" : "双向通用"} · {prompt.status === "history" ? "历史版" : "当前版"}
                    </small>
                  </div>
                  <small>
                    {prompt.purpose === "review" ? "用途：译文评阅" : prompt.purpose === "reference_translation" ? "用途：生成 AI 参考译文（不参与译文评阅）" : prompt.purpose === "report_summary" ? "用途：多模型综述" : "用途：PDF 清洗分段"}
                    {promptDefaultState(data.prompts, prompt) === "personal_active"
                      ? " · 个人默认（正在使用）"
                      : promptDefaultState(data.prompts, prompt) === "official_active"
                        ? " · 官方默认（正在使用）"
                        : promptDefaultState(data.prompts, prompt) === "official_fallback"
                          ? " · 官方默认（已被个人设置覆盖）"
                          : ""}
                  </small>
                  <p>{prompt.body.slice(0, 168)}…</p>
                  <div className="prompt-actions">
                    <button className="text-button" onClick={() => void copyPrompt(prompt)}>复制为自定义</button>
                    {(prompt.scope === "custom" || data.owner.role === "admin" || data.owner.role === "owner") && <button className="text-button" onClick={() => setPromptEditor(prompt)}>{prompt.scope === "official" && prompt.status === "history" ? "回滚为新版本" : "编辑"}</button>}
                    {prompt.status === "current" && <button className="text-button" disabled={["personal_active", "official_active"].includes(promptDefaultState(data.prompts, prompt))} onClick={() => void setDefaultPrompt(prompt)}>{promptDefaultState(data.prompts, prompt) === "official_fallback" ? "恢复使用官方版" : ["personal_active", "official_active"].includes(promptDefaultState(data.prompts, prompt)) ? "正在使用" : "设为个人默认"}</button>}
                    {prompt.scope === "custom" && <button className="text-button danger-text" onClick={() => void deletePrompt(prompt)}>删除</button>}
                  </div>
                </article>
              ))}
            </section>
            <section className="surface-card">
              <div className="section-title">
                <div>
                  <p className="eyebrow">本地复习卡</p>
                  <h2>Anki 导出与连接</h2>
                </div>
                <div>
                  <button
                    className="secondary-button"
                    disabled={busy}
                    onClick={() => void testAnkiConnect()}
                  >
                    测试 AnkiConnect
                  </button>
                  <button
                    className="primary-button compact"
                    disabled={busy || !data.terms.length}
                    onClick={() => void exportTermsToAnki()}
                  >
                    导出全部词条
                  </button>
                </div>
              </div>
              <p className="form-note">
                导出 `.apkg`
                包含日文、中文、关联语境、模型建议或来源标签；AnkiConnect
                只测试本机 `127.0.0.1:8765`，不会上传数据。
              </p>
            </section>
            <section className="surface-card">
              <div className="section-title">
                <div>
                  <p className="eyebrow">受控订阅</p>
                  <h2>RSS 与手动来源检查</h2>
                </div>
                <button
                  className="secondary-button"
                  onClick={() => setShowAddSubscription((value) => !value)}
                >
                  ＋ 添加订阅
                </button>
              </div>
              {showAddSubscription && (
                <SubscriptionForm
                  sources={data.sources}
                  onClose={() => setShowAddSubscription(false)}
                  onCreate={async (payload) => {
                    await request("/api/subscriptions", {
                      method: "POST",
                      body: JSON.stringify(payload),
                    });
                    await refresh(true);
                    setShowAddSubscription(false);
                    setMessage("订阅已保存；请手动检查后确认导入私有资料库。");
                  }}
                />
              )}
              {data.subscriptions?.length ? (
                data.subscriptions.map((subscription) => (
                  <div className="subscription-row" key={subscription.id}>
                    <div>
                      <b>{subscription.name}</b>
                      <small>
                        {subscription.feed_url} · 每{" "}
                        {subscription.interval_hours} 小时 · 待审核{" "}
                        {subscription.pending_count ?? 0} 条
                      </small>
                    </div>
                    <button
                      className="secondary-button"
                      disabled={busy}
                      onClick={() => void checkSubscription(subscription)}
                    >
                      立即检查
                    </button>
                  </div>
                ))
              ) : (
                <Empty label="尚未添加订阅。仅检查你明确配置的 RSS 或来源 URL；新增内容先进入待审核列表，不会自动公开或导入。" />
              )}
            </section>
          </section>
        )}

        {view === "settings" && data.subscriptionItems?.length ? (
          <section className="page-content pending-subscriptions">
            <div className="section-title">
              <div>
                <p className="eyebrow">待人工确认</p>
                <h2>订阅候选内容</h2>
                <p className="form-note">
                  点击导入时才会抓取该页面并加入你的私有资料库。
                </p>
              </div>
              <span className="count-chip">
                {data.subscriptionItems.length}
              </span>
            </div>
            {data.subscriptionItems.map((item) => (
              <article className="pending-subscription" key={item.id}>
                <div>
                  <b>{item.title}</b>
                  <small>{item.url}</small>
                  {item.summary && <p>{item.summary}</p>}
                </div>
                <button
                  className="secondary-button"
                  disabled={busy}
                  onClick={() => void importSubscriptionItem(item)}
                >
                  确认导入
                </button>
              </article>
            ))}
          </section>
        ) : null}

        {view === "settings" && (
          <ProviderMaintenance
            providers={data.providers}
            busy={busy}
            draftStore={draftStore}
            onTest={testProvider}
            onUpdate={updateProvider}
            onDelete={deleteProvider}
          />
        )}

        {view === "terms" && (
          <TermsPage
            terms={data.terms}
            materials={data.materials}
            busy={busy}
            onOpen={openTerm}
            onAdd={() => openTermEditor()}
            onEdit={(term) =>
              openTermEditor({
                ...term,
                tags: decode<string[]>(term.tags_json || "[]", []),
              })
            }
            onDelete={deleteTerm}
            onExport={exportTermsToAnki}
            onImport={importTermsFromAnki}
          />
        )}

        {view === "trash" && (
          <TrashPage
            items={trashItems}
            busy={busy}
            loading={trashLoading}
            pendingAction={trashPendingAction}
            onRestore={restoreTrash}
            onDelete={deleteTrash}
            onEmpty={emptyTrash}
          />
        )}

        {hasAdminAccess && adminVisited && (
          <div hidden={view !== "admin"}>
            <AdminWorkspace
              key={currentUser.id}
              permissions={auth.permissions}
              currentUser={currentUser}
              onMessage={setMessage}
              onContentVisibilityChanged={updateContentVisibility}
              promptsPanel={
              <div className="admin-prompt-panel">
                <div className="section-title">
                  <div>
                    <p className="eyebrow">官方提示词</p>
                    <h2>版本与默认预设</h2>
                  </div>
                  <button
                    type="button"
                    className="secondary-button"
                    onClick={() => setView("settings")}
                  >
                    打开完整提示词设置
                  </button>
                </div>
                {data.prompts
                  .filter((prompt) => prompt.scope === "official")
                  .map((prompt) => (
                    <article className="prompt-card" key={prompt.id}>
                      <b>{prompt.name}</b>
                      <small>
                        {prompt.version} · {prompt.language_pair} · {prompt.status}
                        {prompt.is_default ? " · 当前默认" : ""}
                      </small>
                      <p>{prompt.body.slice(0, 180)}…</p>
                      <div className="prompt-actions">
                        <button
                          type="button"
                          className="text-button"
                          onClick={() => void copyPrompt(prompt)}
                        >
                          复制为自定义
                        </button>
                        {auth.permissions.includes("prompts.manage_official") && (
                          <button
                            type="button"
                            className="text-button"
                            onClick={() => setPromptEditor(prompt)}
                          >
                            编辑为新版本
                          </button>
                        )}
                      </div>
                    </article>
                  ))}
              </div>
              }
            />
          </div>
        )}
      </section>

      {submissionComposer && (
        <ContentSubmissionComposer
          open
          resource_type={submissionComposer.resource_type}
          resource_id={submissionComposer.resource_id}
          initial={submissionComposer.initial}
          submitting={submittingPublicContent}
          closeOnSubmit
          onClose={() => {
            if (!submittingPublicContent) setSubmissionComposer(null);
          }}
          onSubmit={submitPublicContent}
        />
      )}

      {translationDetail && (
        <FloatingWindow
          id={`translation-detail-${translationDetail.id}`}
          title="已保存译文详情"
          index={issuePanels.length + termPanels.length + 10}
          defaultSize={{ width: 980, height: 700 }}
          onClose={() => setTranslationDetail(null)}
        >
          <TranslationDetailViewer
            translation={translationDetail}
            originalTextSnapshot={
              translationDetail.source_snapshot ||
              data.materials.find(
                (material) => material.id === translationDetail.material_id,
              )?.current_text ||
              ""
            }
            originalTitle={
              translationDetail.source_title_snapshot ||
              translationDetail.material_title ||
              "原文快照"
            }
          />
        </FloatingWindow>
      )}

      {accountCenterOpen && <AccountCenter
        open={accountCenterOpen}
        session={auth}
        avatarVersion={avatarVersion}
        onClose={() => setAccountCenterOpen(false)}
        onProfileUpdated={(user) => {
          setAuth((current) => (current ? { ...current, user } : current));
          setData((current) => ({
            ...current,
            owner: {
              ...current.owner,
              display_name: user.display_name,
              role: user.role,
            },
          }));
        }}
        onAvatarChanged={() => setAvatarVersion((value) => value + 1)}
        onSignedOut={() => {
          apiClient.setAccessToken(null);
          apiClient.setCsrfToken(null);
          resetUserScopedState();
          setAuth((current) =>
            current
              ? {
                  ...current,
                  authenticated: false,
                  user: null,
                  permissions: ["public.read"],
                  csrf_token: null,
                  session: null,
                }
              : current,
          );
        }}
        onMessage={setMessage}
      />}

      {referenceWindowOpen && selectedMaterial && (
        <FloatingWindow
          id={`reference-workspace-${data.owner.id}-${selectedMaterial.id}`}
          title="参考译文工作区"
          index={issuePanels.length + termPanels.length + 8}
          defaultSize={{ width: 560, height: 720 }}
          placement="right"
          onClose={() => setReferenceWindowOpen(false)}
        >
          <ReferenceWorkspace
            items={referenceWorkspaceItems}
            activeId={activeReferenceId}
            activeSegmentId={activeSegmentId}
            onSelect={setActiveReferenceId}
            onSegmentHover={setActiveSegmentId}
            canSubmit={canSubmit}
            currentUserId={currentUser.id}
            busy={referenceBusy || Boolean(referenceAction)}
            pendingAction={referenceAction}
            onSubmit={(item) =>
              openSubmissionComposer("reference", item.id, {
                title: selectedMaterial.title,
                source_text: selectedMaterial.current_text,
                reference_text: item.text || "",
                topic: selectedMaterial.topic,
                category: selectedMaterial.topic,
                language_pair: selectedMaterial.language_pair,
                source_label:
                  item.source_label || item.provider_label || "参考译文投稿",
              })
            }
            onConfirm={(item) => void confirmAiReference(item as AiReference)}
            onEdit={(item) =>
              setReferenceEditor(item as ReferenceTranslation)
            }
            onArchive={(item) =>
              void archiveReferenceTranslation(item as ReferenceTranslation)
            }
            onDeleteGenerated={(item) =>
              void deleteGeneratedReference(item as AiReference)
            }
          />
        </FloatingWindow>
      )}
      {referenceEditor && (
        <FloatingWindow
          id={`reference-editor-${referenceEditor.id}`}
          title="编辑参考译文"
          index={issuePanels.length + termPanels.length + 9}
          onClose={() => setReferenceEditor(null)}
        >
          <ReferenceEditorForm
            reference={referenceEditor}
            onCancel={() => setReferenceEditor(null)}
            onSave={saveReferenceTranslation}
          />
        </FloatingWindow>
      )}

      {issuePanels.map((focusedIssue, index) => (
        <FloatingWindow
          key={issuePanelId(focusedIssue.issue)}
          id={issuePanelId(focusedIssue.issue)}
          title="问题详情"
          index={index}
          anchor={focusedIssue.anchor}
          onClose={() =>
            setIssuePanels((current) =>
              current.filter(
                (item) => issuePanelId(item.issue) !== issuePanelId(focusedIssue.issue),
              ),
            )
          }
        >
          <IssueDetails issue={focusedIssue.issue} onCreateTerm={addTermFromIssue} />
        </FloatingWindow>
      ))}
      {materialEditor && (
        <FloatingWindow
          id={`material-editor-${materialEditor.id}`}
          title="编辑材料信息"
          index={issuePanels.length + termPanels.length}
          onClose={() => setMaterialEditor(null)}
        >
          <MaterialEditorForm
            draft={materialEditor}
            sources={data.sources}
            busy={busy}
            onCancel={() => setMaterialEditor(null)}
            onSave={saveMaterialMetadata}
          />
        </FloatingWindow>
      )}
      {sourceEditor && (
        <FloatingWindow
          id={`source-editor-${sourceEditor.id}`}
          title="编辑资料来源"
          index={issuePanels.length + termPanels.length + 1}
          onClose={() => setSourceEditor(null)}
        >
          <SourceEditorForm
            draft={sourceEditor}
            busy={busy}
            onCancel={() => setSourceEditor(null)}
            onSave={saveSourceMetadata}
          />
        </FloatingWindow>
      )}
      {translationEditor && (
        <FloatingWindow
          id={`translation-editor-${translationEditor.id ?? "new"}`}
          title={translationEditor.id ? "编辑译文库记录" : "存入译文库"}
          index={issuePanels.length + termPanels.length + 2}
          onClose={() => setTranslationEditor(null)}
        >
          <TranslationEditorForm
            draft={translationEditor}
            materials={data.materials}
            busy={busy}
            onCancel={() => setTranslationEditor(null)}
            onSave={saveTranslationRecord}
          />
        </FloatingWindow>
      )}
      {promptEditor && <FloatingWindow id={`prompt-editor-${promptEditor.id}`} title="编辑提示词版本" index={issuePanels.length + termPanels.length + 3} onClose={() => setPromptEditor(null)}><PromptEditorForm prompt={promptEditor} onCancel={() => setPromptEditor(null)} onSave={savePrompt} /></FloatingWindow>}
      {reviewDetail && <FloatingWindow id={`review-${reviewDetail.id}`} title="复盘详情" index={issuePanels.length + termPanels.length + 4} onClose={() => setReviewDetail(null)}><ReviewDetails item={reviewDetail} onOpenPractice={() => { if (reviewDetail.material_id) { const material = data.materials.find((entry) => entry.id === reviewDetail.material_id); if (material) chooseMaterial(material); } }} /></FloatingWindow>}
      {modelDetail && (
        <FloatingWindow
          id={`model-review-${modelDetail.id}`}
          title={`${modelDetail.provider_label} · 完整结构化回答`}
          index={issuePanels.length + termPanels.length + 5}
          defaultSize={{ width: 620, height: 720 }}
          onClose={() => setModelDetail(null)}
        >
          <ModelReviewDetails
            result={modelDetail}
            languagePair={selectedMaterial?.language_pair ?? "ja-zh"}
            onFocus={openIssue}
          />
        </FloatingWindow>
      )}
      {termEditor && (
        <FloatingWindow
          id={`term-editor-${termEditor.id ?? "new"}`}
          title={termEditor.id ? "编辑词条" : "录入词条"}
          index={issuePanels.length + termPanels.length}
          onClose={() => setTermEditor(null)}
        >
          <TermEditorForm
            draft={termEditor}
            materials={data.materials}
            busy={busy}
            onCancel={() => setTermEditor(null)}
            onSave={saveTerm}
          />
        </FloatingWindow>
      )}
      {termPanels.map((termDrawer, index) => (
        <FloatingWindow
          key={termDrawer.id}
          id={`term-${termDrawer.id}`}
          title="词条语境"
          index={issuePanels.length + index}
          onClose={() =>
            setTermPanels((current) =>
              current.filter((item) => item.id !== termDrawer.id),
            )
          }
        >
          <p className="eyebrow">{termDrawer.category || "个人词条"}</p>
          <h2>{termDrawer.japanese}</h2>
          <h3>{termDrawer.chinese}</h3>
          <p>{termDrawer.note || "尚未添加笔记。"}</p>
          <div className="context-block">
            <b>出现语境</b>
            <p>{termDrawer.segment_quote || "未关联具体段落"}</p>
            <small>
              该词条已关联到对应材料、译文尝试和错误项；可直接回到对应练习。
            </small>
          </div>
          <div className="form-actions">
            <button
              className="secondary-button"
              onClick={() =>
                openTermEditor({
                  ...termDrawer,
                  tags: decode<string[]>(termDrawer.tags_json || "[]", []),
                })
              }
            >
              编辑
            </button>
            <button
              className="danger-button"
              onClick={() => void deleteTerm(termDrawer)}
            >
              删除
            </button>
          </div>
          <button
            className="secondary-button full"
            onClick={() => {
              if (termDrawer.material_id) {
                setSelectedMaterialId(termDrawer.material_id);
                setView("practice");
              }
              setTermPanels((current) =>
                current.filter((item) => item.id !== termDrawer.id),
              );
            }}
          >
            打开关联练习
          </button>
        </FloatingWindow>
      ))}
      {trashConfirmation && (
        <ConfirmationDialog
          title={
            trashConfirmation.action === "delete"
              ? `永久删除“${trashConfirmation.item.name}”`
              : "清理回收站"
          }
          description={
            trashConfirmation.action === "delete"
              ? "此操作不可恢复。"
              : "将永久删除回收站中的译文、参考译文、术语、复盘项与来源。材料及其依赖仍需逐项确认，不会被批量删除。"
          }
          detail={
            trashConfirmation.action === "delete"
              ? trashConfirmation.dependencySummary
              : undefined
          }
          confirmLabel={
            trashConfirmation.action === "delete" ? "永久删除" : "确认清理"
          }
          onCancel={() => setTrashConfirmation(null)}
          onConfirm={() => void confirmTrashAction()}
        />
      )}
      {pdfCalibrationProgress && (
        <div
          className="interactive-processing-overlay"
          role="dialog"
          aria-modal="true"
          aria-labelledby="pdf-calibration-progress-title"
        >
          <div className="interactive-processing-card" role="status" aria-live="assertive">
            <span className="processing-spinner" aria-hidden="true" />
            <p className="eyebrow">当前页处理</p>
            <h2 id="pdf-calibration-progress-title">PDF 校准进行中</h2>
            <p>
              {pdfCalibrationProgress.phase === "opening"
                ? "正在打开已完成的识别草稿…"
                : pdfCalibrationProgress.phase === "waiting"
                  ? "正在等待识别完成并读取校准草稿…"
                  : "正在按页面版面提取可校准的正文块…"}
            </p>
            <p className="form-note">
              正在处理《{pdfCalibrationProgress.materialTitle}》。请勿切换页面或刷新；完成后会直接打开校准台。
            </p>
          </div>
        </div>
      )}
    </main>
  );
}

function ConfirmationDialog({
  title,
  description,
  detail,
  confirmLabel,
  onCancel,
  onConfirm,
}: {
  title: string;
  description: string;
  detail?: string;
  confirmLabel: string;
  onCancel: () => void;
  onConfirm: () => void;
}) {
  return (
    <div className="modal-backdrop" role="presentation" onMouseDown={onCancel}>
      <section
        className="confirmation-dialog"
        role="dialog"
        aria-modal="true"
        aria-labelledby="confirmation-dialog-title"
        onMouseDown={(event) => event.stopPropagation()}
      >
        <header className="modal-header">
          <div>
            <p className="eyebrow">请确认操作</p>
            <h2 id="confirmation-dialog-title">{title}</h2>
          </div>
          <button className="icon-close" type="button" onClick={onCancel} aria-label="关闭">
            ×
          </button>
        </header>
        <div className="confirmation-dialog-body">
          <p>{description}</p>
          {detail && <p className="confirmation-detail">{detail}</p>}
        </div>
        <footer>
          <button className="secondary-button" type="button" onClick={onCancel}>
            取消
          </button>
          <button className="danger-button" type="button" onClick={onConfirm} autoFocus>
            {confirmLabel}
          </button>
        </footer>
      </section>
    </div>
  );
}

function ReferenceWorkspace({
  items,
  activeId,
  activeSegmentId,
  onSelect,
  onSegmentHover,
  canSubmit,
  currentUserId,
  busy,
  pendingAction,
  onSubmit,
  onConfirm,
  onEdit,
  onArchive,
  onDeleteGenerated,
}: {
  items: WorkspaceReference[];
  activeId: string;
  activeSegmentId: string | null;
  onSelect: (id: string) => void;
  onSegmentHover: (id: string | null) => void;
  canSubmit: boolean;
  currentUserId: string;
  busy: boolean;
  pendingAction: "confirm" | "archive" | "delete" | null;
  onSubmit: (item: WorkspaceReference) => void;
  onConfirm: (item: WorkspaceReference) => void;
  onEdit: (item: WorkspaceReference) => void;
  onArchive: (item: WorkspaceReference) => void;
  onDeleteGenerated: (item: WorkspaceReference) => void;
}) {
  const active = items.find((item) => item.id === activeId) || items[0];
  if (!active)
    return <Empty label="当前材料还没有参考译文。可关闭窗口后选择模型生成。" />;
  return (
    <section className="reference-workspace">
      <div className="reference-version-tabs">
        {items.map((item) => (
          <button
            className={item.id === active.id ? "active" : ""}
            key={item.id}
            onClick={() => onSelect(item.id)}
          >
            <b>{item.provider_label}</b>
            <small>
              {item.workspace_kind === "reference"
                ? `正式 v${item.version ?? 1}`
                : item.is_synthesis
                  ? "AI 综合版"
                  : "AI 待确认"}
            </small>
          </button>
        ))}
      </div>
      <div className="reference-workspace-head">
        <div>
          <span className="pill">
            {active.workspace_kind === "reference"
              ? "人工确认参考"
              : "AI 参考译文·待人工确认"}
          </span>
          <h3>{active.provider_label}</h3>
          <small>{active.model_name}</small>
        </div>
        <div className="reference-actions">
          {active.workspace_kind === "reference" ? (
            <>
              {canSubmit &&
                active.owner_id === currentUserId &&
                active.status !== "published" && (
                  <button
                    className="secondary-button compact"
                    disabled={busy}
                    onClick={() => void onSubmit(active)}
                  >
                    投稿公共库
                  </button>
                )}
              <button
                className="secondary-button compact"
                disabled={busy}
                onClick={() => onEdit(active)}
              >
                编辑
              </button>
              <button
                className="danger-button compact"
                disabled={busy}
                onClick={() => onArchive(active)}
              >
                {pendingAction === "archive" ? "归档中…" : "归档"}
              </button>
            </>
          ) : (
            <>
              {active.status === "completed" && (
                <button
                  className="secondary-button compact"
                  disabled={busy}
                  onClick={() => onConfirm(active)}
                >
                  {pendingAction === "confirm" ? "确认中…" : "人工确认"}
                </button>
              )}
              <button
                className="danger-button compact"
                disabled={busy}
                onClick={() => onDeleteGenerated(active)}
              >
                {pendingAction === "delete" ? "删除中…" : "删除"}
              </button>
            </>
          )}
        </div>
      </div>
      {active.error && <p className="provider-error">{active.error}</p>}
      <div className="reference-segments">
        {active.segments.map((segment, index) => (
          <article
            className={`${segment.matched ? "" : "unmatched"} ${segment.segment_id && activeSegmentId === segment.segment_id ? "linked-segment-active" : ""}`}
            key={`${active.id}-${segment.sort_order}`}
            onMouseEnter={() => onSegmentHover(segment.segment_id)}
            onMouseLeave={() => onSegmentHover(null)}
          >
            <b>{segment.segment_id ? `第 ${index + 1} 段` : "未匹配段落"}</b>
            <p>{segment.text}</p>
          </article>
        ))}
      </div>
      {decode<string[]>(active.warnings_json || "[]", []).map((warning) => (
        <p className="reference-warning" key={warning}>风险提示：{warning}</p>
      ))}
    </section>
  );
}

function ReferenceEditorForm({
  reference,
  onCancel,
  onSave,
}: {
  reference: ReferenceTranslation;
  onCancel: () => void;
  onSave: (
    reference: ReferenceTranslation,
    text: string,
    sourceLabel: string,
  ) => Promise<void>;
}) {
  const [text, setText] = useState(reference.text);
  const [sourceLabel, setSourceLabel] = useState(reference.source_label);
  return (
    <form
      className="term-editor-form"
      onSubmit={(event) => {
        event.preventDefault();
        void onSave(reference, text, sourceLabel);
      }}
    >
      <label>
        参考译文来源
        <input value={sourceLabel} onChange={(event) => setSourceLabel(event.target.value)} required />
      </label>
      <label>
        译文正文
        <textarea className="reference-editor-text" value={text} onChange={(event) => setText(event.target.value)} required />
      </label>
      <div className="form-actions">
        <button type="button" className="secondary-button" onClick={onCancel}>取消</button>
        <button type="submit" className="primary-button">保存新版本</button>
      </div>
    </form>
  );
}

function FloatingWindow({
  id,
  title,
  index,
  anchor,
  defaultSize,
  placement = "center",
  onClose,
  children,
}: {
  id: string;
  title: string;
  index: number;
  anchor?: DOMRect;
  defaultSize?: { width: number; height: number };
  placement?: "center" | "right";
  onClose: () => void;
  children: React.ReactNode;
}) {
  const storageKey = `catti-window-${id}`;
  const clamp = (value: {
    x: number;
    y: number;
    width: number;
    height: number;
  }) => {
    const viewportWidth =
      typeof window === "undefined" ? 1280 : window.innerWidth;
    const viewportHeight =
      typeof window === "undefined" ? 800 : window.innerHeight;
    const width = Math.min(
      Math.max(300, value.width),
      Math.max(300, viewportWidth - 20),
    );
    const height = Math.min(
      Math.max(240, value.height),
      Math.max(240, viewportHeight - 20),
    );
    return {
      width,
      height,
      x: Math.min(
        Math.max(10, value.x),
        Math.max(10, viewportWidth - width - 10),
      ),
      y: Math.min(
        Math.max(10, value.y),
        Math.max(10, viewportHeight - height - 10),
      ),
    };
  };
  const [geometry, setGeometry] = useState(() => {
    const viewport =
      typeof window === "undefined"
        ? { innerWidth: 1280, innerHeight: 800 }
        : window;
    let size = defaultSize || { width: 400, height: 460 };
    try {
      const stored =
        typeof window === "undefined"
          ? null
          : window.localStorage.getItem(storageKey);
      if (stored) size = { ...size, ...JSON.parse(stored) };
    } catch {
      /* use default size */
    }
    const width = Math.min(size.width, viewport.innerWidth - 20);
    const height = Math.min(size.height, viewport.innerHeight - 20);
    const opensLeft = Boolean(anchor && anchor.right + width + 16 > viewport.innerWidth);
    const initial = anchor
      ? { x: opensLeft ? anchor.left - width - 12 : anchor.right + 12, y: anchor.top, width, height }
      : placement === "right"
        ? { x: Math.max(10, viewport.innerWidth - width - 18), y: 18, width, height }
        : { x: Math.max(20, (viewport.innerWidth - width) / 2 + index * 24), y: Math.max(20, (viewport.innerHeight - height) / 2 + index * 24), width, height };
    return clamp(initial);
  });
  const save = (next: typeof geometry) => {
    const clamped = clamp(next);
    setGeometry(clamped);
    window.localStorage.setItem(storageKey, JSON.stringify({ width: clamped.width, height: clamped.height }));
  };
  useEffect(() => {
    const onResize = () => setGeometry((current) => clamp(current));
    window.addEventListener("resize", onResize);
    return () => window.removeEventListener("resize", onResize);
  }, []);
  const windowNode = (
    <div className="floating-layer" aria-live="polite">
    <Rnd
      className="floating-window"
      style={{ position: "absolute", zIndex: 10000 + index }}
      size={{ width: geometry.width, height: geometry.height }}
      position={{ x: geometry.x, y: geometry.y }}
      minWidth={300}
      minHeight={240}
      dragHandleClassName="floating-handle"
      onDrag={(_, position) =>
        setGeometry((current) => ({ ...current, x: position.x, y: position.y }))
      }
      onDragStop={(_, position) =>
        save({ ...geometry, x: position.x, y: position.y })
      }
      onResize={(_, __, element, ___, position) =>
        setGeometry({
          x: position.x,
          y: position.y,
          width: element.offsetWidth,
          height: element.offsetHeight,
        })
      }
      onResizeStop={(_, __, element, ___, position) =>
        save({
          x: position.x,
          y: position.y,
          width: element.offsetWidth,
          height: element.offsetHeight,
        })
      }
    >
      <div className="floating-handle">
        <b>{title}</b>
        <button aria-label={`关闭${title}`} onClick={onClose}>
          ×
        </button>
      </div>
      <div className="floating-content">{children}</div>
    </Rnd>
    </div>
  );
  return typeof document === "undefined" ? null : createPortal(windowNode, document.body);
}

const termTypeName: Record<NonNullable<Term["term_type"]>, string> = {
  word: "单词/术语",
  phrase: "短语/句式",
  grammar: "语法",
  proverb: "谚语/惯用语",
  usage: "语境理解",
  note: "学习笔记",
};

function IssueDetails({
  issue,
  onCreateTerm,
}: {
  issue: Issue;
  onCreateTerm: (issue: Issue) => void;
}) {
  const manual = issue.is_manual || issue.category === "自定义";
  const providerEvidence = issue.provider_evidence ?? [];
  const multipleModels =
    new Set(providerEvidence.map((item) => item.provider)).size > 1;
  return (
    <>
      <div className="drawer-heading">
        <span className={`severity-pill ${issue.severity}`}>
          {severityName[issue.severity]}
        </span>
      </div>
      <p className="eyebrow">{issue.category}</p>
      <h2>{issue.target_quote || issue.source_quote || "需要人工判断"}</h2>
      {!multipleModels && (
        <p>{issue.reason || "可手动补充该问题的说明。"}</p>
      )}
      <div className="drawer-block"><b>对应原文</b><p>{issue.source_quote || "未定位"}</p></div>
      <div className="drawer-block"><b>对应译文</b><p>{issue.target_quote || "未定位"}</p></div>
      {multipleModels ? (
        <div className="drawer-block">
          <b>各模型意见</b>
          <div className="model-opinion-list">
            {providerEvidence.map((evidence, index) => (
              <section
                className="model-opinion"
                key={`${evidence.provider}-${index}`}
              >
                <div>
                  <strong>{evidence.provider}</strong>
                  <span className={`severity-pill ${evidence.issue.severity}`}>
                    {severityName[evidence.issue.severity]}
                  </span>
                </div>
                <small>
                  {evidence.issue.category} · 置信度 {Math.round((evidence.issue.confidence || 0) * 100)}%
                </small>
                <p>{evidence.issue.reason || "未提供判断原因。"}</p>
                <p>
                  <b>建议：</b>
                  {evidence.issue.suggestion || "暂不建议自动修改。"}
                </p>
              </section>
            ))}
          </div>
        </div>
      ) : (
        <div className="drawer-block">
          <b>建议</b>
          <p>{issue.suggestion || "暂不建议自动修改。"}</p>
        </div>
      )}
      {manual ? (
        <div className="confidence manual-confidence">
          人工录入：不显示模型置信度
        </div>
      ) : !multipleModels ? (
        <div className="confidence">
          <span>模型置信度 {Math.round(issue.confidence * 100)}%</span>
          <i>
            <em style={{ width: `${Math.round(issue.confidence * 100)}%` }} />
          </i>
        </div>
      ) : null}
      {!manual && <small className="issue-trace">来源：{multipleModels ? providerEvidence.map((item) => item.provider).join(" · ") : issue.provider_label || "模型评阅"}{issue.raw_category && issue.raw_category !== issue.category ? ` · 原始类别 ${issue.raw_category}` : ""} · {issue.location_status === "located" ? "双向已定位" : issue.location_status === "partial" ? "仅定位一侧" : "旧问题未定位"}</small>}
      <button
        className="secondary-button full"
        onClick={() => onCreateTerm(issue)}
      >
        {manual ? "打开可编辑词条表单" : "以此问题创建可编辑词条"}
      </button>
    </>
  );
}

function TermEditorForm({
  draft,
  materials,
  busy,
  onCancel,
  onSave,
}: {
  draft: TermDraft;
  materials: Material[];
  busy: boolean;
  onCancel: () => void;
  onSave: (draft: TermDraft) => Promise<void>;
}) {
  const [form, setForm] = useState<TermDraft>(draft);
  const set = <K extends keyof TermDraft>(key: K, value: TermDraft[K]) =>
    setForm((current) => ({ ...current, [key]: value }));
  const submit = async (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    await onSave({
      ...form,
      japanese: form.japanese.trim(),
      chinese: form.chinese.trim(),
      tags: (form.tags ?? []).map((item) => item.trim()).filter(Boolean),
    });
  };
  return (
    <form className="term-editor-form" onSubmit={(event) => void submit(event)}>
      <label>
        记录类型
        <select
          value={form.term_type || "word"}
          onChange={(event) =>
            set("term_type", event.target.value as Term["term_type"])
          }
        >
          {Object.entries(termTypeName).map(([value, label]) => (
            <option value={value} key={value}>
              {label}
            </option>
          ))}
        </select>
      </label>
      <div className="form-two">
        <label>
          日文内容
          <input
            value={form.japanese}
            onChange={(event) => set("japanese", event.target.value)}
            required
            placeholder="单词、短语、句式或语法点"
          />
        </label>
        <label>
          中文理解/译法
          <input
            value={form.chinese}
            onChange={(event) => set("chinese", event.target.value)}
            required
            placeholder="译法、解释或自己的理解"
          />
        </label>
      </div>
      <div className="form-two">
        <label>
          分类
          <input
            value={form.category || ""}
            onChange={(event) => set("category", event.target.value)}
            placeholder="如：政策、经济、敬语、句法"
          />
        </label>
        <label>
          标签（逗号分隔）
          <input
            value={(form.tags ?? []).join(", ")}
            onChange={(event) =>
              set(
                "tags",
                event.target.value
                  .split(/[,，]/)
                  .map((item) => item.trim())
                  .filter(Boolean),
              )
            }
            placeholder="CATTI, 易错, 复盘"
          />
        </label>
      </div>
      <label>
        关联材料
        <select
          value={form.material_id || ""}
          onChange={(event) =>
            set("material_id", event.target.value || undefined)
          }
        >
          <option value="">不关联材料</option>
          {materials.map((material) => (
            <option value={material.id} key={material.id}>
              {material.title}
            </option>
          ))}
        </select>
      </label>
      <label>
        原文语境
        <textarea
          value={form.segment_quote || ""}
          onChange={(event) => set("segment_quote", event.target.value)}
          placeholder="填写当时出现的原文、句子或上下文"
        />
      </label>
      <label>
        笔记与复盘要点
        <textarea
          value={form.note || ""}
          onChange={(event) => set("note", event.target.value)}
          placeholder="为什么这样译、容易混淆之处、自己的记忆方法"
        />
      </label>
      <label>
        学习状态
        <select
          value={form.status || "learning"}
          onChange={(event) =>
            set("status", event.target.value as Term["status"])
          }
        >
          <option value="new">新录入</option>
          <option value="learning">学习中</option>
          <option value="mastered">已掌握</option>
        </select>
      </label>
      <div className="form-actions">
        <button type="button" className="secondary-button" onClick={onCancel}>
          取消
        </button>
        <button type="submit" className="primary-button" disabled={busy}>
          {draft.id ? "保存修改" : "录入术语库"}
        </button>
      </div>
    </form>
  );
}

function TermsPage({
  terms,
  materials,
  busy,
  onOpen,
  onAdd,
  onEdit,
  onDelete,
  onExport,
  onImport,
}: {
  terms: Term[];
  materials: Material[];
  busy: boolean;
  onOpen: (term: Term) => void;
  onAdd: () => void;
  onEdit: (term: Term) => void;
  onDelete: (term: Term) => void;
  onExport: () => Promise<void>;
  onImport: (file: File, category: string) => Promise<void>;
}) {
  const [query, setQuery] = useState("");
  const [kind, setKind] = useState("all");
  const [sort, setSort] = useState<TimeSort>("newest");
  const [page, setPage] = useState(1);
  const [importCategory, setImportCategory] = useState("Anki 导入");
  const filtered = useMemo(
    () =>
      sortByTimestamp(
        terms.filter(
          (term) =>
            (kind === "all" || term.term_type === kind) &&
            `${term.japanese} ${term.chinese} ${term.category || ""} ${term.note || ""} ${decode<string[]>(term.tags_json || "[]", []).join(" ")}`
              .toLowerCase()
              .includes(query.toLowerCase()),
        ),
        sort,
        (term) => term.created_at || term.updated_at,
      ),
    [kind, query, sort, terms],
  );
  const pagination = useMemo(
    () => paginateItems(filtered, page, 12),
    [filtered, page],
  );
  const counts = useMemo(
    () =>
      Object.fromEntries(
        Object.keys(termTypeName).map((type) => [
          type,
          terms.filter((term) => term.term_type === type).length,
        ]),
      ),
    [terms],
  );
  return (
    <section className="page-content terms-page">
      <div className="terms-hero">
        <div>
          <p className="eyebrow">可持续积累的个人语言资产</p>
          <h2>术语、语法与语境库</h2>
          <p>
            这里不仅记录词语对译，也记录句式、语法、谚语、语境判断和自己的复盘笔记；每条都可回到原材料。
          </p>
        </div>
        <div className="terms-actions">
          <button
            className="secondary-button"
            disabled={busy || !terms.length}
            onClick={() => void onExport()}
          >
            导出 Anki
          </button>
          <label className="secondary-button import-label">
            导入 Anki
            <input
              type="file"
              accept=".apkg,.csv,.tsv,.txt"
              onChange={(event) => {
                const file = event.target.files?.[0];
                if (file) void onImport(file, importCategory);
                event.currentTarget.value = "";
              }}
            />
          </label>
          <button className="primary-button" onClick={onAdd}>
            ＋ 新建词条
          </button>
        </div>
      </div>
      <div className="term-filter-bar">
        <input
          value={query}
          onChange={(event) => {
            setQuery(event.target.value);
            setPage(1);
          }}
          placeholder="搜索日文、中文、标签、笔记…"
        />
        <select value={kind} onChange={(event) => {
          setKind(event.target.value);
          setPage(1);
        }}>
          <option value="all">全部类型</option>
          {Object.entries(termTypeName).map(([value, label]) => (
            <option value={value} key={value}>
              {label}（{counts[value] ?? 0}）
            </option>
          ))}
        </select>
        <select
          value={sort}
          onChange={(event) => {
            setSort(event.target.value as TimeSort);
            setPage(1);
          }}
          aria-label="按导入时间排序词条"
        >
          <option value="newest">最新导入优先</option>
          <option value="oldest">最早导入优先</option>
        </select>
        <label>
          Anki 导入分类
          <input
            value={importCategory}
            onChange={(event) => setImportCategory(event.target.value)}
          />
        </label>
      </div>
      <div className="term-stat-grid">
        <Metric
          label="全部记录"
          value={String(terms.length)}
          note="单词、句式、语法与笔记"
          tone="blue"
        />
        <Metric
          label="学习中"
          value={String(
            terms.filter((term) => term.status === "learning").length,
          )}
          note="后续可导入复习队列"
          tone="gold"
        />
        <Metric
          label="已掌握"
          value={String(
            terms.filter((term) => term.status === "mastered").length,
          )}
          note="保留语境，仍可检索"
          tone="lavender"
        />
      </div>
      <section className="term-library-grid">
        {pagination.items.map((term) => (
          <article className="term-library-card" key={term.id}>
            <button className="term-library-main" onClick={() => onOpen(term)}>
              <div className="term-card-head">
                <span className="term-kind">
                  {termTypeName[term.term_type || "word"]}
                </span>
                <span>
                  {term.status === "mastered"
                    ? "已掌握"
                    : term.status === "new"
                      ? "新录入"
                      : "学习中"}
                </span>
              </div>
              <h3>{term.japanese}</h3>
              <b>{term.chinese}</b>
              {term.note && <p>{term.note}</p>}
              {decode<string[]>(term.tags_json || "[]", []).length > 0 && (
                <div className="term-tags">
                  {decode<string[]>(term.tags_json || "[]", []).map((tag) => (
                    <i key={tag}>#{tag}</i>
                  ))}
                </div>
              )}
              <small>
                {term.category || "未分类"}
                {term.material_id
                  ? ` · ${materials.find((material) => material.id === term.material_id)?.title || "关联材料"}`
                  : ""}
              </small>
            </button>
            <div className="term-library-actions">
              <button className="text-button" onClick={() => onEdit(term)}>
                编辑
              </button>
              <button
                className="text-button danger-text"
                onClick={() => onDelete(term)}
              >
                删除
              </button>
            </div>
          </article>
        ))}
      </section>
      <Pagination
        page={pagination.page}
        total={pagination.totalItems}
        pageSize={pagination.pageSize}
        label="术语库"
        onPageChange={setPage}
      />
      {!filtered.length && (
        <Empty label="没有找到匹配词条。可以新建，或从 Anki 的 .apkg / CSV / TSV 文件导入。" />
      )}
    </section>
  );
}

function ReviewOverview({
  summary,
  categories,
  selectedCategory,
  onSelectCategory,
}: {
  summary: { total: number; due: number; critical: number; mastered: number };
  categories: string[];
  selectedCategory: string;
  onSelectCategory: (category: string) => void;
}) {
  return (
    <section className="review-overview sticky-review-overview">
      <section className="surface-card">
        <div className="section-title">
          <div>
            <p className="eyebrow">复盘统计与整理</p>
            <h2>错误分布</h2>
          </div>
        </div>
        <div className="term-stat-grid">
          <Metric
            label="复盘卡总数"
            value={String(summary.total)}
            note="去重后的当前卡片"
            tone="blue"
          />
          <Metric
            label="当前待复习"
            value={String(summary.due)}
            note="到期或新录入"
            tone="gold"
          />
          <Metric
            label="严重问题"
            value={String(summary.critical)}
            note="优先处理准确性与完整性"
            tone="rose"
          />
          <Metric
            label="已掌握"
            value={String(summary.mastered)}
            note="历史仍然可追溯"
            tone="lavender"
          />
        </div>
        <div className="review-category-filter">
          <span>按问题类别筛选：</span>
          <button
            className={selectedCategory === "all" ? "active" : ""}
            onClick={() => onSelectCategory("all")}
          >
            全部
          </button>
          {categories.map((category) => (
            <button
              className={selectedCategory === category ? "active" : ""}
              onClick={() => onSelectCategory(category)}
              key={category}
            >
              {category}
            </button>
          ))}
        </div>
      </section>
    </section>
  );
}

function AuthGate({
  configured,
  authMode,
  onComplete,
  onBrowsePublicTranslations,
}: {
  configured: boolean;
  authMode: "local" | "supabase";
  onComplete: () => Promise<void>;
  onBrowsePublicTranslations: () => void;
}) {
  const [mode, setMode] = useState<"login" | "register">(
    configured || authMode === "supabase" ? "login" : "register",
  );
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");
  const [busy, setBusy] = useState(false);
  const [email, setEmail] = useState("");
  const [showPublicLibrary, setShowPublicLibrary] = useState(false);

  if (showPublicLibrary)
    return <PublicLibrary onBack={() => setShowPublicLibrary(false)} />;

  const submit = async (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    const form = new FormData(event.currentTarget);
    setBusy(true);
    setError("");
    setNotice("");
    try {
      const accountEmail = String(form.get("email"));
      const password = String(form.get("password"));
      if (mode === "register") {
        const result = await authController.signUp(
          accountEmail,
          password,
          String(form.get("display_name")),
        );
        if (result.requiresEmailVerification) {
          setNotice("注册已提交。请查收验证邮件，完成邮箱验证后再登录。当前账号为学习者，平台不会自动授予管理权限。");
          setMode("login");
          return;
        }
      } else {
        await authController.signIn(accountEmail, password);
      }
      await onComplete();
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : "账号操作失败");
    } finally {
      setBusy(false);
    }
  };

  const sendPasswordReset = async () => {
    if (!email.trim()) {
      setError("请先填写邮箱地址。");
      return;
    }
    setBusy(true);
    setError("");
    setNotice("");
    try {
      await authController.resetPassword(email.trim());
      setNotice("密码重置邮件已发送，请在邮件中完成后续操作。");
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : "密码重置邮件发送失败");
    } finally {
      setBusy(false);
    }
  };

  const resendEmailConfirmation = async () => {
    if (!email.trim()) {
      setError("请先填写邮箱地址。");
      return;
    }
    setBusy(true);
    setError("");
    setNotice("");
    try {
      await authController.resendEmailConfirmation(email.trim());
      setNotice("验证邮件已重新发送，请在邮箱中打开最新的一封邮件完成验证。");
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : "验证邮件发送失败");
    } finally {
      setBusy(false);
    }
  };

  const cloud = authMode === "supabase";
  return (
    <main className="auth-shell">
      <section className="auth-card">
        <p className="eyebrow">CATTI 日语二笔 · {cloud ? "云端平台" : "本地优先"}</p>
        <h1>
          {mode === "register"
            ? cloud
              ? "注册学习者账号"
              : "创建本地 Owner 账号"
            : cloud
              ? "登录 CATTI 训练平台"
              : "登录本地账号"}
        </h1>
        <p>
          {cloud
            ? "云端账号由 Supabase Auth 管理。新账号固定为学习者；邮箱未验证前只能浏览公开资料和完善账号。"
            : "密码使用安全哈希保存；API Key 仍只在 Windows 凭据库中保存。首次注册会接管当前本地资料、PDF 修订和复盘记录。"}
        </p>
        <form onSubmit={submit}>
          <label>
            邮箱
            <input name="email" type="email" required autoComplete="email" value={email} onChange={(event) => setEmail(event.target.value)} />
          </label>
          {mode === "register" && (
            <label>
              显示名称
              <input
                name="display_name"
                required
                autoComplete="name"
                defaultValue={cloud ? "新用户" : "本地所有者"}
              />
            </label>
          )}
          <label>
            密码
            <input
              name="password"
              type="password"
              required
              minLength={8}
              autoComplete={
                mode === "register" ? "new-password" : "current-password"
              }
            />
          </label>
          {notice && <p className="auth-notice" role="status">{notice}</p>}
          {error && <p className="auth-error" role="alert">{error}</p>}
          <button className="primary-button full" disabled={busy} type="submit">
            {busy
              ? "处理中…"
              : mode === "register"
                ? cloud ? "注册并发送验证邮件" : "创建并进入资料库"
                : "登录"}
          </button>
        </form>
        {(configured || cloud) && (
          <button
            className="text-button auth-switch"
            onClick={() => {
              setMode((current) =>
                current === "login" ? "register" : "login",
              );
              setError("");
            }}
          >
            {mode === "login"
              ? cloud ? "注册学习者账号" : "新建另一个本地账号"
              : "已有账号，返回登录"}
          </button>
        )}
        {cloud && mode === "login" && (
          <>
            <button className="text-button auth-switch" type="button" disabled={busy || !email.trim()} onClick={() => void resendEmailConfirmation()}>
              重新发送验证邮件
            </button>
            <button className="text-button auth-switch" type="button" disabled={busy || !email.trim()} onClick={() => void sendPasswordReset()}>
              发送密码重置邮件
            </button>
          </>
        )}
        <div className="auth-public-entry">
          <span>暂不登录也可以查看已审核发布的资料与投稿译文。</span>
          <button className="secondary-button" type="button" onClick={() => setShowPublicLibrary(true)}>
            浏览公共资料库
          </button>
          <button
            className="secondary-button"
            type="button"
            onClick={onBrowsePublicTranslations}
          >
            浏览公共译文库
          </button>
        </div>
      </section>
    </main>
  );
}


function MaterialEditorForm({
  draft,
  sources,
  busy,
  onCancel,
  onSave,
}: {
  draft: MaterialDraft;
  sources: Source[];
  busy: boolean;
  onCancel: () => void;
  onSave: (draft: MaterialDraft) => Promise<void>;
}) {
  const [form, setForm] = useState<MaterialDraft>(draft);
  const set = <K extends keyof MaterialDraft>(
    key: K,
    value: MaterialDraft[K],
  ) => setForm((current) => ({ ...current, [key]: value }));
  return (
    <form
      className="term-editor-form"
      onSubmit={(event) => {
        event.preventDefault();
        void onSave({
          ...form,
          title: form.title.trim(),
          topic: form.topic.trim() || "未分类",
        });
      }}
    >
      <label>
        材料标题
        <input
          value={form.title}
          onChange={(event) => set("title", event.target.value)}
          required
        />
      </label>
      <div className="form-two">
        <label>
          分类/主题
          <input
            value={form.topic}
            onChange={(event) => set("topic", event.target.value)}
            placeholder="如：社会、经贸、政策"
          />
        </label>
        <label>
          难度
          <input
            value={form.difficulty}
            onChange={(event) => set("difficulty", event.target.value)}
            placeholder="二级"
          />
        </label>
      </div>
      <div className="form-two">
        <label>
          考试方向
          <select
            value={form.language_pair}
            onChange={(event) => {
              const languagePair = event.target.value as "ja-zh" | "zh-ja";
              setForm((current) => ({
                ...current,
                language_pair: languagePair,
                catti_type: languagePair === "zh-ja" ? "中译日" : "日译中",
              }));
            }}
          >
            <option value="ja-zh">日译中</option>
            <option value="zh-ja">中译日</option>
          </select>
        </label>
        <label>
          关联来源
          <select
            value={form.source_id || ""}
            onChange={(event) =>
              set("source_id", event.target.value || undefined)
            }
          >
            <option value="">手动导入</option>
            {sources.map((source) => (
              <option value={source.id} key={source.id}>
                {source.name}
              </option>
            ))}
          </select>
        </label>
      </div>
      <label>
        原文 URL（可选）
        <input
          value={form.source_url || ""}
          onChange={(event) => set("source_url", event.target.value)}
          placeholder="https://…"
        />
      </label>
      <p className="form-note">
        如需修改原文，请进入翻译练习，使用“编辑原文 /
        保存原文”；这样会留下一个新版本，不覆盖旧评阅。
      </p>
      <div className="form-actions">
        <button className="secondary-button" type="button" onClick={onCancel}>
          取消
        </button>
        <button className="primary-button" disabled={busy} type="submit">
          保存材料信息
        </button>
      </div>
    </form>
  );
}

function SourceEditorForm({
  draft,
  busy,
  onCancel,
  onSave,
}: {
  draft: SourceDraft;
  busy: boolean;
  onCancel: () => void;
  onSave: (draft: SourceDraft) => Promise<void>;
}) {
  const [form, setForm] = useState<SourceDraft>(draft);
  const set = <K extends keyof SourceDraft>(key: K, value: SourceDraft[K]) =>
    setForm((current) => ({ ...current, [key]: value }));
  return (
    <form
      className="term-editor-form"
      onSubmit={(event) => {
        event.preventDefault();
        void onSave({ ...form, name: form.name.trim() });
      }}
    >
      <label>
        来源名称
        <input
          value={form.name}
          onChange={(event) => set("name", event.target.value)}
          required
        />
      </label>
      <div className="form-two">
        <label>
          类型
          <select
            value={form.kind}
            onChange={(event) => set("kind", event.target.value)}
          >
            <option value="website">网站</option>
            <option value="textbook">教材</option>
            <option value="official_answer">官方译文</option>
            <option value="news">新闻</option>
          </select>
        </label>
        <label>
          可信等级
          <select
            value={form.trust_level}
            onChange={(event) => set("trust_level", event.target.value)}
          >
            <option>A</option>
            <option>B</option>
            <option>C</option>
          </select>
        </label>
      </div>
      <label>
        站点或资料地址
        <input
          value={form.base_url || ""}
          onChange={(event) => set("base_url", event.target.value)}
          placeholder="https://…"
        />
      </label>
      <label>
        抓取方式
        <select
          value={form.fetch_mode}
          onChange={(event) => set("fetch_mode", event.target.value)}
        >
          <option value="manual_url">手动 URL</option>
          <option value="upload">文件导入</option>
          <option value="rss">RSS 订阅</option>
        </select>
      </label>
      <label>
        来源说明与许可记录
        <textarea
          value={form.notes || ""}
          onChange={(event) => set("notes", event.target.value)}
          placeholder="记录抓取规则、版权/许可与适用范围"
        />
      </label>
      <div className="form-actions">
        <button className="secondary-button" type="button" onClick={onCancel}>
          取消
        </button>
        <button className="primary-button" disabled={busy} type="submit">
          保存来源
        </button>
      </div>
    </form>
  );
}

function TranslationEditorForm({
  draft,
  materials,
  busy,
  onCancel,
  onSave,
}: {
  draft: TranslationDraft;
  materials: Material[];
  busy: boolean;
  onCancel: () => void;
  onSave: (draft: TranslationDraft) => Promise<void>;
}) {
  const [form, setForm] = useState<TranslationDraft>(draft);
  const set = <K extends keyof TranslationDraft>(
    key: K,
    value: TranslationDraft[K],
  ) => setForm((current) => ({ ...current, [key]: value }));
  const chooseMaterial = (materialId: string) => {
    const material = materials.find((item) => item.id === materialId);
    setForm((current) => ({
      ...current,
      material_id: materialId || null,
      revision_id: material ? material.current_revision_id : null,
      attempt_id:
        materialId === current.material_id ? current.attempt_id : null,
      source_snapshot: material?.current_text || current.source_snapshot || "",
      source_title_snapshot:
        material?.title || current.source_title_snapshot || "",
    }));
  };
  return (
    <form
      className="term-editor-form translation-editor-form"
      onSubmit={(event) => {
        event.preventDefault();
        void onSave({
          ...form,
          title: form.title.trim(),
          text: form.text.trim(),
          category: form.category.trim() || "未分类",
          tags: (form.tags || []).map((tag) => tag.trim()).filter(Boolean),
        });
      }}
    >
      <label>
        译文标题
        <input
          value={form.title}
          onChange={(event) => set("title", event.target.value)}
          required
          placeholder="例如：2026-08 政策类练习译文"
        />
      </label>
      <div className="form-two">
        <label>
          分类
          <input
            value={form.category}
            onChange={(event) => set("category", event.target.value)}
            placeholder="如：政策、经贸、社会"
          />
        </label>
        <label>
          标签（逗号分隔）
          <input
            value={(form.tags || []).join(", ")}
            onChange={(event) =>
              set(
                "tags",
                event.target.value
                  .split(/[,，]/)
                  .map((tag) => tag.trim())
                  .filter(Boolean),
              )
            }
            placeholder="CATTI, 初稿, 待复盘"
          />
        </label>
      </div>
      <label>
        关联原文材料
        <select
          value={form.material_id || ""}
          onChange={(event) => chooseMaterial(event.target.value)}
        >
          <option value="">不关联材料</option>
          {materials.map((material) => (
            <option value={material.id} key={material.id}>
              {material.title}
            </option>
          ))}
        </select>
      </label>
      <label>
        原文快照
        <textarea
          value={form.source_snapshot || ""}
          onChange={(event) => set("source_snapshot", event.target.value)}
          placeholder="保存这一版译文对应的原文；关联资料被删除后，仍可用它查看、投稿和复盘。"
        />
      </label>
      <label>
        保存来源说明
        <input
          value={form.source_label || ""}
          onChange={(event) => set("source_label", event.target.value)}
          placeholder="如：练习台手动保存"
        />
      </label>
      <label>
        译文正文
        <textarea
          value={form.text}
          onChange={(event) => set("text", event.target.value)}
          required
          placeholder="手动录入或从翻译练习台带入你的译文"
        />
      </label>
      <p className="form-note">
        这是你的独立译文库记录，不等同于材料的参考译文；可随时编辑、分类、归档，管理员审核后才可发布为公共内容。
      </p>
      <div className="form-actions">
        <button className="secondary-button" type="button" onClick={onCancel}>
          取消
        </button>
        <button className="primary-button" disabled={busy} type="submit">
          {draft.id ? "保存修改" : "保存到译文库"}
        </button>
      </div>
    </form>
  );
}

function TranslationLibraryPage({
  translations,
  materials,
  busy,
  syncing,
  canSubmit,
  onAdd,
  onEdit,
  onDelete,
  onSubmit,
  onOpenPractice,
  onOpenDetail,
  onBrowsePublic,
}: {
  translations: TranslationRecord[];
  materials: Material[];
  busy: boolean;
  syncing: boolean;
  canSubmit: boolean;
  onAdd: () => void;
  onEdit: (translation: TranslationRecord) => void;
  onDelete: (translation: TranslationRecord) => void;
  onSubmit: (translation: TranslationRecord) => void;
  onOpenPractice: (translation: TranslationRecord) => void;
  onOpenDetail: (translation: TranslationRecord) => void;
  onBrowsePublic: () => void;
}) {
  const [query, setQuery] = useState("");
  const [category, setCategory] = useState("all");
  const [sort, setSort] = useState<TimeSort>("newest");
  const [page, setPage] = useState(1);
  const categories = useMemo(
    () =>
      Array.from(
        new Set(translations.map((item) => item.category || "未分类")),
      ).sort(),
    [translations],
  );
  const filtered = useMemo(
    () =>
      sortByTimestamp(
        translations.filter(
          (item) =>
            (category === "all" || item.category === category) &&
            `${item.title} ${item.text} ${item.category} ${decode<string[]>(item.tags_json || "[]", []).join(" ")}`
              .toLowerCase()
              .includes(query.toLowerCase()),
        ),
        sort,
        (item) => item.created_at || item.updated_at,
      ),
    [category, query, sort, translations],
  );
  const pagination = useMemo(
    () => paginateItems(filtered, page, 9),
    [filtered, page],
  );
  return (
    <section className="page-content translation-library-page">
      <section className="translation-library-hero">
        <div>
          <p className="eyebrow">只收录明确手动保存的个人译文</p>
          <h2>译文库与版本整理</h2>
          <p>
            将自己的译文作为可持续改写、分类和复盘的学习资产保存；参考译文仍独立保留在材料里，不会混淆。
          </p>
          {syncing && (
            <p className="library-sync-status" role="status">
              正在同步最新发布状态…
            </p>
          )}
        </div>
        <div className="library-manage-actions">
          <button className="secondary-button" type="button" onClick={onBrowsePublic}>
            浏览公共译文
          </button>
          <button className="primary-button" type="button" onClick={onAdd}>
            ＋ 手动录入译文
          </button>
        </div>
      </section>
      <div className="translation-filter">
        <input
          value={query}
          onChange={(event) => {
            setQuery(event.target.value);
            setPage(1);
          }}
          placeholder="搜索标题、译文、标签或分类…"
        />
        <select
          value={category}
          onChange={(event) => {
            setCategory(event.target.value);
            setPage(1);
          }}
        >
          <option value="all">全部分类</option>
          {categories.map((item) => (
            <option value={item} key={item}>
              {item}
            </option>
          ))}
        </select>
        <select
          value={sort}
          onChange={(event) => {
            setSort(event.target.value as TimeSort);
            setPage(1);
          }}
          aria-label="按导入时间排序译文"
        >
          <option value="newest">最新导入优先</option>
          <option value="oldest">最早导入优先</option>
        </select>
      </div>
      <div className="term-stat-grid">
        <Metric
          label="已保存译文"
          value={String(translations.length)}
          note="明确存入译文库的记录"
          tone="blue"
        />
        <Metric
          label="关联原文"
          value={String(translations.filter((item) => item.material_id).length)}
          note="可回跳至练习语境"
          tone="gold"
        />
        <Metric
          label="公共已发布"
          value={String(
            translations.filter((item) => item.visibility === "public").length,
          )}
          note="需管理员审核后公开"
          tone="lavender"
        />
      </div>
      <section className="translation-card-grid">
        {pagination.items.map((item) => {
          const linkedMaterial = materials.find(
            (material) => material.id === item.material_id,
          );
          return (
          <article className="translation-library-card" key={item.id}>
            <div className="translation-card-head">
              <span className="pill">{item.category || "未分类"}</span>
              <span>
                {item.visibility === "public" ? "公共已发布" : "私有"}
              </span>
            </div>
            <h3>{item.title}</h3>
            <p>
              {item.text.slice(0, 180)}
              {item.text.length > 180 ? "…" : ""}
            </p>
            <small>
              {item.source_title_snapshot ||
                item.material_title ||
                (item.material_id ? linkedMaterial?.title : "未关联原文") ||
                "未关联原文"}{" "}
              · {item.source_label || "手动保存"}
            </small>
            <small>
              {item.source_snapshot
                ? "已冻结原文快照：即使资料被删除也可以查看。"
                : "尚未保存原文快照；可编辑此译文补充。"}
            </small>
            {item.is_syncing && (
              <small className="library-sync-status">正在同步…</small>
            )}
            {decode<string[]>(item.tags_json || "[]", []).length > 0 && (
              <div className="term-tags">
                {decode<string[]>(item.tags_json || "[]", []).map((tag) => (
                  <i key={tag}>#{tag}</i>
                ))}
              </div>
            )}
            <div className="library-manage-actions">
              <button
                className="text-button"
                onClick={() => onOpenDetail(item)}
              >
                查看详情
              </button>
              <button
                className="text-button"
                disabled={!linkedMaterial}
                title={
                  linkedMaterial
                    ? "以关联原文继续练习"
                    : "关联原文已删除；可先查看保存详情"
                }
                onClick={() => onOpenPractice(item)}
              >
                继续练习
              </button>
              <button
                className="secondary-button"
                disabled={busy || item.is_syncing}
                onClick={() => onEdit(item)}
              >
                编辑
              </button>
              {canSubmit &&
                item.is_owner !== false &&
                item.visibility !== "public" && (
                  <button
                    className="secondary-button"
                    disabled={busy || item.is_syncing}
                    onClick={() => onSubmit(item)}
                  >
                    投稿公共库
                  </button>
                )}
              <button
                className="danger-button"
                disabled={busy || item.is_syncing}
                onClick={() => onDelete(item)}
              >
                归档
              </button>
            </div>
          </article>
          );
        })}
      </section>
      <Pagination
        page={pagination.page}
        total={pagination.totalItems}
        pageSize={pagination.pageSize}
        label="译文库"
        onPageChange={setPage}
      />
      {!filtered.length && (
        <Empty label="译文库还是空的。可从翻译练习点“存入译文库”，或手动录入一篇译文。" />
      )}
    </section>
  );
}

function PromptEditorForm({
  prompt,
  onCancel,
  onSave,
}: {
  prompt: Prompt;
  onCancel: () => void;
  onSave: (prompt: Prompt) => Promise<void>;
}) {
  const [form, setForm] = useState(prompt);
  return (
    <form
      className="prompt-editor-form"
      onSubmit={(event) => {
        event.preventDefault();
        void onSave(form);
      }}
    >
      <label>
        名称
        <input
          value={form.name}
          onChange={(event) =>
            setForm((current) => ({ ...current, name: event.target.value }))
          }
          required
        />
      </label>
      <div className="form-two">
        <label>
          版本
          <input
            value={form.version}
            onChange={(event) =>
              setForm((current) => ({
                ...current,
                version: event.target.value,
              }))
            }
            required
          />
        </label>
        <label>
          用途
          <select
            value={form.purpose}
            onChange={(event) =>
              setForm((current) => ({
                ...current,
                purpose: event.target.value as PromptPurpose,
              }))
            }
          >
            <option value="review">评阅</option>
            <option value="reference_translation">AI 参考译文</option>
            <option value="report_summary">多模型综述</option>
            <option value="document_cleanup">PDF 清洗分段</option>
          </select>
        </label>
      </div>
      <label>
        翻译方向
        <select
          value={form.language_pair}
          onChange={(event) =>
            setForm((current) => ({
              ...current,
              language_pair: event.target.value as Prompt["language_pair"],
            }))
          }
        >
          <option value="ja-zh">日译中</option>
          <option value="zh-ja">中译日</option>
          <option value="any">双向通用</option>
        </select>
      </label>
      <label>
        提示词正文
        <textarea
          className="prompt-body-editor"
          value={form.body}
          onChange={(event) =>
            setForm((current) => ({ ...current, body: event.target.value }))
          }
          required
          minLength={20}
        />
      </label>
      {prompt.scope === "official" && (
        <label>
          操作原因
          <textarea
            value={form.change_reason || ""}
            onChange={(event) =>
              setForm((current) => ({
                ...current,
                change_reason: event.target.value,
              }))
            }
            required
            minLength={2}
            maxLength={500}
            placeholder="说明本次官方提示词调整的依据"
          />
        </label>
      )}
      <label className="check-row">
        <input
          type="checkbox"
          checked={Boolean(form.is_default)}
          onChange={(event) =>
            setForm((current) => ({
              ...current,
              is_default: event.target.checked ? 1 : 0,
            }))
          }
        />
        保存后设为此用途及方向的默认版本
      </label>
      <div className="form-actions">
        <button type="button" className="secondary-button" onClick={onCancel}>
          取消
        </button>
        <button
          type="submit"
          className="primary-button"
          disabled={
            prompt.scope === "official" &&
            (form.change_reason?.trim().length || 0) < 2
          }
        >
          {prompt.scope === "official" ? "保存为新官方版本" : "保存版本"}
        </button>
      </div>
    </form>
  );
}

function ReviewDetails({ item, onOpenPractice }: { item: ReviewItem; onOpenPractice: () => void }) {
  const issue = decode<Issue | null>(item.issue_json || "null", null);
  const providers = decode<string[]>(item.provider_labels_json || "[]", []);
  return <div className="review-details"><span className={`severity-pill ${item.severity}`}>{severityName[item.severity]}</span><p className="eyebrow">{item.category || "其他"}</p><h2>{item.title}</h2><p>{item.body || issue?.reason || "暂无详细说明"}</p>{issue && <><div className="drawer-block"><b>对应原文</b><p>{issue.source_quote || "旧记录未定位"}</p></div><div className="drawer-block"><b>对应个人译文</b><p>{issue.target_quote || "旧记录未定位"}</p></div><div className="drawer-block"><b>建议</b><p>{issue.suggestion || "暂无建议"}</p></div>{!issue.is_manual && <small>模型置信度 {Math.round((issue.confidence || 0) * 100)}%</small>}</>}<div className="drawer-block"><b>模型来源</b><p>{providers.join(" · ") || "人工记录"}</p></div><div className="drawer-block"><b>复习历史</b>{item.events?.length ? item.events.map((event) => <p key={event.id}>{dateLabel(event.created_at)} · {event.action === "again" ? "再看" : event.action === "hard" ? "较难" : event.action === "mastered" ? "掌握" : event.action}</p>) : <p>暂无复习操作</p>}</div>{item.material_id && <button className="secondary-button full" onClick={onOpenPractice}>打开关联练习</button>}</div>;
}

function TrashPage({
  items,
  busy,
  loading,
  pendingAction,
  onRestore,
  onDelete,
  onEmpty,
}: {
  items: TrashItem[];
  busy: boolean;
  loading: boolean;
  pendingAction: { action: TrashPendingAction; itemKey?: string } | null;
  onRestore: (item: TrashItem) => Promise<void>;
  onDelete: (item: TrashItem) => Promise<void>;
  onEmpty: () => Promise<void>;
}) {
  const kindName: Record<TrashItem["kind"], string> = { material: "材料", translation: "译文", reference: "参考译文", term: "术语", review: "复盘项", source: "来源" };
  const pendingLabel =
    pendingAction?.action === "restore"
      ? "正在恢复项目…"
      : pendingAction?.action === "delete"
        ? "正在永久删除项目…"
        : pendingAction?.action === "empty"
          ? "正在清理回收站…"
          : loading
            ? "正在加载回收站…"
            : "";
  const actionsDisabled = busy || loading || Boolean(pendingAction);
  return (
    <section className="page-content trash-page">
      <div className="translation-library-hero">
        <div>
          <p className="eyebrow">可恢复归档</p>
          <h2>统一回收站</h2>
          <p>归档内容先进入这里。永久删除材料前会显示依赖清单，默认保留译文、词条与复盘资产。</p>
          {pendingLabel && (
            <p className="eyebrow" role="status" aria-live="polite">
              {pendingLabel}
            </p>
          )}
        </div>
        <button
          className="danger-button"
          disabled={actionsDisabled || !items.length}
          onClick={() => void onEmpty()}
        >
          {pendingAction?.action === "empty" ? "清理中…" : "清理非材料项目"}
        </button>
      </div>
      <section className="surface-card">
        {loading && !items.length ? (
          <Empty label="正在加载回收站…" />
        ) : items.length ? (
          items.map((item) => {
            const itemKey = trashItemKey(item);
            const isPending = pendingAction?.itemKey === itemKey;
            return (
              <div className="trash-row" key={itemKey}>
                <span className="pill">{kindName[item.kind]}</span>
                <div>
                  <b>{item.name}</b>
                  <small>
                    {item.trashed_at
                      ? new Date(item.trashed_at).toLocaleString("zh-CN")
                      : "归档时间未知"}
                  </small>
                </div>
                <button
                  className="secondary-button"
                  disabled={actionsDisabled}
                  onClick={() => void onRestore(item)}
                >
                  {isPending && pendingAction?.action === "restore"
                    ? "恢复中…"
                    : "恢复"}
                </button>
                <button
                  className="danger-button"
                  disabled={actionsDisabled}
                  onClick={() => void onDelete(item)}
                >
                  {isPending && pendingAction?.action === "delete"
                    ? "删除中…"
                    : "永久删除"}
                </button>
              </div>
            );
          })
        ) : (
          <Empty label="回收站是空的。归档的材料、译文、术语和来源会出现在这里。" />
        )}
      </section>
    </section>
  );
}

function Metric({
  label,
  value,
  note,
  tone,
}: {
  label: string;
  value: string;
  note: string;
  tone: string;
}) {
  return (
    <article className={`metric-card metric-${tone}`}>
      <p>{label}</p>
      <b>{value}</b>
      <small>{note}</small>
    </article>
  );
}
function Empty({ label }: { label: string }) {
  return <div className="empty-state">{label}</div>;
}

function ReviewRow({
  item,
  onGrade,
  onOpen,
  onDelete,
}: {
  item: ReviewItem;
  onGrade: (item: ReviewItem, action: "again" | "hard" | "mastered") => void;
  onOpen?: (item: ReviewItem) => void;
  onDelete?: (item: ReviewItem) => void;
}) {
  const providers = decode<string[]>(item.provider_labels_json || "[]", []);
  const lastEvent = item.events?.[0];
  return (
    <article className="review-row" role="button" tabIndex={0} onClick={() => onOpen?.(item)} onKeyDown={(event) => { if (event.key === "Enter") onOpen?.(item); }}>
      <span className={`severity-dot ${item.severity}`} />
      <div>
        <b>{item.title}</b>
        <small>{item.body || item.category || "等待补充说明"}</small>
        {providers.length > 0 && (
          <small className="review-providers">
            {providers.join(" · ")} 指出
            {(item.occurrence_count ?? providers.length) > 1
              ? `（${item.occurrence_count} 个模型共识）`
              : ""}
          </small>
        )}
        {lastEvent && (
          <small className="review-history">
            最近：
            {lastEvent.action === "again"
              ? "再看"
              : lastEvent.action === "hard"
                ? "较难"
                : "掌握"}{" "}
            · {dateLabel(lastEvent.created_at)}
          </small>
        )}
      </div>
      <span className="due-date">
        {item.is_syncing
          ? "同步中…"
          : item.status === "mastered"
            ? "已掌握"
            : dateLabel(item.next_review_at)}
      </span>
      <div className="review-actions">
        <button disabled={item.is_syncing} onClick={(event) => { event.stopPropagation(); onGrade(item, "again"); }}>再看</button>
        <button disabled={item.is_syncing} onClick={(event) => { event.stopPropagation(); onGrade(item, "hard"); }}>较难</button>
        <button disabled={item.is_syncing} onClick={(event) => { event.stopPropagation(); onGrade(item, "mastered"); }}>掌握</button>
        {onDelete && <button className="danger-text" disabled={item.is_syncing} onClick={(event) => { event.stopPropagation(); onDelete(item); }}>删除</button>}
      </div>
    </article>
  );
}

function ModelReviewDetails({
  result,
  languagePair,
  onFocus,
}: {
  result: ModelResult;
  languagePair: "ja-zh" | "zh-ja";
  onFocus: (issue: Issue, anchor?: DOMRect) => void;
}) {
  const review = parseModelReviewPayload<Issue>(result);
  return (
    <div className="model-review-details">
      <div className="model-review-overview">
        <div>
          <p className="eyebrow">{result.provider_label}</p>
          <h2>{result.model_name}</h2>
        </div>
        <strong>{result.total_score ?? "—"}<small>/100</small></strong>
      </div>
      <p className="model-answer-note">
        以下为本次评阅保存的完整结构化回答，内容未经其他模型合并。
      </p>
      <section className="model-answer-section">
        <h3>模型总结</h3>
        <p>{result.summary || "模型未提供总结。"}</p>
      </section>
      <section className="model-answer-section">
        <h3>分项评分</h3>
        <div className="model-dimension-list">
          {Object.entries(review.dimensions).map(([key, value]) => (
            <div key={key}>
              <span>
                {key === "expression"
                  ? languagePair === "zh-ja"
                    ? "日语表达"
                    : "中文表达"
                  : dimensionName[key] ?? key}
              </span>
              <b>{Math.round(value)}</b>
            </div>
          ))}
        </div>
      </section>
      <section className="model-answer-section">
        <h3>全部优点（{review.strengths.length}）</h3>
        {review.strengths.length ? (
          <ul>
            {review.strengths.map((strength, index) => (
              <li key={`${index}-${strength}`}>{strength}</li>
            ))}
          </ul>
        ) : (
          <p>模型未单独列出优点。</p>
        )}
      </section>
      <section className="model-answer-section">
        <h3>全部问题（{review.issues.length}）</h3>
        <div className="model-answer-issues">
          {review.issues.map((issue, index) => (
            <article key={`${issue.category}-${index}`}>
              <header>
                <span className={`severity-pill ${issue.severity}`}>
                  {severityName[issue.severity]}
                </span>
                <b>{issue.category}</b>
                <small>置信度 {Math.round((issue.confidence || 0) * 100)}%</small>
              </header>
              <dl>
                <dt>对应原文</dt>
                <dd>{issue.source_quote || "未定位"}</dd>
                <dt>对应译文</dt>
                <dd>{issue.target_quote || "未定位"}</dd>
                <dt>判断原因</dt>
                <dd>{issue.reason || "未提供"}</dd>
                <dt>修改建议</dt>
                <dd>{issue.suggestion || "未提供"}</dd>
              </dl>
              <button
                className="text-button"
                onClick={(event) =>
                  onFocus(issue, event.currentTarget.getBoundingClientRect())
                }
              >
                定位并查看问题详情
              </button>
            </article>
          ))}
          {!review.issues.length && <p>模型未提出具体问题。</p>}
        </div>
      </section>
    </div>
  );
}

function ModelPanel({
  evaluation,
  onFocus,
  onHover,
  onOpenDetails,
}: {
  evaluation: Evaluation | null;
  onFocus: (issue: Issue, anchor?: DOMRect) => void;
  onHover: (issue: Issue | null) => void;
  onOpenDetails: (result: ModelResult) => void;
}) {
  if (!evaluation)
    return (
      <div className="model-empty">
        <span>✦</span>
        <h3>等待你的译文</h3>
        <p>
          选择一个或多个模型后提交。它们会独立评阅同一版本，不会互相影响结论。
        </p>
        <ul>
          <li>提示词与原文版本会被冻结</li>
          <li>严重度与问题类别统一归档</li>
          <li>多模型结果在报告中保留分歧</li>
        </ul>
      </div>
    );
  return (
    <div className="model-results">
      <div className="report-score">
        <small>模型综合中位数</small>
        <b>
          {evaluation.report.total ?? "—"}
          <i>/100</i>
        </b>
        <span>
          {evaluation.report.range
            ? `${evaluation.report.range[0]}–${evaluation.report.range[1]} 分`
            : "暂无范围"}
        </span>
      </div>
      {evaluation.results.map((result) => {
        const review = parseModelReviewPayload<Issue>(result);
        return (
          <article className="result-card" key={result.id}>
            <div className="result-head">
              <div>
                <b>{result.provider_label}</b>
                <small>{result.model_name}</small>
              </div>
              <strong>{result.total_score ?? "—"}</strong>
            </div>
            <button
              className="model-detail-button"
              onClick={() => onOpenDetails(result)}
            >
              查看完整回答
            </button>
            <p>{result.summary}</p>
            <div className="strengths">
              {review.strengths
                .slice(0, 2)
                .map((item) => (
                  <span key={item}>✓ {item}</span>
                ))}
            </div>
            {review.issues.map((issue, index) => (
              <button
                className="issue-preview"
                key={`${issue.category}-${index}`}
                onMouseEnter={() => onHover(issue)}
                onMouseLeave={() => onHover(null)}
                onClick={(event) => onFocus(issue, event.currentTarget.getBoundingClientRect())}
              >
                <span className={`severity-dot ${issue.severity}`} />
                {issue.category}：
                {issue.target_quote || issue.source_quote || "查看问题"}
              </button>
            ))}
          </article>
        );
      })}
    </div>
  );
}

function Report({
  evaluation,
  languagePair,
  onFocus,
  onHover,
}: {
  evaluation: Evaluation;
  languagePair: "ja-zh" | "zh-ja";
  onFocus: (issue: Issue, anchor?: DOMRect) => void;
  onHover: (issue: Issue | null) => void;
}) {
  const groups = completeReportGroups(evaluation.report);
  return (
    <section className="report-section">
      <div className="report-heading">
        <div>
          <p className="eyebrow">评阅完成</p>
          <h2>本次训练总结</h2>
          <p>{evaluation.report.summary}</p>
        </div>
        <div className="big-score">
          <b>{evaluation.report.total ?? "—"}</b>
          <span>AI 练习评估 / 100</span>
        </div>
      </div>
      <div className="dimension-grid">
        {Object.entries(evaluation.report.dimensions).map(([key, value]) => (
          <div className="dimension" key={key}>
            <span>
              {key === "expression"
                ? languagePair === "zh-ja"
                  ? "日语表达"
                  : "中文表达"
                : dimensionName[key] ?? key}
            </span>
            <b>{Math.round(value)}</b>
            <i>
              <em style={{ width: `${value}%` }} />
            </i>
          </div>
        ))}
      </div>
      <div className="report-columns">
        <article>
          <div className="section-title">
            <div>
              <p className="eyebrow">模型共识</p>
              <h3>{groups.consensus.length} 个重点问题</h3>
            </div>
          </div>
          {groups.consensus.length ? (
            groups.consensus.map((group, index) => (
              <button
                className="consensus-row"
                onMouseEnter={() => onHover(group.issue)}
                onMouseLeave={() => onHover(null)}
                onClick={(event) => onFocus(group.issue, event.currentTarget.getBoundingClientRect())}
                key={`${group.issue.category}-${index}`}
              >
                <span className={`severity-dot ${group.issue.severity}`} />
                <div>
                  <b>
                    {group.issue.category}：
                    {group.issue.target_quote || group.issue.source_quote}
                  </b>
                  <small>{group.providers.join(" · ")} 均指出这一点</small>
                </div>
                <i>→</i>
              </button>
            ))
          ) : (
            <Empty label="所选模型暂未形成重合问题；请查看各自的独立评阅。" />
          )}
        </article>
        <article>
          <div className="section-title">
            <div>
              <p className="eyebrow">保留判断</p>
              <h3>模型分歧与待判断</h3>
            </div>
          </div>
          {groups.disagreements.length ? (
            groups.disagreements.map((group, index) => (
              <button
                className="consensus-row disagreement"
                onMouseEnter={() => onHover(group.issue)}
                onMouseLeave={() => onHover(null)}
                onClick={(event) => onFocus(group.issue, event.currentTarget.getBoundingClientRect())}
                key={`${group.issue.category}-${index}`}
              >
                <span className="severity-dot uncertain" />
                <div>
                  <b>
                    {group.issue.category}：
                    {group.issue.target_quote ||
                      group.issue.source_quote ||
                      "语境判断"}
                  </b>
                  <small>{group.providers.join(" · ")} 的看法尚未重合</small>
                </div>
                <i>→</i>
              </button>
            ))
          ) : (
            <Empty label="没有明显分歧；仍建议以原文语境为最终依据。" />
          )}
        </article>
      </div>
      <p className="report-disclaimer">
        分数为 AI 练习评估，不等同于官方 CATTI
        成绩。参考译文只作为证据，不会进行机械字符串比对。
      </p>
    </section>
  );
}

function SourceForm({
  onClose,
  onCreate,
}: {
  onClose: () => void;
  onCreate: (payload: Record<string, string>) => Promise<void>;
}) {
  const submit = async (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    const form = new FormData(event.currentTarget);
    await onCreate({
      name: String(form.get("name")),
      kind: String(form.get("kind")),
      base_url: String(form.get("base_url")),
      trust_level: String(form.get("trust_level")),
      fetch_mode: "manual_url",
      rights_status: "review_required",
      visibility: "private",
      notes: String(form.get("notes")),
    });
  };
  return (
    <form className="inline-form" onSubmit={submit}>
      <div className="form-heading">
        <h2>配置来源</h2>
        <button type="button" onClick={onClose}>
          ×
        </button>
      </div>
      <label>
        来源名称
        <input name="name" required placeholder="例如：某政府机构日文版" />
      </label>
      <div className="form-two">
        <label>
          类型
          <select name="kind">
            <option value="website">网站</option>
            <option value="textbook">教材</option>
            <option value="official_answer">官方译文</option>
          </select>
        </label>
        <label>
          可信等级
          <select name="trust_level">
            <option>A</option>
            <option>B</option>
            <option>C</option>
          </select>
        </label>
      </div>
      <label>
        站点或来源地址
        <input name="base_url" placeholder="https://…" />
      </label>
      <label>
        审核说明
        <textarea
          name="notes"
          placeholder="记录抓取规则、版权/许可状态和使用范围"
        />
      </label>
      <button className="primary-button" type="submit">
        保存来源配置
      </button>
    </form>
  );
}

function MaterialForm({
  sources,
  providers,
  onClose,
  onCreate,
  onUpload,
  onPreviewUrl,
  onImportUrl,
  onPreviewText,
  onImportText,
}: {
  sources: Source[];
  providers: Provider[];
  onClose: () => void;
  onCreate: (payload: Record<string, string>) => Promise<void>;
  onUpload: (payload: FormData) => Promise<void>;
  onPreviewUrl: (payload: Record<string, unknown>) => Promise<WebImportPreview>;
  onImportUrl: (payload: Record<string, unknown>) => Promise<void>;
  onPreviewText: (payload: Record<string, unknown>) => Promise<TextImportPreview>;
  onImportText: (payload: Record<string, unknown>) => Promise<void>;
}) {
  const [mode, setMode] = useState<"paste" | "file" | "url">("paste");
  const [languagePair, setLanguagePair] = useState<"ja-zh" | "zh-ja">(
    "ja-zh",
  );
  const [pasteText, setPasteText] = useState("");
  const [textImportMode, setTextImportMode] = useState<"direct" | "smart" | "ai">("direct");
  const [textPreview, setTextPreview] = useState<TextImportPreview | null>(null);
  const [textPreviewBusy, setTextPreviewBusy] = useState(false);
  const [textPreviewError, setTextPreviewError] = useState("");
  const [textAiProviderId, setTextAiProviderId] = useState("");
  const titleInputRef = useRef<HTMLInputElement | null>(null);
  const [webPreview, setWebPreview] = useState<WebImportPreview | null>(null);
  const [previewBusy, setPreviewBusy] = useState(false);
  const [previewError, setPreviewError] = useState("");
  const [wechatCaptureRequired, setWechatCaptureRequired] = useState(false);
  const [capturedContent, setCapturedContent] = useState("");
  const [submitBusy, setSubmitBusy] = useState<
    "direct" | "file" | "url" | "text" | null
  >(null);

  const availableTextAiProviders = providers.filter(
    (provider) =>
      Boolean(provider.enabled) &&
      Boolean(provider.key_present) &&
      !Boolean(provider.is_demo) &&
      provider.connection_status === "verified",
  );
  const formBusy = Boolean(submitBusy) || previewBusy || textPreviewBusy;
  const importProcessingLabel = textPreviewBusy
    ? textImportMode === "ai"
      ? "正在 AI 配对双语段落…"
      : "正在智能识别双语段落…"
    : previewBusy
      ? "正在分析网页内容…"
      : submitBusy === "file"
        ? "正在提取并导入文件…"
        : submitBusy === "text"
          ? "正在保存确认后的双语材料…"
          : submitBusy === "url"
            ? "正在导入校准后的网页材料…"
            : "正在导入私人资料库…";

  const resetTextPreview = () => {
    setTextPreview(null);
    setTextPreviewError("");
  };

  const updateTextPair = (id: string, update: Partial<WebImportPair>) =>
    setTextPreview((current) =>
      current
        ? {
            ...current,
            pairs: current.pairs.map((pair) =>
              pair.id === id ? { ...pair, ...update } : pair,
            ),
          }
        : current,
    );

  const moveTextPair = (index: number, direction: -1 | 1) =>
    setTextPreview((current) => {
      if (!current) return current;
      const target = index + direction;
      if (target < 0 || target >= current.pairs.length) return current;
      const pairs = current.pairs.slice();
      [pairs[index], pairs[target]] = [pairs[target], pairs[index]];
      return { ...current, pairs };
    });

  const swapTextDirection = () => {
    if (!textPreview) return;
    const language_pair =
      textPreview.language_pair === "zh-ja" ? "ja-zh" : "zh-ja";
    setLanguagePair(language_pair);
    setTextPreview({
      ...textPreview,
      language_pair,
      pairs: swapBilingualPairs(textPreview.pairs),
    });
  };

  const updateWebPair = (id: string, update: Partial<WebImportPair>) =>
    setWebPreview((current) =>
      current
        ? {
            ...current,
            pairs: current.pairs.map((pair) =>
              pair.id === id ? { ...pair, ...update } : pair,
            ),
          }
        : current,
    );

  const moveWebPair = (index: number, direction: -1 | 1) =>
    setWebPreview((current) => {
      if (!current) return current;
      const target = index + direction;
      if (target < 0 || target >= current.pairs.length) return current;
      const pairs = current.pairs.slice();
      [pairs[index], pairs[target]] = [pairs[target], pairs[index]];
      return { ...current, pairs };
    });

  const swapWebDirection = () => {
    if (!webPreview) return;
    const language_pair =
      webPreview.language_pair === "zh-ja" ? "ja-zh" : "zh-ja";
    setLanguagePair(language_pair);
    setWebPreview({
      ...webPreview,
      language_pair,
      pairs: swapBilingualPairs(webPreview.pairs),
    });
  };

  const submit = async (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    const form = new FormData(event.currentTarget);
    const common = {
      title: String(form.get("title")),
      source_id: String(form.get("source_id")),
      topic: String(form.get("topic")),
      reference_text: String(form.get("reference_text") ?? ""),
      reference_label:
        String(form.get("reference_label") ?? "") || "用户录入参考译文",
      language_pair: languagePair,
      catti_type: languagePair === "zh-ja" ? "中译日" : "日译中",
    };
    if (mode === "paste") {
      const text = pasteText.trim();
      if (!text) {
        setTextPreviewError("请先粘贴需要导入的原文。");
        return;
      }
      if (textImportMode !== "direct") {
        if (!textPreview) {
          if (textImportMode === "ai" && !textAiProviderId) {
            setTextPreviewError("请先选择一个已完成连接测试的模型。 ");
            return;
          }
          setTextPreviewBusy(true);
          setTextPreviewError("");
          try {
            const preview = await onPreviewText({
              text,
              title: common.title,
              language_pair: languagePair,
              mode: textImportMode,
              ...(textImportMode === "ai"
                ? { provider_id: textAiProviderId }
                : {}),
            });
            setTextPreview(preview);
            setLanguagePair(preview.language_pair);
            if (
              preview.detected_title &&
              titleInputRef.current &&
              !titleInputRef.current.value.trim()
            ) {
              titleInputRef.current.value = preview.detected_title;
            }
          } catch (error) {
            setTextPreviewError(
              error instanceof Error ? error.message : "文本识别失败",
            );
          } finally {
            setTextPreviewBusy(false);
          }
          return;
        }
        const confirmedPairs = textPreview.pairs.filter(
          (pair) => pair.included && pair.source_text.trim(),
        );
        if (!confirmedPairs.length) {
          setTextPreviewError("请至少保留一组有原文内容的双语段落。 ");
          return;
        }
        if (!confirmedPairs.some((pair) => pair.reference_text.trim())) {
          setTextPreviewError("请至少保留一组包含参考译文的双语段落。 ");
          return;
        }
        setSubmitBusy("text");
        try {
          await onImportText({
            ...common,
            title: String(form.get("title") || "").trim(),
            source_url: String(form.get("source_url") || ""),
            difficulty: "二级",
            language_pair: textPreview.language_pair,
            catti_type:
              textPreview.language_pair === "zh-ja" ? "中译日" : "日译中",
            recognition_mode: textPreview.mode,
            reference_label: textPreview.reference_label,
            pairs: confirmedPairs,
          });
        } finally {
          setSubmitBusy(null);
        }
        return;
      }
      setSubmitBusy("direct");
      try {
        await onCreate({
          ...common,
          text,
          source_url: String(form.get("source_url")),
          difficulty: "二级",
        });
      } finally {
        setSubmitBusy(null);
      }
      return;
    }
    if (mode === "url") {
      const url = String(form.get("url"));
      setPreviewError("");
      if (!webPreview) {
        setPreviewBusy(true);
        try {
          const preview = await onPreviewUrl({
            ...common,
            url,
            ...(wechatCaptureRequired
              ? { captured_content: capturedContent }
              : {}),
          });
          setWebPreview(preview);
          setLanguagePair(preview.language_pair);
        } catch (error) {
          if (
            error instanceof ApiError &&
            [
              "wechat_verification_required",
              "wechat_capture_unpaired",
            ].includes(error.code)
          ) {
            setWechatCaptureRequired(true);
          }
          setPreviewError(
            error instanceof Error ? error.message : "网页分析失败",
          );
        } finally {
          setPreviewBusy(false);
        }
        return;
      }
      const confirmedPairs = webPreview.pairs.filter(
        (pair) => pair.included && pair.source_text.trim(),
      );
      if (!confirmedPairs.length) {
        setPreviewError("请至少保留一组有原文内容的双语段落。");
        return;
      }
      setSubmitBusy("url");
      try {
        await onImportUrl({
          ...common,
          url,
          language_pair: webPreview.language_pair,
          catti_type:
            webPreview.language_pair === "zh-ja" ? "中译日" : "日译中",
          reference_label:
            String(form.get("reference_label")) || webPreview.reference_label,
          adapter: webPreview.adapter,
          confirmed_pairs: confirmedPairs,
        });
      } finally {
        setSubmitBusy(null);
      }
      return;
    }
    const file = form.get("file");
    if (!(file instanceof File) || file.size === 0)
      throw new Error("请选择要导入的文件");
    const upload = new FormData();
    Object.entries(common).forEach(([key, value]) => upload.append(key, value));
    upload.append("file", file);
    setSubmitBusy("file");
    try {
      await onUpload(upload);
    } finally {
      setSubmitBusy(null);
    }
  };
  return (
    <form
      className="inline-form import-form"
      onSubmit={submit}
      aria-busy={formBusy}
    >
      {formBusy && (
        <div className="import-processing-overlay" role="status" aria-live="assertive">
          <span className="processing-spinner" aria-hidden="true" />
          <div>
            <b>{importProcessingLabel}</b>
            <p>正在处理，请勿切换页面或刷新；完成后会自动进入下一步。</p>
          </div>
        </div>
      )}
      <div className="form-heading">
        <h2>导入私人练习材料</h2>
        <button type="button" onClick={onClose} disabled={formBusy}>
          ×
        </button>
      </div>
      <div className="import-mode" role="tablist" aria-label="导入方式">
        <button
          type="button"
          className={mode === "paste" ? "active" : ""}
          disabled={formBusy}
          onClick={() => {
            setMode("paste");
            setWebPreview(null);
            setPreviewError("");
            setWechatCaptureRequired(false);
            setCapturedContent("");
            resetTextPreview();
          }}
        >
          粘贴文本
        </button>
        <button
          type="button"
          className={mode === "file" ? "active" : ""}
          disabled={formBusy}
          onClick={() => {
            setMode("file");
            setWebPreview(null);
            setPreviewError("");
            setWechatCaptureRequired(false);
            setCapturedContent("");
            resetTextPreview();
          }}
        >
          导入文件
        </button>
        <button
          type="button"
          className={mode === "url" ? "active" : ""}
          disabled={formBusy}
          onClick={() => {
            setMode("url");
            setPreviewError("");
            resetTextPreview();
          }}
        >
          导入网页
        </button>
      </div>
      <div className="form-two">
        <label>
          标题
          <input
            name="title"
            ref={titleInputRef}
            required={
              mode !== "paste" || textImportMode === "direct" || Boolean(textPreview)
            }
            placeholder="材料标题"
          />
        </label>
        <label>
          主题
          <input name="topic" defaultValue="未分类" />
        </label>
      </div>
      <label>
        翻译方向
        <select
          name="language_pair"
          value={languagePair}
          disabled={Boolean(webPreview || textPreview)}
          onChange={(event) => {
            setLanguagePair(event.target.value as "ja-zh" | "zh-ja");
            resetTextPreview();
          }}
        >
          <option value="ja-zh">日译中</option>
          <option value="zh-ja">中译日</option>
        </select>
      </label>
      <label>
        关联来源
        <select name="source_id">
          <option value="">手动导入</option>
          {sources.map((source) => (
            <option value={source.id} key={source.id}>
              {source.name}
            </option>
          ))}
        </select>
      </label>
      {mode === "paste" && (
        <>
          <div
            className="calibration-options text-import-options"
            role="radiogroup"
            aria-label="粘贴文本处理方式"
          >
            <span>导入处理</span>
            <label>
              <input
                type="radio"
                name="text_import_mode"
                checked={textImportMode === "direct"}
                onChange={() => {
                  setTextImportMode("direct");
                  resetTextPreview();
                }}
              />
              直接导入
            </label>
            <label>
              <input
                type="radio"
                name="text_import_mode"
                checked={textImportMode === "smart"}
                onChange={() => {
                  setTextImportMode("smart");
                  resetTextPreview();
                }}
              />
              智能识别双语段落后确认
            </label>
            <label>
              <input
                type="radio"
                name="text_import_mode"
                checked={textImportMode === "ai"}
                onChange={() => {
                  setTextImportMode("ai");
                  resetTextPreview();
                }}
              />
              AI 辅助双语配对后确认
            </label>
          </div>
          {textImportMode === "smart" && (
            <p className="form-note">
              系统会识别交替出现的中日原文和译文段落，并在导入前让你逐组确认；结果不会自动保存。
            </p>
          )}
          {textImportMode === "ai" && (
            <label>
              用于 AI 双语配对的模型
              <select
                value={textAiProviderId}
                onChange={(event) => {
                  setTextAiProviderId(event.target.value);
                  resetTextPreview();
                }}
              >
                <option value="">选择已测试模型…</option>
                {availableTextAiProviders.map((provider) => (
                  <option value={provider.id} key={provider.id}>
                    {provider.label} · {provider.model}
                  </option>
                ))}
              </select>
              <small className="form-note">
                仅在你点击“AI 配对并进入确认”后，粘贴的双语文本才会发送给所选模型；AI 只给配对建议，不会自动导入。
              </small>
            </label>
          )}
          {textImportMode === "ai" && !availableTextAiProviders.length && (
            <p className="web-import-warning" role="status">
              暂无已完成连接测试的模型。请先到“配置模型”保存并测试一个模型，或改用智能识别。
            </p>
          )}
          <label>
            原文 URL（可选）
            <input name="source_url" placeholder="https://…" />
          </label>
          <label>
            {textImportMode === "direct"
              ? languagePair === "zh-ja"
                ? "中文原文"
                : "日文原文"
              : "交替的原文与译文"}
            <textarea
              name="text"
              required
              value={pasteText}
              onChange={(event) => {
                setPasteText(event.target.value);
                resetTextPreview();
              }}
              placeholder={
                textImportMode === "direct"
                  ? `粘贴${languagePair === "zh-ja" ? "中文" : "日文"}原文，导入后仍可通过“保存原文”创建修订版本。`
                  : "保留段落换行粘贴：原文段落、对应译文段落、下一段原文、下一段译文……"
              }
            />
          </label>
          {textPreviewError && (
            <p className="web-import-error" role="alert">
              {textPreviewError}
            </p>
          )}
          {textPreview && (
            <section
              className="web-calibration text-pair-calibration"
              aria-label="双语文本识别确认"
            >
              <div className="web-calibration-heading">
                <div>
                  <p className="eyebrow">
                    {textPreview.mode === "ai" ? "AI 双语配对" : "智能双语识别"}
                  </p>
                  <h3>确认原文与参考译文的段落配对</h3>
                  <p>
                    已识别 {textPreview.pairs.length} 组
                    <span> · </span>
                    {textPreview.language_pair === "zh-ja"
                      ? "中文原文 → 日文参考译文"
                      : "日文原文 → 中文参考译文"}
                    {textPreview.provider_label
                      ? ` · 模型：${textPreview.provider_label}`
                      : " · 本地规则识别"}
                  </p>
                </div>
                <div className="text-pair-actions">
                  <button
                    type="button"
                    className="secondary-button"
                    onClick={swapTextDirection}
                  >
                    交换原文与译文
                  </button>
                  <button
                    type="button"
                    className="secondary-button"
                    onClick={resetTextPreview}
                  >
                    重新识别
                  </button>
                </div>
              </div>
              {textPreview.detected_title && (
                <p className="web-detected-title">
                  识别标题：{textPreview.detected_title}{" "}
                  <button
                    type="button"
                    className="secondary-button"
                    onClick={() => {
                      if (titleInputRef.current) {
                        titleInputRef.current.value = textPreview.detected_title;
                      }
                    }}
                  >
                    使用此标题
                  </button>
                </p>
              )}
              {textPreview.warnings.map((warning, index) => (
                <p className="web-import-warning" key={`${warning}-${index}`}>
                  {warning}
                </p>
              ))}
              <p className="calibration-note">
                确认保留的左侧原文会进入练习资料库，右侧译文会保存为该材料的参考译文；可直接修改、移动、删掉或补充每一组。
              </p>
              <div className="web-pair-labels" aria-hidden="true">
                <span>
                  {textPreview.language_pair === "zh-ja" ? "中文原文" : "日文原文"}
                </span>
                <span>
                  {textPreview.language_pair === "zh-ja"
                    ? "日文参考译文"
                    : "中文参考译文"}
                </span>
              </div>
              <div className="web-pair-list">
                {textPreview.pairs.map((pair, index) => (
                  <div
                    className={`web-pair-row ${pair.included ? "" : "excluded"}`}
                    key={pair.id}
                  >
                    <div className="web-pair-index">{index + 1}</div>
                    <textarea
                      aria-label={`第 ${index + 1} 组原文`}
                      value={pair.source_text}
                      onChange={(event) =>
                        updateTextPair(pair.id, { source_text: event.target.value })
                      }
                    />
                    <textarea
                      aria-label={`第 ${index + 1} 组参考译文`}
                      value={pair.reference_text}
                      onChange={(event) =>
                        updateTextPair(pair.id, { reference_text: event.target.value })
                      }
                    />
                    <div className="web-pair-actions">
                      <label>
                        <input
                          type="checkbox"
                          checked={pair.included}
                          onChange={(event) =>
                            updateTextPair(pair.id, {
                              included: event.target.checked,
                            })
                          }
                        />
                        保留
                      </label>
                      <button
                        type="button"
                        title="上移"
                        aria-label={`上移第 ${index + 1} 组`}
                        disabled={index === 0}
                        onClick={() => moveTextPair(index, -1)}
                      >
                        ↑
                      </button>
                      <button
                        type="button"
                        title="下移"
                        aria-label={`下移第 ${index + 1} 组`}
                        disabled={index === textPreview.pairs.length - 1}
                        onClick={() => moveTextPair(index, 1)}
                      >
                        ↓
                      </button>
                    </div>
                  </div>
                ))}
              </div>
              <button
                type="button"
                className="secondary-button web-add-pair"
                onClick={() =>
                  setTextPreview((current) =>
                    current
                      ? {
                          ...current,
                          pairs: [
                            ...current.pairs,
                            {
                              id: `local-text-pair-${Date.now()}`,
                              source_text: "",
                              reference_text: "",
                              source_language:
                                current.language_pair === "zh-ja" ? "zh" : "ja",
                              target_language:
                                current.language_pair === "zh-ja" ? "ja" : "zh",
                              included: true,
                            },
                          ],
                        }
                      : current,
                  )
                }
              >
                添加一组
              </button>
            </section>
          )}
        </>
      )}
      {mode === "file" && (
        <>
          <label>
            选择文件
            <input
              name="file"
              type="file"
              required
              accept=".txt,.md,.markdown,.docx,.pdf,text/plain,text/markdown,application/pdf,application/vnd.openxmlformats-officedocument.wordprocessingml.document"
            />
          </label>
          <p className="form-note">
            支持 TXT、Markdown、DOCX 和文本型
            PDF；原文件将仅保存在本地私有资料目录。
          </p>
        </>
      )}
      {mode === "url" && (
        <>
          <label>
            网页地址
            <input
              name="url"
              type="url"
              required
              placeholder="https://…"
              onChange={() => {
                setWebPreview(null);
                setPreviewError("");
                setWechatCaptureRequired(false);
                setCapturedContent("");
              }}
            />
          </label>
          <p className="form-note">
            先分析网页正文和双语结构，人工校准后才会保存；本机、内网地址和跳转页面会被拒绝。
          </p>
          {previewError && (
            <p className="web-import-error" role="alert">
              {previewError}
            </p>
          )}
          {wechatCaptureRequired && !webPreview && (
            <section
              className="wechat-capture-fallback"
              aria-label="微信公众号正文后备导入"
            >
              <div>
                <h3>改用复制正文校准</h3>
                <p>
                  在浏览器中完成微信验证后，复制文章标题与正文；系统会在本机识别中日段落，不会把内容发送给第三方服务。
                </p>
              </div>
              <label>
                粘贴公众号正文
                <textarea
                  value={capturedContent}
                  onChange={(event) => setCapturedContent(event.target.value)}
                  placeholder="保留文章中的段落换行，正文前后的公众号说明可以一并粘贴"
                  required
                />
              </label>
            </section>
          )}
          {webPreview && (
            <section className="web-calibration" aria-label="网页双语校准">
              <div className="web-calibration-heading">
                <div>
                  <h3>网页双语校准</h3>
                  <p>
                    {webPreview.adapter === "people_japanese_bilingual"
                      ? "人民网日文版中日对译适配器"
                      : webPreview.adapter === "wechat_bilingual"
                        ? "微信公众号双语正文适配器"
                        : webPreview.adapter === "wechat_captured_bilingual"
                          ? "微信公众号复制正文适配器"
                        : "通用网页正文提取"}
                    <span> · </span>
                    已识别 {webPreview.pairs.length} 组
                    <span> · </span>
                    {webPreview.language_pair === "zh-ja"
                      ? "中文原文 → 日文译文"
                      : "日文原文 → 中文译文"}
                  </p>
                </div>
                <button
                  type="button"
                  className="secondary-button"
                  onClick={swapWebDirection}
                >
                  交换原文与译文
                </button>
              </div>
              {webPreview.detected_title && (
                <p className="web-detected-title">
                  识别标题：{webPreview.detected_title}
                </p>
              )}
              {webPreview.warnings.map((warning, index) => (
                <p className="web-import-warning" key={`${warning}-${index}`}>
                  {warning}
                </p>
              ))}
              <div className="web-pair-labels" aria-hidden="true">
                <span>
                  {webPreview.language_pair === "zh-ja"
                    ? "中文原文"
                    : "日文原文"}
                </span>
                <span>
                  {webPreview.language_pair === "zh-ja"
                    ? "日文参考译文"
                    : "中文参考译文"}
                </span>
              </div>
              <div className="web-pair-list">
                {webPreview.pairs.map((pair, index) => (
                  <div
                    className={`web-pair-row ${pair.included ? "" : "excluded"}`}
                    key={pair.id}
                  >
                    <div className="web-pair-index">{index + 1}</div>
                    <textarea
                      aria-label={`第 ${index + 1} 组原文`}
                      value={pair.source_text}
                      onChange={(event) =>
                        updateWebPair(pair.id, {
                          source_text: event.target.value,
                        })
                      }
                    />
                    <textarea
                      aria-label={`第 ${index + 1} 组参考译文`}
                      value={pair.reference_text}
                      onChange={(event) =>
                        updateWebPair(pair.id, {
                          reference_text: event.target.value,
                        })
                      }
                    />
                    <div className="web-pair-actions">
                      <label>
                        <input
                          type="checkbox"
                          checked={pair.included}
                          onChange={(event) =>
                            updateWebPair(pair.id, {
                              included: event.target.checked,
                            })
                          }
                        />
                        保留
                      </label>
                      <button
                        type="button"
                        title="上移"
                        aria-label={`上移第 ${index + 1} 组`}
                        disabled={index === 0}
                        onClick={() => moveWebPair(index, -1)}
                      >
                        ↑
                      </button>
                      <button
                        type="button"
                        title="下移"
                        aria-label={`下移第 ${index + 1} 组`}
                        disabled={index === webPreview.pairs.length - 1}
                        onClick={() => moveWebPair(index, 1)}
                      >
                        ↓
                      </button>
                    </div>
                  </div>
                ))}
              </div>
              <button
                type="button"
                className="secondary-button web-add-pair"
                onClick={() =>
                  setWebPreview((current) =>
                    current
                      ? {
                          ...current,
                          pairs: [
                            ...current.pairs,
                            {
                              id: `local-pair-${Date.now()}`,
                              source_text: "",
                              reference_text: "",
                              source_language:
                                current.language_pair === "zh-ja" ? "zh" : "ja",
                              target_language:
                                current.language_pair === "zh-ja" ? "ja" : "zh",
                              included: true,
                            },
                          ],
                        }
                      : current,
                  )
                }
              >
                添加一组
              </button>
            </section>
          )}
        </>
      )}
      {mode !== "url" && !(mode === "paste" && textImportMode !== "direct") && (
        <>
          <label>
            参考译文（可选）
            <textarea
              name="reference_text"
              placeholder="录入官方译文或其他参考译文"
            />
          </label>
          <label>
            参考译文来源
            <input name="reference_label" placeholder="例如：教材配套答案" />
          </label>
        </>
      )}
      <button
        className="primary-button"
        type="submit"
        disabled={
          formBusy ||
          (mode === "url" &&
            wechatCaptureRequired &&
            !capturedContent.trim())
        }
      >
        {mode === "file"
          ? submitBusy === "file"
            ? "正在提取并导入文件…"
            : "提取并导入文件"
          : mode === "url"
            ? webPreview
              ? submitBusy === "url"
                ? "正在导入校准内容…"
                : "确认校准并导入"
              : previewBusy
                ? "正在分析网页…"
                : wechatCaptureRequired
                ? "分析已复制正文"
                : "分析网页内容"
            : textPreview
              ? submitBusy === "text"
                ? "正在保存双语材料…"
                : "确认双语段落并导入"
              : textPreviewBusy
                ? textImportMode === "ai"
                  ? "正在 AI 配对…"
                  : "正在识别双语段落…"
                : textImportMode === "smart"
                  ? "智能识别双语段落"
                  : textImportMode === "ai"
                    ? "AI 配对并进入确认"
                    : submitBusy === "direct"
                      ? "正在导入私人资料库…"
                      : "导入私人资料库"}
      </button>
    </form>
  );
}

function CalibrationPanel({
  calibration,
  busy,
  onClose,
  onApply,
}: {
  calibration: Calibration;
  busy: boolean;
  onClose: () => void;
  onApply: (
    blocks: ExtractionBlock[],
    unit: "paragraph" | "sentence",
  ) => Promise<void>;
}) {
  const [blocks, setBlocks] = useState<ExtractionBlock[]>(() =>
    calibration.blocks.slice().sort((a, b) => a.sort_order - b.sort_order),
  );
  const [unit, setUnit] = useState<"paragraph" | "sentence">("paragraph");
  const updateBlock = (id: string, update: Partial<ExtractionBlock>) =>
    setBlocks((current) =>
      current.map((block) =>
        block.id === id ? { ...block, ...update } : block,
      ),
    );
  const move = (index: number, direction: -1 | 1) =>
    setBlocks((current) => {
      const target = index + direction;
      if (target < 0 || target >= current.length) return current;
      const next = current.slice();
      [next[index], next[target]] = [next[target], next[index]];
      return next.map((block, order) => ({ ...block, sort_order: order }));
    });
  const mergeUp = (index: number) =>
    setBlocks((current) => {
      if (index === 0) return current;
      const next = current.slice();
      const previous = next[index - 1];
      const block = next[index];
      next[index - 1] = {
        ...previous,
        text: `${previous.text}\n${block.text}`.trim(),
        included: previous.included || block.included,
        role:
          previous.role === "body" || block.role === "body"
            ? "body"
            : previous.role,
      };
      next[index] = { ...block, included: false, text: "" };
      return next;
    });
  const splitSentences = (index: number) =>
    setBlocks((current) => {
      const block = current[index];
      const parts = block.text
        .split(/(?<=[。！？!?])\s*/)
        .map((item) => item.trim())
        .filter(Boolean);
      if (parts.length < 2) return current;
      const additions = parts.map((text, offset) => ({
        ...block,
        id: offset === 0 ? block.id : `local-${block.id}-${offset}`,
        text,
        sort_order: block.sort_order + offset,
      }));
      return [
        ...current.slice(0, index),
        ...additions,
        ...current.slice(index + 1),
      ].map((item, order) => ({ ...item, sort_order: order }));
    });
  return (
    <section className="calibration-panel" aria-label="PDF 导入校准台">
      <div className="section-title">
        <div>
          <p className="eyebrow">PDF 导入校准台</p>
          <h2>确认正文，再生成新的原文版本</h2>
          <p className="calibration-note">
            识别质量 {Math.round(calibration.draft.quality_score * 100)}% ·{" "}
            {calibration.draft.extraction_mode}
            。被排除的块仍留在候选稿，当前原文和历史评阅不会被改动。
          </p>
        </div>
        <button className="secondary-button" onClick={onClose}>
          稍后校准
        </button>
      </div>
      <div className="calibration-options">
        <span>翻译单元</span>
        <label>
          <input
            type="radio"
            checked={unit === "paragraph"}
            onChange={() => setUnit("paragraph")}
          />
          按段落
        </label>
        <label>
          <input
            type="radio"
            checked={unit === "sentence"}
            onChange={() => setUnit("sentence")}
          />
          按句细分
        </label>
        <button
          className="primary-button compact"
          disabled={
            busy || !blocks.some((item) => item.included && item.text.trim())
          }
          onClick={() =>
            void onApply(
              blocks.filter((item) => item.text.trim()),
              unit,
            )
          }
        >
          保存为新版本
        </button>
      </div>
      <div className="calibration-blocks">
        {blocks.map((block, index) => (
          <article
            className={`calibration-block ${block.included ? "included" : "excluded"}`}
            key={block.id || index}
          >
            <div className="calibration-block-head">
              <span>
                第 {block.page_number} 页 · {index + 1}
              </span>
              <label className="block-include">
                <input
                  type="checkbox"
                  checked={block.included}
                  onChange={(event) =>
                    updateBlock(block.id, { included: event.target.checked })
                  }
                />
                用于原文
              </label>
              <select
                value={block.role}
                onChange={(event) =>
                  updateBlock(block.id, {
                    role: event.target.value as ExtractionBlock["role"],
                  })
                }
              >
                <option value="title">标题</option>
                <option value="body">正文</option>
                <option value="metadata">资料信息</option>
                <option value="header">页眉</option>
                <option value="footer">页脚</option>
              </select>
            </div>
            <textarea
              value={block.text}
              onChange={(event) =>
                updateBlock(block.id, { text: event.target.value })
              }
              aria-label={`校准块 ${index + 1}`}
            />
            <div className="calibration-actions">
              <button onClick={() => move(index, -1)} disabled={index === 0}>
                上移
              </button>
              <button
                onClick={() => move(index, 1)}
                disabled={index === blocks.length - 1}
              >
                下移
              </button>
              <button onClick={() => mergeUp(index)} disabled={index === 0}>
                合并到上段
              </button>
              <button onClick={() => splitSentences(index)}>按句拆分</button>
            </div>
          </article>
        ))}
      </div>
    </section>
  );
}

function SubscriptionForm({
  sources,
  onClose,
  onCreate,
}: {
  sources: Source[];
  onClose: () => void;
  onCreate: (payload: Record<string, string | number>) => Promise<void>;
}) {
  const submit = async (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    const form = new FormData(event.currentTarget);
    await onCreate({
      name: String(form.get("name")),
      feed_url: String(form.get("feed_url")),
      source_id: String(form.get("source_id")) || "",
      interval_hours: Number(form.get("interval_hours")),
    });
  };
  return (
    <form className="inline-form" onSubmit={submit}>
      <div className="form-heading">
        <h2>添加来源订阅</h2>
        <button type="button" onClick={onClose}>
          ×
        </button>
      </div>
      <label>
        订阅名称
        <input name="name" required placeholder="例如：日本政府 RSS" />
      </label>
      <label>
        RSS 或 Atom 地址
        <input
          name="feed_url"
          type="url"
          required
          placeholder="https://example.jp/feed.xml"
        />
      </label>
      <div className="form-two">
        <label>
          关联来源
          <select name="source_id">
            <option value="">暂不关联</option>
            {sources.map((source) => (
              <option key={source.id} value={source.id}>
                {source.name}
              </option>
            ))}
          </select>
        </label>
        <label>
          检查间隔（小时）
          <input
            name="interval_hours"
            type="number"
            min="1"
            max="720"
            defaultValue="24"
          />
        </label>
      </div>
      <p className="form-note">
        首版只保存订阅并按需检查；每条新增内容都停留在待审核区，须由你确认后才可进入私有资料库。
      </p>
      <button className="primary-button" type="submit">
        保存订阅
      </button>
    </form>
  );
}

function ProviderForm({
  draftStore,
  onClose,
  onCreate,
}: {
  draftStore: CattiDraftStore | null;
  onClose: () => void;
  onCreate: (payload: Record<string, string | number>) => Promise<void>;
}) {
  const [providerType, setProviderType] = useState<
    "deepseek" | "openai" | "openai_compatible"
  >("deepseek");
  const [label, setLabel] = useState("");
  const [model, setModel] = useState("deepseek-v4-flash");
  const [baseUrl, setBaseUrl] = useState("");
  const [apiKey, setApiKey] = useState("");
  const [timeout, setTimeout] = useState("45");
  const [thinkingMode, setThinkingMode] = useState<
    "disabled" | "enabled" | "auto"
  >("disabled");
  const [reasoningEffort, setReasoningEffort] = useState<
    "standard" | "low" | "high" | "max"
  >("standard");
  const [apiStyle, setApiStyle] = useState<"auto" | "responses" | "chat_completions">("auto");
  const [submitting, setSubmitting] = useState(false);
  const [error, setError] = useState("");
  const restoredModelDraftRef = useRef(false);
  useEffect(() => {
    if (!draftStore || restoredModelDraftRef.current) return;
    const handle = window.setTimeout(() => {
      const saved = draftStore.loadModelForm("new-provider");
      if (saved) {
        if (saved.providerType === "deepseek" || saved.providerType === "openai" || saved.providerType === "openai_compatible")
          setProviderType(saved.providerType);
        if (typeof saved.label === "string") setLabel(saved.label);
        if (typeof saved.model === "string") setModel(saved.model);
        if (typeof saved.baseUrl === "string") setBaseUrl(saved.baseUrl);
        if (typeof saved.timeout === "string") setTimeout(saved.timeout);
        if (saved.thinkingMode === "disabled" || saved.thinkingMode === "enabled" || saved.thinkingMode === "auto")
          setThinkingMode(saved.thinkingMode);
        if (saved.reasoningEffort === "standard" || saved.reasoningEffort === "low" || saved.reasoningEffort === "high" || saved.reasoningEffort === "max")
          setReasoningEffort(saved.reasoningEffort);
        if (saved.apiStyle === "auto" || saved.apiStyle === "responses" || saved.apiStyle === "chat_completions")
          setApiStyle(saved.apiStyle);
      }
      restoredModelDraftRef.current = true;
    }, 0);
    return () => window.clearTimeout(handle);
  }, [draftStore]);
  useEffect(() => {
    if (!draftStore || !restoredModelDraftRef.current) return;
    const handle = window.setTimeout(() => {
      draftStore.saveModelForm("new-provider", {
        providerType,
        label,
        model,
        baseUrl,
        timeout,
        thinkingMode,
        reasoningEffort,
        apiStyle,
      });
    }, 180);
    return () => window.clearTimeout(handle);
  }, [
    apiStyle,
    baseUrl,
    draftStore,
    label,
    model,
    providerType,
    reasoningEffort,
    thinkingMode,
    timeout,
  ]);
  const changeProvider = (
    next: "deepseek" | "openai" | "openai_compatible",
  ) => {
    setProviderType(next);
    if (next === "deepseek") {
      setModel("deepseek-v4-flash");
      setBaseUrl("");
      setApiStyle("chat_completions");
    } else if (next === "openai") {
      setModel("");
      setBaseUrl("");
      setApiStyle("responses");
    } else {
      setModel("");
      setBaseUrl("");
      setApiStyle("auto");
    }
  };
  const submit = async (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    if (submitting) return;
    setError("");
    setSubmitting(true);
    try {
      await onCreate({
        label,
        provider_type: providerType,
        model,
        base_url: baseUrl,
        api_key: apiKey,
        timeout_seconds: Number(timeout),
        thinking_mode: thinkingMode,
        reasoning_effort: reasoningEffort,
        api_style: apiStyle,
      });
      draftStore?.clearModelForm("new-provider");
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : "模型配置保存失败");
    } finally {
      setSubmitting(false);
    }
  };
  return (
    <form
      className="inline-form provider-form"
      onSubmit={(event) => void submit(event)}
    >
      <div className="form-heading">
        <h2>添加真实模型 API</h2>
        <button type="button" onClick={onClose}>
          ×
        </button>
      </div>
      <label>
        服务商
        <select
          value={providerType}
          onChange={(event) =>
            changeProvider(
              event.target.value as "deepseek" | "openai" | "openai_compatible",
            )
          }
        >
          <option value="deepseek">DeepSeek</option>
          <option value="openai">OpenAI API</option>
          <option value="openai_compatible">其他 OpenAI-compatible</option>
        </select>
      </label>
      <label>
        显示名称
        <input
          value={label}
          onChange={(event) => setLabel(event.target.value)}
          required
          placeholder={
            providerType === "openai"
              ? "例如：我的 OpenAI API"
              : "例如：我的 DeepSeek"
          }
        />
      </label>
      <div className="form-two">
        <label>
          模型名称
          <input
            value={model}
            onChange={(event) => setModel(event.target.value)}
            required
            placeholder={
              providerType === "deepseek"
                ? "deepseek-v4-flash"
                : "填写 OpenAI Platform 或中转方提供的模型名"
            }
          />
        </label>
        <label>
          超时秒数
          <input
            value={timeout}
            onChange={(event) => setTimeout(event.target.value)}
            type="number"
            min="10"
            max="180"
          />
        </label>
      </div>
      <label>
        Base URL（官方 OpenAI/DeepSeek 可留空）
        <input
          value={baseUrl}
          onChange={(event) => setBaseUrl(event.target.value)}
          placeholder={
            providerType === "deepseek"
              ? "https://api.deepseek.com"
              : providerType === "openai"
                ? "https://api.openai.com/v1"
                : "中转服务提供的 Base URL"
          }
        />
      </label>
      <label>调用接口<select value={apiStyle} onChange={(event) => setApiStyle(event.target.value as "auto" | "responses" | "chat_completions")}><option value="auto">自动（OpenAI 官方用 Responses，第三方用 Chat Completions）</option><option value="responses">Responses API</option><option value="chat_completions">Chat Completions</option></select></label>
      {providerType === "openai_compatible" && (
        <p className="form-note">
          大多数 GPT 中转请选择或保留 Chat Completions，Base URL 填到版本根路径（通常以
          <code>/v1</code> 结尾），不要填完整的 <code>/chat/completions</code>。GPT-5
          会自动使用兼容参数；若中转只支持 Responses，再手动切换即可。
        </p>
      )}
      <div className="form-two">
        <label>
          思考模式
          <select
            value={thinkingMode}
            onChange={(event) =>
              setThinkingMode(
                event.target.value as "disabled" | "enabled" | "auto",
              )
            }
          >
            <option value="disabled">关闭（评阅更稳定）</option>
            <option value="enabled">启用深度思考</option>
            <option value="auto">交由模型决定</option>
          </select>
        </label>
        <label>
          推理强度
          <select
            value={reasoningEffort}
            onChange={(event) =>
              setReasoningEffort(
                event.target.value as "standard" | "low" | "high" | "max",
              )
            }
          >
            <option value="standard">默认</option>
            <option value="low">低</option>
            <option value="high">高</option>
            <option value="max">最大</option>
          </select>
        </label>
      </div>
      <label>
        API Key
        <input
          value={apiKey}
          onChange={(event) => setApiKey(event.target.value)}
          type="password"
          required
          autoComplete="off"
          placeholder="仅保存到受保护的密钥存储"
        />
      </label>
      <p className="form-note">
        ChatGPT Plus/Pro 订阅不能直接作为 API Key 使用。选择 OpenAI API 后，请填
        OpenAI Platform 独立创建的 API Key 和该项目可用的模型名；API 费用与
        ChatGPT 订阅分开。
      </p>
      {error && (
        <p className="form-error" role="alert">
          {error}
        </p>
      )}
      <button className="primary-button" type="submit" disabled={submitting}>
        {submitting ? "正在保存…" : "保存并等待测试"}
      </button>
    </form>
  );
}

function ProviderMaintenance({
  providers,
  busy,
  draftStore,
  onTest,
  onUpdate,
  onDelete,
}: {
  providers: Provider[];
  busy: boolean;
  draftStore: CattiDraftStore | null;
  onTest: (provider: Provider) => void;
  onUpdate: (
    provider: Provider,
    payload: Record<string, string | number>,
  ) => Promise<void>;
  onDelete: (provider: Provider) => void;
}) {
  const [editing, setEditing] = useState<Provider | null>(null);
  return (
    <section className="page-content provider-maintenance">
      <section className="surface-card">
        <div className="section-title">
          <div>
            <p className="eyebrow">配置维护</p>
            <h2>编辑或删除模型</h2>
            <p className="form-note">
              DeepSeek 官方兼容配置：Base URL 为{" "}
              <code>https://api.deepseek.com</code>，模型可使用{" "}
              <code>deepseek-v4-flash</code> 或 <code>deepseek-v4-pro</code>
              。保存修改后需要重新测试。
            </p>
          </div>
        </div>
        {editing && (
          <ProviderProfileEditor
            key={editing.id}
            provider={editing}
            draftStore={draftStore}
            onClose={() => setEditing(null)}
            onSave={async (payload) => {
              await onUpdate(editing, payload);
              setEditing(null);
            }}
          />
        )}
        <div className="provider-maintenance-list">
          {providers.map((provider) => (
            <article className="provider-maintenance-row" key={provider.id}>
              <div>
                <b>{provider.label}</b>
                <small>
                  {provider.provider_type} · {provider.model} ·{" "}
                  {provider.base_url}
                </small>
                <small>
                  {provider.key_present
                    ? "API Key 已安全保存（不会回显）"
                    : "未找到 API Key"}
                </small>
              </div>
              <div className="provider-maintenance-actions">
                <button
                  className="secondary-button"
                  disabled={busy}
                  onClick={() => onTest(provider)}
                >
                  测试
                </button>
                <button
                  className="secondary-button"
                  disabled={busy}
                  onClick={() => setEditing(provider)}
                >
                  编辑
                </button>
                <button
                  className="danger-button"
                  disabled={busy}
                  onClick={() => onDelete(provider)}
                >
                  删除
                </button>
              </div>
            </article>
          ))}
        </div>
      </section>
    </section>
  );
}

function ProviderProfileEditor({
  provider,
  draftStore,
  onClose,
  onSave,
}: {
  provider: Provider;
  draftStore: CattiDraftStore | null;
  onClose: () => void;
  onSave: (payload: Record<string, string | number>) => Promise<void>;
}) {
  const [providerType, setProviderType] = useState(provider.provider_type);
  const [label, setLabel] = useState(provider.label);
  const [model, setModel] = useState(provider.model);
  const [baseUrl, setBaseUrl] = useState(provider.base_url ?? "");
  const [apiKey, setApiKey] = useState("");
  const [timeout, setTimeout] = useState(
    String(provider.timeout_seconds ?? 45),
  );
  const [thinkingMode, setThinkingMode] = useState(
    provider.thinking_mode ?? "disabled",
  );
  const [reasoningEffort, setReasoningEffort] = useState(
    provider.reasoning_effort ?? "standard",
  );
  const [apiStyle, setApiStyle] = useState<"auto" | "responses" | "chat_completions">(provider.api_style ?? "auto");
  const restoredModelDraftRef = useRef(false);
  const modelDraftScope = `provider:${provider.id}`;
  useEffect(() => {
    if (!draftStore || restoredModelDraftRef.current) return;
    const handle = window.setTimeout(() => {
      const saved = draftStore.loadModelForm(modelDraftScope);
      if (saved) {
        if (saved.providerType === "deepseek" || saved.providerType === "openai" || saved.providerType === "openai_compatible")
          setProviderType(saved.providerType);
        if (typeof saved.label === "string") setLabel(saved.label);
        if (typeof saved.model === "string") setModel(saved.model);
        if (typeof saved.baseUrl === "string") setBaseUrl(saved.baseUrl);
        if (typeof saved.timeout === "string") setTimeout(saved.timeout);
        if (saved.thinkingMode === "disabled" || saved.thinkingMode === "enabled" || saved.thinkingMode === "auto")
          setThinkingMode(saved.thinkingMode);
        if (saved.reasoningEffort === "standard" || saved.reasoningEffort === "low" || saved.reasoningEffort === "high" || saved.reasoningEffort === "max")
          setReasoningEffort(saved.reasoningEffort);
        if (saved.apiStyle === "auto" || saved.apiStyle === "responses" || saved.apiStyle === "chat_completions")
          setApiStyle(saved.apiStyle);
      }
      restoredModelDraftRef.current = true;
    }, 0);
    return () => window.clearTimeout(handle);
  }, [draftStore, modelDraftScope]);
  useEffect(() => {
    if (!draftStore || !restoredModelDraftRef.current) return;
    const handle = window.setTimeout(() => {
      draftStore.saveModelForm(modelDraftScope, {
        providerType,
        label,
        model,
        baseUrl,
        timeout,
        thinkingMode,
        reasoningEffort,
        apiStyle,
      });
    }, 180);
    return () => window.clearTimeout(handle);
  }, [
    apiStyle,
    baseUrl,
    draftStore,
    label,
    model,
    modelDraftScope,
    providerType,
    reasoningEffort,
    thinkingMode,
    timeout,
  ]);
  const recommended =
    providerType === "deepseek"
      ? { base: "https://api.deepseek.com", model: "deepseek-v4-flash" }
      : providerType === "openai"
        ? { base: "https://api.openai.com/v1", model: model || "gpt-4.1-mini" }
        : { base: baseUrl, model };
  const submit = async (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    await onSave({
      label,
      provider_type: providerType,
      model,
      base_url: baseUrl,
      api_key: apiKey,
      timeout_seconds: Number(timeout),
      thinking_mode: thinkingMode,
      reasoning_effort: reasoningEffort,
      api_style: apiStyle,
    });
    draftStore?.clearModelForm(modelDraftScope);
  };
  return (
    <form
      className="inline-form provider-form editor-provider-form"
      onSubmit={(event) => void submit(event)}
    >
      <div className="form-heading">
        <h2>编辑：{provider.label}</h2>
        <button type="button" onClick={onClose}>
          ×
        </button>
      </div>
      <label>
        服务商
        <select
          value={providerType}
          onChange={(event) => setProviderType(event.target.value)}
        >
          <option value="deepseek">DeepSeek</option>
          <option value="openai">OpenAI API</option>
          <option value="openai_compatible">其他 OpenAI-compatible</option>
        </select>
      </label>
      <div className="form-two">
        <label>
          显示名称
          <input
            value={label}
            onChange={(event) => setLabel(event.target.value)}
            required
          />
        </label>
        <label>
          超时秒数
          <input
            value={timeout}
            onChange={(event) => setTimeout(event.target.value)}
            type="number"
            min="10"
            max="180"
            required
          />
        </label>
      </div>
      <div className="form-two">
        <label>
          模型名称
          <input
            value={model}
            onChange={(event) => setModel(event.target.value)}
            required
          />
        </label>
        <label>
          Base URL
          <input
            value={baseUrl}
            onChange={(event) => setBaseUrl(event.target.value)}
            placeholder={recommended.base}
          />
        </label>
      </div>
      {providerType === "deepseek" && (
        <button
          className="text-button recommended-provider-button"
          type="button"
          onClick={() => {
            setBaseUrl("https://api.deepseek.com");
            setModel("deepseek-v4-flash");
            setApiStyle("chat_completions");
          }}
        >
          使用 DeepSeek 官方推荐配置
        </button>
      )}
      <label>调用接口<select value={apiStyle} onChange={(event) => setApiStyle(event.target.value as "auto" | "responses" | "chat_completions")}><option value="auto">自动（OpenAI 官方用 Responses，第三方用 Chat Completions）</option><option value="responses">Responses API</option><option value="chat_completions">Chat Completions</option></select></label>
      {providerType === "openai_compatible" && (
        <p className="form-note">
          多数 GPT 中转使用 Chat Completions；Base URL 应填写版本根路径而不是完整接口地址。
          GPT-5 的兼容参数和 JSON 回退由后端自动处理。
        </p>
      )}
      <div className="form-two">
        <label>
          思考模式
          <select
            value={thinkingMode}
            onChange={(event) =>
              setThinkingMode(event.target.value as Provider["thinking_mode"])
            }
          >
            <option value="disabled">关闭（评阅更稳定）</option>
            <option value="enabled">启用深度思考</option>
            <option value="auto">交由模型决定</option>
          </select>
        </label>
        <label>
          推理强度
          <select
            value={reasoningEffort}
            onChange={(event) =>
              setReasoningEffort(
                event.target.value as Provider["reasoning_effort"],
              )
            }
          >
            <option value="standard">默认</option>
            <option value="low">低</option>
            <option value="high">高</option>
            <option value="max">最大</option>
          </select>
        </label>
      </div>
      <label>
        替换 API Key（可选）
        <input
          value={apiKey}
          onChange={(event) => setApiKey(event.target.value)}
          type="password"
          autoComplete="new-password"
          placeholder="留空则继续使用已保存的 API Key"
        />
      </label>
      <p className="form-note">
        思考强度只会传给支持该参数的模型；若第三方中转不兼容，会在连接测试中显示真实错误。修改不会显示或导出现有
        Key。
      </p>
      <div className="form-actions">
        <button className="secondary-button" type="button" onClick={onClose}>
          取消
        </button>
        <button className="primary-button" type="submit">
          保存并重新测试
        </button>
      </div>
    </form>
  );
}
