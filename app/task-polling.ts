export type PollableTask<T> = {
  id: string;
  kind?: string;
  status: "queued" | "running" | "completed" | "failed" | "cancelled" | string;
  result?: T | null;
  error?: string | null;
  progress?: {
    phase?: string;
    percent?: number;
    completed_units?: number;
    total_units?: number | null;
  } | null;
  context?: {
    material_id?: string;
    translation_record_id?: string | null;
  } | null;
};

export class TaskPollingError extends Error {
  code: "failed" | "cancelled" | "timeout" | "aborted";

  constructor(
    code: "failed" | "cancelled" | "timeout" | "aborted",
    message: string,
  ) {
    super(message);
    this.name = "TaskPollingError";
    this.code = code;
  }
}

function waitForNextPoll(
  delayMs: number,
  signal: AbortSignal,
  cancellationError: () => TaskPollingError,
): Promise<void> {
  if (signal.aborted) return Promise.reject(cancellationError());
  return new Promise((resolve, reject) => {
    const finish = () => {
      signal.removeEventListener("abort", abort);
      resolve();
    };
    const abort = () => {
      clearTimeout(timer);
      signal.removeEventListener("abort", abort);
      reject(cancellationError());
    };
    const timer = setTimeout(finish, Math.max(0, delayMs));
    signal.addEventListener("abort", abort, { once: true });
  });
}

function loadWithCancellation<T>(
  promise: Promise<T>,
  signal: AbortSignal,
  cancellationError: () => TaskPollingError,
): Promise<T> {
  if (signal.aborted) return Promise.reject(cancellationError());
  return new Promise((resolve, reject) => {
    const abort = () => {
      signal.removeEventListener("abort", abort);
      reject(cancellationError());
    };
    signal.addEventListener("abort", abort, { once: true });
    promise.then(
      (value) => {
        signal.removeEventListener("abort", abort);
        resolve(value);
      },
      (error) => {
        signal.removeEventListener("abort", abort);
        reject(error);
      },
    );
  });
}

export async function pollTaskResult<T>({
  taskId,
  loadTask,
  intervalMs = 1500,
  timeoutMs = 10 * 60 * 1000,
  signal,
  onStatus,
}: {
  taskId: string;
  loadTask: (taskId: string, signal: AbortSignal) => Promise<PollableTask<T>>;
  intervalMs?: number;
  timeoutMs?: number;
  signal?: AbortSignal;
  onStatus?: (task: PollableTask<T>) => void;
}): Promise<T> {
  const controller = new AbortController();
  let cancellation: "timeout" | "aborted" = "aborted";
  const cancellationError = () =>
    cancellation === "timeout"
      ? new TaskPollingError("timeout", "任务处理超时，请稍后在任务状态中检查结果。")
      : new TaskPollingError("aborted", "任务轮询已取消。");
  const abortFromCaller = () => {
    cancellation = "aborted";
    controller.abort();
  };
  const timeout = setTimeout(() => {
    cancellation = "timeout";
    controller.abort();
  }, Math.max(0, timeoutMs));
  if (signal?.aborted) abortFromCaller();
  else signal?.addEventListener("abort", abortFromCaller, { once: true });

  try {
    while (true) {
      if (controller.signal.aborted) throw cancellationError();
      const task = await loadWithCancellation(
        loadTask(taskId, controller.signal),
        controller.signal,
        cancellationError,
      );
      onStatus?.(task);
      if (task.status === "completed") {
        if (task.result == null) {
          throw new TaskPollingError("failed", "任务已完成，但没有返回可用结果。");
        }
        return task.result;
      }
      if (task.status === "failed") {
        throw new TaskPollingError("failed", task.error || "任务处理失败。");
      }
      if (task.status === "cancelled") {
        throw new TaskPollingError("cancelled", task.error || "任务已取消。");
      }

      await waitForNextPoll(intervalMs, controller.signal, cancellationError);
    }
  } finally {
    clearTimeout(timeout);
    signal?.removeEventListener("abort", abortFromCaller);
  }
}
