const LOCAL_API_ORIGIN = "http://127.0.0.1:8000";

function isLoopbackHostname(hostname?: string): boolean {
  return hostname === "localhost" || hostname === "127.0.0.1" || hostname === "::1";
}

export function resolveApiProxyOrigin({
  explicit,
  nodeEnv,
  requestHostname,
}: {
  explicit?: string;
  nodeEnv?: string;
  requestHostname?: string;
} = {}): string | null {
  if (explicit) return explicit.replace(/\/$/, "");
  if (isLoopbackHostname(requestHostname) || nodeEnv !== "production") {
    return LOCAL_API_ORIGIN;
  }
  return null;
}
