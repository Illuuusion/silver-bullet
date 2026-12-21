import { afterEach, describe, expect, it, vi } from "vitest";
import { NextRequest } from "next/server";
import { GET, POST } from "../app/api/auth/[...path]/route";

const context = (path: string[]) => ({ params: Promise.resolve({ path }) });
const request = (path: string, init?: ConstructorParameters<typeof NextRequest>[1]) => new NextRequest(`https://creator.example/api/auth/${path}`, init);

afterEach(() => { vi.unstubAllGlobals(); vi.unstubAllEnvs(); });

describe("same-origin session proxy", () => {
  it("allowlists paths and methods before making any upstream call", async () => {
    const fetch = vi.fn(); vi.stubGlobal("fetch", fetch);
    expect((await GET(request("email/start"), context(["email", "start"]))).status).toBe(404);
    expect((await POST(request("session", { method: "POST" }), context(["session"]))).status).toBe(404);
    expect((await GET(request("session?creator_id=foreign"), context(["session"]))).status).toBe(400);
    expect(fetch).not.toHaveBeenCalled();
  });

  it("forwards cookie only to trusted backend and keeps GET safe", async () => {
    vi.stubEnv("DECISION_API_URL", "https://backend.example");
    const fetch = vi.fn().mockResolvedValue(new Response("{}")); vi.stubGlobal("fetch", fetch);
    const response = await GET(request("session", { headers: { Cookie: "__Host-superapp_session=opaque", Authorization: "Bearer operator", "X-CSRF-Token": "a".repeat(64), "X-Creator-Id": "foreign" } }), context(["session"]));
    const [url, options] = fetch.mock.calls[0];
    expect(url).toBe("https://backend.example/api/v1/auth/session");
    expect(options.headers).toEqual({ Cookie: "__Host-superapp_session=opaque" });
    expect(options.cache).toBe("no-store"); expect(options.redirect).toBe("error");
    expect(response.headers.get("cache-control")).toBe("private, no-store");
  });

  it("forwards bounded mutation headers and preserves cookie clearing with 204", async () => {
    const fetch = vi.fn().mockResolvedValue(new Response(null, { status: 204, headers: { "Set-Cookie": "__Host-superapp_session=; Path=/; Max-Age=0; Secure; HttpOnly; SameSite=Lax", "X-Internal": "private" } })); vi.stubGlobal("fetch", fetch);
    const response = await POST(request("logout", { method: "POST", headers: { Cookie: "session=x", Origin: "https://creator.example", "X-CSRF-Token": "a".repeat(64), Authorization: "Bearer ignored" } }), context(["logout"]));
    expect(response.status).toBe(204); expect(await response.text()).toBe("");
    expect(fetch.mock.calls[0][1].headers).toEqual({ Cookie: "session=x", Origin: "https://creator.example", "X-CSRF-Token": "a".repeat(64) });
    expect(response.headers.get("set-cookie")).toContain("HttpOnly");
    expect(response.headers.has("x-internal")).toBe(false);
  });

  it("bounds cookies and bodies and refuses redirects or invalid backends", async () => {
    const fetch = vi.fn().mockRejectedValue(new Error("redirect refused")); vi.stubGlobal("fetch", fetch);
    expect((await GET(request("session", { headers: { Cookie: "x".repeat(4097) } }), context(["session"]))).status).toBe(431);
    expect((await POST(request("logout", { method: "POST", body: "x".repeat(4097) }), context(["logout"]))).status).toBe(413);
    expect(fetch).not.toHaveBeenCalled();
    vi.stubEnv("DECISION_API_URL", "https://untrusted.example/path");
    expect((await GET(request("session"), context(["session"]))).status).toBe(503);
    expect(fetch).not.toHaveBeenCalled();
    vi.stubEnv("DECISION_API_URL", "https://backend.example");
    expect((await GET(request("session"), context(["session"]))).status).toBe(503);
  });
});
