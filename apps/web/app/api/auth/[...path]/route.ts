import { pilotUpstream } from "@/lib/pilot-upstream";
import { NextRequest } from "next/server";
import { readBoundedBody } from "@/lib/request-body";

export const dynamic = "force-dynamic";
const privateHeaders = { "Cache-Control": "private, no-store" };

async function forward(request: NextRequest, path: string[]) {
  const relative = path.join("/");
  const legalRead = request.method === "GET" && (relative === "legal/documents" || relative === "legal/status" || relative === "legal/pending" || /^legal\/documents\/[a-z][a-z0-9-]{0,63}\/[a-zA-Z0-9._-]{1,64}\/(ru|en)$/.test(relative));
  const legalWrite = request.method === "POST" && ["legal/accept", "legal/consent", "legal/pending/accept", "legal/pending/cancel"].includes(relative);
  const developmentLogin = relative === "dev-login" && process.env.NODE_ENV === "development";
  const contractProbe = relative.startsWith("instagram-contract-probe/");
  const developmentProbe = process.env.NODE_ENV === "development" && (request.method === "GET"
    ? ["instagram-contract-probe/availability", "instagram-contract-probe/identity/status"].includes(relative)
    : ["instagram-contract-probe/start", "instagram-contract-probe/complete", "instagram-contract-probe/identity/advance", "instagram-contract-probe/identity/start", "instagram-contract-probe/identity/complete", "instagram-contract-probe/identity/reset"].includes(relative));
  const allowed = (!contractProbe || developmentProbe) && (developmentProbe || developmentLogin || (request.method === "GET" ? ["session", "onboarding", "instagram/availability", "pilot-availability"].includes(relative) : ["pilot/redeem", "pilot/login", "logout", "logout-all", "email/start", "email/complete", "instagram/start", "instagram/complete", "onboarding"].includes(relative)));
  if (!allowed && !legalRead && !legalWrite) {
    return Response.json({ detail: "Invalid auth path" }, { status: 404, headers: privateHeaders });
  }
  if (request.nextUrl.search) {
    return Response.json({ detail: "Invalid query" }, { status: 400, headers: privateHeaders });
  }
  // Explicit allowlist strips Forwarded, X-Forwarded-For, X-Real-IP and
  // X-Forwarded-Host; never derive a rate-limit source from browser headers.
  const headers: Record<string, string> = {};
  const pilotHost = request.headers.get("x-superapp-pilot-host");
  if (pilotHost) headers.Host = pilotHost;
  let body: string | undefined;
  const cookie = request.headers.get("cookie");
  if (cookie) {
    if (cookie.length > 4096) {
      return Response.json({ detail: "Cookie header too large" }, { status: 431, headers: privateHeaders });
    }
    headers.Cookie = cookie;
  }
  if (request.method === "POST") {
    const origin = request.headers.get("origin");
    const csrf = request.headers.get("x-csrf-token");
    if (origin && origin.length <= 512) headers.Origin = origin;
    if (!relative.startsWith("email/") && csrf && /^[0-9a-f]{64}$/.test(csrf)) headers["X-CSRF-Token"] = csrf;
    const bytes = await readBoundedBody(request, 4096);
    if (bytes === null) return Response.json({ detail: "Request body too large" }, { status: 413, headers: privateHeaders });
    const acceptsBody = ["pilot/redeem", "pilot/login", "email/start", "email/complete", "instagram/complete", "instagram-contract-probe/complete", "instagram-contract-probe/identity/advance", "instagram-contract-probe/identity/complete", "onboarding"].includes(relative);
    if (bytes.byteLength && !acceptsBody && !legalWrite) {
      return Response.json({ detail: "This action has no request body" }, { status: 400, headers: privateHeaders });
    }
    if (acceptsBody || legalWrite) {
      body = new TextDecoder().decode(bytes);
      headers["Content-Type"] = "application/json";
    }
  }
  try {
    const configured = process.env.DECISION_API_URL;
    if (!configured && process.env.NODE_ENV === "production") throw new Error("Missing API URL");
    const base = new URL(configured ?? "http://127.0.0.1:8000");
    if (!["http:", "https:"].includes(base.protocol) || base.username || base.password || base.search || base.hash || base.pathname !== "/") {
      throw new Error("Invalid API URL");
    }
    const target = relative === "onboarding" ? "onboarding" : `auth/${relative}`;
    const transport = pilotHost ? (url: string, options: RequestInit) => pilotUpstream(url, options, pilotHost) : fetch;
    const upstream = await transport(`${base.origin}/api/v1/${target}`, {
      method: request.method, headers, body, cache: "no-store", redirect: "error",
      signal: AbortSignal.timeout(15000),
    });
    const responseHeaders = new Headers({ ...privateHeaders, "content-type": "application/json" });
    // The fixed backend is the sole authority for cookie policy. Never reflect
    // request headers or forward arbitrary upstream response headers.
    for (const value of upstream.headers.getSetCookie()) responseHeaders.append("Set-Cookie", value);
    return new Response(upstream.status === 204 ? null : await upstream.text(), {
      status: upstream.status, headers: responseHeaders,
    });
  } catch {
    console.error("auth_proxy_unavailable");
    return Response.json({ detail: "Auth API is unavailable" }, { status: 503, headers: privateHeaders });
  }
}

export async function GET(request: NextRequest, { params }: { params: Promise<{ path: string[] }> }) {
  return forward(request, (await params).path);
}

export async function POST(request: NextRequest, { params }: { params: Promise<{ path: string[] }> }) {
  return forward(request, (await params).path);
}
