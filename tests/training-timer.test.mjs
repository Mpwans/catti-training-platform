import assert from "node:assert/strict";
import test from "node:test";

import {
  createOptimisticTrainingState,
  createTrainingMutationGate,
  normalizeTrainingState,
  trainingSnapshotBaselineMonotonicMs,
  trainingTimerDisplay,
} from "../app/training-timer.ts";

test("training timer display derives elapsed time from the last server snapshot", () => {
  const state = normalizeTrainingState({
    server_now: "2026-08-12T00:00:00.000Z",
    timezone: "Asia/Shanghai",
    local_date: "2026-08-12",
    today_training_seconds: 120,
    timer: {
      id: "session-1",
      status: "running",
      duration_seconds: 600,
      elapsed_ms: 480_000,
      remaining_ms: 120_000,
      lease_expires_at: "2026-08-12T00:10:00.000Z",
      version: 4,
    },
  });

  assert.deepEqual(trainingTimerDisplay(state, 1_000, 10_500), {
    durationSeconds: 600,
    remainingMs: 110_500,
    todayTrainingSeconds: 129,
    running: true,
  });
});

test("training timer stops locally at lease expiry without exceeding server time", () => {
  const state = normalizeTrainingState({
    server_now: "2026-08-12T00:00:00.000Z",
    today_training_seconds: 50,
    timer: {
      id: "session-2",
      status: "running",
      duration_seconds: 300,
      elapsed_ms: 0,
      remaining_ms: 300_000,
      lease_expires_at: "2026-08-12T00:00:03.000Z",
      version: 1,
    },
  });

  assert.deepEqual(trainingTimerDisplay(state, 1_000, 8_000), {
    durationSeconds: 300,
    remainingMs: 297_000,
    todayTrainingSeconds: 53,
    running: false,
  });
});

test("training timer shows only the new local day's elapsed time before its next sync", () => {
  const state = normalizeTrainingState({
    server_now: "2026-01-01T15:59:50.000Z",
    timezone: "Asia/Shanghai",
    local_date: "2026-01-01",
    today_training_seconds: 480,
    timer: {
      id: "session-midnight",
      status: "running",
      duration_seconds: 600,
      elapsed_ms: 100_000,
      remaining_ms: 500_000,
      lease_expires_at: "2026-01-01T16:01:20.000Z",
      version: 1,
    },
  });

  assert.deepEqual(trainingTimerDisplay(state, 1_000, 21_000), {
    durationSeconds: 600,
    remainingMs: 480_000,
    todayTrainingSeconds: 10,
    running: true,
  });
});

test("training timer ignores invalid values and does not revive expired sessions", () => {
  const state = normalizeTrainingState({
    server_now: "not-a-date",
    today_training_seconds: -1,
    timer: {
      id: "session-3",
      status: "expired",
      duration_seconds: 0,
      remaining_ms: -10,
      elapsed_ms: -10,
      version: -1,
    },
  });

  assert.equal(state.today_training_seconds, 0);
  assert.equal(state.timer?.duration_seconds, 60);
  assert.equal(state.timer?.remaining_ms, 0);
  assert.deepEqual(trainingTimerDisplay(state, 1_000, 10_000), {
    durationSeconds: 60,
    remainingMs: 0,
    todayTrainingSeconds: 0,
    running: false,
  });
});

test("optimistic start is visibly running throughout a delayed request", () => {
  const idle = normalizeTrainingState({
    server_now: "2026-08-12T00:00:00.000Z",
    timezone: "Asia/Shanghai",
    local_date: "2026-08-12",
    today_training_seconds: 120,
    timer: {
      id: null,
      status: "idle",
      duration_seconds: 600,
      elapsed_ms: 0,
      remaining_ms: 600_000,
      version: 0,
    },
  });
  const optimistic = createOptimisticTrainingState(idle, "start", {
    baselineMonotonicMs: 1_000,
    nowMonotonicMs: 1_000,
    nowWallClockMs: Date.parse("2026-08-12T00:00:00.000Z"),
    durationSeconds: 600,
  });

  assert.deepEqual(trainingTimerDisplay(optimistic, 1_000, 1_000), {
    durationSeconds: 600,
    remainingMs: 600_000,
    todayTrainingSeconds: 120,
    running: true,
  });
  // This is the visual state while a deliberately delayed 3-second mutation
  // request is still in flight.
  assert.deepEqual(trainingTimerDisplay(optimistic, 1_000, 4_000), {
    durationSeconds: 600,
    remainingMs: 597_000,
    todayTrainingSeconds: 123,
    running: true,
  });
});

test("optimistic pause freezes immediately until the delayed response arrives", () => {
  const running = normalizeTrainingState({
    server_now: "2026-08-12T00:00:00.000Z",
    timezone: "Asia/Shanghai",
    local_date: "2026-08-12",
    today_training_seconds: 120,
    timer: {
      id: "session-pause",
      status: "running",
      duration_seconds: 600,
      elapsed_ms: 0,
      remaining_ms: 600_000,
      lease_expires_at: "2026-08-12T00:01:30.000Z",
      version: 1,
    },
  });
  const paused = createOptimisticTrainingState(running, "pause", {
    baselineMonotonicMs: 1_000,
    nowMonotonicMs: 5_150,
    nowWallClockMs: Date.parse("2026-08-12T00:00:04.150Z"),
  });

  assert.deepEqual(trainingTimerDisplay(paused, 5_150, 8_150), {
    durationSeconds: 600,
    remainingMs: 595_850,
    todayTrainingSeconds: 124,
    running: false,
  });
  assert.deepEqual(trainingTimerDisplay(paused, 5_150, 30_000), {
    durationSeconds: 600,
    remainingMs: 595_850,
    todayTrainingSeconds: 124,
    running: false,
  });
});

test("a successful mutation response recalibrates from its server snapshot", () => {
  const serverResponse = normalizeTrainingState({
    server_now: "2026-08-12T00:00:00.000Z",
    timezone: "Asia/Shanghai",
    local_date: "2026-08-12",
    today_training_seconds: 120,
    timer: {
      id: "session-started",
      status: "running",
      duration_seconds: 600,
      elapsed_ms: 0,
      remaining_ms: 600_000,
      lease_expires_at: "2026-08-12T00:01:30.000Z",
      version: 1,
    },
  });
  const baseline = trainingSnapshotBaselineMonotonicMs(
    serverResponse,
    4_000,
    Date.parse("2026-08-12T00:00:03.000Z"),
    1_000,
  );

  assert.equal(baseline, 1_000);
  assert.deepEqual(trainingTimerDisplay(serverResponse, baseline, 4_000), {
    durationSeconds: 600,
    remainingMs: 597_000,
    todayTrainingSeconds: 123,
    running: true,
  });
});

test("failed optimistic actions recover to the next server-authoritative sync", () => {
  const idle = normalizeTrainingState({
    server_now: "2026-08-12T00:00:00.000Z",
    timezone: "Asia/Shanghai",
    local_date: "2026-08-12",
    today_training_seconds: 120,
    timer: {
      id: null,
      status: "idle",
      duration_seconds: 600,
      elapsed_ms: 0,
      remaining_ms: 600_000,
      version: 0,
    },
  });
  const optimisticStart = createOptimisticTrainingState(idle, "start", {
    baselineMonotonicMs: 1_000,
    nowMonotonicMs: 1_000,
    nowWallClockMs: Date.parse("2026-08-12T00:00:00.000Z"),
  });
  assert.equal(trainingTimerDisplay(optimisticStart, 1_000, 2_000).running, true);
  // A failed Start's forced sync returns the original idle state.
  assert.equal(trainingTimerDisplay(idle, 2_000, 2_000).running, false);

  const running = normalizeTrainingState({
    server_now: "2026-08-12T00:00:03.000Z",
    timezone: "Asia/Shanghai",
    local_date: "2026-08-12",
    today_training_seconds: 123,
    timer: {
      id: "session-still-running",
      status: "running",
      duration_seconds: 600,
      elapsed_ms: 3_000,
      remaining_ms: 597_000,
      lease_expires_at: "2026-08-12T00:01:33.000Z",
      version: 1,
    },
  });
  const optimisticPause = createOptimisticTrainingState(running, "pause", {
    baselineMonotonicMs: 4_000,
    nowMonotonicMs: 4_000,
    nowWallClockMs: Date.parse("2026-08-12T00:00:03.000Z"),
  });
  assert.equal(trainingTimerDisplay(optimisticPause, 4_000, 7_000).running, false);
  // A failed Pause's forced sync restores the server's running state.
  assert.equal(trainingTimerDisplay(running, 7_000, 8_000).running, true);
});

test("the synchronous mutation gate admits only one rapid timer action", () => {
  const gate = createTrainingMutationGate();
  const first = gate.begin();

  assert.equal(first, 1);
  assert.equal(gate.begin(), null);
  assert.equal(gate.isPending(), true);
  assert.equal(gate.canApplySync(0), false);
  assert.equal(gate.finish(first), true);
  assert.equal(gate.canApplySync(first), true);
  assert.equal(gate.begin(), 2);
});

test("late UI ticks calculate the exact monotonic elapsed interval", () => {
  const running = normalizeTrainingState({
    server_now: "2026-08-12T00:00:00.000Z",
    timezone: "Asia/Shanghai",
    local_date: "2026-08-12",
    today_training_seconds: 0,
    timer: {
      id: "session-late-tick",
      status: "running",
      duration_seconds: 600,
      elapsed_ms: 0,
      remaining_ms: 600_000,
      lease_expires_at: "2026-08-12T00:10:00.000Z",
      version: 1,
    },
  });

  assert.deepEqual(trainingTimerDisplay(running, 12.5, 80_525.25), {
    durationSeconds: 600,
    remainingMs: 519_487.25,
    todayTrainingSeconds: 80,
    running: true,
  });
});

test("an optimistic running state is still bounded by the server lease", () => {
  const idle = normalizeTrainingState({
    server_now: "2026-08-12T00:00:00.000Z",
    timezone: "Asia/Shanghai",
    local_date: "2026-08-12",
    lease_seconds: 90,
    today_training_seconds: 0,
    timer: {
      id: null,
      status: "idle",
      duration_seconds: 600,
      elapsed_ms: 0,
      remaining_ms: 600_000,
      version: 0,
    },
  });
  const optimistic = createOptimisticTrainingState(idle, "start", {
    baselineMonotonicMs: 1_000,
    nowMonotonicMs: 1_000,
    nowWallClockMs: Date.parse("2026-08-12T00:00:00.000Z"),
  });

  assert.equal(trainingTimerDisplay(optimistic, 1_000, 91_500).running, false);
  assert.equal(
    trainingTimerDisplay(optimistic, 1_000, 91_500).todayTrainingSeconds,
    90,
  );
});
