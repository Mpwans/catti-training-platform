export function resolveApiBase({
  explicit,
}: {
  explicit?: string;
  nodeEnv?: string;
} = {}): string {
  if (explicit) return explicit.replace(/\/$/, "");
  return "";
}

export async function settleBackgroundRequest(
  request: Promise<unknown>,
  onError?: (error: Error) => void,
): Promise<void> {
  try {
    await request;
  } catch (error) {
    onError?.(error instanceof Error ? error : new Error("后台保存失败"));
  }
}

const DEFAULT_API_BASE = resolveApiBase({
  explicit: process.env.NEXT_PUBLIC_API_URL,
  nodeEnv: process.env.NODE_ENV,
});

type FetchLike = typeof fetch;

type ApiClientOptions = {
  baseUrl?: string;
  fetchImpl?: FetchLike;
};

type ApiFieldError = {
  field?: string;
  message?: string;
  loc?: unknown[];
  msg?: string;
};

type ApiErrorPayload = {
  error?: {
    code?: string;
    message?: string;
    fields?: ApiFieldError[];
    field_errors?: ApiFieldError[];
  };
  detail?: unknown;
  request_id?: string;
};

export class ApiError extends Error {
  status: number;
  code: string;
  requestId?: string;
  fields: ApiFieldError[];

  constructor(
    message: string,
    options: {
      status: number;
      code?: string;
      requestId?: string;
      fields?: ApiFieldError[];
    },
  ) {
    super(message);
    this.name = "ApiError";
    this.status = options.status;
    this.code = options.code ?? "request_failed";
    this.requestId = options.requestId;
    this.fields = options.fields ?? [];
  }
}

function fieldErrorMessage(fields: ApiFieldError[]): string {
  return fields
    .map((item) => {
      const field =
        item.field ??
        item.loc
          ?.filter((part) => part !== "body")
          .map(String)
          .join(" → ");
      const message = item.message ?? item.msg ?? "数据格式不正确";
      return `${field ? `${field}：` : ""}${message}`;
    })
    .join("；");
}

export function formatApiError(payload: ApiErrorPayload): {
  message: string;
  code?: string;
  requestId?: string;
  fields: ApiFieldError[];
} {
  if (payload.error) {
    const fields = payload.error.fields ?? payload.error.field_errors ?? [];
    const detail = fieldErrorMessage(fields);
    return {
      message: [payload.error.message || "请求失败", detail]
        .filter(Boolean)
        .join("："),
      code: payload.error.code,
      requestId: payload.request_id,
      fields,
    };
  }
  if (typeof payload.detail === "string")
    return { message: payload.detail, requestId: payload.request_id, fields: [] };
  if (Array.isArray(payload.detail)) {
    const fields = payload.detail as ApiFieldError[];
    return {
      message: fieldErrorMessage(fields),
      requestId: payload.request_id,
      fields,
    };
  }
  if (payload.detail && typeof payload.detail === "object") {
    const nested = payload.detail as { code?: string; message?: string };
    return {
      message: nested.message || JSON.stringify(payload.detail),
      code: nested.code,
      requestId: payload.request_id,
      fields: [],
    };
  }
  return { message: "请求失败", requestId: payload.request_id, fields: [] };
}

export function createApiClient(options: ApiClientOptions = {}) {
  const baseUrl = (options.baseUrl ?? DEFAULT_API_BASE).replace(/\/$/, "");
  const fetchImpl = options.fetchImpl ?? fetch;
  let csrfToken: string | null = null;
  let accessToken: string | null = null;

  const setCsrfToken = (token?: string | null) => {
    csrfToken = token || null;
  };

  const setAccessToken = (token?: string | null) => {
    accessToken = token || null;
  };

  const request = async <T>(path: string, init: RequestInit = {}): Promise<T> => {
    const method = (init.method ?? "GET").toUpperCase();
    const headers = new Headers(init.headers);
    const isFormData =
      typeof FormData !== "undefined" && init.body instanceof FormData;
    if (init.body && !isFormData && !headers.has("Content-Type"))
      headers.set("Content-Type", "application/json");
    if (!["GET", "HEAD", "OPTIONS"].includes(method) && csrfToken)
      headers.set("X-CSRF-Token", csrfToken);
    if (accessToken) headers.set("Authorization", `Bearer ${accessToken}`);

    const response = await fetchImpl(`${baseUrl}${path}`, {
      ...init,
      method,
      headers,
      credentials: "include",
    });
    const text = response.status === 204 ? "" : await response.text();
    let payload: unknown = undefined;
    if (text) {
      try {
        payload = JSON.parse(text);
      } catch {
        payload = text;
      }
    }
    if (!response.ok) {
      const errorPayload =
        payload && typeof payload === "object"
          ? (payload as ApiErrorPayload)
          : ({ detail: typeof payload === "string" ? payload : "请求失败" } satisfies ApiErrorPayload);
      const formatted = formatApiError(errorPayload);
      throw new ApiError(formatted.message, {
        status: response.status,
        code: formatted.code,
        requestId: formatted.requestId,
        fields: formatted.fields,
      });
    }
    if (payload && typeof payload === "object" && "csrf_token" in payload) {
      setCsrfToken((payload as { csrf_token?: string | null }).csrf_token);
    }
    return payload as T;
  };

  const requestBlob = async (
    path: string,
    init: RequestInit = {},
  ): Promise<Blob> => {
    const headers = new Headers(init.headers);
    if (accessToken) headers.set("Authorization", `Bearer ${accessToken}`);
    const response = await fetchImpl(`${baseUrl}${path}`, {
      ...init,
      method: init.method ?? "GET",
      headers,
      credentials: "include",
    });
    if (!response.ok) {
      let payload: ApiErrorPayload = { detail: "资源读取失败" };
      try {
        payload = (await response.json()) as ApiErrorPayload;
      } catch {
        // Keep the readable fallback when an upstream returns a non-JSON body.
      }
      const formatted = formatApiError(payload);
      throw new ApiError(formatted.message, {
        status: response.status,
        code: formatted.code,
        requestId: formatted.requestId,
        fields: formatted.fields,
      });
    }
    return response.blob();
  };

  return {
    request,
    requestBlob,
    setCsrfToken,
    setAccessToken,
    getCsrfToken: () => csrfToken,
    getAccessToken: () => accessToken,
    url: (path: string) => `${baseUrl}${path}`,
  };
}

export const apiClient = createApiClient();
export const request = apiClient.request;
export const apiUrl = apiClient.url;

export function formRequest<T>(path: string, body: FormData): Promise<T> {
  return request<T>(path, { method: "POST", body });
}
