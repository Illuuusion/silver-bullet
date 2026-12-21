import { afterEach, expect, it, vi } from "vitest";
import { NextRequest } from "next/server";
import { GET, POST } from "../app/api/instagram/[...path]/route";
const args = (path: string) => ({ params: Promise.resolve({ path: path.split("/") }) });
afterEach(() => { vi.unstubAllGlobals(); vi.unstubAllEnvs(); });
it("forwards cookie, exact Origin and CSRF while stripping bearer and provider secrets", async () => {
  const fetch = vi.fn().mockResolvedValue(Response.json({ state: "connected", username: "creator", access_token: "private", access_token_secret_ref: "private-reference" }));
  vi.stubGlobal("fetch", fetch); vi.stubEnv("DECISION_API_URL", "http://127.0.0.1:8000");
  const result = await POST(new NextRequest("http://localhost/api/instagram/complete", {
    method: "POST", headers: { cookie: "superapp_session_dev=cookie-secret", Origin: "http://localhost", "X-CSRF-Token": "a".repeat(64), Authorization: "Bearer ignored", "X-Forwarded-Host": "evil", "Content-Type": "application/json" }, body: JSON.stringify({ code: "code", state: "x".repeat(43) }),
  }), args("complete"));
  expect(fetch.mock.calls[0][0]).toBe("http://127.0.0.1:8000/api/v1/social-connections/instagram/complete");
  expect(fetch.mock.calls[0][1]).toMatchObject({ redirect: "error", headers: { Cookie: "superapp_session_dev=cookie-secret", Origin: "http://localhost", "X-CSRF-Token": "a".repeat(64) } });
  expect(fetch.mock.calls[0][1].headers).not.toHaveProperty("Authorization");
  expect(fetch.mock.calls[0][1].headers).not.toHaveProperty("X-Forwarded-Host");
  expect(await result.json()).toEqual({ state: "connected", username: "creator" });
  expect(result.headers.get("cache-control")).toBe("private, no-store");
});
it("restricts methods, paths, query parameters and request sizes", async () => {
  const fetch = vi.fn(); vi.stubGlobal("fetch", fetch);
  for (const path of ["callback", "sync", "http-evil", "../auth/session"]) expect((await GET(new NextRequest("http://localhost/api/instagram/" + path), args(path))).status).toBe(404);
  expect((await GET(new NextRequest("http://localhost/api/instagram/status?code=private"), args("status"))).status).toBe(400);
  expect((await POST(new NextRequest("http://localhost/api/instagram/complete", { method: "POST", body: "x".repeat(4097) }), args("complete"))).status).toBe(413);
  expect(fetch).not.toHaveBeenCalled();
});
it("sanitizes provider errors and refuses upstream redirects", async () => {
  vi.stubEnv("DECISION_API_URL", "http://127.0.0.1:8000");
  const fetch = vi.fn().mockResolvedValueOnce(new Response("private-provider-token", { status: 400 })).mockRejectedValueOnce(new Error("redirect-with-secret")); vi.stubGlobal("fetch", fetch);
  for (const status of [400, 503]) {
    const result = await GET(new NextRequest("http://localhost/api/instagram/status"), args("status"));
    expect(result.status).toBe(status); expect(await result.text()).not.toContain("secret");
  }
});

it("forwards only a bounded OAuth operation fingerprint on read-only status lookup", async () => {
  const fetch = vi.fn().mockResolvedValue(Response.json({ state: "connected", operation_confirmed: true, access_token: "never-exposed" }));
  vi.stubGlobal("fetch", fetch); vi.stubEnv("DECISION_API_URL", "http://127.0.0.1:8000");
  const result = await GET(new NextRequest("http://localhost/api/instagram/status", { headers: { "X-OAuth-Operation": "a".repeat(64), "X-Session-Id": "foreign" } }), args("status"));
  expect(fetch.mock.calls[0][1].method).toBe("GET");
  expect(fetch.mock.calls[0][1].headers["X-OAuth-Operation"]).toBe("a".repeat(64));
  expect(fetch.mock.calls[0][1].headers).not.toHaveProperty("X-Session-Id");
  expect(await result.json()).toEqual({ state: "connected", operation_confirmed: true });
  const invalid = await GET(new NextRequest("http://localhost/api/instagram/status", { headers: { "X-OAuth-Operation": "raw-state" } }), args("status"));
  expect(invalid.status).toBe(400);
  expect(fetch).toHaveBeenCalledOnce();
});

it.each([[401, "session_expired"], [403, "session_conflict"]])("keeps app session failure %s separate from Meta outages", async (status, detail) => {
  vi.stubEnv("DECISION_API_URL", "http://127.0.0.1:8000");
  vi.stubGlobal("fetch", vi.fn().mockResolvedValue(Response.json({ detail: "private-context" }, { status: status as number })));
  const result = await POST(new NextRequest("http://localhost/api/instagram/complete", { method: "POST", body: "{}" }), args("complete"));
  expect(await result.json()).toEqual({ detail });
});

it("exposes full-scan checkpoints without exposing provider cursors or token URLs", async () => {
  const account = "11111111-1111-1111-1111-111111111111";
  const fetch = vi.fn().mockResolvedValue(Response.json({ state: "paused", full_history: true, catalog_only: true, history_complete: false, continuation_available: true, checkpoint_at: "2026-10-28T10:00:00Z", oldest_found_at: "2020-01-01", retry_at: null, next_cursor: "private-cursor", next: "https://example.invalid?access_token=private", access_token: "private" }));
  vi.stubGlobal("fetch", fetch); vi.stubEnv("DECISION_API_URL", "http://127.0.0.1:8000");
  const status = await GET(new NextRequest(`http://localhost/api/instagram/${account}/import-status`), args(`${account}/import-status`));
  expect(await status.json()).toEqual({ state: "paused", full_history: true, catalog_only: true, history_complete: false, continuation_available: true, checkpoint_at: "2026-10-28T10:00:00Z", oldest_found_at: "2020-01-01", retry_at: null });
  fetch.mockResolvedValueOnce(Response.json({ state: "paused" }));
  const pause = await POST(new NextRequest(`http://localhost/api/instagram/${account}/import-pause`, { method: "POST", headers: { Origin: "http://localhost", "X-CSRF-Token": "a".repeat(64) } }), args(`${account}/import-pause`));
  expect(pause.status).toBe(200);
  expect(fetch.mock.calls[1][0]).toContain(`/social-accounts/instagram/${account}/import-pause`);
  expect(fetch.mock.calls[1][1].headers["X-CSRF-Token"]).toBe("a".repeat(64));
});
