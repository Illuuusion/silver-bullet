import { afterEach, expect, it, vi } from "vitest";
import { cleanup, render, screen, waitFor } from "@testing-library/react";
import { NextRequest } from "next/server";
import Home from "../app/page";
import { GET, POST } from "../app/api/auth/[...path]/route";

const context = { params: Promise.resolve({ path: ["dev-login"] }) };
const response = (body: unknown, status = 200) => new Response(JSON.stringify(body), { status });
afterEach(() => { cleanup(); vi.unstubAllEnvs(); vi.unstubAllGlobals(); window.localStorage.clear(); });

it.each(["production", "test"])("excludes bypass in %s even if backend would enable it", async mode => {
  vi.stubEnv("NODE_ENV", mode);
  const fetch = vi.fn().mockResolvedValue(response({}, 401)); vi.stubGlobal("fetch", fetch);
  render(<Home />);
  await screen.findByRole("button", { name: /Instagram/i });
  expect(screen.queryByText("Continue as development user")).toBeNull();
  expect((await GET(new NextRequest("https://creator.example/api/auth/dev-login"), context)).status).toBe(404);
  expect((await POST(new NextRequest("https://creator.example/api/auth/dev-login", { method: "POST" }), context)).status).toBe(404);
  await waitFor(() => expect(fetch.mock.calls.map(call => call[0])).toEqual(["/api/auth/session", "/api/auth/instagram/availability"]));
});

it("hides bypass when backend setting is disabled and retains email form", async () => {
  vi.stubEnv("NODE_ENV", "development");
  vi.stubGlobal("fetch", vi.fn().mockImplementation((url: string) => Promise.resolve(response({}, url.endsWith("dev-login") ? 404 : 401))));
  render(<Home />);
  await screen.findByRole("button", { name: /Instagram/i });
  expect(screen.queryByText("Continue as development user")).toBeNull();
});

it("keeps development bypass out of public navigation even when enabled", async () => {
  vi.stubEnv("NODE_ENV", "development");
  const fetch = vi.fn(async (url: string) => url.endsWith("session") ? response({}, 401) : response({ enabled: true }));
  vi.stubGlobal("fetch", fetch); render(<Home />);
  await screen.findByRole("button", { name: /Instagram/i });
  expect(screen.queryByText("Continue as development user")).toBeNull();
  expect(fetch.mock.calls.some(([url]) => url.endsWith("dev-login"))).toBe(false);
});

it("proxies cookies, exact Origin, and CSRF without operator credentials or identity input", async () => {
  vi.stubEnv("NODE_ENV", "development");
  const cookie = "__Host-superapp_session=opaque; Path=/; Secure; HttpOnly; SameSite=Lax";
  const fetch = vi.fn().mockResolvedValue(new Response(null, { status: 204, headers: { "Set-Cookie": cookie } }));
  vi.stubGlobal("fetch", fetch);
  const origin = "https://dev-test.trycloudflare.com";
  const request = (suffix = "", body?: string) => new NextRequest(`${origin}/api/auth/dev-login${suffix}`, {
    method: "POST", body, headers: { Origin: origin, Authorization: "Bearer ignored", "X-User-Id": "foreign", "X-CSRF-Token": "a".repeat(64) },
  });
  expect((await POST(request("?user_id=foreign"), context)).status).toBe(400);
  expect((await POST(request("", JSON.stringify({ user_id: "foreign" })), context)).status).toBe(400);
  expect(fetch).not.toHaveBeenCalled();
  const result = await POST(request(), context);
  expect(result.status).toBe(204);
  expect(result.headers.get("set-cookie")).toBe(cookie);
  expect(fetch.mock.calls[0][1].headers).toEqual({ Origin: origin, "X-CSRF-Token": "a".repeat(64) });
});

// Existing non-pilot scenarios have an explicitly disabled admission capability.
vi.mock("../lib/auth", async importOriginal => {
  const actual = await importOriginal<typeof import("../lib/auth")>();
  return { ...actual, authApi: (...args: Parameters<typeof actual.authApi>) => args[0] === "pilot-availability" ? Promise.resolve({ mode: null }) : actual.authApi(...args) };
});
