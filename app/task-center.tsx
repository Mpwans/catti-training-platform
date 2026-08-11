"use client";

export type TaskCenterItem = {
  id: string;
  kind: string;
  status: "queued" | "running" | "completed" | "failed" | "cancelled" | string;
  progress?: {
    phase?: string;
    percent?: number;
    completed_units?: number;
    total_units?: number | null;
  } | null;
  error?: string | null;
  created_at?: string;
  updated_at?: string;
  retryable?: boolean;
  context?: {
    material_id?: string;
    translation_record_id?: string | null;
  } | null;
};

const taskNames: Record<string, string> = {
  evaluation: "模型评阅",
  pdf_reprocess: "PDF 重新识别",
  import_url: "网页内容导入",
  material_import: "材料导入",
};

const statusNames: Record<string, string> = {
  queued: "排队中",
  running: "处理中",
  completed: "已完成",
  failed: "失败",
  cancelled: "已取消",
};

export function taskTitle(task: Pick<TaskCenterItem, "kind">) {
  return taskNames[task.kind] || "后台任务";
}

export function taskStatusLabel(task: TaskCenterItem) {
  const status = statusNames[task.status] || task.status;
  const progress = task.progress;
  if (!progress) return status;
  if (progress.total_units && progress.completed_units != null)
    return `${status} · ${progress.completed_units}/${progress.total_units}`;
  return progress.percent != null ? `${status} · ${progress.percent}%` : status;
}

export function TaskCenter({
  tasks,
  loading,
  open,
  onToggle,
  onRefresh,
  onRetry,
}: {
  tasks: TaskCenterItem[];
  loading: boolean;
  open: boolean;
  onToggle: () => void;
  onRefresh: () => void;
  onRetry: (task: TaskCenterItem) => void;
}) {
  const activeCount = tasks.filter((task) =>
    ["queued", "running"].includes(task.status),
  ).length;
  return (
    <div className="task-center-root">
      <button
        className={`task-center-trigger ${activeCount ? "has-active" : ""}`}
        type="button"
        aria-expanded={open}
        onClick={onToggle}
      >
        任务
        {activeCount > 0 && <span aria-label={`${activeCount} 个任务处理中`}>{activeCount}</span>}
      </button>
      {open && (
        <section className="task-center-popover" aria-label="后台任务">
          <header>
            <div>
              <b>任务中心</b>
              <small>任务会在后台继续执行</small>
            </div>
            <button
              className="text-button"
              type="button"
              disabled={loading}
              onClick={onRefresh}
            >
              {loading ? "同步中…" : "刷新"}
            </button>
          </header>
          <div className="task-center-list">
            {tasks.length ? (
              tasks.map((task) => (
                <article key={task.id} className={`task-center-item status-${task.status}`}>
                  <div>
                    <b>{taskTitle(task)}</b>
                    <small>{taskStatusLabel(task)}</small>
                    {task.error && <em>{task.error}</em>}
                  </div>
                  <div className="task-center-actions">
                    <span>{taskStatusLabel(task)}</span>
                    {task.retryable && (
                      <button
                        className="text-button"
                        type="button"
                        disabled={loading}
                        onClick={() => onRetry(task)}
                      >
                        重试
                      </button>
                    )}
                  </div>
                </article>
              ))
            ) : (
              <p className="task-center-empty">暂无最近的后台任务。</p>
            )}
          </div>
        </section>
      )}
    </div>
  );
}
