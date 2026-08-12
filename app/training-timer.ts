export type TrainingTimerStatus =
  | "running"
  | "paused"
  | "completed"
  | "expired"
  | "idle";

export type TrainingTimerSnapshot = {
  id: string | null;
  status: TrainingTimerStatus;
  duration_seconds: number;
  elapsed_ms: number;
  remaining_ms: number;
  lease_expires_at: string | null;
  version: number;
};

export type TrainingStateSnapshot = {
  server_now: string;
  timezone: string;
  local_date: string;
  today_training_seconds: number;
  lease_seconds: number;
  default_duration_seconds: number;
  timer: TrainingTimerSnapshot | null;
};

export type TrainingTimerDisplay = {
  durationSeconds: number;
  remainingMs: number;
  todayTrainingSeconds: number;
  running: boolean;
};

export type TrainingTimerMutation = "start" | "resume" | "pause" | "reset";

export type TrainingTimerMutationGate = {
  begin: () => number | null;
  finish: (generation: number) => boolean;
  isPending: () => boolean;
  generation: () => number;
  canApplySync: (generation: number) => boolean;
};

export type TrainingPreferenceSaveCoordinator = {
  enqueue: (durationSeconds: number) => void;
  isPending: () => boolean;
};

const DEFAULT_DURATION_SECONDS = 60 * 60;
const DEFAULT_LEASE_SECONDS = 90;

function finiteNumber(value: unknown, fallback = 0): number {
  const numberValue = Number(value);
  return Number.isFinite(numberValue) ? numberValue : fallback;
}

function timestamp(value: string | null | undefined): number | null {
  if (!value) return null;
  const parsed = Date.parse(value);
  return Number.isFinite(parsed) ? parsed : null;
}

function bounded(value: number, minimum: number, maximum: number): number {
  return Math.max(minimum, Math.min(maximum, value));
}

export function parseTrainingMinutesDraft(value: string): number | null {
  if (!value.trim()) return null;
  const minutes = Number(value);
  if (!Number.isFinite(minutes)) return null;
  return Math.min(240, Math.max(1, Math.round(minutes)));
}

export function commitTrainingMinutesDraft(
  value: string,
  fallbackDurationSeconds: number,
): { draftMinutes: string; durationSeconds: number; valid: boolean } {
  const minutes = parseTrainingMinutesDraft(value);
  if (minutes === null) {
    const fallbackMinutes = Math.min(
      240,
      Math.max(1, Math.round(fallbackDurationSeconds / 60)),
    );
    return {
      draftMinutes: String(fallbackMinutes),
      durationSeconds: fallbackMinutes * 60,
      valid: false,
    };
  }
  return {
    draftMinutes: String(minutes),
    durationSeconds: minutes * 60,
    valid: true,
  };
}

function localDateAt(value: number, timezone: string): string | null {
  try {
    const parts = new Intl.DateTimeFormat("en-CA", {
      timeZone: timezone,
      year: "numeric",
      month: "2-digit",
      day: "2-digit",
    }).formatToParts(new Date(value));
    const values = Object.fromEntries(
      parts
        .filter((part) => part.type !== "literal")
        .map((part) => [part.type, part.value]),
    );
    if (!values.year || !values.month || !values.day) return null;
    return `${values.year}-${values.month}-${values.day}`;
  } catch {
    return null;
  }
}

function millisecondsSinceLocalMidnight(
  startMs: number,
  endMs: number,
  timezone: string,
): number | null {
  const startDate = localDateAt(startMs, timezone);
  const endDate = localDateAt(endMs, timezone);
  if (!startDate || !endDate || startDate === endDate) return null;

  // The active session is capped at four hours by the server, so the interval
  // can cross at most one local midnight. Binary search avoids trusting the
  // browser's own timezone or daylight-saving offset.
  let low = startMs;
  let high = endMs;
  while (high - low > 1) {
    const middle = Math.floor((low + high) / 2);
    if (localDateAt(middle, timezone) === startDate) low = middle;
    else high = middle;
  }
  return Math.max(0, endMs - high);
}

export function normalizeTrainingState(value: unknown): TrainingStateSnapshot {
  const raw = (value && typeof value === "object" ? value : {}) as Partial<
    TrainingStateSnapshot
  > & { timer?: Partial<TrainingTimerSnapshot> | null };
  const rawTimer = raw.timer;
  const durationSeconds = Math.max(
    60,
    Math.round(finiteNumber(rawTimer?.duration_seconds, DEFAULT_DURATION_SECONDS)),
  );
  const durationMs = durationSeconds * 1000;
  const remainingMs = Math.min(
    durationMs,
    Math.max(0, finiteNumber(rawTimer?.remaining_ms, durationMs)),
  );
  const status: TrainingTimerStatus =
    rawTimer?.status === "running" ||
    rawTimer?.status === "paused" ||
    rawTimer?.status === "completed" ||
    rawTimer?.status === "expired" ||
    rawTimer?.status === "idle"
      ? rawTimer.status
      : "idle";

  return {
    server_now:
      typeof raw.server_now === "string" && raw.server_now
        ? raw.server_now
        : new Date().toISOString(),
    timezone: typeof raw.timezone === "string" ? raw.timezone : "",
    local_date: typeof raw.local_date === "string" ? raw.local_date : "",
    today_training_seconds: Math.max(
      0,
      Math.floor(finiteNumber(raw.today_training_seconds)),
    ),
    lease_seconds: Math.max(
      1,
      Math.floor(finiteNumber(raw.lease_seconds, DEFAULT_LEASE_SECONDS)),
    ),
    default_duration_seconds: Math.min(
      14_400,
      Math.max(
        60,
        Math.round(
          finiteNumber(raw.default_duration_seconds, durationSeconds),
        ),
      ),
    ),
    timer: rawTimer
      ? {
          id: typeof rawTimer.id === "string" && rawTimer.id ? rawTimer.id : null,
          status,
          duration_seconds: durationSeconds,
          elapsed_ms: Math.max(0, finiteNumber(rawTimer.elapsed_ms)),
          remaining_ms: remainingMs,
          lease_expires_at:
            typeof rawTimer.lease_expires_at === "string"
              ? rawTimer.lease_expires_at
              : null,
          version: Math.max(0, Math.floor(finiteNumber(rawTimer.version))),
        }
      : null,
  };
}

export function trainingTimerDisplay(
  state: TrainingStateSnapshot,
  baselineMonotonicMs: number,
  nowMonotonicMs: number,
): TrainingTimerDisplay {
  const timer = state.timer;
  if (!timer) {
    return {
      durationSeconds: DEFAULT_DURATION_SECONDS,
      remainingMs: DEFAULT_DURATION_SECONDS * 1000,
      todayTrainingSeconds: state.today_training_seconds,
      running: false,
    };
  }

  const durationMs = timer.duration_seconds * 1000;
  let runningMs = 0;
  let leaseRemainingMs: number | null = null;
  if (timer.status === "running" && timer.remaining_ms > 0) {
    runningMs = Math.max(0, nowMonotonicMs - baselineMonotonicMs);
    runningMs = Math.min(runningMs, timer.remaining_ms);
    const serverNowMs = timestamp(state.server_now);
    const leaseExpiresAtMs = timestamp(timer.lease_expires_at);
    if (serverNowMs !== null && leaseExpiresAtMs !== null) {
      leaseRemainingMs = Math.max(0, leaseExpiresAtMs - serverNowMs);
      runningMs = Math.min(runningMs, leaseRemainingMs);
    }
  }
  const remainingMs = Math.max(0, Math.min(durationMs, timer.remaining_ms - runningMs));
  const running =
    timer.status === "running" &&
    remainingMs > 0 &&
    (leaseRemainingMs === null || runningMs < leaseRemainingMs);

  let todayTrainingSeconds = state.today_training_seconds + Math.floor(runningMs / 1000);
  const serverNowMs = timestamp(state.server_now);
  if (serverNowMs !== null && state.timezone && runningMs > 0) {
    const elapsedSinceMidnight = millisecondsSinceLocalMidnight(
      serverNowMs,
      serverNowMs + runningMs,
      state.timezone,
    );
    if (elapsedSinceMidnight !== null)
      todayTrainingSeconds = Math.floor(elapsedSinceMidnight / 1000);
  }

  return {
    durationSeconds: timer.duration_seconds,
    remainingMs,
    todayTrainingSeconds,
    running,
  };
}

/**
 * Returns a clock suitable for measuring an interval in this browser session.
 * It deliberately never compares this value to server timestamps.
 */
export function trainingMonotonicNow(): number {
  if (
    typeof performance !== "undefined" &&
    typeof performance.now === "function"
  )
    return performance.now();
  return Date.now();
}

/**
 * Align a server snapshot to the local monotonic clock. The server timestamp
 * is only used to account for time between its effective timestamp and receipt;
 * the result is clamped to the request's local lifetime so clock skew cannot
 * make the browser invent elapsed training time.
 */
export function trainingSnapshotBaselineMonotonicMs(
  state: TrainingStateSnapshot,
  receivedAtMonotonicMs: number,
  receivedAtWallClockMs: number,
  requestStartedAtMonotonicMs = receivedAtMonotonicMs,
): number {
  const serverNowMs = timestamp(state.server_now);
  if (serverNowMs === null) return receivedAtMonotonicMs;
  const elapsedSinceServerMs = Math.max(
    0,
    receivedAtWallClockMs - serverNowMs,
  );
  const candidate = receivedAtMonotonicMs - elapsedSinceServerMs;
  const requestFloor = Math.min(
    requestStartedAtMonotonicMs,
    receivedAtMonotonicMs,
  );
  return bounded(candidate, requestFloor, receivedAtMonotonicMs);
}

/**
 * Build a temporary visual projection for one explicit user action. It never
 * creates accounting data: a mutation response or a follow-up sync always
 * replaces this snapshot with the server's state.
 */
export function createOptimisticTrainingState(
  state: TrainingStateSnapshot,
  action: TrainingTimerMutation,
  {
    baselineMonotonicMs,
    nowMonotonicMs,
    nowWallClockMs,
    durationSeconds,
  }: {
    baselineMonotonicMs: number;
    nowMonotonicMs: number;
    nowWallClockMs: number;
    durationSeconds?: number;
  },
): TrainingStateSnapshot {
  const currentTimer = state.timer;
  const currentDisplay = trainingTimerDisplay(
    state,
    baselineMonotonicMs,
    nowMonotonicMs,
  );
  const resolvedDurationSeconds = Math.max(
    60,
    Math.round(
      finiteNumber(
        durationSeconds ?? currentTimer?.duration_seconds,
        DEFAULT_DURATION_SECONDS,
      ),
    ),
  );
  const durationMs = resolvedDurationSeconds * 1_000;
  const localDateNow =
    localDateAt(nowWallClockMs, state.timezone) || state.local_date;
  const todayTrainingSeconds =
    currentDisplay.running || localDateNow === state.local_date
      ? currentDisplay.todayTrainingSeconds
      : 0;
  const remainingMs = bounded(currentDisplay.remainingMs, 0, durationMs);
  const elapsedMs = Math.max(0, durationMs - remainingMs);
  const base = {
    ...state,
    server_now: new Date(nowWallClockMs).toISOString(),
    local_date: localDateNow,
    today_training_seconds: todayTrainingSeconds,
  };
  const timer = {
    id: currentTimer?.id ?? null,
    duration_seconds: resolvedDurationSeconds,
    elapsed_ms: elapsedMs,
    remaining_ms: remainingMs,
    lease_expires_at: null,
    version: currentTimer?.version ?? 0,
  };
  const optimisticLeaseExpiresAt = new Date(
    nowWallClockMs + state.lease_seconds * 1_000,
  ).toISOString();

  if (action === "start") {
    return {
      ...base,
      timer: {
        ...timer,
        status: "running",
        elapsed_ms: 0,
        remaining_ms: durationMs,
        lease_expires_at: optimisticLeaseExpiresAt,
      },
    };
  }
  if (action === "resume") {
    return {
      ...base,
      timer: {
        ...timer,
        status: "running",
        lease_expires_at: optimisticLeaseExpiresAt,
      },
    };
  }
  if (action === "pause") {
    return { ...base, timer: { ...timer, status: "paused" } };
  }
  return {
    ...base,
    timer: {
      id: null,
      status: "idle",
      duration_seconds: resolvedDurationSeconds,
      elapsed_ms: 0,
      remaining_ms: durationMs,
      lease_expires_at: null,
      version: 0,
    },
  };
}

/**
 * Absorb authoritative metadata without allowing normal HTTP latency to make
 * the visible countdown move backwards after a successful mutation.
 */
export function reconcileTrainingMutationResponse(
  payload: unknown,
  optimisticState: TrainingStateSnapshot,
  optimisticBaselineMonotonicMs: number,
  action: TrainingTimerMutation,
  {
    requestStartedAtMonotonicMs,
    receivedAtMonotonicMs,
    receivedAtWallClockMs,
    frozenRemainingSeconds,
    committedDurationSeconds,
  }: {
    requestStartedAtMonotonicMs: number;
    receivedAtMonotonicMs: number;
    receivedAtWallClockMs: number;
    frozenRemainingSeconds?: number;
    committedDurationSeconds?: number;
  },
): { state: TrainingStateSnapshot; baselineMonotonicMs: number } {
  const authoritative = normalizeTrainingState(payload);
  const authoritativeBaseline = trainingSnapshotBaselineMonotonicMs(
    authoritative,
    receivedAtMonotonicMs,
    receivedAtWallClockMs,
    requestStartedAtMonotonicMs,
  );
  const optimisticDisplay = trainingTimerDisplay(
    optimisticState,
    optimisticBaselineMonotonicMs,
    receivedAtMonotonicMs,
  );
  const authoritativeDisplay = trainingTimerDisplay(
    authoritative,
    authoritativeBaseline,
    receivedAtMonotonicMs,
  );
  const timer = authoritative.timer;

  if ((action === "start" || action === "resume") && timer) {
    const remainingMs = Math.min(
      optimisticDisplay.remainingMs,
      authoritativeDisplay.remainingMs,
    );
    const defaultDurationSeconds =
      action === "start" && committedDurationSeconds !== undefined
        ? bounded(Math.round(committedDurationSeconds), 60, 14_400)
        : authoritative.default_duration_seconds;
    return {
      state: {
        ...authoritative,
        default_duration_seconds: defaultDurationSeconds,
        today_training_seconds: Math.max(
          authoritative.today_training_seconds,
          optimisticDisplay.todayTrainingSeconds,
        ),
        timer: {
          ...timer,
          elapsed_ms: Math.max(0, timer.duration_seconds * 1_000 - remainingMs),
          remaining_ms: remainingMs,
        },
      },
      baselineMonotonicMs: receivedAtMonotonicMs,
    };
  }

  if (action === "pause" && timer && frozenRemainingSeconds !== undefined) {
    const remainingMs = bounded(
      Math.round(frozenRemainingSeconds) * 1_000,
      0,
      timer.duration_seconds * 1_000,
    );
    return {
      state: {
        ...authoritative,
        timer: {
          ...timer,
          elapsed_ms: Math.max(0, timer.duration_seconds * 1_000 - remainingMs),
          remaining_ms: remainingMs,
        },
      },
      baselineMonotonicMs: receivedAtMonotonicMs,
    };
  }

  if (action === "reset" && timer && committedDurationSeconds !== undefined) {
    const durationSeconds = Math.min(
      14_400,
      Math.max(60, Math.round(committedDurationSeconds)),
    );
    return {
      state: {
        ...authoritative,
        timer: {
          ...timer,
          duration_seconds: durationSeconds,
          elapsed_ms: 0,
          remaining_ms: durationSeconds * 1_000,
        },
      },
      baselineMonotonicMs: receivedAtMonotonicMs,
    };
  }

  return { state: authoritative, baselineMonotonicMs: authoritativeBaseline };
}

/** Serialize writes and coalesce queued edits so the newest duration wins. */
export function createTrainingPreferenceSaveCoordinator({
  save,
  onSaved,
  onError,
}: {
  save: (durationSeconds: number) => Promise<void>;
  onSaved?: (durationSeconds: number) => void;
  onError?: (error: unknown, durationSeconds: number) => void;
}): TrainingPreferenceSaveCoordinator {
  let pending = false;
  let queued: number | null = null;
  let latestRequested: number | null = null;

  const drain = async () => {
    if (pending) return;
    pending = true;
    while (queued !== null) {
      const durationSeconds = queued;
      queued = null;
      try {
        await save(durationSeconds);
        if (durationSeconds === latestRequested) onSaved?.(durationSeconds);
      } catch (error) {
        if (durationSeconds === latestRequested)
          onError?.(error, durationSeconds);
      }
    }
    pending = false;
  };

  return {
    enqueue: (durationSeconds) => {
      if (durationSeconds === latestRequested && (pending || queued !== null))
        return;
      latestRequested = durationSeconds;
      queued = durationSeconds;
      void drain();
    },
    isPending: () => pending || queued !== null,
  };
}

/**
 * A synchronous mutation gate keeps two rapid clicks from issuing two timer
 * mutations before React has had a chance to render disabled controls.
 */
export function createTrainingMutationGate(): TrainingTimerMutationGate {
  let pending = false;
  let currentGeneration = 0;
  return {
    begin: () => {
      if (pending) return null;
      pending = true;
      currentGeneration += 1;
      return currentGeneration;
    },
    finish: (generation) => {
      if (!pending || generation !== currentGeneration) return false;
      pending = false;
      return true;
    },
    isPending: () => pending,
    generation: () => currentGeneration,
    canApplySync: (generation) =>
      !pending && generation === currentGeneration,
  };
}

export function browserTrainingTimezone(): string {
  try {
    return Intl.DateTimeFormat().resolvedOptions().timeZone || "";
  } catch {
    return "";
  }
}

export function createTrainingClientSessionId(): string {
  if (typeof crypto !== "undefined" && typeof crypto.randomUUID === "function")
    return crypto.randomUUID();
  return `web-${Date.now()}-${Math.random().toString(36).slice(2, 12)}`;
}
