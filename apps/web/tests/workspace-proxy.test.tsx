import { afterEach, expect, it, vi } from "vitest";
import { NextRequest } from "next/server";
import { GET, POST } from "../app/api/workspace/[...path]/route";
import { workspaceFixture } from "./workspace-fixtures";
const args = (path: string) => ({ params: Promise.resolve({ path: path.split("/") }) });
const id = "11111111-1111-1111-1111-111111111111";
afterEach(() => { vi.unstubAllGlobals(); vi.unstubAllEnvs(); });
it("forwards only session authority, no bearer, developer IDs or forwarded headers", async () => {
  const fixture = workspaceFixture("analyzing");
  const fetch = vi.fn().mockResolvedValue(Response.json({ ...fixture, private_payload: "forbidden", connection: { ...fixture.connection, access_token: "forbidden" } }));
  vi.stubGlobal("fetch", fetch); vi.stubEnv("DECISION_API_URL", "http://127.0.0.1:8000");
  const result = await GET(new NextRequest("http://localhost/api/workspace/status", { headers: { Cookie: "superapp_session_dev=fixture-cookie", Authorization: "Bearer ignored", "X-Development-Creator-Id": id, "X-Forwarded-Host": "evil" } }), args("status"));
  expect(fetch.mock.calls[0][0]).toBe("http://127.0.0.1:8000/api/v1/workspace/status");
  expect(fetch.mock.calls[0][1].headers).toEqual({ Cookie: "superapp_session_dev=fixture-cookie" });
  expect(result.headers.get("cache-control")).toBe("private, no-store");
  expect(await result.text()).not.toContain("forbidden");
});
it("forwards explicit existing Decision writes with Origin, CSRF and account", async () => {
  const fetch = vi.fn().mockResolvedValue(Response.json({ decision_id: id }));
  vi.stubGlobal("fetch", fetch); vi.stubEnv("DECISION_API_URL", "http://127.0.0.1:8000");
  const result = await POST(new NextRequest(`http://localhost/api/workspace/decisions/${id}/accept`, { method: "POST", headers: { Origin: "http://localhost", "X-CSRF-Token": "a".repeat(64), "X-Social-Account-Id": id, Cookie: "superapp_session_dev=fixture-cookie" } }), args(`decisions/${id}/accept`));
  expect(result.status).toBe(200); expect(fetch.mock.calls[0][1].headers).toMatchObject({ Origin: "http://localhost", "X-CSRF-Token": "a".repeat(64), "X-Social-Account-Id": id });
});
it("rejects GET mutations, extra status queries, overlarge writes and upstream errors", async () => {
  const fetch = vi.fn(); vi.stubGlobal("fetch", fetch);
  expect((await GET(new NextRequest(`http://localhost/api/workspace/decisions/${id}/accept`), args(`decisions/${id}/accept`))).status).toBe(404);
  expect((await GET(new NextRequest("http://localhost/api/workspace/status?retry=1"), args("status"))).status).toBe(400);
  expect((await POST(new NextRequest("http://localhost/api/workspace/status", { method: "POST" }), args("status"))).status).toBe(404);
  expect((await POST(new NextRequest(`http://localhost/api/workspace/decisions/${id}/accept`, { method: "POST", headers: { "X-Social-Account-Id": id }, body: "x".repeat(4097) }), args(`decisions/${id}/accept`))).status).toBe(413);
  expect(fetch).not.toHaveBeenCalled();
  vi.stubEnv("DECISION_API_URL", "http://127.0.0.1:8000"); fetch.mockResolvedValue(new Response("private-path-secret", { status: 500 }));
  expect(await (await GET(new NextRequest("http://localhost/api/workspace/status"), args("status"))).text()).not.toContain("secret");
});
it("forwards retry only as an empty session POST with the source precondition", async () => {
  const path = `content/${id}/retry-analysis`;
  const fetch = vi.fn().mockResolvedValue(Response.json({ outcome: "STARTED" }));
  vi.stubGlobal("fetch", fetch); vi.stubEnv("DECISION_API_URL", "http://127.0.0.1:8000");
  const headers = { Origin: "http://localhost", "X-CSRF-Token": "a".repeat(64), "X-Social-Account-Id": id, "If-Match": "b".repeat(64) };
  expect((await GET(new NextRequest(`http://localhost/api/workspace/${path}`), args(path))).status).toBe(404);
  expect((await POST(new NextRequest(`http://localhost/api/workspace/${path}`, { method: "POST", headers: { "X-Social-Account-Id": id } }), args(path))).status).toBe(400);
  expect((await POST(new NextRequest(`http://localhost/api/workspace/${path}`, { method: "POST", headers, body: '{"retryable":true}' }), args(path))).status).toBe(400);
  expect(fetch).not.toHaveBeenCalled();
  expect((await POST(new NextRequest(`http://localhost/api/workspace/${path}`, { method: "POST", headers }), args(path))).status).toBe(200);
  expect(fetch.mock.calls[0][1].headers).toMatchObject(headers);
});
it("forwards bounded session draft reads, use and saves without accepting arbitrary paths", async () => {
  const fetch = vi.fn().mockImplementation(() => Promise.resolve(Response.json({ id, version: 2 })));
  vi.stubGlobal("fetch", fetch); vi.stubEnv("DECISION_API_URL", "http://127.0.0.1:8000");
  const headers = { "X-Social-Account-Id": id, Origin: "http://localhost", "X-CSRF-Token": "a".repeat(64), Cookie: "superapp_session_dev=fixture-cookie" };
  for (const path of ["drafts", `drafts/${id}`]) expect((await GET(new NextRequest(`http://localhost/api/workspace/${path}`, { headers }), args(path))).status).toBe(200);
  const use = `decisions/${id}/use`, save = `drafts/${id}/save`;
  expect((await POST(new NextRequest(`http://localhost/api/workspace/${use}`, { method: "POST", headers }), args(use))).status).toBe(200);
  const body = JSON.stringify({ concept: "я".repeat(2000), objective: "angle", hook: "", intended_content_format: "short video", version: 1 });
  expect((await POST(new NextRequest(`http://localhost/api/workspace/${save}`, { method: "POST", headers, body }), args(save))).status).toBe(200);
  expect(fetch.mock.calls.at(-1)![1].headers).toMatchObject({ "Content-Type": "application/json", "X-CSRF-Token": "a".repeat(64) });
  expect((await POST(new NextRequest(`http://localhost/api/workspace/${save}`, { method: "POST", headers, body: "x".repeat(32769) }), args(save))).status).toBe(413);
  expect((await GET(new NextRequest(`http://localhost/api/workspace/${save}`, { headers }), args(save))).status).toBe(404);
});

it("forwards publication selection and explicit linkage through the session boundary", async () => {
  const fetch = vi.fn().mockImplementation(() => Promise.resolve(Response.json([])));
  vi.stubGlobal("fetch", fetch); vi.stubEnv("DECISION_API_URL", "http://127.0.0.1:8000");
  const headers = { "X-Social-Account-Id": id, Origin: "http://localhost", "X-CSRF-Token": "a".repeat(64), Cookie: "superapp_session_dev=fixture-cookie" };
  const read = `drafts/${id}/publications`, link = `drafts/${id}/link-publication`;
  expect((await GET(new NextRequest(`http://localhost/api/workspace/${read}?offset=50`, { headers }), args(read))).status).toBe(200);
  expect(fetch.mock.calls.at(-1)![0]).toContain("publications?offset=50");
  expect((await GET(new NextRequest(`http://localhost/api/workspace/${read}?creator_id=${id}`, { headers }), args(read))).status).toBe(400);
  expect((await GET(new NextRequest(`http://localhost/api/workspace/${link}`, { headers }), args(link))).status).toBe(404);
  const body = JSON.stringify({ content_item_id: id, publication_identity: "b".repeat(64), version: 1, confirmed: true });
  expect((await POST(new NextRequest(`http://localhost/api/workspace/${link}`, { method: "POST", headers, body }), args(link))).status).toBe(200);
  expect(fetch.mock.calls.at(-1)![1]).toMatchObject({ headers: { "Content-Type": "application/json", "X-CSRF-Token": headers["X-CSRF-Token"] }, body });
});

it("keeps reference discovery read-only and separate from publication writes", async () => {
  const fetch = vi.fn().mockImplementation(() => Promise.resolve(Response.json([])));
  vi.stubGlobal("fetch", fetch);
  const path = `drafts/${id}/references`, headers = { "X-Social-Account-Id": id };
  expect((await GET(new NextRequest(`http://localhost/api/workspace/${path}?offset=50`, { headers }), args(path))).status).toBe(200);
  expect(fetch.mock.calls.at(-1)![0]).toContain("references?offset=50");
  expect((await POST(new NextRequest(`http://localhost/api/workspace/${path}`, { method: "POST", headers }), args(path))).status).toBe(404);
  expect((await GET(new NextRequest(`http://localhost/api/workspace/${path}?topic=secret`, { headers }), args(path))).status).toBe(400);
});


it("forwards preparation JSON with CSRF and a bounded multilingual brief body", async () => {
  const fetch = vi.fn<(input: string, init: RequestInit) => Promise<Response>>(async () => Response.json({ readiness: { state: "INCOMPLETE" } }));
  vi.stubGlobal("fetch", fetch);
  const path = `drafts/${id}/prepare`;
  const headers = { "X-Social-Account-Id": id, "X-CSRF-Token": "a".repeat(64), Origin: "http://localhost", "Content-Type": "application/json" };
  const body = JSON.stringify({ version: 3, language: "ru", creator_context: { topic: "Бумажный конверт" } });
  expect((await POST(new NextRequest(`http://localhost/api/workspace/${path}`, { method: "POST", headers, body }), args(path))).status).toBe(200);
  expect(fetch.mock.calls.at(-1)![1]).toMatchObject({ body, headers: { "Content-Type": "application/json", "X-CSRF-Token": headers["X-CSRF-Token"], Origin: headers.Origin } });
  expect((await GET(new NextRequest(`http://localhost/api/workspace/${path}`, { headers }), args(path))).status).toBe(404);
  // New bounded production fields may exceed the former four-field 16 KiB cap in RU.
  const multilingual = JSON.stringify({ concept: "я".repeat(2000), objective: "я".repeat(500), hook: "я".repeat(500), intended_content_format: "я".repeat(128), creator_context: { topic: "я".repeat(200), audience: "я".repeat(200), goal: "я".repeat(300), message: "я".repeat(400), example: "я".repeat(800), cta: "я".repeat(400) }, production_plan: { sequence: "я".repeat(2000), visual_plan: "я".repeat(1000), filming_instructions: "я".repeat(1000), ending: "я".repeat(500), cta: "я".repeat(500), creator_reviewed: false } });
  expect(new TextEncoder().encode(multilingual).length).toBeGreaterThan(16384);
  const save = `drafts/${id}/save`;
  expect((await POST(new NextRequest(`http://localhost/api/workspace/${save}`, { method: "POST", headers, body: multilingual }), args(save))).status).toBe(200);
  expect((await POST(new NextRequest(`http://localhost/api/workspace/${save}`, { method: "POST", headers, body: "x".repeat(32769) }), args(save))).status).toBe(413);
});
it("allows only bounded catalog filters and explicit note deletion/recovery", async () => {
  const fetch = vi.fn().mockImplementation(() => Promise.resolve(Response.json({ items: [] })));
  vi.stubGlobal("fetch", fetch); vi.stubEnv("DECISION_API_URL", "http://127.0.0.1:8000");
  const headers = { "X-Social-Account-Id": id, Origin: "http://localhost", "X-CSRF-Token": "a".repeat(64) };
  expect((await GET(new NextRequest("http://localhost/api/workspace/studio/reels?limit=5&sort=views&period=year", { headers }), args("studio/reels"))).status).toBe(200);
  for (const query of ["limit=6", "sort=reach", "period=forever", "sort=views&sort=likes", "token=private"]) expect((await GET(new NextRequest(`http://localhost/api/workspace/studio/reels?${query}`, { headers }), args("studio/reels"))).status).toBe(400);
  for (const action of ["delete", "restore"]) {
    const path = `studio/notes/${id}/${action}`;
    expect((await GET(new NextRequest(`http://localhost/api/workspace/${path}`), args(path))).status).toBe(404);
    expect((await POST(new NextRequest(`http://localhost/api/workspace/${path}`, { method: "POST", headers }), args(path))).status).toBe(200);
    expect(fetch.mock.calls.at(-1)?.[1].headers).toMatchObject({ "X-CSRF-Token": "a".repeat(64), Origin: "http://localhost" });
  }
});

it("proxies owner avatar bytes privately and rejects unsafe or oversized image responses", async () => {
  const fetch = vi.fn(); vi.stubGlobal("fetch", fetch); vi.stubEnv("DECISION_API_URL", "http://127.0.0.1:8000");
  const path = `accounts/${id}/avatar`;
  const request = () => new NextRequest(`http://localhost/api/workspace/${path}`, { headers: { Cookie: "superapp_session_dev=fixture-cookie", Authorization: "Bearer must-not-forward" } });
  fetch.mockResolvedValue(new Response(new Uint8Array([255, 216, 255]), { headers: { "Content-Type": "image/jpeg", "X-Provider-Url": "secret", "Set-Cookie": "forbidden" } }));
  const image = await GET(request(), args(path));
  expect(image.status).toBe(200); expect(image.headers.get("cache-control")).toBe("private, no-store");
  expect(image.headers.get("x-provider-url")).toBeNull(); expect(image.headers.get("set-cookie")).toBeNull();
  expect(fetch.mock.calls[0][1].headers).toEqual({ Cookie: "superapp_session_dev=fixture-cookie" });
  fetch.mockResolvedValue(new Response("<svg/>", { headers: { "Content-Type": "image/svg+xml" } }));
  expect((await GET(request(), args(path))).status).toBe(502);
  fetch.mockResolvedValue(new Response(new Uint8Array(1048577), { headers: { "Content-Type": "image/jpeg" } }));
  expect((await GET(request(), args(path))).status).toBe(502);
  fetch.mockResolvedValue(new Response("private-provider-error", { status: 404 }));
  const missing = await GET(request(), args(path));
  expect(missing.status).toBe(404); expect(await missing.text()).not.toContain("private-provider-error");
});
