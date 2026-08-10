"use client";

import {
  FormEvent,
  PointerEvent as ReactPointerEvent,
  ReactNode,
  useEffect,
  useMemo,
  useRef,
  useState,
} from "react";
import {
  AccountRole,
  AccountStatus,
  AdminSectionId,
  ROLE_LABELS,
  STATUS_LABELS,
  adminSectionsForPermissions,
  assignableRoles,
  canSubmitPublicContent,
  contentPublicationState,
  filterAuditLogs,
} from "./account-access";
import { apiClient, request } from "./catti-api";
import { authController } from "./catti-auth";

export type AccountUser = {
  id: string;
  username?: string | null;
  display_name: string;
  email?: string | null;
  role: AccountRole;
  status: AccountStatus;
  email_verified: boolean;
  avatar_key?: string | null;
  last_login_at?: string | null;
  created_at?: string | null;
};

export type SessionState = {
  configured: boolean;
  authenticated: boolean;
  auth_mode: "local" | "supabase" | string;
  user: AccountUser | null;
  permissions: string[];
  csrf_token?: string | null;
  session?: {
    created_at?: string | null;
    last_seen_at?: string | null;
    expires_at?: string | null;
    user_agent?: string | null;
  } | null;
};

type AvatarCacheEntry = {
  url: string | null;
  pending?: Promise<string | null>;
};

const accountAvatarCache = new Map<string, AvatarCacheEntry>();

function accountAvatarCacheKey(user: AccountUser, avatarVersion: number): string | null {
  if (!user.avatar_key) return null;
  return `${user.id}:${user.avatar_key}:${avatarVersion}`;
}

function cachedAvatarUrl(cacheKey: string | null): string | null {
  if (!cacheKey) return null;
  return accountAvatarCache.get(cacheKey)?.url ?? null;
}

function preloadAccountAvatar(
  cacheKey: string | null,
  avatarVersion: number,
): Promise<string | null> {
  if (!cacheKey) return Promise.resolve(null);
  const cached = accountAvatarCache.get(cacheKey);
  if (cached?.url) return Promise.resolve(cached.url);
  if (cached?.pending) return cached.pending;
  const pending = apiClient
    .requestBlob(`/api/v1/me/avatar?v=${avatarVersion}`)
    .then((blob) => {
      const url = URL.createObjectURL(blob);
      if (accountAvatarCache.get(cacheKey)?.pending !== pending) {
        URL.revokeObjectURL(url);
        return null;
      }
      accountAvatarCache.set(cacheKey, { url });
      return url;
    })
    .catch(() => {
      if (accountAvatarCache.get(cacheKey)?.pending === pending) {
        accountAvatarCache.set(cacheKey, { url: null });
      }
      return null;
    });
  accountAvatarCache.set(cacheKey, { url: null, pending });
  return pending;
}

function invalidateAccountAvatar(userId: string) {
  const prefix = `${userId}:`;
  for (const [cacheKey, entry] of accountAvatarCache) {
    if (!cacheKey.startsWith(prefix)) continue;
    if (entry.url) URL.revokeObjectURL(entry.url);
    accountAvatarCache.delete(cacheKey);
  }
}

function cacheUploadedAvatar(
  user: AccountUser,
  avatarVersion: number,
  avatar: Blob,
) {
  const cacheKey = accountAvatarCacheKey(user, avatarVersion);
  if (!cacheKey) return;
  const previous = accountAvatarCache.get(cacheKey);
  if (previous?.url) URL.revokeObjectURL(previous.url);
  accountAvatarCache.set(cacheKey, { url: URL.createObjectURL(avatar) });
}

type AccountMenuProps = {
  session: SessionState;
  avatarVersion: number;
  onOpenAccount: () => void;
  onLogout: () => Promise<void>;
};

function AccountAvatar({
  user,
  avatarVersion,
}: {
  user: AccountUser;
  avatarVersion: number;
}) {
  const cacheKey = accountAvatarCacheKey(user, avatarVersion);
  const [avatarState, setAvatarState] = useState(() => ({
    cacheKey,
    url: cachedAvatarUrl(cacheKey),
  }));
  const avatarUrl =
    avatarState.cacheKey === cacheKey
      ? avatarState.url
      : cachedAvatarUrl(cacheKey);

  useEffect(() => {
    if (!cacheKey) return;
    let active = true;
    void preloadAccountAvatar(cacheKey, avatarVersion).then((url) => {
      if (active) {
        setAvatarState({ cacheKey, url });
      }
    });
    return () => {
      active = false;
    };
  }, [avatarVersion, cacheKey]);

  if (cacheKey && avatarUrl)
    return (
      <span
        aria-hidden="true"
        className="account-avatar-image"
        style={{
          backgroundImage: `url(${avatarUrl})`,
        }}
      />
    );
  return <span aria-hidden="true">{user.display_name.trim().slice(0, 1) || "我"}</span>;
}

function useAccountPrefetch(user: AccountUser | null, avatarVersion: number) {
  const cacheKey = user ? accountAvatarCacheKey(user, avatarVersion) : null;
  const userId = user?.id ?? "";
  const canTrackSubmissions = Boolean(user && canSubmitPublicContent(user.role));

  useEffect(() => {
    if (cacheKey) void preloadAccountAvatar(cacheKey, avatarVersion);
    if (canTrackSubmissions && userId) void preloadMySubmissionProgress(userId, 1);
  }, [avatarVersion, cacheKey, canTrackSubmissions, userId]);
}

export function AccountMenu({
  session,
  avatarVersion,
  onOpenAccount,
  onLogout,
}: AccountMenuProps) {
  const [open, setOpen] = useState(false);
  const rootRef = useRef<HTMLDivElement>(null);
  const user = session.user;

  useAccountPrefetch(user, avatarVersion);

  useEffect(() => {
    if (!open) return;
    const close = (event: MouseEvent) => {
      if (!rootRef.current?.contains(event.target as Node)) setOpen(false);
    };
    const escape = (event: KeyboardEvent) => {
      if (event.key === "Escape") setOpen(false);
    };
    document.addEventListener("mousedown", close);
    document.addEventListener("keydown", escape);
    return () => {
      document.removeEventListener("mousedown", close);
      document.removeEventListener("keydown", escape);
    };
  }, [open]);

  if (!user) return null;
  return (
    <div className="account-menu-root" ref={rootRef}>
      <button
        className="avatar account-menu-trigger"
        type="button"
        title="打开账号菜单"
        aria-label="打开账号菜单"
        aria-expanded={open}
        aria-haspopup="menu"
        aria-controls="account-menu"
        onClick={() => setOpen((value) => !value)}
      >
        <AccountAvatar user={user} avatarVersion={avatarVersion} />
      </button>
      {open && (
        <div className="account-popover" id="account-menu" role="menu">
          <div className="account-popover-profile">
            <div className="account-popover-avatar" aria-hidden="true">
              <AccountAvatar user={user} avatarVersion={avatarVersion} />
            </div>
            <div>
              <b>{user.display_name}</b>
              <span>@{user.username || "未设置用户名"}</span>
            </div>
          </div>
          <div className="account-popover-meta">
            <span>{user.email || "未设置邮箱"}</span>
            <span>{ROLE_LABELS[user.role] || user.role}</span>
          </div>
          <div className="account-popover-actions">
            <button
              type="button"
              role="menuitem"
              onClick={() => {
                setOpen(false);
                onOpenAccount();
              }}
            >
              账号设置
            </button>
            <button
              type="button"
              role="menuitem"
              className="danger-text"
              onClick={() => {
                setOpen(false);
                void onLogout();
              }}
            >
              退出登录
            </button>
          </div>
        </div>
      )}
    </div>
  );
}

type AccountCenterProps = {
  open: boolean;
  session: SessionState;
  avatarVersion: number;
  onClose: () => void;
  onProfileUpdated: (user: AccountUser) => void;
  onAvatarChanged: () => void;
  onSignedOut: () => void;
  onMessage: (message: string) => void;
};

type AccountSession = {
  id: string;
  created_at?: string | null;
  last_seen_at?: string | null;
  expires_at?: string | null;
  user_agent?: string | null;
  current?: boolean;
};

type MySubmission = {
  id: string;
  resource_type: "material" | "translation" | "reference" | "source";
  resource_id: string;
  snapshot: Record<string, unknown>;
  status: "pending" | "approved" | "rejected" | "withdrawn";
  decision_reason?: string | null;
  created_at: string;
  updated_at?: string | null;
};

type MySubmissionsPage = {
  items: MySubmission[];
  total: number;
  page: number;
  page_size: number;
  total_pages: number;
};

type SubmissionProgressCacheEntry = {
  data?: MySubmissionsPage;
  pending?: Promise<MySubmissionsPage>;
};

type SubmissionProgressState = {
  cacheKey: string;
  data: MySubmissionsPage | null;
  loading: boolean;
};

const submissionProgressCache = new Map<string, SubmissionProgressCacheEntry>();

function submissionProgressCacheKey(userId: string, page: number): string {
  return `${userId}:submission-progress:${page}`;
}

function cachedMySubmissionProgress(
  userId: string,
  page: number,
): MySubmissionsPage | null {
  return submissionProgressCache.get(submissionProgressCacheKey(userId, page))?.data ?? null;
}

function preloadMySubmissionProgress(
  userId: string,
  page: number,
  { force = false }: { force?: boolean } = {},
): Promise<MySubmissionsPage> {
  const cacheKey = submissionProgressCacheKey(userId, page);
  const cached = submissionProgressCache.get(cacheKey);
  if (cached?.data && !force) return Promise.resolve(cached.data);
  if (cached?.pending) return cached.pending;
  const pending = request<MySubmissionsPage>(
    `/api/v1/submissions/mine?page=${page}&page_size=${SUBMISSIONS_PER_PAGE}`,
  )
    .then((result) => {
      const data: MySubmissionsPage = {
        ...result,
        items: result.items ?? [],
        page: result.page || page,
        page_size: result.page_size || SUBMISSIONS_PER_PAGE,
        total: result.total ?? 0,
        total_pages: Math.max(1, result.total_pages || 1),
      };
      if (submissionProgressCache.get(cacheKey)?.pending === pending) {
        submissionProgressCache.set(cacheKey, { data });
      }
      return data;
    })
    .catch((reason) => {
      if (submissionProgressCache.get(cacheKey)?.pending === pending) {
        if (cached?.data) {
          submissionProgressCache.set(cacheKey, { data: cached.data });
        } else {
          submissionProgressCache.delete(cacheKey);
        }
      }
      throw reason;
    });
  submissionProgressCache.set(cacheKey, { data: cached?.data, pending });
  return pending;
}

function updateCachedMySubmissionProgress(
  userId: string,
  page: number,
  updated: MySubmission,
) {
  const cacheKey = submissionProgressCacheKey(userId, page);
  const cached = submissionProgressCache.get(cacheKey);
  if (!cached?.data) return;
  submissionProgressCache.set(cacheKey, {
    ...cached,
    data: {
      ...cached.data,
      items: cached.data.items.map((item) =>
        item.id === updated.id ? { ...item, ...updated } : item,
      ),
    },
  });
}

const MY_SUBMISSION_RESOURCE_LABELS: Record<MySubmission["resource_type"], string> = {
  material: "材料",
  translation: "译文",
  reference: "参考译文",
  source: "来源",
};

const MY_SUBMISSION_STATUS_LABELS: Record<MySubmission["status"], string> = {
  pending: "待审核",
  approved: "已通过",
  rejected: "已驳回",
  withdrawn: "已撤回",
};

const AVATAR_MAX_SOURCE_BYTES = 10 * 1024 * 1024;
const AVATAR_TARGET_UPLOAD_BYTES = 850 * 1024;
const AVATAR_CROP_VIEW_SIZE = 240;
const AVATAR_OUTPUT_SIZE = 512;
const SUBMISSIONS_PER_PAGE = 8;

type AvatarCropDraft = {
  image: HTMLImageElement;
  objectUrl: string;
  width: number;
  height: number;
  name: string;
  size: number;
};

type AvatarCropPosition = {
  x: number;
  y: number;
};

function clampAvatarCropPosition(
  position: AvatarCropPosition,
  draft: AvatarCropDraft,
  zoom: number,
): AvatarCropPosition {
  const baseScale = AVATAR_CROP_VIEW_SIZE / Math.min(draft.width, draft.height);
  const scale = baseScale * zoom;
  const maxX = Math.max(0, (draft.width * scale - AVATAR_CROP_VIEW_SIZE) / 2);
  const maxY = Math.max(0, (draft.height * scale - AVATAR_CROP_VIEW_SIZE) / 2);
  return {
    x: Math.max(-maxX, Math.min(maxX, position.x)),
    y: Math.max(-maxY, Math.min(maxY, position.y)),
  };
}

function canvasToBlob(canvas: HTMLCanvasElement, quality: number): Promise<Blob> {
  return new Promise((resolve, reject) => {
    canvas.toBlob(
      (blob) => {
        if (blob) resolve(blob);
        else reject(new Error("头像图片处理失败，请换一张图片后重试。"));
      },
      "image/webp",
      quality,
    );
  });
}

async function createCroppedAvatarFile(
  draft: AvatarCropDraft,
  zoom: number,
  position: AvatarCropPosition,
): Promise<File> {
  const baseScale = AVATAR_CROP_VIEW_SIZE / Math.min(draft.width, draft.height);
  const scale = baseScale * zoom;
  const sourceSize = AVATAR_CROP_VIEW_SIZE / scale;
  const sourceX = draft.width / 2 - sourceSize / 2 - position.x / scale;
  const sourceY = draft.height / 2 - sourceSize / 2 - position.y / scale;
  const options = [
    { size: AVATAR_OUTPUT_SIZE, quality: 0.9 },
    { size: AVATAR_OUTPUT_SIZE, quality: 0.8 },
    { size: 420, quality: 0.82 },
    { size: 360, quality: 0.82 },
  ];

  let finalBlob: Blob | null = null;
  for (const option of options) {
    const canvas = document.createElement("canvas");
    canvas.width = option.size;
    canvas.height = option.size;
    const context = canvas.getContext("2d");
    if (!context) throw new Error("浏览器无法处理头像图片，请换一张图片后重试。");
    context.drawImage(
      draft.image,
      sourceX,
      sourceY,
      sourceSize,
      sourceSize,
      0,
      0,
      option.size,
      option.size,
    );
    const blob = await canvasToBlob(canvas, option.quality);
    finalBlob = blob;
    if (blob.size <= AVATAR_TARGET_UPLOAD_BYTES) break;
  }

  if (!finalBlob) throw new Error("头像图片处理失败，请换一张图片后重试。");
  const mediaType = finalBlob.type === "image/png" ? "image/png" : "image/webp";
  const extension = mediaType === "image/png" ? ".png" : ".webp";
  return new File([finalBlob], `avatar-${Date.now()}${extension}`, {
    type: mediaType,
  });
}

function avatarFileSize(bytes: number): string {
  if (bytes < 1024 * 1024) return `${Math.max(1, Math.round(bytes / 1024))} KB`;
  return `${(bytes / (1024 * 1024)).toFixed(1)} MB`;
}

function timestamp(value?: string | null) {
  if (!value) return "暂无记录";
  return new Intl.DateTimeFormat("zh-CN", {
    dateStyle: "medium",
    timeStyle: "short",
  }).format(new Date(value));
}

type AvatarCropDialogProps = {
  draft: AvatarCropDraft;
  busy: boolean;
  onClose: () => void;
  onReselect: () => void;
  onConfirm: (file: File) => Promise<boolean>;
};

function AvatarCropDialog({
  draft,
  busy,
  onClose,
  onReselect,
  onConfirm,
}: AvatarCropDialogProps) {
  const [zoom, setZoom] = useState(1);
  const [position, setPosition] = useState<AvatarCropPosition>({ x: 0, y: 0 });
  const [processing, setProcessing] = useState(false);
  const [cropError, setCropError] = useState("");
  const dragRef = useRef<{
    pointerId: number;
    startX: number;
    startY: number;
    position: AvatarCropPosition;
  } | null>(null);
  const baseScale = AVATAR_CROP_VIEW_SIZE / Math.min(draft.width, draft.height);
  const imageScale = baseScale * zoom;
  const disabled = busy || processing;

  const updateZoom = (value: number) => {
    const nextZoom = Math.max(1, Math.min(4, value));
    setZoom(nextZoom);
    setPosition((current) => clampAvatarCropPosition(current, draft, nextZoom));
  };

  const beginDrag = (event: ReactPointerEvent<HTMLDivElement>) => {
    if (disabled) return;
    event.preventDefault();
    event.currentTarget.setPointerCapture(event.pointerId);
    dragRef.current = {
      pointerId: event.pointerId,
      startX: event.clientX,
      startY: event.clientY,
      position,
    };
  };

  const moveDrag = (event: ReactPointerEvent<HTMLDivElement>) => {
    const drag = dragRef.current;
    if (!drag || drag.pointerId !== event.pointerId) return;
    setPosition(
      clampAvatarCropPosition(
        {
          x: drag.position.x + event.clientX - drag.startX,
          y: drag.position.y + event.clientY - drag.startY,
        },
        draft,
        zoom,
      ),
    );
  };

  const finishDrag = (event: ReactPointerEvent<HTMLDivElement>) => {
    if (dragRef.current?.pointerId !== event.pointerId) return;
    dragRef.current = null;
    if (event.currentTarget.hasPointerCapture(event.pointerId)) {
      event.currentTarget.releasePointerCapture(event.pointerId);
    }
  };

  const confirmCrop = async () => {
    setProcessing(true);
    setCropError("");
    try {
      const file = await createCroppedAvatarFile(draft, zoom, position);
      const uploaded = await onConfirm(file);
      if (uploaded) onClose();
    } catch (reason) {
      setCropError(reason instanceof Error ? reason.message : "头像处理失败，请换一张图片后重试。");
    } finally {
      setProcessing(false);
    }
  };

  return (
    <div className="avatar-crop-backdrop" role="presentation">
      <section
        className="avatar-crop-dialog"
        role="dialog"
        aria-modal="true"
        aria-labelledby="avatar-crop-title"
      >
        <header>
          <div>
            <p className="eyebrow">头像设置</p>
            <h3 id="avatar-crop-title">裁切并确认头像</h3>
          </div>
          <button
            type="button"
            className="icon-close"
            aria-label="关闭头像裁切"
            disabled={disabled}
            onClick={onClose}
          >
            ×
          </button>
        </header>
        <div className="avatar-crop-content">
          <div
            className="avatar-crop-preview"
            aria-label="头像裁切预览，可拖动图片调整位置"
            onPointerDown={beginDrag}
            onPointerMove={moveDrag}
            onPointerUp={finishDrag}
            onPointerCancel={finishDrag}
          >
            {/* The local object URL is deliberately shown raw so canvas can crop it before upload. */}
            {/* eslint-disable-next-line @next/next/no-img-element */}
            <img
              src={draft.objectUrl}
              alt="待裁切的头像"
              draggable={false}
              style={{
                width: `${draft.width * imageScale}px`,
                height: `${draft.height * imageScale}px`,
                transform: `translate(-50%, -50%) translate(${position.x}px, ${position.y}px)`,
              }}
            />
            <span className="avatar-crop-frame" aria-hidden="true" />
          </div>
          <div className="avatar-crop-controls">
            <p>
              <b>{draft.name}</b>
              <span>
                原图 {avatarFileSize(draft.size)}
                ，上传前会裁切为方形并自动压缩。
              </span>
            </p>
            <label>
              缩放
              <input
                type="range"
                min="1"
                max="4"
                step="0.01"
                value={zoom}
                disabled={disabled}
                onChange={(event) => updateZoom(Number(event.target.value))}
              />
              <small>{Math.round(zoom * 100)}%</small>
            </label>
            <p className="account-guidance">
              可直接拖动照片来调整位置。为了上传更稳定，最终头像会压缩到约 850 KB 以内；原图可选择至 10 MB。
            </p>
            {cropError && <p className="auth-error" role="alert">{cropError}</p>}
          </div>
        </div>
        <footer>
          <button type="button" className="secondary-button" disabled={disabled} onClick={onReselect}>
            重新选择照片
          </button>
          <span />
          <button type="button" className="text-button" disabled={disabled} onClick={onClose}>
            取消
          </button>
          <button type="button" className="primary-button" disabled={disabled} onClick={() => void confirmCrop()}>
            {processing ? "正在处理…" : "确认并上传"}
          </button>
        </footer>
      </section>
    </div>
  );
}

export function AccountCenter({
  open,
  session,
  avatarVersion,
  onClose,
  onProfileUpdated,
  onAvatarChanged,
  onSignedOut,
  onMessage,
}: AccountCenterProps) {
  const user = session.user;
  const userId = user?.id ?? "";
  const canTrackSubmissions = Boolean(user && canSubmitPublicContent(user.role));
  const [displayName, setDisplayName] = useState(user?.display_name ?? "");
  const [username, setUsername] = useState(user?.username ?? "");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [sessions, setSessions] = useState<AccountSession[]>([]);
  const [sessionsManagedBy, setSessionsManagedBy] = useState<"local" | "supabase">(
    session.auth_mode === "local" ? "local" : "supabase",
  );
  const [currentPassword, setCurrentPassword] = useState("");
  const [newPassword, setNewPassword] = useState("");
  const [newEmail, setNewEmail] = useState(user?.email ?? "");
  const [submissionPage, setSubmissionPage] = useState(1);
  const [submissionProgress, setSubmissionProgress] =
    useState<SubmissionProgressState>(() => {
      const cacheKey = userId ? submissionProgressCacheKey(userId, 1) : "";
      const data = userId ? cachedMySubmissionProgress(userId, 1) : null;
      return { cacheKey, data, loading: !data };
    });
  const [submissionReasonAction, setSubmissionReasonAction] =
    useState<ReasonAction | null>(null);
  const [avatarCropDraft, setAvatarCropDraft] = useState<AvatarCropDraft | null>(null);
  const avatarFileInputRef = useRef<HTMLInputElement>(null);

  useEffect(() => {
    if (!open || !user) return;
    let active = true;
    request<{ items: AccountSession[]; managed_by: "local" | "supabase" }>(
      "/api/v1/me/sessions",
    )
      .then((result) => {
        if (!active) return;
        setSessions(result.items ?? []);
        setSessionsManagedBy(result.managed_by);
      })
      .catch((reason) => {
        if (active)
          setError(reason instanceof Error ? reason.message : "设备会话加载失败");
      });
    return () => {
      active = false;
    };
  }, [open, user]);

  useEffect(
    () => () => {
      if (avatarCropDraft) URL.revokeObjectURL(avatarCropDraft.objectUrl);
    },
    [avatarCropDraft],
  );

  useEffect(() => {
    if (!open || !canTrackSubmissions || !userId) return;
    const cacheKey = submissionProgressCacheKey(userId, submissionPage);
    const cached = cachedMySubmissionProgress(userId, submissionPage);
    let active = true;
    void preloadMySubmissionProgress(userId, submissionPage, { force: true })
      .then((result) => {
        if (!active) return;
        const totalPages = Math.max(1, result.total_pages || 1);
        if (submissionPage > totalPages) {
          setSubmissionPage(totalPages);
          return;
        }
        setSubmissionProgress({ cacheKey, data: result, loading: false });
      })
      .catch((reason) => {
        if (active) {
          setError(reason instanceof Error ? reason.message : "投稿进度加载失败");
          setSubmissionProgress({ cacheKey, data: cached, loading: false });
        }
      });
    return () => {
      active = false;
    };
  }, [canTrackSubmissions, open, submissionPage, userId]);

  if (!open || !user) return null;

  const activeSubmissionCacheKey = submissionProgressCacheKey(userId, submissionPage);
  const cachedSubmissionProgress = cachedMySubmissionProgress(userId, submissionPage);
  const currentSubmissionProgress =
    submissionProgress.cacheKey === activeSubmissionCacheKey
      ? submissionProgress
      : {
          cacheKey: activeSubmissionCacheKey,
          data: cachedSubmissionProgress,
          loading: !cachedSubmissionProgress,
        };
  const submissions = currentSubmissionProgress.data?.items ?? [];
  const submissionTotal = currentSubmissionProgress.data?.total ?? 0;
  const submissionTotalPages = Math.max(
    1,
    currentSubmissionProgress.data?.total_pages ?? 1,
  );
  const submissionsLoading = currentSubmissionProgress.loading;

  const closeAccountCenter = () => {
    setAvatarCropDraft(null);
    setSubmissionPage(1);
    onClose();
  };

  const changeSubmissionPage = (nextPage: number) => {
    const page = Math.max(1, Math.min(submissionTotalPages, nextPage));
    const cacheKey = submissionProgressCacheKey(userId, page);
    const cached = cachedMySubmissionProgress(userId, page);
    setSubmissionPage(page);
    setSubmissionProgress({ cacheKey, data: cached, loading: !cached });
  };

  const saveProfile = async (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    setBusy(true);
    setError("");
    try {
      const updated = await request<AccountUser>("/api/v1/me", {
        method: "PATCH",
        body: JSON.stringify({
          display_name: displayName.trim(),
          username: username.trim(),
        }),
      });
      onProfileUpdated(updated);
      onMessage("账号资料已保存。");
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : "账号资料保存失败");
    } finally {
      setBusy(false);
    }
  };

  const openAvatarCropper = (file?: File) => {
    if (!file) return;
    if (!new Set(["image/png", "image/jpeg", "image/webp"]).has(file.type)) {
      setError("头像仅支持 PNG、JPEG 或 WebP 格式。");
      return;
    }
    if (file.size > AVATAR_MAX_SOURCE_BYTES) {
      setError("请选择不超过 10 MB 的头像图片。");
      return;
    }
    const objectUrl = URL.createObjectURL(file);
    const image = new Image();
    image.onload = () => {
      if (!image.naturalWidth || !image.naturalHeight) {
        URL.revokeObjectURL(objectUrl);
        setError("这张图片无法读取，请换一张图片后重试。");
        return;
      }
      setError("");
      setAvatarCropDraft({
        image,
        objectUrl,
        width: image.naturalWidth,
        height: image.naturalHeight,
        name: file.name || "未命名头像",
        size: file.size,
      });
    };
    image.onerror = () => {
      URL.revokeObjectURL(objectUrl);
      setError("这张图片无法读取，请换一张 PNG、JPEG 或 WebP 图片后重试。");
    };
    image.src = objectUrl;
  };

  const uploadAvatar = async (file: File): Promise<boolean> => {
    const body = new FormData();
    body.set("file", file);
    setBusy(true);
    setError("");
    try {
      const uploaded = await request<{ avatar_key?: string }>("/api/v1/me/avatar", {
        method: "POST",
        body,
      });
      const updatedUser = {
        ...user,
        avatar_key: uploaded.avatar_key || `uploaded-${Date.now()}`,
      };
      invalidateAccountAvatar(user.id);
      cacheUploadedAvatar(updatedUser, avatarVersion + 1, file);
      onProfileUpdated(updatedUser);
      onAvatarChanged();
      onMessage("头像已更新。");
      return true;
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : "头像上传失败");
      return false;
    } finally {
      setBusy(false);
    }
  };

  const deleteAvatar = async () => {
    setBusy(true);
    setError("");
    try {
      await request("/api/v1/me/avatar", { method: "DELETE" });
      invalidateAccountAvatar(user.id);
      onProfileUpdated({ ...user, avatar_key: null });
      onAvatarChanged();
      onMessage("头像已删除。");
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : "头像删除失败");
    } finally {
      setBusy(false);
    }
  };

  const signOutAll = async () => {
    if (!window.confirm("退出当前账号在所有设备上的会话吗？")) return;
    setBusy(true);
    setError("");
    try {
      await authController.signOutAll();
      onSignedOut();
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : "退出全部设备失败");
      setBusy(false);
    }
  };

  const revokeSession = async (sessionId: string, current = false) => {
    setBusy(true);
    setError("");
    try {
      await request(`/api/v1/me/sessions/${sessionId}`, { method: "DELETE" });
      setSessions((items) => items.filter((item) => item.id !== sessionId));
      if (current) onSignedOut();
      else onMessage("指定设备会话已退出。");
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : "设备会话退出失败");
    } finally {
      setBusy(false);
    }
  };

  const changeLocalPassword = async (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    setBusy(true);
    setError("");
    try {
      await request("/api/v1/me/password", {
        method: "POST",
        body: JSON.stringify({
          current_password: currentPassword,
          new_password: newPassword,
        }),
      });
      setCurrentPassword("");
      setNewPassword("");
      onMessage("本地密码已修改，其他设备会话已退出。");
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : "本地密码修改失败");
    } finally {
      setBusy(false);
    }
  };

  const sendCloudPasswordReset = async () => {
    if (!user.email) return;
    setBusy(true);
    setError("");
    try {
      await authController.resetPassword(user.email);
      onMessage("密码重置邮件已发送，请在邮件中完成修改。");
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : "密码重置邮件发送失败");
    } finally {
      setBusy(false);
    }
  };

  const updateCloudEmail = async (event: FormEvent<HTMLFormElement>) => {
    event.preventDefault();
    setBusy(true);
    setError("");
    try {
      await authController.updateEmail(newEmail.trim());
      onMessage("验证邮件已发送到新邮箱。完成验证前，账号邮箱不会显示为已修改。");
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : "新邮箱验证邮件发送失败");
    } finally {
      setBusy(false);
    }
  };

  const resendCloudEmailConfirmation = async () => {
    if (!user.email) return;
    setBusy(true);
    setError("");
    try {
      await authController.resendEmailConfirmation(user.email);
      onMessage("验证邮件已重新发送，请在邮箱中打开最新的一封邮件完成验证。");
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : "验证邮件发送失败");
    } finally {
      setBusy(false);
    }
  };

  const requestSubmissionWithdrawal = (submission: MySubmission) => {
    const title = String(
      submission.snapshot?.title || submission.snapshot?.name || "未命名内容",
    );
    setSubmissionReasonAction({
      title: "撤回投稿",
      description: `撤回“${title}”后，该投稿不会继续进入公共库审核。`,
      submitLabel: "确认撤回",
      tone: "danger",
      run: async (reason) => {
        setBusy(true);
        setError("");
        try {
          const updated = await request<MySubmission>(
            `/api/v1/submissions/${submission.id}/withdraw`,
            {
              method: "POST",
              body: JSON.stringify({ reason }),
            },
          );
          const resolved = { ...updated, status: updated.status || "withdrawn" };
          updateCachedMySubmissionProgress(userId, submissionPage, resolved);
          setSubmissionProgress((current) => {
            if (current.cacheKey !== activeSubmissionCacheKey || !current.data) {
              return current;
            }
            return {
              ...current,
              data: {
                ...current.data,
                items: current.data.items.map((item) =>
                  item.id === submission.id ? { ...item, ...resolved } : item,
                ),
              },
            };
          });
          setSubmissionReasonAction(null);
          onMessage(`“${title}”的投稿已撤回。`);
        } catch (reason) {
          setError(reason instanceof Error ? reason.message : "撤回投稿失败");
        } finally {
          setBusy(false);
        }
      },
    });
  };

  return (
    <div className="modal-backdrop account-center-backdrop" role="presentation">
      <section
        className="account-center"
        role="dialog"
        aria-modal="true"
        aria-labelledby="account-center-title"
      >
        <header className="modal-header">
          <div>
            <p className="eyebrow">个人账号</p>
            <h2 id="account-center-title">账号设置</h2>
          </div>
          <button type="button" className="icon-close" aria-label="关闭账号设置" onClick={closeAccountCenter}>
            ×
          </button>
        </header>
        <div className="account-center-body">
          <aside className="account-profile-summary">
            <div className="account-large-avatar">
              <AccountAvatar user={user} avatarVersion={avatarVersion} />
            </div>
            <b>{user.display_name}</b>
            <span>@{user.username}</span>
            <small>{user.email}</small>
            <i>{ROLE_LABELS[user.role]}</i>
            <button
              type="button"
              className="secondary-button account-upload-label"
              disabled={busy}
              onClick={() => avatarFileInputRef.current?.click()}
            >
              更换头像
            </button>
            <input
              ref={avatarFileInputRef}
              className="account-avatar-file-input"
              type="file"
              accept="image/png,image/jpeg,image/webp"
              tabIndex={-1}
              aria-hidden="true"
              disabled={busy}
              onChange={(event) => {
                const file = event.currentTarget.files?.[0];
                event.currentTarget.value = "";
                openAvatarCropper(file);
              }}
            />
            {user.avatar_key && (
              <button type="button" className="text-button danger-text" disabled={busy} onClick={() => void deleteAvatar()}>
                删除头像
              </button>
            )}
          </aside>
          <div className="account-settings-content">
            <form className="account-profile-form" onSubmit={saveProfile}>
              <h3>公开资料</h3>
              <label>
                显示名称
                <input value={displayName} maxLength={80} required onChange={(event) => setDisplayName(event.target.value)} />
              </label>
              <label>
                用户名
                <span className="field-prefix">@</span>
                <input
                  value={username}
                  minLength={3}
                  maxLength={15}
                  pattern="[a-z][a-z0-9_]{2,14}"
                  required
                  onChange={(event) => setUsername(event.target.value.toLowerCase())}
                />
                <small>3–15 位，小写字母开头，仅可使用小写字母、数字和下划线。</small>
              </label>
              {error && <p className="auth-error" role="alert">{error}</p>}
              <button className="primary-button" type="submit" disabled={busy}>保存账号资料</button>
            </form>
            {canSubmitPublicContent(user.role) && (
              <section className="account-submission-section">
                <div>
                  <h3>投稿进度</h3>
                  <p>查看本人提交到公共库的审核状态。审核员只能看到提交时生成的冻结快照。</p>
                </div>
                <div className="account-submission-list" aria-live="polite">
                  {submissionsLoading ? <p className="account-guidance">正在加载这一页投稿进度…</p> : submissions.length ? submissions.map((item) => {
                    const title = String(
                      item.snapshot?.title || item.snapshot?.name || "未命名内容",
                    );
                    return (
                      <article key={item.id}>
                        <div>
                          <span>{MY_SUBMISSION_RESOURCE_LABELS[item.resource_type]}</span>
                          <b>{title}</b>
                          <small>
                            提交于 {timestamp(item.created_at)}
                            {item.decision_reason ? ` · 处理说明：${item.decision_reason}` : ""}
                          </small>
                        </div>
                        <div className="account-submission-actions">
                          <i className={`account-status status-${item.status}`}>
                            {MY_SUBMISSION_STATUS_LABELS[item.status]}
                          </i>
                          {item.status === "pending" && (
                            <button
                              type="button"
                              className="text-button danger-text"
                              disabled={busy}
                              onClick={() => requestSubmissionWithdrawal(item)}
                            >
                              撤回
                            </button>
                          )}
                        </div>
                      </article>
                    );
                  }) : <p className="account-guidance">目前没有投稿记录。</p>}
                </div>
                {submissionTotalPages > 1 && (
                  <nav className="account-submission-pagination" aria-label="投稿记录分页">
                    <span>共 {submissionTotal} 条 · 第 {submissionPage} / {submissionTotalPages} 页</span>
                    <div>
                      <button
                        type="button"
                        className="secondary-button"
                        disabled={busy || submissionsLoading || submissionPage <= 1}
                        onClick={() => changeSubmissionPage(submissionPage - 1)}
                      >
                        上一页
                      </button>
                      <button
                        type="button"
                        className="secondary-button"
                        disabled={busy || submissionsLoading || submissionPage >= submissionTotalPages}
                        onClick={() => changeSubmissionPage(submissionPage + 1)}
                      >
                        下一页
                      </button>
                    </div>
                  </nav>
                )}
              </section>
            )}
            <section className="account-security-section">
              <h3>身份与会话</h3>
              <dl>
                <div><dt>认证模式</dt><dd>{session.auth_mode === "local" ? "本地账号" : "Supabase 云端账号"}</dd></div>
                <div><dt>邮箱状态</dt><dd>{user.email_verified ? "已验证" : "待验证"}</dd></div>
                <div><dt>账号状态</dt><dd>{STATUS_LABELS[user.status]}</dd></div>
                <div><dt>最近活动</dt><dd>{timestamp(session.session?.last_seen_at)}</dd></div>
                <div><dt>会话到期</dt><dd>{timestamp(session.session?.expires_at)}</dd></div>
              </dl>
              {session.auth_mode === "local" ? (
                <form className="account-password-form" onSubmit={changeLocalPassword}>
                  <h4>修改本地密码</h4>
                  <label>当前密码<input type="password" autoComplete="current-password" required value={currentPassword} onChange={(event) => setCurrentPassword(event.target.value)} /></label>
                  <label>新密码<input type="password" autoComplete="new-password" minLength={8} required value={newPassword} onChange={(event) => setNewPassword(event.target.value)} /></label>
                  <button className="secondary-button" type="submit" disabled={busy}>修改密码</button>
                </form>
              ) : (
                <div className="account-cloud-security">
                  <p className="account-guidance">邮箱验证和密码重置由 Supabase Auth 通过邮件完成。发送成功只表示邮件请求已受理，不会伪造邮箱已验证或已修改状态。</p>
                  {!user.email_verified && (
                    <button className="secondary-button" type="button" disabled={busy || !user.email} onClick={() => void resendCloudEmailConfirmation()}>
                      重新发送当前邮箱验证邮件
                    </button>
                  )}
                  <form onSubmit={updateCloudEmail}>
                    <label>新邮箱<input type="email" required value={newEmail} onChange={(event) => setNewEmail(event.target.value)} /></label>
                    <button className="secondary-button" type="submit" disabled={busy || newEmail.trim() === user.email}>验证新邮箱</button>
                  </form>
                  <button className="text-button" type="button" disabled={busy || !user.email} onClick={() => void sendCloudPasswordReset()}>发送密码重置邮件</button>
                </div>
              )}
              <div className="account-session-list">
                <h4>登录设备</h4>
                {sessionsManagedBy === "supabase" ? (
                  <p className="account-guidance">云端设备会话由 Supabase 管理。可使用“退出全部设备”全局撤销刷新令牌。</p>
                ) : sessions.length ? sessions.map((item) => (
                  <article key={item.id}>
                    <div><b>{item.current ? "当前设备" : "其他设备"}</b><span>{item.user_agent || "未记录设备信息"}</span><small>最近活动：{timestamp(item.last_seen_at)}</small></div>
                    <button className="text-button danger-text" type="button" disabled={busy} onClick={() => void revokeSession(item.id, item.current)}>退出</button>
                  </article>
                )) : <p className="account-guidance">没有可管理的本地设备会话。</p>}
              </div>
              <button type="button" className="secondary-button danger-outline" disabled={busy} onClick={() => void signOutAll()}>
                退出全部设备
              </button>
            </section>
          </div>
        </div>
      </section>
      {avatarCropDraft && (
        <AvatarCropDialog
          key={avatarCropDraft.objectUrl}
          draft={avatarCropDraft}
          busy={busy}
          onClose={() => setAvatarCropDraft(null)}
          onReselect={() => avatarFileInputRef.current?.click()}
          onConfirm={uploadAvatar}
        />
      )}
      {submissionReasonAction && (
        <ReasonDialog
          action={submissionReasonAction}
          busy={busy}
          onClose={() => setSubmissionReasonAction(null)}
        />
      )}
    </div>
  );
}

type AdminUser = AccountUser & {
  private_material_count?: number;
  translation_count?: number;
  evaluation_count?: number;
  submission_count?: number;
  published_content_count?: number;
};

type Submission = {
  id: string;
  resource_type: string;
  resource_id: string;
  status: string;
  snapshot: Record<string, unknown>;
  decision_reason?: string | null;
  created_at: string;
};

export type PublicContentVisibilityChange = {
  id: string;
  resource_type: "materials" | "translations" | "references" | "sources";
  public_resource_id?: string | null;
};

type AdminContentItem = PublicContentVisibilityChange & {
  title?: string | null;
  name?: string | null;
  owner_id?: string | null;
  owner_display_name?: string | null;
  visibility?: string | null;
  status?: string | null;
  topic?: string | null;
  language_pair?: string | null;
  source_label?: string | null;
  verification_status?: string | null;
  rights_status?: string | null;
  approved_submission?: boolean | { id?: string; status?: string } | null;
  approved_snapshot_current?: boolean | null;
  submission_status?: string | null;
  review_status?: string | null;
  is_public_inventory?: boolean | null;
  delete_allowed?: boolean | null;
  delete_endpoint?: string | null;
  updated_at?: string | null;
};

type AdminContentResponse = {
  materials: AdminContentItem[];
  translations: AdminContentItem[];
  references: AdminContentItem[];
  sources: AdminContentItem[];
};

const EMPTY_ADMIN_CONTENT: AdminContentResponse = {
  materials: [],
  translations: [],
  references: [],
  sources: [],
};

const CONTENT_LABELS: Record<keyof AdminContentResponse, string> = {
  materials: "材料",
  translations: "译文",
  references: "参考译文",
  sources: "来源",
};

function isPublishedContent(item: AdminContentItem) {
  return item.visibility === "public" || item.status === "published";
}

/**
 * The inventory is an operating queue, not a mirror of every learner's
 * private workspace.  A private resource only enters this queue after its
 * frozen submission has been approved and is still current.
 */
function isPublicInventoryItem(item: AdminContentItem) {
  const approved =
    Boolean(item.approved_submission) ||
    item.submission_status === "approved" ||
    item.review_status === "approved" ||
    item.is_public_inventory === true;
  return (
    isPublishedContent(item) ||
    (approved && item.approved_snapshot_current !== false)
  );
}

function snapshotText(snapshot: Record<string, unknown>, keys: string[]) {
  for (const key of keys) {
    const value = snapshot[key];
    if (typeof value === "string" && value.trim()) return value.trim();
  }
  return "";
}

type SubmissionReviewColumn = {
  label: string;
  text: string;
  unavailable: string;
};

function submissionReviewColumns(item: Submission): SubmissionReviewColumn[] {
  const snapshot = item.snapshot || {};
  const original = snapshotText(snapshot, [
    "original_text",
    "source_text",
    "material_text",
    "input_text",
    ...(item.resource_type === "material" ? ["text"] : []),
  ]);
  const translation = snapshotText(snapshot, [
    "translation_text",
    "translated_text",
    "target_text",
    ...(item.resource_type === "translation" ? ["text"] : []),
  ]);
  const reference = snapshotText(snapshot, [
    "reference_text",
    "reference_translation",
    "official_translation",
    ...(item.resource_type === "reference" ? ["text"] : []),
  ]);
  const originalColumn: SubmissionReviewColumn = {
    label: "原文",
    text: original,
    unavailable: "当前投稿快照未携带原文；审核时不会读取投稿者的私人资料。",
  };

  if (item.resource_type === "translation") {
    return [
      originalColumn,
      {
        label: "译文",
        text: translation,
        unavailable: "当前投稿快照未携带译文。",
      },
    ];
  }
  if (item.resource_type === "reference") {
    return [
      originalColumn,
      {
        label: "参考译文",
        text: reference,
        unavailable: "当前投稿快照未携带参考译文。",
      },
    ];
  }
  return [originalColumn];
}

function SubmissionReviewPreview({ item }: { item: Submission }) {
  const columns = submissionReviewColumns(item);
  return (
    <section className="submission-snapshot" aria-label="完整投稿快照">
      <header>
        <div>
          <b>投稿内容检视</b>
          <span>只展示投稿时冻结的内容，不会读取投稿者后续的私人修改。</span>
        </div>
        <span>{columns.length > 1 ? "并排阅读" : "原文阅读"}</span>
      </header>
      <div className={`submission-review-grid columns-${columns.length}`}>
        {columns.map((column) => (
          <article key={column.label}>
            <h4>{column.label}</h4>
            {column.text ? (
              <div className="submission-review-text">{column.text}</div>
            ) : (
              <p className="submission-review-unavailable">{column.unavailable}</p>
            )}
          </article>
        ))}
      </div>
      <details className="submission-raw-snapshot">
        <summary>完整投稿快照（技术详情）</summary>
        <pre>{JSON.stringify(item.snapshot, null, 2)}</pre>
      </details>
    </section>
  );
}

type AdminJob = {
  id: string;
  kind: string;
  status: string;
  error?: string | null;
  attempt_count?: number;
  max_attempts?: number;
  created_at?: string;
  updated_at?: string;
};

type AuditLog = {
  id: string;
  actor_id?: string;
  action: string;
  target_type: string;
  target_id: string;
  reason: string;
  request_id?: string | null;
  created_at: string;
};

type PlatformSettings = {
  registration_enabled: boolean;
  submissions_enabled: boolean;
  anonymous_library_enabled: boolean;
};

type Dashboard = {
  users: Record<string, number>;
  submissions: Record<string, number>;
  jobs: Record<string, number>;
  public_content: number;
};

type ReasonAction = {
  title: string;
  description: string;
  submitLabel: string;
  tone?: "normal" | "danger";
  run: (reason: string) => Promise<void>;
};

type AdminExecuteOptions = {
  section?: AdminSectionId;
  activity?: string;
  onStart?: () => void;
  onSuccess?: (result: unknown) => void;
  onFailure?: () => void;
};

function ReasonDialog({
  action,
  busy,
  onClose,
}: {
  action: ReasonAction;
  busy: boolean;
  onClose: () => void;
}) {
  const [reason, setReason] = useState("");
  return (
    <div className="modal-backdrop" role="presentation">
      <form
        className="reason-dialog"
        role="dialog"
        aria-modal="true"
        aria-labelledby="reason-dialog-title"
        onSubmit={(event) => {
          event.preventDefault();
          void action.run(reason.trim());
        }}
      >
        <header>
          <div><p className="eyebrow">权限操作</p><h2 id="reason-dialog-title">{action.title}</h2></div>
          <button type="button" className="icon-close" aria-label="取消操作" onClick={onClose}>×</button>
        </header>
        <p>{action.description}</p>
        <label>
          操作原因
          <textarea value={reason} minLength={2} maxLength={1000} required autoFocus onChange={(event) => setReason(event.target.value)} />
        </label>
        <div className="modal-actions">
          <button type="button" className="text-button" onClick={onClose}>取消</button>
          <button type="submit" className={action.tone === "danger" ? "danger-button" : "primary-button"} disabled={busy || reason.trim().length < 2}>
            {busy ? "处理中…" : action.submitLabel}
          </button>
        </div>
      </form>
    </div>
  );
}

function UserAccessDialog({
  user,
  actorRole,
  busy,
  onClose,
  onSubmit,
}: {
  user: AdminUser;
  actorRole: AccountRole;
  busy: boolean;
  onClose: () => void;
  onSubmit: (role: AccountRole, status: AccountStatus, reason: string) => Promise<void>;
}) {
  const roles = assignableRoles(actorRole);
  const [role, setRole] = useState<AccountRole>(user.role);
  const [status, setStatus] = useState<AccountStatus>(user.status);
  const [reason, setReason] = useState("");
  return (
    <div className="modal-backdrop" role="presentation">
      <form
        className="reason-dialog user-access-dialog"
        role="dialog"
        aria-modal="true"
        aria-labelledby="user-access-title"
        onSubmit={(event) => {
          event.preventDefault();
          void onSubmit(role, status, reason.trim());
        }}
      >
        <header>
          <div><p className="eyebrow">用户权限</p><h2 id="user-access-title">调整 {user.display_name}</h2></div>
          <button type="button" className="icon-close" aria-label="取消调整" onClick={onClose}>×</button>
        </header>
        <div className="user-access-fields">
          <label>角色<select value={role} onChange={(event) => setRole(event.target.value as AccountRole)}>{roles.map((value) => <option value={value} key={value}>{ROLE_LABELS[value]}</option>)}</select></label>
          <label>账号状态<select value={status} onChange={(event) => setStatus(event.target.value as AccountStatus)}>{Object.entries(STATUS_LABELS).map(([value, label]) => <option value={value} key={value}>{label}</option>)}</select></label>
          <label>操作原因<textarea value={reason} minLength={2} maxLength={500} required autoFocus onChange={(event) => setReason(event.target.value)} /></label>
        </div>
        <div className="modal-actions">
          <button type="button" className="text-button" onClick={onClose}>取消</button>
          <button type="submit" className={status === "suspended" ? "danger-button" : "primary-button"} disabled={busy || reason.trim().length < 2}>{busy ? "处理中…" : "确认调整"}</button>
        </div>
      </form>
    </div>
  );
}

type AdminWorkspaceProps = {
  permissions: string[];
  currentUser: AccountUser;
  promptsPanel: ReactNode;
  onMessage: (message: string) => void;
  onContentVisibilityChanged: (
    content: PublicContentVisibilityChange,
    published: boolean,
  ) => void | Promise<void>;
};

export function AdminWorkspace({
  permissions,
  currentUser,
  promptsPanel,
  onMessage,
  onContentVisibilityChanged,
}: AdminWorkspaceProps) {
  const sections = useMemo(() => adminSectionsForPermissions(permissions), [permissions]);
  const [active, setActive] = useState<AdminSectionId>(sections[0]?.id ?? "overview");
  const [dashboard, setDashboard] = useState<Dashboard | null>(null);
  const [users, setUsers] = useState<AdminUser[]>([]);
  const [submissions, setSubmissions] = useState<Submission[]>([]);
  const [content, setContent] = useState<AdminContentResponse>(
    EMPTY_ADMIN_CONTENT,
  );
  const [contentKind, setContentKind] =
    useState<keyof AdminContentResponse>("materials");
  const [expandedSubmissionId, setExpandedSubmissionId] = useState<string | null>(
    null,
  );
  const [jobs, setJobs] = useState<AdminJob[]>([]);
  const [audit, setAudit] = useState<AuditLog[]>([]);
  const [settings, setSettings] = useState<PlatformSettings | null>(null);
  const [settingsReason, setSettingsReason] = useState("");
  const [busy, setBusy] = useState(false);
  const [pendingActionLabel, setPendingActionLabel] = useState("");
  const [backgroundSyncSections, setBackgroundSyncSections] = useState<
    Set<AdminSectionId>
  >(() => new Set());
  const [loadingSection, setLoadingSection] = useState<AdminSectionId | null>(
    null,
  );
  const [error, setError] = useState("");
  const [reasonAction, setReasonAction] = useState<ReasonAction | null>(null);
  const [editingUser, setEditingUser] = useState<AdminUser | null>(null);
  const [userQuery, setUserQuery] = useState("");
  const [userRole, setUserRole] = useState("");
  const [userStatus, setUserStatus] = useState("");
  const [submissionStatus, setSubmissionStatus] = useState("pending");
  const [loadedSections, setLoadedSections] = useState<Set<AdminSectionId>>(
    () => new Set(),
  );
  const lastSubmissionStatusRef = useRef(submissionStatus);
  const adminPrefetchStartedRef = useRef(false);
  const adminPrefetchAliveRef = useRef(true);
  const backgroundSyncTimersRef = useRef<Record<string, number>>({});
  const sectionMutationVersionRef = useRef<Record<string, number>>({});
  const [auditActor, setAuditActor] = useState("");
  const [auditAction, setAuditAction] = useState("");
  const [auditObject, setAuditObject] = useState("");
  const [auditFrom, setAuditFrom] = useState("");
  const [auditTo, setAuditTo] = useState("");
  const filteredAudit = useMemo(
    () =>
      filterAuditLogs(audit, {
        actor: auditActor,
        action: auditAction,
        object: auditObject,
        from: auditFrom,
        to: auditTo,
      }),
    [audit, auditActor, auditAction, auditObject, auditFrom, auditTo],
  );

  useEffect(() => {
    adminPrefetchAliveRef.current = true;
    const syncTimers = backgroundSyncTimersRef.current;
    return () => {
      adminPrefetchAliveRef.current = false;
      Object.values(syncTimers).forEach((timer) => {
        window.clearTimeout(timer);
      });
    };
  }, []);

  const sectionMutationVersion = (section: AdminSectionId) =>
    sectionMutationVersionRef.current[section] || 0;
  const markSectionMutated = (section: AdminSectionId) => {
    sectionMutationVersionRef.current[section] = sectionMutationVersion(section) + 1;
  };

  const prefetchMostUsedSections = (skipSection?: AdminSectionId) => {
    if (adminPrefetchStartedRef.current) return;

    const canReviewSubmissions = sections.some(
      (section) => section.id === "submissions",
    );
    const canManageContent = sections.some((section) => section.id === "content");
    const hasPrefetchableSection = sections.some((section) =>
      ["submissions", "content", "users", "jobs", "audit", "settings"].includes(
        section.id,
      ),
    );
    if (!hasPrefetchableSection) return;

    adminPrefetchStartedRef.current = true;
    const prefetches: Promise<void>[] = [];
    const prefetch = <Result,>(
      section: AdminSectionId,
      task: () => Promise<Result>,
      apply: (result: Result) => void,
    ) => {
      const requestVersion = sectionMutationVersion(section);
      prefetches.push(
        task()
          .then((result) => {
            if (
              !adminPrefetchAliveRef.current ||
              requestVersion !== sectionMutationVersion(section)
            ) {
              return;
            }
            apply(result);
            setLoadedSections((current) => {
              if (current.has(section)) return current;
              const next = new Set(current);
              next.add(section);
              return next;
            });
          })
          .catch(() => {
            // Prefetching is opportunistic: preserve the visible cache on failure.
          }),
      );
    };

    if (canReviewSubmissions && skipSection !== "submissions") {
      prefetch(
        "submissions",
        () => request<{ items: Submission[] }>("/api/v1/admin/submissions?status=pending"),
        (result) => setSubmissions(result.items ?? []),
      );
    }

    if (canManageContent && skipSection !== "content") {
      prefetch(
        "content",
        () => request<AdminContentResponse>("/api/v1/admin/content"),
        (result) =>
          setContent({
            materials: result.materials ?? [],
            translations: result.translations ?? [],
            references: result.references ?? [],
            sources: result.sources ?? [],
          }),
      );
    }

    if (skipSection !== "users" && sections.some((section) => section.id === "users")) {
      prefetch(
        "users",
        () => request<{ items: AdminUser[] }>("/api/v1/admin/users?"),
        (result) => setUsers(result.items ?? []),
      );
    }
    if (skipSection !== "jobs" && sections.some((section) => section.id === "jobs")) {
      prefetch(
        "jobs",
        () => request<{ items: AdminJob[] }>("/api/v1/admin/jobs"),
        (result) => setJobs(result.items ?? []),
      );
    }
    if (skipSection !== "audit" && sections.some((section) => section.id === "audit")) {
      prefetch(
        "audit",
        () => request<{ items: AuditLog[] }>("/api/v1/admin/audit"),
        (result) => setAudit(result.items ?? []),
      );
    }
    if (skipSection !== "settings" && sections.some((section) => section.id === "settings")) {
      prefetch(
        "settings",
        () => request<PlatformSettings>("/api/v1/admin/settings"),
        (result) => setSettings(result),
      );
    }

    void Promise.all(prefetches);
  };

  const load = async (
    section: AdminSectionId = active,
    { force = false, background = false }: { force?: boolean; background?: boolean } = {},
  ) => {
    if (!force && loadedSections.has(section)) return;
    const requestVersion = sectionMutationVersion(section);
    const canApply = () => requestVersion === sectionMutationVersion(section);
    if (!background) {
      setLoadingSection(section);
      setError("");
    }
    try {
      if (section === "overview") {
        const result = await request<Dashboard>("/api/v1/admin/dashboard");
        if (!canApply()) return;
        setDashboard(result);
        prefetchMostUsedSections();
      }
      if (section === "users") {
        const query = new URLSearchParams();
        if (userQuery.trim()) query.set("query", userQuery.trim());
        if (userRole) query.set("role", userRole);
        if (userStatus) query.set("status", userStatus);
        const result = await request<{ items: AdminUser[] }>(`/api/v1/admin/users?${query}`);
        if (!canApply()) return;
        setUsers(result.items);
      }
      if (section === "submissions") {
        const result = await request<{ items: Submission[] }>(`/api/v1/admin/submissions?status=${encodeURIComponent(submissionStatus)}`);
        if (!canApply()) return;
        setSubmissions(result.items);
      }
      if (section === "content") {
        const result = await request<AdminContentResponse>("/api/v1/admin/content");
        if (!canApply()) return;
        setContent({
          materials: result.materials ?? [],
          translations: result.translations ?? [],
          references: result.references ?? [],
          sources: result.sources ?? [],
        });
      }
      if (section === "jobs") {
        const result = await request<{ items: AdminJob[] }>("/api/v1/admin/jobs");
        if (!canApply()) return;
        setJobs(result.items);
      }
      if (section === "audit") {
        const result = await request<{ items: AuditLog[] }>("/api/v1/admin/audit");
        if (!canApply()) return;
        setAudit(result.items);
      }
      if (section === "settings") {
        const result = await request<PlatformSettings>("/api/v1/admin/settings");
        if (!canApply()) return;
        setSettings(result);
      }
      if (!canApply()) return;
      setLoadedSections((current) => {
        if (current.has(section)) return current;
        const next = new Set(current);
        next.add(section);
        return next;
      });
    } catch (reason) {
      if (!background) {
        setError(reason instanceof Error ? reason.message : "管理员数据加载失败");
      }
    } finally {
      if (!background) {
        setLoadingSection((current) =>
          current === section ? null : current,
        );
      }
    }
  };

  useEffect(() => {
    if (!sections.some((section) => section.id === active)) return;
    const force =
      active === "submissions" &&
      lastSubmissionStatusRef.current !== submissionStatus;
    lastSubmissionStatusRef.current = submissionStatus;
    const handle = window.setTimeout(() => {
      prefetchMostUsedSections(active);
      void load(active, { force });
    }, 0);
    return () => window.clearTimeout(handle);
    // Filters are submitted explicitly to avoid firing a request for every key stroke.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [active, submissionStatus]);

  const queueSectionSync = (section: AdminSectionId = active) => {
    const existing = backgroundSyncTimersRef.current[section];
    if (existing) window.clearTimeout(existing);
    setBackgroundSyncSections((current) => {
      if (current.has(section)) return current;
      const next = new Set(current);
      next.add(section);
      return next;
    });
    backgroundSyncTimersRef.current[section] = window.setTimeout(() => {
      delete backgroundSyncTimersRef.current[section];
      void load(section, { force: true, background: true }).finally(() => {
        setBackgroundSyncSections((current) => {
          if (!current.has(section)) return current;
          const next = new Set(current);
          next.delete(section);
          return next;
        });
      });
    }, 700);
  };

  const execute = async (
    action: (reason: string) => Promise<unknown>,
    reason: string,
    success: string,
    afterSuccess?: (result: unknown) => void | Promise<void>,
    options: AdminExecuteOptions = {},
  ) => {
    const mutationSection = options.section || active;
    setBusy(true);
    setError("");
    setPendingActionLabel(options.activity || "正在处理后台操作…");
    markSectionMutated(mutationSection);
    options.onStart?.();
    try {
      const result = await action(reason);
      await afterSuccess?.(result);
      options.onSuccess?.(result);
      setReasonAction(null);
      queueSectionSync(mutationSection);
      onMessage(success);
    } catch (failure) {
      options.onFailure?.();
      setError(failure instanceof Error ? failure.message : "操作失败");
    } finally {
      setBusy(false);
      setPendingActionLabel("");
    }
  };

  const replaceContentItem = (
    target: AdminContentItem,
    update: (item: AdminContentItem) => AdminContentItem,
  ) => {
    setContent((current) => ({
      ...current,
      [target.resource_type]: current[target.resource_type].map((item) =>
        item.id === target.id ? update(item) : item,
      ),
    }));
  };

  const openSubmissionDecision = (
    item: Submission,
    decision: "approved" | "rejected",
  ) => {
    const approved = decision === "approved";
    let previousSubmission: Submission | null = item;
    setReasonAction({
      title: approved ? "批准投稿" : "驳回投稿",
      description: approved
        ? "批准后会进入公共内容发布流程。审核依据仅为这份冻结快照。"
        : "投稿快照会保留，投稿者可以查看驳回原因。",
      submitLabel: approved ? "批准" : "确认驳回",
      tone: approved ? "normal" : "danger",
      run: (reason) =>
        execute(
          (value) =>
            request<Submission>(`/api/v1/admin/submissions/${item.id}/decision`, {
              method: "POST",
              body: JSON.stringify({ decision, reason: value }),
            }),
          reason,
          approved ? "投稿已批准并记录审计日志。" : "投稿已驳回并记录原因。",
          undefined,
          {
            section: "submissions",
            activity: approved ? "正在批准投稿…" : "正在驳回投稿…",
            onStart: () => {
              setSubmissions((current) => {
                previousSubmission = current.find((entry) => entry.id === item.id) || item;
                if (submissionStatus === "pending") {
                  return current.filter((entry) => entry.id !== item.id);
                }
                return current.map((entry) =>
                  entry.id === item.id ? { ...entry, status: decision } : entry,
                );
              });
              setExpandedSubmissionId((current) => (current === item.id ? null : current));
              setDashboard((current) => {
                if (!current) return current;
                return {
                  ...current,
                  submissions: {
                    ...current.submissions,
                    pending: Math.max(0, (current.submissions.pending || 0) - 1),
                    [decision]: (current.submissions[decision] || 0) + 1,
                  },
                };
              });
            },
            onSuccess: (result) => {
              const updated = result as Submission;
              if (submissionStatus === "") {
                setSubmissions((current) =>
                  current.map((entry) => (entry.id === item.id ? updated : entry)),
                );
              }
            },
            onFailure: () => {
              if (!previousSubmission) return;
              setSubmissions((current) => {
                if (current.some((entry) => entry.id === previousSubmission?.id)) {
                  return current.map((entry) =>
                    entry.id === previousSubmission?.id ? previousSubmission : entry,
                  );
                }
                return [previousSubmission, ...current];
              });
              setDashboard((current) => {
                if (!current) return current;
                return {
                  ...current,
                  submissions: {
                    ...current.submissions,
                    pending: (current.submissions.pending || 0) + 1,
                    [decision]: Math.max(0, (current.submissions[decision] || 0) - 1),
                  },
                };
              });
            },
          },
        ),
    });
  };

  const openContentAction = (
    item: AdminContentItem,
    action: "publish" | "unpublish",
  ) => {
    const publishing = action === "publish";
    const label = item.title || item.name || item.source_label || item.id;
    if (publishing) {
      const publication = contentPublicationState(item);
      if (!publication.allowed) {
        setError(publication.message);
        return;
      }
    }
    let previousItem: AdminContentItem | null = item;
    setReasonAction({
      title: publishing ? `发布${CONTENT_LABELS[item.resource_type]}` : `下架${CONTENT_LABELS[item.resource_type]}`,
      description: publishing
        ? `将“${label}”发布为公共内容。只会使用后台返回的安全元数据与已批准投稿状态。`
        : `撤回“${label}”的公共可见性，版本和审计记录会保留。`,
      submitLabel: publishing ? "确认发布" : "确认下架",
      tone: publishing ? "normal" : "danger",
      run: (reason) =>
        execute(
          (value) =>
            request(
              publishing
                ? `/api/v1/admin/content/${item.resource_type}/${item.id}/publish`
                : `/api/v1/admin/content/${item.resource_type}/${item.id}/unpublish`,
              { method: "POST", body: JSON.stringify({ reason: value }) },
            ),
          reason,
          publishing ? "公共内容已发布。" : "公共内容已下架。",
          async (result) =>
            onContentVisibilityChanged(
              result as PublicContentVisibilityChange,
              publishing,
            ),
          {
            section: "content",
            activity: publishing ? "正在发布公共内容…" : "正在下架公共内容…",
            onStart: () => {
              replaceContentItem(item, (current) => {
                previousItem = current;
                return {
                  ...current,
                  visibility: publishing ? "public" : "private",
                  status: publishing ? "published" : "draft",
                  updated_at: new Date().toISOString(),
                };
              });
              if (item.resource_type === "materials") {
                setDashboard((current) =>
                  current
                    ? {
                        ...current,
                        public_content: Math.max(
                          0,
                          current.public_content + (publishing ? 1 : -1),
                        ),
                      }
                    : current,
                );
              }
            },
            onSuccess: (result) => {
              const updated = result as Partial<AdminContentItem>;
              replaceContentItem(item, (current) => ({
                ...current,
                ...updated,
                resource_type: current.resource_type,
              }));
            },
            onFailure: () => {
              if (previousItem) replaceContentItem(item, () => previousItem as AdminContentItem);
              if (item.resource_type === "materials") {
                setDashboard((current) =>
                  current
                    ? {
                        ...current,
                        public_content: Math.max(
                          0,
                          current.public_content + (publishing ? -1 : 1),
                        ),
                      }
                    : current,
                );
              }
            },
          },
        ),
    });
  };

  const openContentDeleteAction = (item: AdminContentItem) => {
    let removedItem: AdminContentItem | null = item;
    const label = item.title || item.name || item.source_label || item.id;
    setReasonAction({
      title: `删除${CONTENT_LABELS[item.resource_type]}`,
      description: `删除“${label}”会将其从公共内容库存移除；该操作会由后台保留审计记录。`,
      submitLabel: "确认删除",
      tone: "danger",
      run: (reason) =>
        execute(
          (value) =>
            request(
              item.delete_endpoint ||
                `/api/v1/admin/content/${item.resource_type}/${item.id}`,
              { method: "DELETE", body: JSON.stringify({ reason: value }) },
            ),
          reason,
          "公共内容已删除。",
          async (result) =>
            onContentVisibilityChanged(
              result as PublicContentVisibilityChange,
              false,
            ),
          {
            section: "content",
            activity: "正在删除公共内容…",
            onStart: () => {
              setContent((current) => {
                removedItem = current[item.resource_type].find(
                  (entry) => entry.id === item.id,
                ) || null;
                return {
                  ...current,
                  [item.resource_type]: current[item.resource_type].filter(
                    (entry) => entry.id !== item.id,
                  ),
                };
              });
            },
            onFailure: () => {
              if (!removedItem) return;
              setContent((current) => ({
                ...current,
                [item.resource_type]: [removedItem as AdminContentItem, ...current[item.resource_type]],
              }));
            },
          },
        ),
    });
  };

  const openJobAction = (job: AdminJob, action: "retry" | "cancel") => {
    const retrying = action === "retry";
    const nextStatus = retrying ? "queued" : "cancelled";
    let previousJob: AdminJob | null = job;
    setReasonAction({
      title: retrying ? "重试任务" : "取消任务",
      description: retrying
        ? "任务会重新进入持久队列，已有输入与历史错误不会被删除。"
        : "取消只停止后续处理，任务输入、当前状态和审计记录会保留。",
      submitLabel: retrying ? "重新排队" : "确认取消",
      tone: retrying ? "normal" : "danger",
      run: (reason) =>
        execute(
          (value) =>
            request<AdminJob>(`/api/v1/admin/jobs/${job.id}/${action}`, {
              method: "POST",
              body: JSON.stringify({ reason: value }),
            }),
          reason,
          retrying ? "任务已重新排队。" : "任务已取消并记录原因。",
          undefined,
          {
            section: "jobs",
            activity: retrying ? "正在重新排队任务…" : "正在取消任务…",
            onStart: () => {
              setJobs((current) =>
                current.map((item) => {
                  if (item.id !== job.id) return item;
                  previousJob = item;
                  return {
                    ...item,
                    status: nextStatus,
                    error: retrying ? null : item.error,
                    attempt_count: retrying ? 0 : item.attempt_count,
                    updated_at: new Date().toISOString(),
                  };
                }),
              );
            },
            onSuccess: (result) => {
              const updated = result as AdminJob;
              setJobs((current) =>
                current.map((item) => (item.id === job.id ? { ...item, ...updated } : item)),
              );
            },
            onFailure: () => {
              if (!previousJob) return;
              setJobs((current) =>
                current.map((item) =>
                  item.id === job.id ? previousJob as AdminJob : item,
                ),
              );
            },
          },
        ),
    });
  };

  const updateUserAccess = async (
    user: AdminUser,
    role: AccountRole,
    status: AccountStatus,
    reason: string,
  ) => {
    let previousUser: AdminUser | null = user;
    setBusy(true);
    setError("");
    setPendingActionLabel("正在更新用户权限…");
    markSectionMutated("users");
    setUsers((current) =>
      current.map((item) => {
        if (item.id !== user.id) return item;
        previousUser = item;
        return { ...item, role, status };
      }),
    );
    try {
      await request(`/api/v1/admin/users/${user.id}`, {
        method: "PATCH",
        body: JSON.stringify({ role, status, reason }),
      });
      setEditingUser(null);
      queueSectionSync("users");
      onMessage("用户角色与状态已更新。");
    } catch (failure) {
      if (previousUser) {
        setUsers((current) =>
          current.map((item) => (item.id === user.id ? previousUser as AdminUser : item)),
        );
      }
      setError(failure instanceof Error ? failure.message : "用户权限调整失败");
    } finally {
      setBusy(false);
      setPendingActionLabel("");
    }
  };

  const activeContentKind =
    contentKind === "sources" && content.sources.length === 0
      ? "materials"
      : contentKind;
  const visibleContentItems = useMemo(
    () => content[activeContentKind].filter(isPublicInventoryItem),
    [activeContentKind, content],
  );
  const visibleContentKinds = useMemo(
    () =>
      (Object.keys(CONTENT_LABELS) as (keyof AdminContentResponse)[]).filter(
        (kind) => kind !== "sources" || content.sources.length > 0,
      ),
    [content.sources.length],
  );

  if (!sections.length)
    return <section className="page-content"><div className="admin-empty">该账号没有后台权限。</div></section>;

  const activeSectionLabel =
    sections.find((section) => section.id === active)?.label || "当前栏目";
  const initialLoading =
    active === "overview" && !dashboard && loadingSection === "overview";
  const activeSectionLoading =
    loadingSection === active && !loadedSections.has(active);
  const refreshing =
    (loadingSection === active && loadedSections.has(active)) ||
    backgroundSyncSections.has(active);

  return (
    <section className="page-content admin-workspace">
      <header className="admin-header">
        <div><p className="eyebrow">平台运营</p><h2>管理员后台</h2><p>权限、投稿和公开内容在同一业务 API 中审核；私人学习正文与 API Key 不在后台展示。</p></div>
        <span>{ROLE_LABELS[currentUser.role]}</span>
      </header>
      <nav className="admin-tabs" role="tablist" aria-label="管理员后台栏目">
        {sections.map((section) => (
          <button
            type="button"
            role="tab"
            aria-selected={active === section.id}
            className={active === section.id ? "active" : ""}
            key={section.id}
            onClick={() => setActive(section.id)}
          >
            {section.label}
          </button>
        ))}
      </nav>
      {error && <p className="admin-error" role="alert">{error}</p>}
      {initialLoading && <p className="admin-loading" role="status">正在加载后台数据…</p>}
      {!initialLoading && activeSectionLoading && <p className="admin-section-loading" role="status">正在准备“{activeSectionLabel}”的数据；其他栏目仍可立即切换。</p>}
      {(pendingActionLabel || refreshing) && <p className="admin-refreshing" role="status" aria-live="polite">{pendingActionLabel || "后台已更新，正在静默同步最新数据…"}</p>}

      {!initialLoading && active === "overview" && dashboard && (
        <section className="admin-section" role="tabpanel">
          <div className="admin-metrics">
            <div><span>用户总数</span><b>{Object.values(dashboard.users).reduce((sum, value) => sum + value, 0)}</b></div>
            <div><span>待审投稿</span><b>{dashboard.submissions.pending ?? 0}</b></div>
            <div><span>公开材料</span><b>{dashboard.public_content}</b></div>
            <div><span>异常任务</span><b>{(dashboard.jobs.failed ?? 0) + (dashboard.jobs.cancelled ?? 0)}</b></div>
          </div>
          <div className="admin-overview-list">
            <h3>角色分布</h3>
            {Object.entries(dashboard.users).map(([role, count]) => <div key={role}><span>{ROLE_LABELS[role as AccountRole] || role}</span><b>{count}</b></div>)}
          </div>
        </section>
      )}

      {!initialLoading && active === "users" && (
        <section className="admin-section" role="tabpanel">
          <form className="admin-filterbar" onSubmit={(event) => { event.preventDefault(); void load("users", { force: true }); }}>
            <input aria-label="搜索用户" placeholder="搜索用户名、显示名或邮箱" value={userQuery} onChange={(event) => setUserQuery(event.target.value)} />
            <select aria-label="按角色筛选" value={userRole} onChange={(event) => setUserRole(event.target.value)}><option value="">全部角色</option>{Object.entries(ROLE_LABELS).map(([role, label]) => <option value={role} key={role}>{label}</option>)}</select>
            <select aria-label="按状态筛选" value={userStatus} onChange={(event) => setUserStatus(event.target.value)}><option value="">全部状态</option>{Object.entries(STATUS_LABELS).map(([status, label]) => <option value={status} key={status}>{label}</option>)}</select>
            <button className="secondary-button" type="submit">筛选</button>
          </form>
          <div className="admin-table-wrap"><table className="admin-table"><thead><tr><th>账号</th><th>角色</th><th>状态</th><th>私有资产统计</th><th>操作</th></tr></thead><tbody>
            {users.map((user) => <tr key={user.id}><td><b>{user.display_name}</b><small>@{user.username} · {user.email}</small></td><td>{ROLE_LABELS[user.role]}</td><td><span className={`account-status status-${user.status}`}>{STATUS_LABELS[user.status]}</span></td><td>{user.private_material_count ?? 0} 材料 · {user.translation_count ?? 0} 译文 · {user.evaluation_count ?? 0} 评阅</td><td><button className="text-button" type="button" disabled={currentUser.role !== "owner" && ["admin", "owner"].includes(user.role)} title={currentUser.role !== "owner" && ["admin", "owner"].includes(user.role) ? "只有所有者可以管理管理员账号" : "调整角色和账号状态"} onClick={() => setEditingUser(user)}>调整</button></td></tr>)}
          </tbody></table></div>
          {!users.length && <div className="admin-empty">没有符合筛选条件的用户。</div>}
        </section>
      )}

      {!initialLoading && active === "submissions" && (
        <section className="admin-section" role="tabpanel">
          <div className="admin-filterbar compact"><label>审核状态<select value={submissionStatus} onChange={(event) => setSubmissionStatus(event.target.value)}><option value="pending">待审核</option><option value="approved">已批准</option><option value="rejected">已驳回</option><option value="">全部</option></select></label></div>
          <div className="admin-list">
            {submissions.map((item) => (
              <article className="admin-submission-row" key={item.id}>
                <div className="admin-list-row">
                  <div>
                    <span className="pill">{item.resource_type}</span>
                    <h3>{String(item.snapshot.title || item.snapshot.name || "未命名投稿")}</h3>
                    <p>{String(item.snapshot.source_url || item.snapshot.topic || "投稿快照")}</p>
                    <small>{timestamp(item.created_at)} · {item.status}</small>
                  </div>
                  <div className="admin-row-actions">
                    <button className="text-button" type="button" aria-expanded={expandedSubmissionId === item.id} onClick={() => setExpandedSubmissionId((current) => current === item.id ? null : item.id)}>
                      {expandedSubmissionId === item.id ? "收起检视" : "检视投稿"}
                    </button>
                    {item.status === "pending" && <>
                      <button className="secondary-button" type="button" onClick={() => openSubmissionDecision(item, "approved")}>批准</button>
                      <button className="text-button danger-text" type="button" onClick={() => openSubmissionDecision(item, "rejected")}>驳回</button>
                    </>}
                  </div>
                </div>
                {expandedSubmissionId === item.id && (
                  <SubmissionReviewPreview item={item} />
                )}
              </article>
            ))}
          </div>
          {!submissions.length && <div className="admin-empty">当前没有投稿记录。</div>}
        </section>
      )}

      {!initialLoading && active === "content" && (
        <section className="admin-section admin-content-inventory" role="tabpanel">
          <header className="admin-section-heading">
            <div><h3>公共内容库存</h3><p>只显示已批准且快照仍有效的投稿，或已发布内容；不会把用户私人草稿、AI 生成记录和未投稿内容混入运营库存。</p></div>
            <button className="secondary-button" type="button" onClick={() => void load("content", { force: true })}>刷新</button>
          </header>
          <nav className="content-kind-tabs" aria-label="公共内容类型">
            {visibleContentKinds.map((kind) => (
              <button type="button" className={activeContentKind === kind ? "active" : ""} key={kind} onClick={() => setContentKind(kind)}>
                {CONTENT_LABELS[kind]} <span>{content[kind].filter(isPublicInventoryItem).length}</span>
              </button>
            ))}
          </nav>
          <div className="admin-list">
            {visibleContentItems.map((item) => {
              const published = isPublishedContent(item);
              const publication = contentPublicationState(item);
              return (
                <article className="admin-list-row content-inventory-row" key={`${item.resource_type}-${item.id}`}>
                  <div>
                    <div className="content-inventory-status">
                      <span className="pill">{CONTENT_LABELS[item.resource_type]}</span>
                      <span className={`account-status ${publication.allowed ? "status-completed" : publication.label === "审核后已变更" ? "status-failed" : "status-pending"}`}>{publication.label}</span>
                      <span className={`account-status ${published ? "status-completed" : ""}`}>{published ? "已发布" : item.status || "未发布"}</span>
                    </div>
                    <h3>{item.title || item.name || item.source_label || "未命名内容"}</h3>
                    <p>{[item.topic, item.language_pair, item.verification_status, item.rights_status].filter(Boolean).join(" · ") || "无附加公开元数据"}</p>
                    {!publication.allowed && item.approved_submission && (
                      <p className="content-publication-warning">{publication.message}</p>
                    )}
                    <small>所有者：{item.owner_display_name || item.owner_id || "未记录"} · 更新于 {timestamp(item.updated_at)}</small>
                  </div>
                  <div className="admin-row-actions">
                    {published ? (
                      <button className="secondary-button" type="button" onClick={() => openContentAction(item, "unpublish")}>下架</button>
                    ) : (
                      <button className="primary-button compact" type="button" disabled={!publication.allowed} title={publication.message} onClick={() => openContentAction(item, "publish")}>发布</button>
                    )}
                    {(["owner", "admin"].includes(currentUser.role) &&
                      item.delete_allowed !== false) && (
                      <button className="text-button danger-text" type="button" onClick={() => openContentDeleteAction(item)}>删除</button>
                    )}
                  </div>
                </article>
              );
            })}
          </div>
          {!visibleContentItems.length && <div className="admin-empty">该类型暂无已审核或已发布的可运营内容。</div>}
        </section>
      )}
      {!initialLoading && active === "prompts" && <section className="admin-section" role="tabpanel">{promptsPanel}</section>}

      {!initialLoading && active === "jobs" && (
        <section className="admin-section" role="tabpanel">
          <div className="admin-list">
            {jobs.map((job) => (
              <article className="admin-list-row" key={job.id}>
                <div>
                  <span className={`account-status status-${job.status}`}>{job.status}</span>
                  <h3>{job.kind}</h3>
                  <p>{job.error || "暂无错误信息"}</p>
                  <small>尝试 {job.attempt_count ?? 0}/{job.max_attempts ?? "—"} · {timestamp(job.updated_at || job.created_at)}</small>
                </div>
                <div className="admin-row-actions">
                  {job.status === "failed" && (
                    <button className="secondary-button" type="button" onClick={() => openJobAction(job, "retry")}>重试</button>
                  )}
                  {["queued", "running"].includes(job.status) && (
                    <button className="text-button danger-text" type="button" onClick={() => openJobAction(job, "cancel")}>取消</button>
                  )}
                </div>
              </article>
            ))}
          </div>
          {!jobs.length && <div className="admin-empty">暂无后台任务。</div>}
        </section>
      )}

      {!initialLoading && active === "audit" && (
        <section className="admin-section" role="tabpanel">
          <div className="admin-filterbar audit-filterbar" aria-label="审计筛选">
            <input aria-label="按操作者筛选" placeholder="操作者 ID" value={auditActor} onChange={(event) => setAuditActor(event.target.value)} />
            <input aria-label="按动作筛选" placeholder="动作，例如 published" value={auditAction} onChange={(event) => setAuditAction(event.target.value)} />
            <input aria-label="按对象筛选" placeholder="对象类型或 ID" value={auditObject} onChange={(event) => setAuditObject(event.target.value)} />
            <label>开始日期<input type="date" value={auditFrom} onChange={(event) => setAuditFrom(event.target.value)} /></label>
            <label>结束日期<input type="date" value={auditTo} onChange={(event) => setAuditTo(event.target.value)} /></label>
          </div>
          <div className="admin-table-wrap"><table className="admin-table audit-table"><thead><tr><th>时间</th><th>操作者</th><th>操作</th><th>对象</th><th>原因</th><th>请求</th></tr></thead><tbody>{filteredAudit.map((item) => <tr key={item.id}><td>{timestamp(item.created_at)}</td><td><code>{item.actor_id || "系统"}</code></td><td>{item.action}</td><td>{item.target_type} · {item.target_id}</td><td>{item.reason}</td><td><code>{item.request_id || "—"}</code></td></tr>)}</tbody></table></div>
          {!filteredAudit.length && <div className="admin-empty">没有符合筛选条件的审计记录。</div>}
        </section>
      )}

      {!initialLoading && active === "settings" && settings && (
        <form className="admin-section platform-settings" role="tabpanel" onSubmit={async (event) => {
          event.preventDefault();
          setBusy(true);
          setError("");
          setPendingActionLabel("正在保存平台设置…");
          markSectionMutated("settings");
          try {
            const updated = await request<PlatformSettings>("/api/v1/admin/settings", { method: "PATCH", body: JSON.stringify({ ...settings, reason: settingsReason.trim() }) });
            setSettings(updated);
            setSettingsReason("");
            queueSectionSync("settings");
            onMessage("平台基础设置已保存并写入审计日志。");
          } catch (reason) { setError(reason instanceof Error ? reason.message : "平台设置保存失败"); }
          finally { setBusy(false); setPendingActionLabel(""); }
        }}>
          <h3>平台基础设置</h3>
          <label className="setting-toggle"><input type="checkbox" checked={settings.registration_enabled} onChange={(event) => setSettings({ ...settings, registration_enabled: event.target.checked })} /><span><b>开放注册</b><small>关闭后现有账号仍可登录。</small></span></label>
          <label className="setting-toggle"><input type="checkbox" checked={settings.submissions_enabled} onChange={(event) => setSettings({ ...settings, submissions_enabled: event.target.checked })} /><span><b>开放投稿</b><small>控制新投稿入口，不影响审核中的快照。</small></span></label>
          <label className="setting-toggle"><input type="checkbox" checked={settings.anonymous_library_enabled} onChange={(event) => setSettings({ ...settings, anonymous_library_enabled: event.target.checked })} /><span><b>访客公共资料库</b><small>仅展示已发布材料和已核验参考译文。</small></span></label>
          <label>操作原因<textarea value={settingsReason} minLength={2} maxLength={500} required onChange={(event) => setSettingsReason(event.target.value)} /></label>
          <button className="primary-button" type="submit" disabled={busy || settingsReason.trim().length < 2}>{busy ? "保存中…" : "保存平台设置"}</button>
        </form>
      )}

      {reasonAction && <ReasonDialog action={reasonAction} busy={busy} onClose={() => setReasonAction(null)} />}
      {editingUser && <UserAccessDialog
        user={editingUser}
        actorRole={currentUser.role}
        busy={busy}
        onClose={() => setEditingUser(null)}
        onSubmit={(role, status, reason) =>
          updateUserAccess(editingUser, role, status, reason)
        }
      />}
    </section>
  );
}
