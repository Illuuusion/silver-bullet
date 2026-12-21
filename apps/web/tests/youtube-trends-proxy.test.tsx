import { afterEach, expect, it, vi } from "vitest";
import { NextRequest } from "next/server";
import { GET } from "../app/api/workspace/[...path]/route";

afterEach(() => { vi.unstubAllGlobals(); vi.unstubAllEnvs(); });
it("forwards source/consent privately and cannot enable collection or forward a Google key", async () => {
  const fetch = vi.fn(async () => Response.json({ items: [] }));
  vi.stubGlobal("fetch", fetch); vi.stubEnv("DECISION_API_URL", "http://127.0.0.1:8000");
  const query = "source=youtube&youtube_consent=true&category=study&days=7&mode=fresh";
  const request = new NextRequest(`http://localhost/api/workspace/trends?${query}`, { headers: { Cookie: "superapp_session_dev=fixture", "X-Goog-Api-Key": "must-not-forward" } });
  const args = { params: Promise.resolve({ path: ["trends"] }) };
  const response = await GET(request, args);
  expect(response.status).toBe(200);
  expect(response.headers.get("cache-control")).toBe("private, no-store");
  expect(fetch.mock.calls[0]).toEqual([`http://127.0.0.1:8000/api/v1/workspace/trends?${query}`, expect.objectContaining({ headers: { Cookie: "superapp_session_dev=fixture" } })]);
  for (const invalid of ["source=tiktok", "source=youtube&source=all", "youtube_consent=yes", "api_key=private", "enabled=true", "pageToken=next"]) {
    expect((await GET(new NextRequest(`http://localhost/api/workspace/trends?${invalid}`), args)).status).toBe(400);
  }
  expect(fetch).toHaveBeenCalledTimes(1);
});
