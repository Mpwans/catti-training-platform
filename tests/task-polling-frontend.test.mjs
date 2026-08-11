import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import test from "node:test";

test("task polling returns the completed task result and reports progress", async () => {
  const { pollTaskResult } = await import("../app/task-polling.ts");
  const responses = [
    { id: "task-1", status: "queued", result: null, error: null },
    { id: "task-1", status: "running", result: null, error: null },
    { id: "task-1", status: "completed", result: { run: { id: "run-1" } }, error: null },
  ];
  const statuses = [];

  const result = await pollTaskResult({
    taskId: "task-1",
    loadTask: async () => responses.shift(),
    intervalMs: 0,
    timeoutMs: 100,
    onStatus: (task) => statuses.push(task.status),
  });

  assert.deepEqual(result, { run: { id: "run-1" } });
  assert.deepEqual(statuses, ["queued", "running", "completed"]);
});

test("task polling exposes failed and cancelled task errors", async (t) => {
  const { TaskPollingError, pollTaskResult } = await import("../app/task-polling.ts");

  await t.test("failed", async () => {
    await assert.rejects(
      pollTaskResult({
        taskId: "task-failed",
        loadTask: async () => ({
          id: "task-failed",
          status: "failed",
          result: null,
          error: "模型返回格式无效",
        }),
        intervalMs: 0,
        timeoutMs: 100,
      }),
      (error) =>
        error instanceof TaskPollingError &&
        error.code === "failed" &&
        /模型返回格式无效/.test(error.message),
    );
  });

  await t.test("cancelled", async () => {
    await assert.rejects(
      pollTaskResult({
        taskId: "task-cancelled",
        loadTask: async () => ({
          id: "task-cancelled",
          status: "cancelled",
          result: null,
          error: null,
        }),
        intervalMs: 0,
        timeoutMs: 100,
      }),
      (error) =>
        error instanceof TaskPollingError &&
        error.code === "cancelled" &&
        /取消/.test(error.message),
    );
  });
});

test("task polling times out and aborts without leaving another poll behind", async () => {
  const { TaskPollingError, pollTaskResult } = await import("../app/task-polling.ts");

  await assert.rejects(
    pollTaskResult({
      taskId: "task-timeout",
      loadTask: async () => ({ id: "task-timeout", status: "running" }),
      intervalMs: 1,
      timeoutMs: 5,
    }),
    (error) => error instanceof TaskPollingError && error.code === "timeout",
  );

  const controller = new AbortController();
  let calls = 0;
  const polling = pollTaskResult({
    taskId: "task-abort",
    loadTask: async () => {
      calls += 1;
      return { id: "task-abort", status: "queued" };
    },
    intervalMs: 20,
    timeoutMs: 100,
    signal: controller.signal,
    onStatus: () => controller.abort(),
  });
  await assert.rejects(
    polling,
    (error) => error instanceof TaskPollingError && error.code === "aborted",
  );
  await new Promise((resolve) => setTimeout(resolve, 30));
  assert.equal(calls, 1);
});

test("task polling timeout also interrupts a stalled status request", async () => {
  const { TaskPollingError, pollTaskResult } = await import("../app/task-polling.ts");
  const polling = pollTaskResult({
    taskId: "task-stalled",
    loadTask: async () => new Promise(() => {}),
    intervalMs: 1,
    timeoutMs: 5,
  });

  await assert.rejects(
    Promise.race([
      polling,
      new Promise((_, reject) =>
        setTimeout(() => reject(new Error("轮询器未中断挂起请求")), 50),
      ),
    ]),
    (error) => error instanceof TaskPollingError && error.code === "timeout",
  );
});

test("evaluation submission moves queued worker work into the background task center", async () => {
  const app = await readFile(new URL("../app/catti-app.tsx", import.meta.url), "utf8");

  assert.match(app, /Evaluation\s*\|\s*QueuedTaskResponse/);
  assert.match(app, /pollTaskResult<Evaluation>/);
  assert.match(app, /`\/api\/v1\/tasks\/\$\{taskId\}`/);
  assert.match(app, /评阅任务已转入后台/);
  assert.match(app, /queuedTaskCenterItem\(response\.task, "evaluation"/);
  assert.match(app, /evaluationTaskControllerRef\.current\?\.abort\(\)/);
});

test("queued evaluation leaves the task center closed until the user opens it", async () => {
  const app = await readFile(new URL("../app/catti-app.tsx", import.meta.url), "utf8");
  const queuedBranchStart = app.indexOf('if ("queued" in response && response.queued) {');
  const queuedBranchEnd = app.indexOf("\n      const evaluation = response;", queuedBranchStart);

  assert.ok(queuedBranchStart >= 0, "expected the queued evaluation branch");
  assert.ok(queuedBranchEnd > queuedBranchStart, "expected the queued branch boundary");
  assert.doesNotMatch(
    app.slice(queuedBranchStart, queuedBranchEnd),
    /setTaskCenterOpen\(/,
  );
  assert.match(
    app.slice(queuedBranchStart, queuedBranchEnd),
    /评阅任务已转入后台/,
  );
});

test("evaluation background polling is cleaned up when the application unmounts", async () => {
  const app = await readFile(new URL("../app/catti-app.tsx", import.meta.url), "utf8");

  assert.match(
    app,
    /evaluationTaskControllerRef\.current\?\.abort\(\);\s*taskMonitorControllersRef\.current\.forEach/,
  );
});

test("active evaluation tasks survive task-center refreshes and resume monitoring", async () => {
  const app = await readFile(new URL("../app/catti-app.tsx", import.meta.url), "utf8");

  assert.match(app, /mergeTaskCenterItems\(current, result\.items \?\? \[\]\)/);
  assert.match(app, /catti-active-tasks:/);
  assert.match(app, /const monitorEvaluationTask = useCallback/);
  assert.match(app, /task\.kind !== "evaluation" \|\| !isActiveBackgroundTask\(task\)/);
  assert.match(app, /evaluationInProgress/);
  assert.match(app, /后台评阅未完成：/);
});
