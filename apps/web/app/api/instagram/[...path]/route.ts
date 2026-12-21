import { NextRequest } from "next/server";
import { readBoundedBody } from "@/lib/request-body";
import { pilotUpstream } from "@/lib/pilot-upstream";

export const dynamic = "force-dynamic";
const privateHeaders = { "Cache-Control": "private, no-store" };
const safeFields = ["provider", "state", "connection_id", "social_account_id", "username", "display_name", "profile_access", "insights_access", "reconnect_required", "token_expires_at", "connected_at", "last_authorized_at", "authorization_generation", "operation_confirmed"];

async function forward(request: NextRequest, path: string[]) {
  const relative = path.join("/");
  const contentList = /^[0-9a-f-]{36}\/imported-content$/.test(relative);
  const importing = contentList || /^[0-9a-f-]{36}\/import(-(status|pause))?$/.test(relative);
  const allowed = request.method === "GET" ? relative === "status" || contentList || (importing && relative.endsWith("/import-status")) :
    ["start", "add", "complete", "mock/consent"].includes(relative) || /^[0-9a-f-]{36}\/disconnect$/.test(relative) || (importing && (relative.endsWith("/import") || relative.endsWith("/import-pause")));
  const fail = (status: number) => Response.json({ detail: "Instagram connection is unavailable" }, { status, headers: privateHeaders });
  if (!allowed) return fail(404);
  if (request.nextUrl.search) return fail(400);
  const headers: Record<string, string> = {};
  const account = request.headers.get("x-social-account-id");
  if (account) { if (!/^[0-9a-f-]{36}$/.test(account)) return fail(400); headers["X-Social-Account-Id"] = account; }
  const pilotHost = request.headers.get("x-superapp-pilot-host");
  if (pilotHost) headers.Host = pilotHost;
  const operation = request.headers.get("x-oauth-operation");
  if (operation && relative === "status") {
    if (!/^[0-9a-f]{64}$/.test(operation)) return fail(400);
    headers["X-OAuth-Operation"] = operation;
  }
  const cookie = request.headers.get("cookie");
  if (cookie) { if (cookie.length > 4096) return fail(431); headers.Cookie = cookie; }
  let body: string | undefined;
  if (request.method === "POST") {
    const origin = request.headers.get("origin"), csrf = request.headers.get("x-csrf-token");
    if (origin && origin.length <= 512) headers.Origin = origin;
    if (csrf && /^[0-9a-f]{64}$/.test(csrf)) headers["X-CSRF-Token"] = csrf;
    const bytes = await readBoundedBody(request, 4096);
    if (bytes === null) return fail(413);
    if (["complete", "mock/consent"].includes(relative) || relative.endsWith("/import")) {
      body = new TextDecoder().decode(bytes); headers["Content-Type"] = "application/json";
    } else if (bytes.byteLength) return fail(400);
  }
  try {
    const configured = process.env.DECISION_API_URL;
    if (!configured && process.env.NODE_ENV === "production") return fail(503);
    const base = new URL(configured ?? "http://127.0.0.1:8000");
    if (!["http:", "https:"].includes(base.protocol) || base.username || base.password || base.search || base.hash || base.pathname !== "/") return fail(503);
    const resource = importing ? "social-accounts" : "social-connections";
    const transport = pilotHost ? (url: string, options: RequestInit) => pilotUpstream(url, options, pilotHost) : fetch;
    const upstream = await transport(`${base.origin}/api/v1/${resource}/instagram/${relative}`, {
      method: request.method, headers, body, redirect: "error", cache: "no-store",
      signal: AbortSignal.timeout(45000),
    });
    if (!upstream.ok) {
      const failure = await upstream.json().catch(() => ({}));
      const errors = ["import_queue_full", "authorization_required", "continuation_unavailable", "session_conflict", "session_expired", "invalid_state", "connection_conflict", "timeout", "network_failure", "provider_unavailable", "rate_limited", "invalid_token", "permission_denied", "missing_profile_permission", "invalid_authorization_code", "account_restricted", "authentication_or_permission_failure"];
      if (errors.includes(failure.detail)) return Response.json({ detail: failure.detail }, { status: upstream.status, headers: privateHeaders });
      if ([401, 403].includes(upstream.status)) return Response.json({ detail: upstream.status === 401 ? "session_expired" : "session_conflict" }, { status: upstream.status, headers: privateHeaders });
      return fail(upstream.status >= 300 && upstream.status < 400 ? 502 : upstream.status);
    }
    const parsed = await upstream.json();
    if (contentList) {
      if (!Array.isArray(parsed) || parsed.length > 50) return fail(502);
      const fields = ["id", "caption", "published_at"];
      return Response.json(parsed.map(item => Object.fromEntries(fields.map(key => [key, item[key]]))), { headers: privateHeaders });
    }
    const importFields = ["import_id", "state", "discovered", "imported", "created", "skipped", "queued_for_analysis", "pages", "metrics_available", "error", "last_success_at", "recovery_available", "continuation_available", "catalog_only", "full_history", "history_complete", "retry_at", "checkpoint_at", "oldest_found_at"];
    const keys = importing ? importFields : ["start", "add"].includes(relative) ? ["authorization_url", "provider", "expires_at"] : relative === "mock/consent" ? ["callback_url"] : safeFields;
    return Response.json(Object.fromEntries(keys.filter(key => key in parsed).map(key => [key, parsed[key]])), { status: upstream.status, headers: privateHeaders });
  } catch { return fail(503); }
}
export async function GET(request: NextRequest, { params }: { params: Promise<{ path: string[] }> }) { return forward(request, (await params).path); }
export async function POST(request: NextRequest, { params }: { params: Promise<{ path: string[] }> }) { return forward(request, (await params).path); }
