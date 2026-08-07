import { resolveApiProxyOrigin } from "../../api-proxy";

let cloudflareEnvPromise: Promise<Record<string, unknown> | null> | undefined;

async function cloudflareApiOrigin(): Promise<string | undefined> {
  cloudflareEnvPromise ??= import("cloudflare:workers")
    .then(({ env }) => env as Record<string, unknown>)
    .catch(() => null);
  const value = (await cloudflareEnvPromise)?.CATTI_API_ORIGIN;
  return typeof value === "string" && value.trim() ? value : undefined;
}

async function proxy(request: Request, context: { params: Promise<{ path: string[] }> }) {
  const incoming = new URL(request.url);
  const apiOrigin = resolveApiProxyOrigin({
    explicit: (await cloudflareApiOrigin()) ?? process.env.CATTI_API_ORIGIN,
    nodeEnv: process.env.NODE_ENV,
    requestHostname: incoming.hostname,
  });
  if (!apiOrigin) {
    return Response.json(
      { error: { code: "api_origin_missing", message: "API 服务尚未配置" } },
      { status: 503 },
    );
  }
  const { path } = await context.params;
  const target = `${apiOrigin}/api/${path.map(encodeURIComponent).join("/")}${incoming.search}`;
  const headers = new Headers(request.headers);
  headers.delete("host");
  headers.delete("content-length");
  let response: Response;
  try {
    response = await fetch(target, {
      method: request.method,
      headers,
      body: request.method === "GET" || request.method === "HEAD" ? undefined : request.body,
      redirect: "manual",
      // Required by Node fetch when forwarding a streaming request body.
      duplex: "half",
    } as RequestInit & { duplex: "half" });
  } catch {
    return Response.json(
      {
        error: {
          code: "api_unavailable",
          message: "本地 API 服务暂时无法连接，请重新启动 CATTI 平台",
        },
      },
      { status: 502 },
    );
  }
  const outgoingHeaders = new Headers(response.headers);
  outgoingHeaders.delete("content-encoding");
  outgoingHeaders.delete("content-length");
  return new Response(response.body, {
    status: response.status,
    statusText: response.statusText,
    headers: outgoingHeaders,
  });
}

export const GET = proxy;
export const POST = proxy;
export const PUT = proxy;
export const PATCH = proxy;
export const DELETE = proxy;
export const OPTIONS = proxy;
