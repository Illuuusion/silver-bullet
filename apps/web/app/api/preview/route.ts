import { NextRequest } from "next/server";
export const dynamic = "force-dynamic";
export async function POST(request: NextRequest) {
  const origin = "http://127.0.0.1:13139";
  if (process.env.SB_ISOLATED_LEGAL_PREVIEW !== "1" || request.headers.get("host") !== new URL(origin).host || request.headers.get("origin") !== origin || process.env.DECISION_API_URL !== "http://127.0.0.1:18139") return new Response(null, { status: 404 });
  const upstream = await fetch("http://127.0.0.1:18139/__preview/start", { method: "POST", headers: { Origin: origin }, cache: "no-store", redirect: "error" });
  if (!upstream.ok) return new Response(null, { status: 503 });
  const response = new Response(null, { status: 303, headers: { Location: "/", "Cache-Control": "no-store" } });
  for (const cookie of upstream.headers.getSetCookie()) response.headers.append("Set-Cookie", cookie);
  return response;
}
