import { afterEach, describe, expect, it, vi } from "vitest";
import { cleanup, render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { InstagramConnection } from "../app/instagram-connection";
import { InstagramConfirmation } from "../app/connect/instagram/callback/confirmation";
import { instagramCallback } from "../lib/instagram";
import { instagramDictionary } from "../lib/instagram-i18n";
import { languageStorageKey } from "../lib/i18n";
import config from "../next.config";
const session = { user_id: "u", creator_id: "c", csrf_token: "a".repeat(64), display_name: "Creator", expires_at: "2026-10-07" };
const response = (body: unknown, status = 200) => new Response(JSON.stringify(body), { status });
const disconnected = { provider: "instagram", state: "not_connected", connection_id: null, username: null, display_name: null };
afterEach(() => { cleanup(); vi.unstubAllGlobals(); window.localStorage.clear(); window.history.replaceState(null, "", "/"); });

describe.each(["en", "ru"] as const)("Instagram browser flow %s", language => {
  const t = instagramDictionary(language);
  it("starts with session CSRF and renders safe errors", async () => {
    const fetch = vi.fn().mockResolvedValueOnce(response(disconnected)).mockResolvedValueOnce(response({}, 503));
    vi.stubGlobal("fetch", fetch); const user = userEvent.setup();
    render(<InstagramConnection session={session} language={language} />);
    expect(await screen.findByText(t.not_connected)).toBeTruthy();
    await user.click(screen.getByRole("button", { name: t.connect }));
    expect(await screen.findByText(t.error)).toBeTruthy();
    expect(fetch.mock.calls[1][0]).toBe("/api/instagram/start");
    expect(fetch.mock.calls[1][1]).toMatchObject({ method: "POST", credentials: "same-origin", headers: { "X-CSRF-Token": session.csrf_token } });
    expect(JSON.stringify(window.localStorage)).not.toContain(session.csrf_token);
  });
  it.each(["connected", "permission_incomplete", "reconnect_required", "disconnected"] as const)("renders %s without UUIDs or fabricated analytics", async state => {
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(response({ ...disconnected, state, connection_id: "internal-uuid", username: "creator" })));
    render(<InstagramConnection session={session} language={language} />);
    expect(await screen.findByRole("button", { name: t.reconnect })).toBeTruthy();
    if (["connected", "permission_incomplete"].includes(state)) {
      expect(await screen.findByText("@creator")).toBeTruthy();
      expect(screen.getByText(t.next)).toBeTruthy();
    } else expect(await screen.findByText(t[state])).toBeTruthy();
    expect(screen.queryByText("internal-uuid")).toBeNull();
  });
  it("disconnects explicitly and preserves the historical-data message", async () => {
    const fetch = vi.fn().mockResolvedValueOnce(response({ ...disconnected, state: "connected", connection_id: "owned-id", username: "creator" })).mockResolvedValueOnce(response({ ...disconnected, state: "disconnected", connection_id: "owned-id" }));
    vi.stubGlobal("fetch", fetch); const user = userEvent.setup(); render(<InstagramConnection session={session} language={language} />);
    await user.click(await screen.findByRole("button", { name: t.disconnect }));
    expect(await screen.findByText(t.disconnected)).toBeTruthy();
    expect(fetch.mock.calls[1][0]).toBe("/api/instagram/owned-id/disconnect");
    expect(fetch.mock.calls[1][1].headers["X-CSRF-Token"]).toBe(session.csrf_token);
  });
  it("callback GET bootstraps only a session and requires explicit completion", async () => {
    window.localStorage.setItem(languageStorageKey, language);
    window.history.replaceState(null, "", "/connect/instagram/callback?code=private-code&state=" + "x".repeat(43));
    const fetch = vi.fn().mockResolvedValueOnce(response(session)).mockResolvedValueOnce(response({ detail: "invalid_state" }, 400));
    vi.stubGlobal("fetch", fetch); const user = userEvent.setup(); render(<InstagramConfirmation />);
    const button = await screen.findByRole("button", { name: t.confirm });
    await vi.waitFor(() => expect(button.hasAttribute("disabled")).toBe(false));
    expect(window.location.search).toBe(""); expect(fetch.mock.calls).toHaveLength(1);
    expect(fetch.mock.calls[0][0]).toBe("/api/auth/session");
    expect(JSON.stringify(window.localStorage)).not.toContain("private-code");
    await user.click(button);
    expect(fetch.mock.calls[1][0]).toBe("/api/instagram/complete");
    expect(fetch.mock.calls[1][1]).toMatchObject({ method: "POST", headers: { "X-CSRF-Token": session.csrf_token }, body: JSON.stringify({ code: "private-code", state: "x".repeat(43) }) });
    expect((await screen.findByRole("alert")).textContent).toContain(language === "ru" ? "Ссылка истекла" : "This link expired");
    expect(fetch.mock.calls[2][0]).toBe("/api/instagram/status");
    expect(fetch.mock.calls[2][1].method).toBe("GET");
  });
});
it("bounds callback parameters and rejects duplicates, provider errors and ownership injection", async () => {
  const valid = "?code=code&state=" + "x".repeat(43);
  expect(instagramCallback(valid)).toEqual({ code: "code", state: "x".repeat(43) });
  for (const query of ["", valid + "&state=other", valid + "&code=other", valid + "&creator_id=foreign", "?error=private-provider-error&state=" + "x".repeat(43), "?code=" + "x".repeat(2049) + "&state=" + "x".repeat(43)]) expect(instagramCallback(query)).toBeNull();
  window.history.replaceState(null, "", "/connect/instagram/callback?error=private-provider-error");
  const fetch = vi.fn(); vi.stubGlobal("fetch", fetch); render(<InstagramConfirmation />);
  expect(await screen.findByRole("alert")).toBeTruthy(); expect(fetch).not.toHaveBeenCalled();
  expect(screen.queryByText("private-provider-error")).toBeNull(); expect(window.location.search).toBe("");
});
it("applies private callback headers and forbids third-party assets", async () => {
  const rule = (await config.headers!()).find(rule => rule.source === "/connect/instagram/callback")!;
  expect(rule.headers).toContainEqual({ key: "Referrer-Policy", value: "no-referrer" });
  expect(rule.headers).toContainEqual({ key: "Cache-Control", value: "private, no-store" });
  expect(rule.headers.find(header => header.key === "Content-Security-Policy")?.value).toContain("frame-ancestors 'none'");
});
