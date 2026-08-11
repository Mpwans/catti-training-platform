import assert from "node:assert/strict";
import test from "node:test";

import {
  normalizeTrainingState,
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
