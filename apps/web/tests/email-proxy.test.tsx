import { afterEach, expect, it, vi } from "vitest";
import { NextRequest } from "next/server";
import { GET, POST } from "../app/api/auth/[...path]/route";
const context = (path: string[]) => ({ params: Promise.resolve({ path }) });
afterEach(() => { vi.unstubAllGlobals(); vi.unstubAllEnvs(); });
it("forwards bounded email JSON and binding cookies without bearer or pre-auth CSRF", async () => {
  const fetch = vi.fn().mockResolvedValue(new Response("{}", { headers: { "Set-Cookie": "__Host-superapp_binding=opaque; HttpOnly; Secure; Path=/" } })); vi.stubGlobal("fetch", fetch);
  vi.stubEnv("DECISION_API_URL", "https://backend.example");
  const body = JSON.stringify({ email: "pilot@example.com", language: "ru" });
  const request = new NextRequest("https://creator.example/api/auth/email/start", { method: "POST", body, headers: { Origin: "https://creator.example", Cookie: "__Host-superapp_binding=opaque", Authorization: "Bearer ignored", "X-CSRF-Token": "a".repeat(64), "X-Forwarded-For": "spoofed", Forwarded: "for=spoofed", "X-Real-IP": "spoofed", "X-Forwarded-Host": "spoofed" } });
  const response = await POST(request, context(["email", "start"]));
  expect(fetch.mock.calls[0][0]).toBe("https://backend.example/api/v1/auth/email/start");
  expect(fetch.mock.calls[0][1]).toMatchObject({ body, redirect: "error", cache: "no-store", headers: { Origin: "https://creator.example", Cookie: "__Host-superapp_binding=opaque", "Content-Type": "application/json" } });
  expect(fetch.mock.calls[0][1].headers).not.toHaveProperty("Authorization");
  expect(fetch.mock.calls[0][1].headers).not.toHaveProperty("X-CSRF-Token");
  expect(fetch.mock.calls[0][1].headers).not.toHaveProperty("X-Forwarded-For");
  for (const header of ["Forwarded", "X-Real-IP", "X-Forwarded-Host"]) expect(fetch.mock.calls[0][1].headers).not.toHaveProperty(header);
  expect(response.headers.get("set-cookie")).toContain("HttpOnly");
});
it("maps onboarding to the exact backend route and forwards mutation CSRF", async () => {
  const fetch = vi.fn().mockResolvedValue(new Response("{}")); vi.stubGlobal("fetch", fetch);
  const request = new NextRequest("http://localhost/api/auth/onboarding", { method: "POST", body: JSON.stringify({ display_name: "Pilot", preferred_language: "en" }), headers: { Origin: "http://localhost", "X-CSRF-Token": "a".repeat(64) } });
  expect((await POST(request, context(["onboarding"]))).status).toBe(200);
  expect(fetch.mock.calls[0][0]).toContain("/api/v1/onboarding");
  expect(fetch.mock.calls[0][1].headers["X-CSRF-Token"]).toBe("a".repeat(64));
});
it("refuses email GETs, arbitrary paths, queries, and oversized bodies", async () => {
  const fetch = vi.fn(); vi.stubGlobal("fetch", fetch);
  expect((await GET(new NextRequest("http://localhost/api/auth/email/complete"), context(["email", "complete"]))).status).toBe(404);
  expect((await POST(new NextRequest("http://localhost/api/auth/email/complete?token=x", { method: "POST" }), context(["email", "complete"]))).status).toBe(400);
  expect((await POST(new NextRequest("http://localhost/api/auth/email/complete", { method: "POST", body: "x".repeat(4097) }), context(["email", "complete"]))).status).toBe(413);
  expect((await POST(new NextRequest("http://localhost/api/auth/anything", { method: "POST" }), context(["anything"]))).status).toBe(404);
  expect(fetch).not.toHaveBeenCalled();
});
