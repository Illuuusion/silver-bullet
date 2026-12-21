import { act, cleanup, render, screen, waitFor } from "@testing-library/react";
import { webcrypto } from "node:crypto";
import userEvent from "@testing-library/user-event";
import { afterEach, expect, it, vi } from "vitest";
import { renderToString } from "react-dom/server";
import { hydrateRoot } from "react-dom/client";
import Home from "../app/page";
import { LocaleProvider } from "../app/locale-provider";
import { InstagramConfirmation } from "../app/connect/instagram/callback/confirmation";
import { useLanguage } from "../lib/use-language";
import { createLocaleStore, languageCookie, explicitLanguageKey } from "../lib/locale-store";
import { dictionary, languageStorageKey, type Language } from "../lib/i18n";
import { instagramDictionary } from "../lib/instagram-i18n";
import { instagramAuthDictionary } from "../lib/instagram-auth-i18n";
import { authDictionary } from "../lib/auth-i18n";
import { workspaceDictionary } from "../lib/workspace-i18n";
import { workspaceFixture } from "./workspace-fixtures";
import * as instagramAuth from "../lib/instagram-auth";
import { studioCopy } from "../lib/studio-i18n";
vi.mock("../lib/drafts", async importOriginal => ({ ...(await importOriginal<typeof import("../lib/drafts")>()), draftApi: vi.fn().mockResolvedValue([]) }));

const session = { user_id: "test-user", creator_id: "test-creator", display_name: "Tester", csrf_token: "test-csrf", expires_at: "2030-01-01" };
const profile = { display_name: "Tester", preferred_language: "ru" as Language, onboarding_completed_at: "2026-01-01" };
const response = (value: unknown, status = 200) => new Response(JSON.stringify(value), { status });
afterEach(() => {
  cleanup(); vi.restoreAllMocks(); vi.unstubAllGlobals(); localStorage.clear(); sessionStorage.clear();
  document.cookie = `${languageCookie}=; Path=/; Max-Age=0`;
  window.history.replaceState(null, "", "/");
});
function Reader() { const [language] = useLanguage(); return <p data-testid="reader">{dictionary(language).home}</p>; }
it.each(["ru", "en"] as const)("%s login, callback, onboarding and workspace share the explicit preference", async language => {
  let signedIn = false, completed = false;
  const fetch = vi.fn().mockImplementation((url: string, options?: RequestInit) => {
    if (url.endsWith("instagram/complete")) { signedIn = true; return Promise.resolve(response({ authenticated: true })); }
    if (url.endsWith("accounts")) return Promise.resolve(Response.json({ active_account_id: null, accounts: [] }));
    if (url.endsWith("session")) return Promise.resolve(response(signedIn ? session : {}, signedIn ? 200 : 401));
    if (url.endsWith("onboarding")) {
      if (options?.method === "POST") { completed = true; expect(JSON.parse(options.body as string).preferred_language).toBe(language); }
      return Promise.resolve(response({ ...profile, preferred_language: language === "ru" ? "en" : "ru", onboarding_completed_at: completed ? profile.onboarding_completed_at : null }));
    }
    if (url.endsWith("workspace/status")) return Promise.resolve(response(workspaceFixture("requires_credential_upgrade")));
    return Promise.resolve(response({ enabled: true }));
  });
  vi.stubGlobal("fetch", fetch);
  const tree = (page: React.ReactNode) => <LocaleProvider initialLanguage="en">{page}<Reader /></LocaleProvider>;
  const view = render(tree(<Home />));
  await screen.findByRole("button", { name: instagramAuthDictionary("en").continue });
  await userEvent.selectOptions(screen.getByRole("combobox"), language);
  vi.stubGlobal("crypto", webcrypto);
  const opened = vi.spyOn(instagramAuth, "openWorkspace").mockImplementation(() => {});
  const state = "x".repeat(43);
  sessionStorage.setItem("instagram-login", await instagramAuth.loginStateFingerprint(state));
  window.history.replaceState(null, "", `/connect/instagram/callback?state=${state}&code=test-proof`);
  view.rerender(tree(<InstagramConfirmation />));
  const confirm = await screen.findByRole("button", { name: instagramAuthDictionary(language).complete });
  await userEvent.click(confirm);
  await waitFor(() => expect(opened).toHaveBeenCalledOnce());
  expect(screen.getByTestId("reader").textContent).toBe(dictionary(language).home);
  // A full OAuth document navigation restores explicit intent as well.
  view.unmount(); signedIn = true;
  const home = render(tree(<Home />));
  await screen.findByRole("heading", { name: authDictionary(language).onboarding });
  await userEvent.type(screen.getByRole("textbox"), "Tester");
  await userEvent.click(screen.getByRole("button", { name: authDictionary(language).save }));
  await userEvent.click(await screen.findByRole("link", { name: studioCopy[language].statistics }));
  await screen.findByRole("heading", { name: workspaceDictionary(language).requires_credential_upgrade });
  expect(screen.getByTestId("reader").textContent).toBe(dictionary(language).home);
  home.rerender(tree(<><Home /><Reader /></>));
  expect(document.documentElement.lang).toBe(language);
});
it("respects authenticated preference unless a user explicitly selects another language", async () => {
  localStorage.setItem(languageStorageKey, "en");
  const store = createLocaleStore("en");
  store.authenticate(session, { ...profile });
  expect(store.snapshot()).toBe("ru");
  vi.stubGlobal("fetch", vi.fn().mockResolvedValue(response({})));
  store.change("en");
  store.authenticate(session, { ...profile });
  expect(store.snapshot()).toBe("en");
  await waitFor(() => expect(fetch).toHaveBeenCalled());
});
it("updates the whole workspace shell, preserves EN on navigation and reload, then persists RU", async () => {
  const fetch = vi.fn().mockImplementation((url: string) => Promise.resolve(response(url.endsWith("accounts") ? { active_account_id: null, accounts: [] } : url.endsWith("session") ? session : url.endsWith("onboarding") ? profile : workspaceFixture("requires_credential_upgrade"))));
  vi.stubGlobal("fetch", fetch);
  const tree = (page: React.ReactNode) => <LocaleProvider initialLanguage="ru">{page}<Reader /></LocaleProvider>;
  const view = render(tree(<Home />));
  await userEvent.click(await screen.findByRole("link", { name: studioCopy.ru.statistics }));
  await screen.findByRole("heading", { name: workspaceDictionary("ru").requires_credential_upgrade });
  await userEvent.selectOptions(screen.getByRole("combobox", { name: dictionary("ru").language }), "en");
  expect(screen.getByTestId("reader").textContent).toBe("Home");
  expect(screen.getByRole("navigation", { name: dictionary("en").navigation }).getAttribute("aria-label")).toBe(dictionary("en").navigation);
  view.rerender(tree(<InstagramConfirmation />));
  await screen.findByRole("combobox", { name: "Language" });
  view.unmount();
  render(tree(<Home />));
  await userEvent.click(await screen.findByRole("link", { name: studioCopy.en.statistics }));
  await screen.findByRole("heading", { name: workspaceDictionary("en").requires_credential_upgrade });
  await userEvent.selectOptions(screen.getByRole("combobox", { name: dictionary("en").language }), "ru");
  await waitFor(() => expect(fetch.mock.calls.some(call => call[0].endsWith("onboarding") && (call[1] as RequestInit | undefined)?.body?.toString().includes('"preferred_language":"ru"'))).toBe(true));
  expect(localStorage.getItem(languageStorageKey)).toBe("ru");
  expect(document.cookie).toContain(`${languageCookie}=ru`);
});
it("persistence and browser write failures never revert the in-memory choice", async () => {
  const fetch = vi.fn().mockRejectedValue(new Error("Unavailable")); vi.stubGlobal("fetch", fetch);
  const store = createLocaleStore("ru"); store.authenticate(session, { ...profile });
  vi.spyOn(Storage.prototype, "setItem").mockImplementation(() => { throw new Error("Unavailable"); });
  store.change("en");
  await waitFor(() => expect(fetch).toHaveBeenCalled());
  expect(store.snapshot()).toBe("en");
  store.authenticate(session, { ...profile });
  expect(store.snapshot()).toBe("en");
});
it("serializes rapid changes including returning to the initially persisted locale", async () => {
  const fetch = vi.fn().mockResolvedValue(response({})); vi.stubGlobal("fetch", fetch);
  const store = createLocaleStore("ru"); store.authenticate(session, { ...profile });
  store.change("en"); store.change("ru");
  await waitFor(() => expect(fetch).toHaveBeenCalledTimes(2));
  expect(fetch.mock.calls.map(call => JSON.parse(call[1].body).preferred_language)).toEqual(["en", "ru"]);
});
it("logout and returning login preserve the explicit browser preference", () => {
  vi.stubGlobal("fetch", vi.fn().mockResolvedValue(response({})));
  const store = createLocaleStore("ru"); store.authenticate(session, { ...profile }); store.change("en");
  store.authenticate(null);
  expect(store.snapshot()).toBe("en");
  const reloaded = createLocaleStore("en"); reloaded.authenticate(session, { ...profile });
  expect(reloaded.snapshot()).toBe("en");
  expect(sessionStorage.getItem(explicitLanguageKey)).toBe("en");
});
it.each(["ru", "en"] as const)("server markup and hydration agree with persisted %s cookie", async language => {
  document.cookie = `${languageCookie}=${language}; Path=/`;
  const tree = <LocaleProvider initialLanguage={language}><Reader /></LocaleProvider>;
  const container = document.createElement("div"); document.body.append(container);
  container.innerHTML = renderToString(tree);
  expect(container.textContent).toBe(dictionary(language).home);
  const errors: unknown[] = [];
  let root: ReturnType<typeof hydrateRoot>;
  await act(async () => { root = hydrateRoot(container, tree, { onRecoverableError: error => errors.push(error) }); });
  expect(container.textContent).toBe(dictionary(language).home); expect(errors).toEqual([]);
  await act(async () => root.unmount()); container.remove();
});
it.each(["en", "ru"] as const)("preparing workspace advances by automatic read-only polling in %s", async language => {
  const { CreatorWorkspace } = await import("../app/creator-workspace");
  const preparing = workspaceFixture("requires_credential_upgrade");
  preparing.connection.state = "requires_credential_upgrade";
  preparing.poll_after_seconds = 10;
  const fetch = vi.fn().mockResolvedValueOnce(response(preparing))
    .mockResolvedValue(response(workspaceFixture("connected_no_import")));
  vi.stubGlobal("fetch", fetch);
  vi.useFakeTimers();
  await act(async () => { render(<CreatorWorkspace session={session} language={language} />); });
  const t = workspaceDictionary(language);
  expect(screen.getByRole("heading", { name: t.requires_credential_upgrade })).toBeTruthy();
  expect(screen.queryByRole("button", { name: t.refreshStatus })).toBeNull();
  expect(screen.queryByRole("button", { name: instagramDictionary(language).importContent })).toBeNull();
  try {
    await act(async () => { await vi.advanceTimersByTimeAsync(10000); });
    expect(screen.getByRole("heading", { name: t.connected_no_import })).toBeTruthy();
    expect(fetch.mock.calls.length).toBe(2);
    expect(fetch.mock.calls.every(call => call[0] === "/api/workspace/status")).toBe(true);
    expect(fetch.mock.calls.every(call => !(call[1] as RequestInit).method || (call[1] as RequestInit).method === "GET")).toBe(true);
  } finally { vi.useRealTimers(); }
});
it("honors saved authenticated language even before onboarding completion", () => {
  localStorage.setItem(languageStorageKey, "en");
  const store = createLocaleStore("en");
  store.authenticate(session, { ...profile, onboarding_completed_at: null });
  expect(store.snapshot()).toBe("ru");
});
it("existing-session callback respects saved language without replacing explicit intent", async () => {
  window.history.replaceState(null, "", "/connect/instagram/callback?state=" + "x".repeat(43) + "&code=test-proof");
  vi.stubGlobal("fetch", vi.fn().mockImplementation((url: string) => Promise.resolve(response(url.endsWith("session") ? session : profile))));
  render(<LocaleProvider initialLanguage="en"><InstagramConfirmation /><Reader /></LocaleProvider>);
  await screen.findByRole("combobox", { name: "Язык" });
  expect(screen.getByTestId("reader").textContent).toBe(dictionary("ru").home);
  await userEvent.selectOptions(screen.getByRole("combobox"), "en");
  expect(screen.getByTestId("reader").textContent).toBe(dictionary("en").home);
});
it("a stale onboarding response cannot drop the final preference write", async () => {
  let finish: (value: Response) => void = () => {};
  const fetch = vi.fn().mockImplementationOnce(() => new Promise<Response>(resolve => { finish = resolve; }))
    .mockResolvedValue(response({}));
  vi.stubGlobal("fetch", fetch);
  const store = createLocaleStore("ru"); store.authenticate(session, { ...profile });
  store.change("en");
  await waitFor(() => expect(fetch).toHaveBeenCalledTimes(1));
  store.change("ru"); store.authenticate(session, { ...profile });
  finish(response({}));
  await waitFor(() => expect(fetch).toHaveBeenCalledTimes(2));
  expect(JSON.parse(fetch.mock.calls[1][1].body).preferred_language).toBe("ru");
  expect(store.snapshot()).toBe("ru");
});
