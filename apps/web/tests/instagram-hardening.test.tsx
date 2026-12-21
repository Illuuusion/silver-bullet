import { afterEach, describe, expect, it, vi } from "vitest";
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { InstagramConfirmation } from "../app/connect/instagram/callback/confirmation";
import { ReelCard, reelTitle, safeReelPermalink } from "../app/reel-card";
import { languageStorageKey } from "../lib/i18n";
import * as auth from "../lib/instagram-auth";

const session = { user_id: "u", creator_id: "c", csrf_token: "a".repeat(64), display_name: "Creator", expires_at: "2027-01-01" };
const response = (body: unknown, status = 200) => new Response(JSON.stringify(body), { status });
afterEach(() => { cleanup(); vi.restoreAllMocks(); vi.unstubAllGlobals(); window.localStorage.clear(); window.history.replaceState(null, "", "/"); });

describe.each(["ru", "en"] as const)("reconciled OAuth %s", language => {
  it.each([true, false])("lost complete response, matching receipt=%s", async confirmed => {
    window.localStorage.setItem(languageStorageKey, language);
    window.history.replaceState(null, "", "/connect/instagram/callback?code=one-use-code&state=" + "x".repeat(43));
    const redirect = vi.spyOn(auth, "openWorkspace").mockImplementation(() => {});
    const fetch = vi.fn().mockResolvedValueOnce(response(session)).mockRejectedValueOnce(new TypeError("Network failed"))
      .mockResolvedValueOnce(response({ state: "connected", operation_confirmed: confirmed }));
    vi.stubGlobal("fetch", fetch);
    render(<InstagramConfirmation />);
    const button = await screen.findByRole("button", { name: language === "ru" ? "Завершить подключение Instagram" : "Complete Instagram connection" });
    await vi.waitFor(() => expect(button.hasAttribute("disabled")).toBe(false));
    await userEvent.click(button);
    if (confirmed) await vi.waitFor(() => expect(redirect).toHaveBeenCalledOnce());
    else expect((await screen.findByRole("alert")).textContent).toContain(language === "ru" ? "пока не подтверждён" : "not confirmed yet");
    expect(fetch.mock.calls.filter(([, options]) => options.method === "POST")).toHaveLength(1);
    expect(fetch.mock.calls[2][0]).toBe("/api/instagram/status");
    expect(fetch.mock.calls[2][1].headers["X-OAuth-Operation"]).toMatch(/^[0-9a-f]{64}$/);
    expect(JSON.stringify(window.localStorage)).not.toContain("one-use-code");
  });
  it("expired state remains a distinct error after unconfirmed status lookup", async () => {
    window.localStorage.setItem(languageStorageKey, language);
    window.history.replaceState(null, "", "/connect/instagram/callback?code=code&state=" + "x".repeat(43));
    vi.stubGlobal("fetch", vi.fn().mockResolvedValueOnce(response(session)).mockResolvedValueOnce(response({ detail: "invalid_state" }, 400)).mockResolvedValueOnce(response({ state: "connected", operation_confirmed: false })));
    render(<InstagramConfirmation />);
    const button = await screen.findByRole("button", { name: language === "ru" ? "Завершить подключение Instagram" : "Complete Instagram connection" });
    await vi.waitFor(() => expect(button.hasAttribute("disabled")).toBe(false));
    await userEvent.click(button);
    expect((await screen.findByRole("alert")).textContent).toContain(language === "ru" ? "уже использована" : "already used");
  });
  it("reel reserves vertical image dimensions and survives a missing cover", () => {
    const { container, unmount } = render(<ReelCard id="aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa" caption={null} published="2026-10-25T12:00:00Z" language={language} permalink="https://www.instagram.com/reel/safe/" />);
    const img = container.querySelector("img")!;
    expect(img.getAttribute("loading")).toBe("lazy");
    expect(img.getAttribute("width")).toBe("90");
    expect(img.getAttribute("height")).toBe("160");
    expect(img.src).toContain("/api/workspace/content/");
    fireEvent.error(img);
    expect(screen.getByLabelText(language === "ru" ? "Обложка недоступна" : "Cover unavailable")).toBeTruthy();
    expect(screen.getByText(reelTitle(null, "2026-10-25T12:00:00Z", language))).toBeTruthy();
    expect(screen.getByRole("link").getAttribute("rel")).toContain("noreferrer");
    unmount();
    render(<ReelCard id="aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa" caption={null} published="2026-10-25T12:00:00Z" language={language} />);
    expect(container.querySelector("img")).toBeNull();
  });
});

it.each(["javascript:alert(1)", "https://evil.test/reel/a", "https://www.instagram.com/reel/a?access_token=secret", "https://user:pass@www.instagram.com/reel/a", "http://www.instagram.com/reel/a"])("rejects unsafe public links %s", value => {
  expect(safeReelPermalink(value)).toBeNull();
});
