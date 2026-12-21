import { NextRequest, NextResponse } from "next/server";
import { pilotPolicy, pilotRoute, readOnlyRoute, realPilotRoute } from "@/lib/pilot-policy";

export async function proxy(request: NextRequest) {
  const fail = (status: number) => NextResponse.json({ detail: "Request unavailable" }, { status, headers: { "Cache-Control": "private, no-store" } });
  try {
    const policy = await pilotPolicy();
    const forwarded = new Headers(request.headers);
    forwarded.delete("x-superapp-pilot-host");
    if (!policy.enabled) return NextResponse.next({ request: { headers: forwarded } });
    if (policy.real_user && policy.accepting !== true) return fail(503);
    const origin = new URL(policy.origin!);
    // The literal Host is authoritative. Forwarded host/proto never grant access.
    const route = policy.read_only === true ? (method: string, path: string) => readOnlyRoute(method, path, policy.canary_auth === true) : policy.real_user ? (method: string, path: string) => realPilotRoute(method, path, policy.studio_local === true) : pilotRoute;
    if (request.headers.get("host") !== origin.host || !route(request.method, request.nextUrl.pathname)) return fail(404);
    if (request.headers.get("origin") && request.headers.get("origin") !== origin.origin) return fail(403);
    if (request.method === "POST" && request.headers.get("origin") !== origin.origin) return fail(403);
    if (request.headers.get("content-length") && (!/^\d+$/.test(request.headers.get("content-length")!) || Number(request.headers.get("content-length")) > (request.nextUrl.pathname.startsWith("/api/workspace/studio/") || request.nextUrl.pathname.startsWith("/api/workspace/trends/library") || request.nextUrl.pathname.endsWith("/save") || request.nextUrl.pathname.endsWith("/prepare") ? 32768 : 4096))) return fail(413);
    forwarded.set("x-superapp-pilot-host", origin.host);
    return NextResponse.next({ request: { headers: forwarded } });
  } catch { return fail(503); }
}
// Include every route, including static assets and framework internals.
export const config = { matcher: "/:path*" };
