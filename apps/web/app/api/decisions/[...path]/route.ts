import { NextRequest } from "next/server";
import { readBoundedBody } from "@/lib/request-body";

export const dynamic = "force-dynamic";
const uuid = "[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}";
const readPath = new RegExp(`^(?:current|accounts|${uuid}|${uuid}/trials/(?:[1-9]|10)/candidate-content)$`);
const writePath = new RegExp(`^${uuid}/(?:accept|reject|abandon|trials/(?:[1-9]|10)/link-content)$`);
const privateHeaders = { "Cache-Control": "private, no-store" };

async function forward(request: NextRequest, path: string[]) {
  const relative = path.join("/");
  if (!(request.method === "GET" ? readPath : writePath).test(relative)) {
    return Response.json({ detail: "Invalid Decision path" }, { status: 404, headers: privateHeaders });
  }
  const headers: Record<string, string> = {};
  const authorization = request.headers.get("authorization");
  const account = request.headers.get("x-social-account-id");
  if (authorization && /^Bearer [A-Za-z0-9_=-]{1,1024}$/.test(authorization)) {
    headers.Authorization = authorization;
  } else if (process.env.NODE_ENV === "development" && process.env.WEB_DEVELOPMENT_AUTH_ENABLED === "true") {
    const creator = request.headers.get("x-development-creator-id");
    if (!creator || !new RegExp(`^${uuid}$`).test(creator)) {
      return Response.json({ detail: "Authentication required" }, { status: 401, headers: privateHeaders });
    }
    headers["X-Development-Creator-Id"] = creator;
  } else {
    return Response.json({ detail: "Authentication required" }, { status: 401, headers: privateHeaders });
  }
  if (relative !== "accounts") {
    if (!account || !new RegExp(`^${uuid}$`).test(account)) {
      return Response.json({ detail: "Select a social account" }, { status: 400, headers: privateHeaders });
    }
    headers["X-Social-Account-Id"] = account;
  }
  const query = new URLSearchParams();
  for (const [key, value] of request.nextUrl.searchParams) {
    if (!relative.endsWith("/candidate-content") || !["limit", "offset"].includes(key) || !/^\d{1,5}$/.test(value) || query.has(key)) {
      return Response.json({ detail: "Invalid query" }, { status: 400, headers: privateHeaders });
    }
    query.set(key, value);
  }
  let body: string | undefined;
  if (request.method === "POST") {
    const bytes = await readBoundedBody(request, 4096);
    if (bytes === null) return Response.json({ detail: "Request body too large" }, { status: 413, headers: privateHeaders });
    body = Buffer.from(bytes).toString("utf8");
    if (relative.endsWith("/link-content")) headers["Content-Type"] = "application/json";
    else if (body.length) {
      return Response.json({ detail: "This action has no request body" }, { status: 400, headers: privateHeaders });
    }
  }
  try {
    const configured = process.env.DECISION_API_URL;
    if (!configured && process.env.NODE_ENV === "production") throw new Error("Missing API URL");
    const base = new URL(configured ?? "http://127.0.0.1:8000");
    if (!["http:", "https:"].includes(base.protocol) || base.username || base.password || base.search || base.hash || base.pathname !== "/") {
      throw new Error("Invalid API URL");
    }
    const endpoint = relative === "accounts" ? "/api/v1/creator-accounts" : `/api/v1/decisions/${relative}`;
    const upstream = await fetch(`${base.origin}${endpoint}${query.size ? `?${query}` : ""}`, {
      method: request.method, headers, body, cache: "no-store", redirect: "error",
      signal: AbortSignal.timeout(15000),
    });
    return new Response(await upstream.text(), {
      status: upstream.status,
      headers: { ...privateHeaders, "content-type": "application/json" },
    });
  } catch {
    console.error("decision_proxy_unavailable");
    return Response.json({ detail: "Decision API is unavailable" }, { status: 503, headers: privateHeaders });
  }
}

export async function GET(request: NextRequest, { params }: { params: Promise<{ path: string[] }> }) {
  return forward(request, (await params).path);
}

export async function POST(request: NextRequest, { params }: { params: Promise<{ path: string[] }> }) {
  return forward(request, (await params).path);
}
