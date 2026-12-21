import { webcrypto } from "node:crypto";
import { loginStateFingerprint } from "../lib/instagram-auth";
import { afterEach, expect, it, vi } from "vitest";
import { cleanup, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { NextRequest } from "next/server";
import { InstagramLogin } from "../app/instagram-login";
import { InstagramConfirmation } from "../app/connect/instagram/callback/confirmation";
import { GET, POST } from "../app/api/auth/[...path]/route";

const response = (body: unknown, status = 200) => new Response(JSON.stringify(body), { status });
afterEach(() => {
  cleanup(); vi.unstubAllEnvs(); vi.unstubAllGlobals(); sessionStorage.clear();
  window.history.replaceState(null, "", "/");
});

it("keeps Instagram visible but disabled when authentication is unavailable", async () => {
  vi.stubGlobal("fetch", vi.fn().mockResolvedValue(response({ enabled: false, development_probe: false })));
  render(<InstagramLogin />);
  expect((await screen.findByRole("button", { name: "Continue with Instagram" }) as HTMLButtonElement).disabled).toBe(true);
});

it.each(["production", "test"])("hides diagnostic UI in %s even for a malformed enabled response", async mode => {
  vi.stubEnv("NODE_ENV", mode);
  vi.stubGlobal("fetch", vi.fn().mockResolvedValue(response({ enabled: true, development_probe: true })));
  render(<InstagramLogin />);
  await screen.findByRole("button", { name: "Continue with Instagram" });
  expect(screen.queryByText(/Development identity probe/)).toBeNull();
});

it("does not expose a probe through normal login", async () => {
  vi.stubEnv("NODE_ENV", "development");
  vi.stubGlobal("fetch", vi.fn().mockResolvedValue(response({ enabled: true, development_probe: true })));
  render(<InstagramLogin />);
  await screen.findByRole("button", { name: "Continue with Instagram" });
  expect(screen.queryByText(/Development identity probe/)).toBeNull();
});

it("anonymous callback removes parameters and performs only explicit POST completion", async () => {
  vi.stubGlobal("crypto", webcrypto);
  sessionStorage.setItem("instagram-login", await loginStateFingerprint("x".repeat(43)));
  window.history.replaceState(null, "", "/connect/instagram/callback?state=" + "x".repeat(43) + "&code=test-proof");
  const fetch = vi.fn().mockResolvedValue(response({ status: "INSTAGRAM_SIGNUP_NOT_YET_ENABLED" }, 409));
  vi.stubGlobal("fetch", fetch);
  render(<InstagramConfirmation />);
  expect(window.location.search).toBe("");
  expect(fetch).not.toHaveBeenCalled();
  const button = await screen.findByRole("button", { name: /Instagram/i });
  await waitFor(() => expect((button as HTMLButtonElement).disabled).toBe(false));
  await userEvent.click(button);
  expect(fetch.mock.calls[0][0]).toBe("/api/auth/instagram/complete");
  expect(fetch.mock.calls[0][1]).toMatchObject({ method: "POST", credentials: "same-origin", cache: "no-store" });
  expect(await screen.findByText(/Instagram signup is not enabled/)).toBeTruthy();
  expect(sessionStorage.getItem("instagram-login")).toBeNull();
});

it("proxy allowlists login POST and availability GET, preserving cookies and Origin", async () => {
  vi.stubEnv("DECISION_API_URL", "https://backend.example");
  const fetch = vi.fn().mockImplementation(() => Promise.resolve(response({}))); vi.stubGlobal("fetch", fetch);
  const start = { params: Promise.resolve({ path: ["instagram", "start"] }) };
  expect((await GET(new NextRequest("https://app.test/api/auth/instagram/start"), start)).status).toBe(404);
  expect((await POST(new NextRequest("https://app.test/api/auth/instagram/start", {
    method: "POST", headers: { Origin: "https://app.test", Cookie: "binding=test", Authorization: "foreign" },
  }), start)).status).toBe(200);
  expect(fetch.mock.calls[0][1].headers).toEqual({ Origin: "https://app.test", Cookie: "binding=test" });
  expect(fetch.mock.calls[0][1]).toMatchObject({ redirect: "error", cache: "no-store" });
  const complete = { params: Promise.resolve({ path: ["instagram", "complete"] }) };
  expect((await POST(new NextRequest("https://app.test/api/auth/instagram/complete", {
    method: "POST", body: JSON.stringify({ state: "x".repeat(43), code: "test-proof" }),
    headers: { Origin: "https://app.test" },
  }), complete)).status).toBe(200);
  const availability = { params: Promise.resolve({ path: ["instagram", "availability"] }) };
  expect((await GET(new NextRequest("https://app.test/api/auth/instagram/availability"), availability)).status).toBe(200);
});

it("abandoned login fingerprint cannot reroute an existing social connection", async () => {
  vi.stubGlobal("crypto", webcrypto);
  sessionStorage.setItem("instagram-login", await loginStateFingerprint("y".repeat(43)));
  window.history.replaceState(null, "", "/connect/instagram/callback?state=" + "x".repeat(43) + "&code=test-proof");
  const fetch = vi.fn().mockResolvedValue(response({ csrf_token: "a".repeat(64) }));
  vi.stubGlobal("fetch", fetch); render(<InstagramConfirmation />);
  const button = await screen.findByRole("button", { name: /Instagram/i });
  await waitFor(() => expect((button as HTMLButtonElement).disabled).toBe(false));
  await userEvent.click(button);
  expect(fetch.mock.calls[0][0]).toBe("/api/auth/session");
  expect(fetch.mock.calls[1][0]).toBe("/api/instagram/complete");
  expect(sessionStorage.getItem("instagram-login")).toBeNull();
});

it("invalid callback clears abandoned login routing metadata", async () => {
  sessionStorage.setItem("instagram-login", "old-fingerprint");
  window.history.replaceState(null, "", "/connect/instagram/callback?error=access_denied");
  const fetch = vi.fn(); vi.stubGlobal("fetch", fetch); render(<InstagramConfirmation />);
  await screen.findByRole("alert");
  expect(sessionStorage.getItem("instagram-login")).toBeNull();
  expect(fetch).not.toHaveBeenCalled();
});

vi.mock("../lib/instagram-auth", async importOriginal => {
  const actual = await importOriginal<typeof import("../lib/instagram-auth")>();
  return { ...actual, openWorkspace: vi.fn() };
});
it.each(["new user", "returning user"])("successful %s callback establishes session then opens workspace", async () => {
  const { openWorkspace } = await import("../lib/instagram-auth");
  vi.mocked(openWorkspace).mockClear();
  vi.stubGlobal("crypto", webcrypto);
  localStorage.setItem("creator-language", "en");
  sessionStorage.setItem("instagram-login", await loginStateFingerprint("x".repeat(43)));
  window.history.replaceState(null, "", "/connect/instagram/callback?state=" + "x".repeat(43) + "&code=test-proof");
  const fetch = vi.fn().mockResolvedValue(response({ authenticated: true, instagram_connection: "requires_credential_upgrade" }));
  vi.stubGlobal("fetch", fetch); render(<InstagramConfirmation />);
  const button = await screen.findByRole("button", { name: /Complete sign in|Завершить вход/i });
  await waitFor(() => expect((button as HTMLButtonElement).disabled).toBe(false));
  expect(openWorkspace).not.toHaveBeenCalled();
  await userEvent.click(button);
  expect(openWorkspace).toHaveBeenCalledTimes(1);
  expect(fetch.mock.calls[0][0]).toBe("/api/auth/instagram/complete");
  expect(fetch.mock.calls[0][1]).toMatchObject({ method: "POST", credentials: "same-origin" });
  expect(screen.queryByText(/diagnostic|диагностик/i)).toBeNull();
});

it.each(["ownership_conflict", "permissions_missing", "invalid_identity", "invalid_state", "session_failed", "login_disabled", "provider_unavailable"] as const)("localizes typed callback error %s without exposing backend data", async error => {
  const { instagramAuthDictionary } = await import("../lib/instagram-auth-i18n");
  vi.stubGlobal("crypto", webcrypto);
  sessionStorage.setItem("instagram-login", await loginStateFingerprint("x".repeat(43)));
  window.history.replaceState(null, "", "/connect/instagram/callback?state=" + "x".repeat(43) + "&code=test-proof");
  vi.stubGlobal("fetch", vi.fn().mockResolvedValue(response({ detail: error }, error === "ownership_conflict" ? 409 : 400)));
  render(<InstagramConfirmation />);
  const button = await screen.findByRole("button", { name: /Complete sign in|Завершить вход/i });
  await waitFor(() => expect((button as HTMLButtonElement).disabled).toBe(false));
  await userEvent.click(button);
  expect(await screen.findByText(instagramAuthDictionary("en").errors[error])).toBeTruthy();
});
