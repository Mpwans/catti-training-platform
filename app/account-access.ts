export type AccountRole =
  | "learner"
  | "contributor"
  | "reviewer"
  | "admin"
  | "owner";

export type AccountStatus = "active" | "suspended";

export type AdminSectionId =
  | "overview"
  | "users"
  | "submissions"
  | "content"
  | "prompts"
  | "jobs"
  | "audit"
  | "settings";

export const ROLE_LABELS: Record<AccountRole, string> = {
  learner: "学习者",
  contributor: "投稿者",
  reviewer: "审核员",
  admin: "管理员",
  owner: "所有者",
};

export const STATUS_LABELS: Record<AccountStatus, string> = {
  active: "正常",
  suspended: "已封禁",
};

const ADMIN_SECTIONS: {
  id: AdminSectionId;
  label: string;
  permission: string;
}[] = [
  { id: "overview", label: "概览", permission: "users.read_metadata" },
  { id: "users", label: "用户", permission: "users.read_metadata" },
  { id: "submissions", label: "投稿", permission: "moderation.review" },
  { id: "content", label: "公共内容", permission: "content.publish" },
  { id: "prompts", label: "提示词", permission: "prompts.manage_official" },
  { id: "jobs", label: "任务", permission: "jobs.manage" },
  { id: "audit", label: "审计", permission: "audit.read" },
  { id: "settings", label: "设置", permission: "settings.manage" },
];

export function adminSectionsForPermissions(permissions: string[]) {
  const allowed = new Set(permissions);
  return ADMIN_SECTIONS.filter((section) => allowed.has(section.permission));
}

export function canOpenAdmin(permissions: string[]): boolean {
  return adminSectionsForPermissions(permissions).length > 0;
}

export function canSubmitPublicContent(role: AccountRole): boolean {
  return role !== "learner";
}

export type PublicationApproval = {
  approved_submission?:
    | boolean
    | { id?: string; status?: string }
    | null;
  approved_snapshot_current?: boolean | null;
};

export function contentPublicationState(item: PublicationApproval): {
  allowed: boolean;
  label: string;
  message: string;
} {
  const approved =
    item.approved_submission === true ||
    (typeof item.approved_submission === "object" &&
      item.approved_submission?.status === "approved");
  if (!approved) {
    return {
      allowed: false,
      label: "尚无批准投稿",
      message: "必须先批准投稿快照",
    };
  }
  if (item.approved_snapshot_current !== true) {
    return {
      allowed: false,
      label: "审核后已变更",
      message: "内容在审核后已变更，请重新投稿审核",
    };
  }
  return {
    allowed: true,
    label: "投稿已批准",
    message: "发布已审核内容",
  };
}

export function assignableRoles(actorRole: AccountRole): AccountRole[] {
  if (actorRole === "owner")
    return ["learner", "contributor", "reviewer", "admin", "owner"];
  if (actorRole === "admin") return ["learner", "contributor", "reviewer"];
  return [];
}

export type AuditFilter = {
  actor?: string;
  action?: string;
  object?: string;
  from?: string;
  to?: string;
};

export type FilterableAuditLog = {
  actor_id?: string | null;
  action: string;
  target_type: string;
  target_id: string;
  created_at: string;
};

export function filterAuditLogs<T extends FilterableAuditLog>(
  logs: T[],
  filter: AuditFilter,
): T[] {
  const includes = (value: string | null | undefined, query?: string) =>
    !query?.trim() ||
    String(value ?? "")
      .toLocaleLowerCase()
      .includes(query.trim().toLocaleLowerCase());
  const from = filter.from ? new Date(`${filter.from}T00:00:00`) : null;
  const to = filter.to ? new Date(`${filter.to}T23:59:59.999`) : null;
  return logs.filter((item) => {
    const created = new Date(item.created_at);
    return (
      includes(item.actor_id, filter.actor) &&
      includes(item.action, filter.action) &&
      includes(`${item.target_type} ${item.target_id}`, filter.object) &&
      (!from || created >= from) &&
      (!to || created <= to)
    );
  });
}
