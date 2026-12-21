import { pilotUpstream } from "@/lib/pilot-upstream";
import { NextRequest } from "next/server";
import { readBoundedBody } from "@/lib/request-body";

export const dynamic = "force-dynamic";
const privateHeaders = { "Cache-Control": "private, no-store" };
const uuid = "[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}";
const candidate = new RegExp(`^decisions/${uuid}/trials/(?:[1-9]|10)/candidate-content$`);
const retry = new RegExp("^content/" + uuid + "/retry-analysis$");
const mutation = new RegExp(`^decisions/${uuid}/(?:use|accept|reject|abandon|trials/(?:[1-9]|10)/link-content)$`);
const draftRead = new RegExp(`^drafts(?:/${uuid})?$`);
const draftSave = new RegExp(`^drafts/${uuid}/(?:save|prepare)$`);
const draftPublications = new RegExp(`^drafts/${uuid}/(?:publications|references)$`);
const draftLink = new RegExp(`^drafts/${uuid}/link-publication$`);

async function forward(request: NextRequest, path: string[]) {
  const relative = path.join("/");
  const avatar = new RegExp(`^accounts/${uuid}/avatar$`).test(relative);
  const accountRead = relative === "accounts" || avatar;
  const accountWrite = new RegExp(`^accounts/${uuid}/select$`).test(relative);
  const libraryRead = relative === "trends/library";
  const libraryWrite = relative === "trends/library" || new RegExp(`^trends/library/${uuid}/(?:save|delete|ideas)$`).test(relative);
  const hashtagRead = relative === "trends/instagram-hashtags";
  const manualSearch = relative === "trends/instagram-search";
  const freshRead = relative === "trends/fresh-videos";
  const hashtagWrite = relative === "trends/instagram-hashtags/search";
  const trendsRead = relative === "trends" || libraryRead || hashtagRead || freshRead || manualSearch;
  const trendsWrite = relative === "trends/ideas" || libraryWrite || hashtagWrite || manualSearch;
  const studioRead = /^studio\/(?:capabilities|history|reels)$/.test(relative) || new RegExp(`^studio/notes/${uuid}$`).test(relative);
  const studioWrite = relative === "studio/notes" || relative === "studio/analyze" || new RegExp(`^studio/(?:notes/${uuid}/(?:save|generate|delete|restore)|jobs/${uuid}/cancel)$`).test(relative);
  const thumbnail = new RegExp("^content/" + uuid + "/thumbnail$").test(relative);
  const fail = (status: number) => Response.json({ detail: "Workspace is unavailable" }, { status, headers: privateHeaders });
  if (!(request.method === "GET" ? trendsRead || accountRead || studioRead || thumbnail || ["status", "insights"].includes(relative) || candidate.test(relative) || draftRead.test(relative) || draftPublications.test(relative) : trendsWrite || accountWrite || studioWrite || relative === "ideas/prepare" || mutation.test(relative) || retry.test(relative) || draftSave.test(relative) || draftLink.test(relative))) return fail(404);
  const query = new URLSearchParams();
  let thumbnailAccount: string | null = null;
  for (const [key, value] of request.nextUrl.searchParams) {
    if (freshRead) {
      if (query.has(key) || !(key === "category" && ["study", "work", "humor", "lifestyle", "creativity", "other"].includes(value) || key === "tag" && value.length <= 100)) return fail(400);
      query.set(key, value); continue;
    }
    if (hashtagRead || hashtagWrite || manualSearch) return fail(400);
    if (libraryRead) {
      if (query.has(key) || !(key === "search" && value.length <= 200 || key === "category" && ["study", "work", "humor", "lifestyle", "creativity", "other"].includes(value) || key === "platform" && ["instagram", "tiktok"].includes(value) || key === "order" && ["newest", "oldest"].includes(value) || key === "offset" && /^\d{1,6}$/.test(value) && Number(value) <= 100000 || key === "limit" && /^(?:[1-9]|[1-4][0-9]|50)$/.test(value))) return fail(400);
      query.set(key, value); continue;
    }
    if (trendsRead) {
      if (query.has(key) || !(key === "category" && /^[a-z]{1,32}$/.test(value) || key === "tag" && value.length <= 64 || key === "mode" && ["fresh", "popular", "rising"].includes(value) || key === "days" && ["0", "1", "7", "30"].includes(value) || ["metrics_only", "youtube_consent"].includes(key) && ["true", "false"].includes(value) || key === "source" && ["all", "instagram", "youtube"].includes(value))) return fail(400);
      query.set(key, value); continue;
    }
    if (relative === "studio/history") {
      if (query.has(key) || !(key === "limit" && /^(?:[1-9]|[1-4][0-9]|50)$/.test(value) || ["cursor", "deleted_cursor"].includes(key) && /^[A-Za-z0-9_-]{1,1024}$/.test(value) || key === "search" && value.length <= 200)) return fail(400);
      query.set(key, value); continue;
    }
    if (thumbnail && key === "account" && new RegExp(`^${uuid}$`).test(value) && thumbnailAccount === null) { thumbnailAccount = value; continue; }
    if (relative === "studio/reels" && (key === "limit" && ["5", "10", "20", "50"].includes(value) || key === "sort" && ["newest", "views", "likes", "comments", "engagement", "views_7d"].includes(value) || key === "period" && ["30d", "year", "all"].includes(value))) {
      if (query.has(key)) return fail(400);
      query.set(key, value); continue;
    }
    if (!(candidate.test(relative) && ["limit", "offset"].includes(key) || (draftPublications.test(relative) || relative === "studio/reels") && key === "offset") || !/^\d{1,5}$/.test(value) || query.has(key)) return fail(400);
    query.set(key, value);
  }
  const headers: Record<string, string> = {};
  const pilotHost = request.headers.get("x-superapp-pilot-host");
  if (pilotHost) headers.Host = pilotHost;
  const cookie = request.headers.get("cookie");
  if (cookie) { if (cookie.length > 4096) return fail(431); headers.Cookie = cookie; }
  const account = request.headers.get("x-social-account-id") ?? thumbnailAccount;
  if (account) {
    if (!new RegExp(`^${uuid}$`).test(account)) return fail(400);
    headers["X-Social-Account-Id"] = account;
  }
  if (!trendsRead && !libraryWrite && !hashtagWrite && !accountRead && !accountWrite && relative !== "status" && !thumbnail && (!(studioRead || studioWrite) || ["studio/reels", "studio/analyze"].includes(relative)) && !account) return fail(400);
  let body: string | undefined;
  if (request.method === "POST") {
    if (retry.test(relative)) {
      const source = request.headers.get("if-match");
      if (!source || !/^[0-9a-f]{64}$/.test(source)) return fail(400);
      headers["If-Match"] = source;
    }
    const origin = request.headers.get("origin"), csrf = request.headers.get("x-csrf-token");
    if (origin && origin.length <= 512) headers.Origin = origin;
    if (csrf && /^[0-9a-f]{64}$/.test(csrf)) headers["X-CSRF-Token"] = csrf;
    const bytes = await readBoundedBody(request, draftSave.test(relative) || studioWrite || libraryWrite ? 32768 : 4096);
    if (bytes === null) return fail(413);
    body = Buffer.from(bytes).toString("utf8");
    if (trendsWrite || studioWrite || relative.endsWith("/link-content") || draftSave.test(relative) || draftLink.test(relative)) headers["Content-Type"] = "application/json";
    else if (body) return fail(400);
  }
  try {
    const configured = process.env.DECISION_API_URL;
    if (!configured && process.env.NODE_ENV === "production") return fail(503);
    const base = new URL(configured ?? "http://127.0.0.1:8000");
    if (!["http:", "https:"].includes(base.protocol) || base.username || base.password || base.search || base.hash || base.pathname !== "/") return fail(503);
    const transport = pilotHost ? (url: string, options: RequestInit) => pilotUpstream(url, options, pilotHost) : fetch;
    const upstream = await transport(`${base.origin}/api/v1/workspace/${relative}${query.size ? `?${query}` : ""}`, {
      method: request.method, headers, body, cache: "no-store", redirect: "error", signal: AbortSignal.timeout(hashtagWrite || manualSearch ? 30000 : 15000),
    });
    if (!upstream.ok) {
      if (libraryWrite && request.method === "POST" && upstream.status === 422) {
        const validation = await upstream.json().catch(() => null);
        // Only a fixed error code crosses the proxy; never reflect input or validation context.
        const urlError = Array.isArray(validation?.detail) && validation.detail.some((error: { loc?: unknown }) =>
          Array.isArray(error?.loc) && error.loc[0] === "body" && error.loc[1] === "url");
        return Response.json({ detail: urlError ? "Invalid publication URL" : "Invalid trend fields",
          code: urlError ? "invalid_publication_url" : "invalid_trend_fields" }, { status: 422, headers: privateHeaders });
      }
      return fail(upstream.status >= 300 && upstream.status < 400 ? 502 : upstream.status);
    }
    if (upstream.status === 204) return new Response(null, { status: 204, headers: privateHeaders });
    if (thumbnail || avatar) {
      const type = upstream.headers.get("content-type")?.split(";")[0];
      if (!["image/jpeg", "image/png", "image/webp"].includes(type ?? "")) return fail(502);
      const bytes = await upstream.arrayBuffer();
      if (bytes.byteLength > 1048576) return fail(502);
      return new Response(bytes, { headers: { ...privateHeaders, "Content-Type": type!, "X-Content-Type-Options": "nosniff" } });
    }
    const parsed = await upstream.json();
    if (relative === "status") {
      const fields = ["state", "connection", "import_status", "analysis", "results", "content", "next_action", "poll_after_seconds"];
      const safe = Object.fromEntries(fields.map(key => [key, parsed[key]]));
      const connectionFields = ["state", "connection_id", "social_account_id", "username", "display_name", "insights_access"];
      safe.connection = Object.fromEntries(connectionFields.map(key => [key, parsed.connection[key]]));
      return Response.json(safe, { headers: privateHeaders });
    }
    return Response.json(parsed, { status: libraryWrite ? upstream.status : 200, headers: privateHeaders });
  } catch { return fail(503); }
}
export async function GET(request: NextRequest, { params }: { params: Promise<{ path: string[] }> }) { return forward(request, (await params).path); }
export async function POST(request: NextRequest, { params }: { params: Promise<{ path: string[] }> }) { return forward(request, (await params).path); }
