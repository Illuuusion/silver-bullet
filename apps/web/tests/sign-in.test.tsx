import { cleanup, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, expect, it, vi } from "vitest";
import { SignIn } from "../app/sign-in";
import Home from "../app/page";
import { languageStorageKey } from "../lib/i18n";
import { studioCopy } from "../lib/studio-i18n";
import { workspaceFixture } from "./workspace-fixtures";

afterEach(() => { cleanup(); vi.unstubAllGlobals(); localStorage.clear(); window.history.replaceState(null, "", "/"); });

it("canary binds the one-time proof before completion and retains no code", async () => {
  const fetch = vi.fn().mockImplementation(() => Promise.resolve(Response.json({ login_code: null })));
  vi.stubGlobal("fetch", fetch);
  const authenticated = vi.fn(), user = userEvent.setup();
  render(<SignIn language="ru" canary onAuthenticated={authenticated} />);
  await user.type(screen.getByLabelText("Имя пользователя"), "owner");
  const code = screen.getByLabelText("Код доступа");
  await user.type(code, "n".repeat(43));
  expect(fetch).not.toHaveBeenCalled();
  await user.click(screen.getByRole("button"));
  expect(fetch.mock.calls.map(([url]) => url)).toEqual(["/api/auth/pilot/redeem", "/api/auth/pilot/login"]);
  await waitFor(() => expect(authenticated).toHaveBeenCalledOnce());
  expect(code).toHaveProperty("value", "");
  expect(localStorage.length).toBe(0);
});

it.each(["ru", "en"] as const)("%s signs in with an existing access code without redeeming an invitation", async language => {
  const fetch = vi.fn().mockResolvedValue(Response.json({ login_code: null }));
  vi.stubGlobal("fetch", fetch);
  const authenticated = vi.fn(), user = userEvent.setup();
  render(<SignIn language={language} onAuthenticated={authenticated} />);
  const username = screen.getByLabelText(language === "ru" ? "Имя пользователя" : "Username");
  const code = screen.getByLabelText(language === "ru" ? "Код доступа" : "Access code");
  expect(code.getAttribute("name")).toBe("access_code");
  expect(code.getAttribute("autocomplete")).toBe("off");
  expect(screen.queryByText(/invitation|приглашени|pilot|тестер/i)).toBeNull();
  await user.type(username, "tester"); await user.type(code, "a".repeat(43));
  await user.click(screen.getByRole("button"));
  expect(authenticated).toHaveBeenCalledOnce();
  expect(fetch).toHaveBeenCalledWith("/api/auth/pilot/login", expect.objectContaining({ method: "POST", credentials: "same-origin", body: JSON.stringify({ handle: "tester", secret: "a".repeat(43) }) }));
  expect(code).toHaveProperty("value", "");
  expect(localStorage.length).toBe(0);
});

it.each(["ru", "en"] as const)("%s clears a rejected code and allows retry", async language => {
  const fetch = vi.fn().mockResolvedValueOnce(Response.json({}, { status: 401 })).mockResolvedValueOnce(Response.json({}));
  vi.stubGlobal("fetch", fetch);
  const authenticated = vi.fn(), user = userEvent.setup();
  render(<SignIn language={language} onAuthenticated={authenticated} />);
  await user.type(screen.getByLabelText(language === "ru" ? "Имя пользователя" : "Username"), "tester");
  const code = screen.getByLabelText(language === "ru" ? "Код доступа" : "Access code");
  await user.type(code, "x".repeat(43)); await user.click(screen.getByRole("button"));
  await screen.findByRole("alert");
  expect(code).toHaveProperty("value", ""); expect(authenticated).not.toHaveBeenCalled();
  await user.type(code, "a".repeat(43)); await user.click(screen.getByRole("button"));
  expect(authenticated).toHaveBeenCalledOnce();
});

it.each(["ru", "en"] as const)("%s restores a live session directly into Studio after remount", async language => {
  localStorage.setItem(languageStorageKey, language);
  const session = { user_id: "u", creator_id: "c", display_name: "Creator", csrf_token: "a".repeat(64), expires_at: "2030-01-01" };
  const fetch = vi.fn(async (url: string) => {
    if (url.endsWith("pilot-availability")) return Response.json({ mode: "real-user-pilot-v1" });
    if (url.endsWith("accounts")) return Promise.resolve(Response.json({ active_account_id: null, accounts: [] }));
    if (url.endsWith("session")) return Response.json(session);
    if (url.endsWith("onboarding")) return Response.json({ display_name: "Creator", preferred_language: language, onboarding_completed_at: "2026-10-27" });
    if (url.endsWith("capabilities")) return Response.json({ generation: true, processing: true, import_depths: [10, 20, 50] });
    if (url.endsWith("history")) return Response.json({ notes: [], jobs: [] });
    if (url.split("?")[0].endsWith("reels")) return Response.json({ items: [], total_imported: 0, completed: 0, incomplete: 0 });
    if (url.endsWith("import-status")) return Response.json({ continuation_available: false });
    return Response.json(workspaceFixture("connected_no_import"));
  });
  vi.stubGlobal("fetch", fetch);
  const first = render(<Home />);
  await screen.findByRole("textbox", { name: studioCopy[language].prompt });
  first.unmount(); render(<Home />);
  await screen.findByRole("textbox", { name: studioCopy[language].prompt });
  expect(screen.getByRole("link", { name: studioCopy[language].studio }).getAttribute("aria-current")).toBe("page");
  expect(screen.queryByLabelText(language === "ru" ? "Код доступа" : "Access code")).toBeNull();
  await waitFor(() => expect(fetch.mock.calls.filter(([url]) => url.endsWith("session"))).toHaveLength(2));
  expect(fetch.mock.calls.some(([url]) => url.endsWith("redeem") || url.endsWith("pilot/login"))).toBe(false);
});
