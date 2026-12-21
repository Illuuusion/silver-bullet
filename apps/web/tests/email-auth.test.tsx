import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { cleanup, render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import Home from "../app/page";
import { EmailConfirmation } from "../app/auth/email/callback/confirmation";
import { instagramDictionary } from "../lib/instagram-i18n";
import { authDictionary } from "../lib/auth-i18n";
import { callbackToken } from "../lib/auth";
import { dictionary } from "../lib/i18n";
import { workspaceFixture } from "./workspace-fixtures";
import config from "../next.config";
import { studioCopy } from "../lib/studio-i18n";

const response = (body: unknown, status = 200) => new Response(JSON.stringify(body), { status, headers: { "Content-Type": "application/json" } });
const session = { user_id: "u", creator_id: "c", csrf_token: "a".repeat(64), expires_at: "2026-10-07", display_name: "Pilot" };
const onboarding = { display_name: "Creator", preferred_language: "en", onboarding_completed_at: null };
beforeEach(() => { vi.stubEnv("NEXT_PUBLIC_EMAIL_AUTH_RECOVERY_ENABLED", "true"); });
afterEach(() => { cleanup(); vi.unstubAllEnvs(); vi.unstubAllGlobals(); window.localStorage.clear(); window.history.replaceState(null, "", "/"); });

describe.each(["en", "ru"] as const)("email authentication %s", language => {
  const a = authDictionary(language), t = dictionary(language), i = instagramDictionary(language);
  it("shows only Instagram even when the legacy email flag is enabled", async () => {
    vi.stubGlobal("fetch", vi.fn(async (url: string) => url.endsWith("session") ? response({}, 401) : response({ enabled: true })));
    const user = userEvent.setup(); render(<Home />);
    await user.selectOptions(screen.getByRole("combobox"), language);
    expect(await screen.findByRole("button", { name: language === "ru" ? "Войти через Instagram" : "Continue with Instagram" })).toBeTruthy();
    expect(screen.queryByLabelText(a.email)).toBeNull();
    expect(screen.queryByLabelText(t.token)).toBeNull();
    expect(screen.queryByRole("textbox")).toBeNull();
  });
  it("bootstraps refresh, completes onboarding with memory CSRF, and logs out", async () => {
    const fetch = vi.fn().mockResolvedValueOnce(response(session)).mockResolvedValueOnce(response(onboarding))
      .mockResolvedValueOnce(response({ ...onboarding, display_name: "Pilot", preferred_language: language, onboarding_completed_at: "2026-09-30" }))
      .mockResolvedValueOnce(response(workspaceFixture()))
      .mockResolvedValueOnce(new Response(null, { status: 204 }));
    vi.stubGlobal("fetch", (url: string, options?: RequestInit) => url === "/api/workspace/accounts" ? Promise.resolve(response({ active_account_id: null, accounts: [] })) : url === "/api/workspace/studio/capabilities" ? Promise.resolve(response({ generation: false, processing: false, import_depths: [10] })) : url === "/api/auth/instagram/availability" ? Promise.resolve(response({ enabled: false, development_probe: false })) : fetch(url, options)); const user = userEvent.setup(); render(<Home />);
    await user.selectOptions(screen.getByRole("combobox"), language);
    await user.type(await screen.findByLabelText(a.name), "Pilot");
    await user.click(screen.getByRole("button", { name: a.save }));
    await userEvent.click(await screen.findByRole("link", { name: studioCopy[language].statistics }));
    expect(await screen.findByRole("button", { name: i.connect })).toBeTruthy();
    expect(fetch.mock.calls[2][1].headers).toMatchObject({ "X-CSRF-Token": session.csrf_token });
    await user.click(screen.getByRole("button", { name: t.signOut }));
    expect(await screen.findByRole("button", { name: language === "ru" ? "Войти через Instagram" : "Continue with Instagram" })).toBeTruthy();
    expect(fetch.mock.calls[4][1].headers).toMatchObject({ "X-CSRF-Token": session.csrf_token });
    expect(JSON.stringify(window.localStorage)).not.toContain(session.csrf_token);
  });
  it("renders existing completed account on refresh", async () => {
    const fetch = vi.fn().mockResolvedValueOnce(response(session)).mockResolvedValueOnce(response({ ...onboarding, preferred_language: language, onboarding_completed_at: "2026-09-30" })).mockResolvedValueOnce(response(workspaceFixture()));
    vi.stubGlobal("fetch", (url: string, options?: RequestInit) => url === "/api/workspace/accounts" ? Promise.resolve(response({ active_account_id: null, accounts: [] })) : fetch(url, options));
    render(<Home />);
    await userEvent.click(await screen.findByRole("link", { name: studioCopy[language].statistics }));
    expect(await screen.findByRole("button", { name: i.connect })).toBeTruthy();
    expect(screen.queryByLabelText(a.name)).toBeNull();
  });
  it("GET landing only renders confirmation, explicit POST can fail safely", async () => {
    window.history.replaceState(null, "", "/auth/email/callback?token=" + "x".repeat(43));
    const fetch = vi.fn().mockResolvedValue(response({}, 400)); vi.stubGlobal("fetch", (url: string, options?: RequestInit) => url === "/api/auth/legal/documents" ? Promise.resolve(response({ enabled: false, documents: [] })) : fetch(url, options));
    const user = userEvent.setup(); render(<EmailConfirmation />);
    await user.selectOptions(screen.getByRole("combobox"), language);
    expect(await screen.findByRole("button", { name: a.confirm })).toBeTruthy();
    expect(fetch).not.toHaveBeenCalled(); expect(window.location.search).toBe("");
    await user.click(screen.getByRole("button", { name: a.confirm }));
    expect(fetch.mock.calls[0][0]).toBe("/api/auth/email/complete");
    expect(fetch.mock.calls[0][1].method).toBe("POST");
    expect(fetch.mock.calls[0][1].headers).not.toHaveProperty("X-CSRF-Token");
    expect(await screen.findByText(a.invalidHelp)).toBeTruthy();
  });
});
it("rejects duplicate and foreign query parameters without an authentication request", async () => {
  expect(callbackToken("?token=" + "x".repeat(43))).toBe("x".repeat(43));
  for (const query of ["", "?token=bad", "?token=" + "x".repeat(43) + "&token=" + "y".repeat(43), "?token=" + "x".repeat(43) + "&next=https://evil.example"]) expect(callbackToken(query)).toBeNull();
  window.history.replaceState(null, "", "/auth/email/callback?token=bad");
  const fetch = vi.fn(); vi.stubGlobal("fetch", fetch); render(<EmailConfirmation />);
  expect(await screen.findByRole("alert")).toBeTruthy(); expect(fetch).not.toHaveBeenCalled();
});
it("sets no-store, no-referrer and restricts third-party callback assets", async () => {
  const rules = await config.headers!();
  expect(rules[0].source).toBe("/auth/email/callback");
  expect(rules[0].headers).toContainEqual({ key: "Referrer-Policy", value: "no-referrer" });
  expect(rules[0].headers).toContainEqual({ key: "Cache-Control", value: "private, no-store" });
  expect(rules[0].headers.find(item => item.key === "Content-Security-Policy")?.value).toContain("connect-src 'self'");
});
it("retries bootstrap failure without exposing email registration", async () => {
  let failed = true;
  const fetch = vi.fn(async (url: string) => url.endsWith("session") ? response({}, failed ? 503 : 401) : response({ enabled: true }));
  vi.stubGlobal("fetch", fetch); const user = userEvent.setup(); render(<Home />);
  await user.selectOptions(screen.getByRole("combobox"), "en");
  await screen.findByRole("alert"); failed = false;
  await user.click(screen.getByRole("button", { name: authDictionary("en").retry }));
  await screen.findByRole("button", { name: "Continue with Instagram" });
  expect(screen.queryByRole("textbox")).toBeNull();
});

// Existing non-pilot scenarios have an explicitly disabled admission capability.
vi.mock("../lib/auth", async importOriginal => {
  const actual = await importOriginal<typeof import("../lib/auth")>();
  return { ...actual, authApi: (...args: Parameters<typeof actual.authApi>) => args[0] === "pilot-availability" ? Promise.resolve({ mode: null }) : actual.authApi(...args) };
});
