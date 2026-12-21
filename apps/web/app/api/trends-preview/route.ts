import { NextRequest } from "next/server";
export const dynamic = "force-dynamic";
export async function POST(request: NextRequest) {
  const fresh = process.env.SB_INSTAGRAM_FRESH_PREVIEW === "1";
  const videoFirst = process.env.SB_HASHTAG_VIDEO_FIRST_PREVIEW === "1";
  const hashtag = process.env.SB_INSTAGRAM_HASHTAG_PREVIEW === "1";
  const youtube = process.env.SB_YOUTUBE_TRENDS_PREVIEW === "1";
  const library = process.env.SB_FREE_TREND_LIBRARY_PREVIEW === "1";
  const origin = fresh ? "http://127.0.0.1:13154" : videoFirst ? "http://127.0.0.1:13153" : hashtag ? "http://127.0.0.1:13152" : library ? "http://127.0.0.1:13151" : youtube ? "http://127.0.0.1:13150" : "http://127.0.0.1:13149";
  const api = fresh ? "http://127.0.0.1:18154" : videoFirst ? "http://127.0.0.1:18153" : hashtag ? "http://127.0.0.1:18152" : library ? "http://127.0.0.1:18151" : youtube ? "http://127.0.0.1:18150" : "http://127.0.0.1:18149";
  if (process.env.SB_TRENDS_PREVIEW !== "1" || request.headers.get("host") !== new URL(origin).host || request.headers.get("origin") !== origin || process.env.DECISION_API_URL !== api) return new Response(null, { status: 404 });
  const upstream = await fetch(`${api}/__preview/start`, { method: "POST", headers: { Origin: origin }, cache: "no-store", redirect: "error", signal: AbortSignal.timeout(10000) });
  if (!upstream.ok) return new Response(null, { status: 503 });
  const response = new Response(null, { status: 303, headers: { Location: "/#trends", "Cache-Control": "no-store" } });
  for (const cookie of upstream.headers.getSetCookie()) response.headers.append("Set-Cookie", cookie);
  return response;
}
