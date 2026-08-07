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
        // Email confirmation links must work when opened in a different browser
        // from the one that submitted the registration form.
        flowType: "implicit",
        persistSession: true,
      },
    }) as SupabaseLike,
});
