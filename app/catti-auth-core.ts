export type AuthMode = "local" | "supabase";

export type PublicAuthConfig = {
  auth_mode: AuthMode;
  supabase_url?: string | null;
  supabase_anon_key?: string | null;
};

export type AuthSessionState = {
  configured: boolean;
  authenticated: boolean;
  auth_mode: AuthMode;
  user: Record<string, unknown> | null;
  permissions: string[];
  csrf_token?: string | null;
  session?: Record<string, unknown> | null;
};

type LegacyStatus = {
  configured: boolean;
  authenticated: boolean;
  user: Record<string, unknown> | null;
  csrf_token?: string | null;
};

export type ApiLike = {
  request<T = unknown>(path: string, init?: RequestInit): Promise<T>;
  setAccessToken(token?: string | null): void;
  setCsrfToken(token?: string | null): void;
};

type CloudSession = { access_token: string };
type CloudError = { message?: string } | null;

export type SupabaseLike = {
  auth: {
    getSession(): Promise<{ data: { session: CloudSession | null }; error: CloudError }>;
    onAuthStateChange(callback: (event: string, session: CloudSession | null) => void): {
      data: { subscription: { unsubscribe(): void } };
    };
    signInWithPassword(payload: { email: string; password: string }): Promise<{
      data: { session: CloudSession | null };
      error: CloudError;
    }>;
    signUp(payload: {
      email: string;
      password: string;
      options: {
        data: { display_name: string };
        emailRedirectTo?: string;
      };
    }): Promise<{ data: { session: CloudSession | null }; error: CloudError }>;
    signOut(options?: { scope: "global" }): Promise<{ error: CloudError }>;
    resetPasswordForEmail(
      email: string,
      options: { redirectTo?: string },
    ): Promise<{ error: CloudError }>;
    resend(payload: {
      type: "signup";
      email: string;
      options?: { emailRedirectTo?: string };
    }): Promise<{ error: CloudError }>;
    updateUser(
      payload: { email: string },
      options?: { emailRedirectTo?: string },
    ): Promise<{ error: CloudError }>;
  };
};

type AuthControllerOptions = {
  api: ApiLike;
  createSupabaseClient: (url: string, anonKey: string) => SupabaseLike;
};

function unauthenticated(mode: AuthMode, configured: boolean): AuthSessionState {
  return {
    configured,
    authenticated: false,
    auth_mode: mode,
    user: null,
    permissions: ["public.read"],
    csrf_token: null,
    session: null,
  };
}

function authMessage(error: CloudError, fallback: string) {
  if (!error) return;
  const message = error.message?.trim() || fallback;
  if (/invalid login credentials/i.test(message))
    throw new Error("邮箱或密码不正确；新注册账号请先点击验证邮件。");
  if (/email not confirmed/i.test(message))
    throw new Error("邮箱尚未验证，请先点击验证邮件后再登录。");
  if (/pkce|code verifier|implicit grant flow/i.test(message))
    throw new Error("验证链接无法在当前浏览器恢复，请重新注册并在邮件中打开最新链接。");
  throw new Error(message);
}

function browserRedirectUrl(): string | undefined {
  if (typeof window === "undefined" || !window.location?.origin) return undefined;
  return new URL("/", window.location.origin).toString();
}

export function createAuthController(options: AuthControllerOptions) {
  const { api, createSupabaseClient } = options;
  let config: PublicAuthConfig | null = null;
  let supabase: SupabaseLike | null = null;
  let subscription: { unsubscribe(): void } | null = null;

  const setCloudSession = (session?: CloudSession | null) => {
    api.setCsrfToken(null);
    api.setAccessToken(session?.access_token ?? null);
  };

  const loadBusinessSession = async (configured = true) => {
    const session = await api.request<Omit<AuthSessionState, "configured">>(
      "/api/v1/session",
    );
    return { ...session, configured } as AuthSessionState;
  };

  const ensureConfigured = async () => {
    if (!config)
      config = await api.request<PublicAuthConfig>("/api/v1/auth/config");
    if (config.auth_mode === "supabase" && !supabase) {
      if (!config.supabase_url || !config.supabase_anon_key)
        throw new Error("云端身份服务配置不完整，请联系平台管理员。");
      supabase = createSupabaseClient(
        config.supabase_url,
        config.supabase_anon_key,
      );
    }
    return config;
  };

  const subscribe = () => {
    if (!supabase || subscription) return;
    subscription = supabase.auth.onAuthStateChange((_event, session) => {
      setCloudSession(session);
    }).data.subscription;
  };

  const initialize = async (): Promise<AuthSessionState> => {
    const current = await ensureConfigured();
    if (current.auth_mode === "local") {
      api.setAccessToken(null);
      const legacy = await api.request<LegacyStatus>("/api/auth/status");
      api.setCsrfToken(legacy.csrf_token);
      if (!legacy.authenticated)
        return unauthenticated("local", legacy.configured);
      return loadBusinessSession(legacy.configured);
    }
    const restored = await supabase!.auth.getSession();
    authMessage(restored.error, "无法恢复云端登录状态");
    setCloudSession(restored.data.session);
    subscribe();
    return loadBusinessSession(true);
  };

  const signIn = async (email: string, password: string) => {
    const current = await ensureConfigured();
    if (current.auth_mode === "local") {
      await api.request("/api/auth/login", {
        method: "POST",
        body: JSON.stringify({ email, password }),
      });
      return loadBusinessSession(true);
    }
    const result = await supabase!.auth.signInWithPassword({ email, password });
    authMessage(result.error, "云端登录失败");
    setCloudSession(result.data.session);
    return loadBusinessSession(true);
  };

  const signUp = async (email: string, password: string, displayName: string) => {
    const current = await ensureConfigured();
    if (current.auth_mode === "local") {
      await api.request("/api/auth/register", {
        method: "POST",
        body: JSON.stringify({ email, password, display_name: displayName }),
      });
      return {
        state: await loadBusinessSession(true),
        requiresEmailVerification: false,
      };
    }
    const result = await supabase!.auth.signUp({
      email,
      password,
      options: {
        data: { display_name: displayName },
        emailRedirectTo: browserRedirectUrl(),
      },
    });
    authMessage(result.error, "云端注册失败");
    setCloudSession(result.data.session);
    return {
      state: result.data.session
        ? await loadBusinessSession(true)
        : unauthenticated("supabase", true),
      requiresEmailVerification: !result.data.session,
    };
  };

  const signOut = async () => {
    const current = await ensureConfigured();
    if (current.auth_mode === "local")
      await api.request("/api/auth/logout", { method: "POST" });
    else {
      const result = await supabase!.auth.signOut();
      authMessage(result.error, "云端退出失败");
    }
    api.setAccessToken(null);
    api.setCsrfToken(null);
  };

  const signOutAll = async () => {
    const current = await ensureConfigured();
    if (current.auth_mode === "local")
      await api.request("/api/v1/me/sign-out-all", { method: "POST" });
    else {
      const result = await supabase!.auth.signOut({ scope: "global" });
      authMessage(result.error, "无法退出全部云端会话");
    }
    api.setAccessToken(null);
    api.setCsrfToken(null);
  };

  const resetPassword = async (email: string) => {
    const current = await ensureConfigured();
    if (current.auth_mode !== "supabase")
      throw new Error("本地账号请在账号中心直接修改密码。");
    const redirectTo =
      typeof window === "undefined" ? undefined : `${window.location.origin}/`;
    const result = await supabase!.auth.resetPasswordForEmail(email, {
      redirectTo,
    });
    authMessage(result.error, "密码重置邮件发送失败");
  };

  const updateEmail = async (email: string) => {
    const current = await ensureConfigured();
    if (current.auth_mode !== "supabase")
      throw new Error("本地账号邮箱不通过云端验证服务修改。");
    const result = await supabase!.auth.updateUser(
      { email },
      { emailRedirectTo: browserRedirectUrl() },
    );
    authMessage(result.error, "验证新邮箱的邮件发送失败");
  };

  const resendEmailConfirmation = async (email: string) => {
    const current = await ensureConfigured();
    if (current.auth_mode !== "supabase")
      throw new Error("本地账号不需要通过云端验证邮箱。");
    const result = await supabase!.auth.resend({
      type: "signup",
      email,
      options: { emailRedirectTo: browserRedirectUrl() },
    });
    authMessage(result.error, "验证邮件发送失败");
  };

  return {
    initialize,
    signIn,
    signUp,
    signOut,
    signOutAll,
    resetPassword,
    updateEmail,
    resendEmailConfirmation,
    getMode: () => config?.auth_mode ?? null,
    dispose: () => {
      subscription?.unsubscribe();
      subscription = null;
    },
  };
}
