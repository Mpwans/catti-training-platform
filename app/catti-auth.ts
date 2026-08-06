import { createClient } from "@supabase/supabase-js";
import { apiClient } from "./catti-api";
import type { SupabaseLike } from "./catti-auth-core";
import { createAuthController } from "./catti-auth-core";

export * from "./catti-auth-core";

export const authController = createAuthController({
  api: apiClient,
  createSupabaseClient: (url, anonKey) =>
    createClient(url, anonKey, {
      auth: {
        autoRefreshToken: true,
        detectSessionInUrl: true,
        persistSession: true,
      },
    }) as SupabaseLike,
});
