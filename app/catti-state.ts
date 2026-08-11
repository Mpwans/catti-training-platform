export type EvaluationLike = {
  run: { status: string };
  report: { status?: string };
};

export type TimeSortOrder = "newest" | "oldest";

export function sortByTimestamp<T>(
  items: readonly T[],
  order: TimeSortOrder,
  getTimestamp: (item: T) => string | null | undefined,
): T[] {
  const direction = order === "newest" ? -1 : 1;
  return items
    .map((item, index) => ({
      item,
      index,
      timestamp: Date.parse(getTimestamp(item) || ""),
    }))
    .sort((first, second) => {
      const firstMissing = Number.isNaN(first.timestamp);
      const secondMissing = Number.isNaN(second.timestamp);
      if (firstMissing !== secondMissing) return firstMissing ? 1 : -1;
      const difference = (first.timestamp - second.timestamp) * direction;
      return difference || first.index - second.index;
    })
    .map(({ item }) => item);
}

export function paginateItems<T>(
  items: readonly T[],
  requestedPage: number,
  pageSize: number,
) {
  const safePageSize = Math.max(1, Math.floor(pageSize));
  const totalPages = Math.max(1, Math.ceil(items.length / safePageSize));
  const page = Math.min(totalPages, Math.max(1, Math.floor(requestedPage) || 1));
  const start = (page - 1) * safePageSize;
  return {
    items: items.slice(start, start + safePageSize),
    page,
    pageSize: safePageSize,
    totalItems: items.length,
    totalPages,
  };
}

export type BackgroundTaskSnapshot = {
  id: string;
  status: string;
  created_at?: string;
  updated_at?: string;
};

export function isActiveBackgroundTask(task: Pick<BackgroundTaskSnapshot, "status">) {
  return task.status === "queued" || task.status === "running";
}

function backgroundTaskUpdatedAt(task: BackgroundTaskSnapshot) {
  const timestamp = Date.parse(task.updated_at || task.created_at || "");
  return Number.isNaN(timestamp) ? null : timestamp;
}

function backgroundTaskStatusRank(status: string) {
  if (["completed", "failed", "cancelled"].includes(status)) return 3;
  if (status === "running") return 2;
  if (status === "queued") return 1;
  return 0;
}

function newerTaskSnapshot<T extends BackgroundTaskSnapshot>(
  current: T,
  incoming: T,
) {
  const currentUpdatedAt = backgroundTaskUpdatedAt(current);
  const incomingUpdatedAt = backgroundTaskUpdatedAt(incoming);
  if (
    currentUpdatedAt !== null &&
    incomingUpdatedAt !== null &&
    currentUpdatedAt !== incomingUpdatedAt
  ) {
    return incomingUpdatedAt > currentUpdatedAt
      ? { ...current, ...incoming }
      : { ...incoming, ...current };
  }
  if (backgroundTaskStatusRank(incoming.status) > backgroundTaskStatusRank(current.status))
    return { ...current, ...incoming };
  return { ...incoming, ...current };
}

/**
 * Keep a locally-created active task visible when an older task-center fetch
 * finishes after the task was queued. The server remains authoritative once it
 * reports that task, including terminal state and retry transitions.
 */
export function mergeTaskCenterItems<T extends BackgroundTaskSnapshot>(
  current: readonly T[],
  incoming: readonly T[],
): T[] {
  const merged = new Map<string, T>();
  for (const task of current) merged.set(task.id, task);
  for (const task of incoming) {
    const existing = merged.get(task.id);
    merged.set(task.id, existing ? newerTaskSnapshot(existing, task) : task);
  }
  return [...merged.values()]
    .filter(
      (task) =>
        incoming.some((candidate) => candidate.id === task.id) ||
        isActiveBackgroundTask(task),
    )
    .sort((first, second) => {
      const firstActive = isActiveBackgroundTask(first);
      const secondActive = isActiveBackgroundTask(second);
      if (firstActive !== secondActive) return firstActive ? -1 : 1;
      return (backgroundTaskUpdatedAt(second) || 0) - (backgroundTaskUpdatedAt(first) || 0);
    });
}

type PromptDefaultLike = {
  id: string;
  purpose: string;
  language_pair: string;
  scope: "official" | "custom";
  status: string;
  is_default: number | boolean;
};

export type PromptDefaultState =
  | "personal_active"
  | "official_active"
  | "official_fallback"
  | "inactive";

export function promptDefaultState<T extends PromptDefaultLike>(
  prompts: T[],
  prompt: T,
): PromptDefaultState {
  if (prompt.status !== "current" || !prompt.is_default) return "inactive";
  if (prompt.scope === "custom") return "personal_active";
  const hasPersonalOverride = prompts.some(
    (candidate) =>
      candidate.scope === "custom" &&
      candidate.status === "current" &&
      Boolean(candidate.is_default) &&
      candidate.purpose === prompt.purpose &&
      (candidate.language_pair === prompt.language_pair ||
        candidate.language_pair === "any"),
  );
  return hasPersonalOverride ? "official_fallback" : "official_active";
}

export function nextEvaluationState<T extends EvaluationLike>(
  previous: T | null,
  incoming: T,
) {
  const completed =
    incoming.run.status === "completed" &&
    incoming.report.status === "completed";
  return {
    evaluation: completed ? incoming : previous,
    latestRun: incoming,
    annotationMode: completed || Boolean(previous),
    completed,
  };
}

export function dedupeReferences<T extends { id: string; generation_result_id?: string | null }>(
  items: T[],
): T[] {
  const seen = new Set<string>();
  return items.filter((item) => {
    const key = item.generation_result_id || item.id;
    if (seen.has(key)) return false;
    seen.add(key);
    return true;
  });
}

export function alignReferenceText(
  text: string,
  segments: { id: string }[],
) {
  return text
    .split(/\n\s*\n/)
    .map((part) => part.trim())
    .filter(Boolean)
    .map((part, index) => ({
      segment_id: segments[index]?.id ?? null,
      sort_order: index,
      text: part,
      matched: Boolean(segments[index]),
    }));
}

export function alignReferenceSegments(
  existing: {
    segment_id?: string | null;
    sort_order?: number;
    text: string;
    matched?: boolean;
  }[] | undefined,
  text: string,
  sourceSegments: { id: string }[],
) {
  const candidates =
    existing?.length && existing.some((segment) => segment.text.trim())
      ? existing
      : alignReferenceText(text, sourceSegments);
  return candidates.map((segment, index) => {
    const segmentId = segment.segment_id || sourceSegments[index]?.id || null;
    return {
      ...segment,
      segment_id: segmentId,
      sort_order: segment.sort_order ?? index,
      matched: Boolean(segmentId),
    };
  });
}

export function swapBilingualPairs<
  T extends {
    source_text: string;
    reference_text: string;
    source_language?: string;
    target_language?: string;
  },
>(pairs: T[]): T[] {
  return pairs.map((pair) => {
    const languages =
      "source_language" in pair || "target_language" in pair
        ? {
            source_language: pair.target_language,
            target_language: pair.source_language,
          }
        : {};
    return {
      ...pair,
      ...languages,
      source_text: pair.reference_text,
      reference_text: pair.source_text,
    } as T;
  });
}

type LocationIssue = {
  severity?: string;
  category?: string;
  source_quote?: string;
  target_quote?: string;
  source_start?: number | null;
  source_end?: number | null;
  target_start?: number | null;
  target_end?: number | null;
  provider_label?: string;
};

function intervalsOverlap(
  firstStart?: number | null,
  firstEnd?: number | null,
  secondStart?: number | null,
  secondEnd?: number | null,
) {
  return (
    typeof firstStart === "number" &&
    typeof firstEnd === "number" &&
    typeof secondStart === "number" &&
    typeof secondEnd === "number" &&
    Math.max(firstStart, secondStart) < Math.min(firstEnd, secondEnd)
  );
}

function compactQuote(value?: string) {
  return (value ?? "").normalize("NFKC").replace(/\s+/g, "");
}

function quotesOverlap(first?: string, second?: string) {
  const firstQuote = compactQuote(first);
  const secondQuote = compactQuote(second);
  return (
    Math.min(firstQuote.length, secondQuote.length) >= 4 &&
    (firstQuote.includes(secondQuote) || secondQuote.includes(firstQuote))
  );
}

export function issuesShareLocation(
  first: LocationIssue,
  second: LocationIssue,
) {
  const sourceMatches =
    intervalsOverlap(
      first.source_start,
      first.source_end,
      second.source_start,
      second.source_end,
    ) || quotesOverlap(first.source_quote, second.source_quote);
  const targetMatches =
    intervalsOverlap(
      first.target_start,
      first.target_end,
      second.target_start,
      second.target_end,
    ) || quotesOverlap(first.target_quote, second.target_quote);
  const sameCategory = (first.category ?? "") === (second.category ?? "");
  return (
    (sourceMatches && targetMatches) ||
    (sameCategory && (sourceMatches || targetMatches))
  );
}

export function mergeIssuesByLocation<T extends LocationIssue>(issues: T[]) {
  type Evidence = { provider: string; issue: T };
  type Merged = T & { provider_evidence: Evidence[] };
  const severityRank: Record<string, number> = {
    uncertain: 0,
    minor: 1,
    major: 2,
    critical: 3,
  };
  const merged: Merged[] = [];
  for (const issue of issues) {
    const provider = issue.provider_label || "模型评阅";
    const groupIndex = merged.findIndex(
      (candidate) =>
        !candidate.provider_evidence.some(
          (evidence) => evidence.provider === provider,
        ) && issuesShareLocation(candidate, issue),
    );
    if (groupIndex < 0) {
      merged.push({
        ...issue,
        provider_evidence: [{ provider, issue }],
      });
      continue;
    }
    const current = merged[groupIndex];
    const evidence = [...current.provider_evidence, { provider, issue }];
    const primary =
      (severityRank[issue.severity || "uncertain"] ?? 0) >
      (severityRank[current.severity || "uncertain"] ?? 0)
        ? issue
        : current;
    merged[groupIndex] = { ...primary, provider_evidence: evidence };
  }
  return merged;
}

export function withProviderLabel<T extends object>(
  issues: T[],
  providerLabel: string,
) {
  return issues.map((issue) => ({
    ...issue,
    provider_label: providerLabel,
  }));
}

function parseJsonValue<T>(value: string | undefined, fallback: T): T {
  if (!value) return fallback;
  try {
    return JSON.parse(value) as T;
  } catch {
    return fallback;
  }
}

function normalizeReviewTextList(value: unknown): string[] {
  if (typeof value === "string") {
    const text = value.trim();
    return text ? [text] : [];
  }
  if (!Array.isArray(value)) return [];

  // Some OpenAI-compatible models return a single strengths string despite
  // the requested array. Older saved records consequently contain one item
  // per character. Repair that representation before a detail view renders it.
  const rawItems = value.filter((item): item is string => typeof item === "string");
  if (
    rawItems.length >= 8 &&
    rawItems.every((item) => Array.from(item).length <= 1)
  ) {
    const restored = rawItems.join("").replace(/\s+/g, " ").trim();
    return restored ? [restored] : [];
  }
  return rawItems.map((item) => item.trim()).filter(Boolean);
}

export function parseModelReviewPayload<
  TIssue extends object = Record<string, unknown>,
>(result: {
  provider_label: string;
  dimensions_json?: string;
  issues_json?: string;
  strengths_json?: string;
}) {
  return {
    dimensions: parseJsonValue<Record<string, number>>(
      result.dimensions_json,
      {},
    ),
    issues: withProviderLabel(
      parseJsonValue<TIssue[]>(result.issues_json, []),
      result.provider_label,
    ),
    strengths: normalizeReviewTextList(
      parseJsonValue<unknown>(result.strengths_json, []),
    ),
  };
}

export function completeReportGroups<TConsensus, TDisagreement>(report: {
  consensus: TConsensus[];
  disagreements: TDisagreement[];
}) {
  return {
    consensus: report.consensus,
    disagreements: report.disagreements,
  };
}

export function materialMatchesLibraryFilter(
  material: {
    title?: string;
    topic?: string;
    source_name?: string | null;
    is_owner?: boolean;
    visibility?: string;
    status?: string;
    language_pair?: string;
    references?: unknown[];
  },
  filter: string,
  query: string,
) {
  const needle = query.trim().toLocaleLowerCase();
  const searchable = [material.title, material.topic, material.source_name]
    .filter(Boolean)
    .join(" ")
    .toLocaleLowerCase();
  if (needle && !searchable.includes(needle)) return false;
  if (filter === "mine") return material.is_owner !== false;
  if (filter === "public")
    return material.visibility === "public" && material.status === "published";
  if (filter === "reference") return Boolean(material.references?.length);
  if (filter === "ja-zh" || filter === "zh-ja")
    return material.language_pair === filter;
  return true;
}
