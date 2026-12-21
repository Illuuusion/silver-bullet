import { webcrypto } from "node:crypto";
import { act, cleanup, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { NextRequest } from "next/server";
import { InstagramContractProbeControl } from "../app/instagram-contract-probe";
import { InstagramIdentityStabilityPanel } from "../app/instagram-identity-stability";
import { InstagramConfirmation } from "../app/connect/instagram/callback/confirmation";
import { GET, POST } from "../app/api/auth/[...path]/route";
import { dictionary, Language, languageStorageKey } from "../lib/i18n";
import { probeDictionary } from "../lib/probe-i18n";
import { useLanguage } from "../lib/use-language";
import { loginStateFingerprint } from "../lib/instagram-auth";
import { Diagnostic } from "../lib/identity-stability";

const response = (value: unknown) => new Response(JSON.stringify(value));
const initial: Diagnostic = { current_phase: null, completed_phases: [], evidence: [], pending: false, long_lived_token: "NOT TESTED", refresh: "NOT TESTED" };
const recorded: Diagnostic = {
  ...initial, current_phase: "REPEAT_AUTH", completed_phases: ["INITIAL_AUTH", "REPEAT_AUTH"],
  evidence: [{ phase: "REPEAT_AUTH", successful: true,
    fields: { token_response_user_id: { present: true, json_type: "string" }, profile_id: { present: true, json_type: "number" }, profile_user_id: { present: false, json_type: "null" } },
    comparisons: { token_user_id_equals_profile_id: false, profile_id_same_as_baseline: true, profile_user_id_same_as_baseline: null },
  }],
};
function LanguageControl() {
  const [language, change] = useLanguage();
  return <select aria-label={dictionary(language).language} value={language} onChange={event => change(event.target.value as Language)}><option value="en">EN</option><option value="ru">RU</option></select>;
}
beforeEach(() => {
  vi.stubEnv("NODE_ENV", "development");
  localStorage.setItem(languageStorageKey, "en");
});
afterEach(() => {
  cleanup(); sessionStorage.clear(); localStorage.clear(); vi.unstubAllEnvs(); vi.unstubAllGlobals();
  window.history.replaceState(null, "", "/");
});

it("updates every probe entry, status, evidence and action string immediately RU ↔ EN", async () => {
  vi.stubGlobal("fetch", vi.fn().mockImplementation((url: string) => Promise.resolve(response(url.endsWith("availability") ? { enabled: true } : recorded))));
  render(<><LanguageControl /><InstagramContractProbeControl /></>);
  await screen.findByRole("region", { name: probeDictionary("en").identityTitle });
  for (const locale of ["ru", "en", "ru", "en"] as const) {
    await userEvent.selectOptions(screen.getByRole("combobox", { name: /Language|Язык/ }), locale);
    const t = probeDictionary(locale), other = probeDictionary(locale === "en" ? "ru" : "en");
    expect(screen.getByText(t.notice)).toBeTruthy();
    expect(screen.getByRole("button", { name: t.runContract })).toBeTruthy();
    const panel = within(screen.getByRole("region", { name: t.identityTitle }));
    for (const text of [t.privacy, t.next, t.reconnect, t.selectNext, t.success, t.long, t.refreshStatus, t.equal, t.different, t.unknown, t.fields.profile_id, t.comparisons.profile_id_same_as_baseline]) {
      expect(panel.getAllByText(text).length).toBeGreaterThan(0);
      if (text !== other.fields.profile_id) expect(screen.queryByText(other.privacy)).toBeNull();
    }
    for (const button of [t.advance, t.runIdentity, t.refresh, t.reset]) expect(panel.getByRole("button", { name: button })).toBeTruthy();
    expect(screen.queryByRole("button", { name: other.runContract })).toBeNull();
    expect(localStorage.getItem(languageStorageKey)).toBe(locale);
  }
});

it("requires an explicit advancement before starting and persists only locale, no identities", async () => {
  let status = initial;
  const fetch = vi.fn().mockImplementation((url: string, options?: RequestInit) => {
    if (url.endsWith("advance")) {
      expect(JSON.parse(options?.body as string)).toEqual({ phase: "INITIAL_AUTH" });
      status = { ...initial, current_phase: "INITIAL_AUTH" };
    }
    return Promise.resolve(response(status));
  });
  vi.stubGlobal("fetch", fetch);
  render(<InstagramIdentityStabilityPanel />);
  const t = probeDictionary("en");
  const start = await screen.findByRole("button", { name: t.runIdentity });
  expect((start as HTMLButtonElement).disabled).toBe(true);
  expect(fetch.mock.calls.every(call => call[0].endsWith("status"))).toBe(true);
  await userEvent.click(screen.getByRole("button", { name: t.advance }));
  await waitFor(() => expect((start as HTMLButtonElement).disabled).toBe(false));
  expect(fetch.mock.calls.some(call => call[0].endsWith("start"))).toBe(false);
  expect(sessionStorage.length).toBe(0);
  expect(localStorage.length).toBe(1);
});

it.each(["contract", "identity"])("callback %s confirmation and success respect locale and switch without stale strings", async kind => {
  vi.stubGlobal("crypto", webcrypto);
  localStorage.setItem(languageStorageKey, "ru");
  const key = kind === "contract" ? "instagram-contract-probe" : "instagram-identity-stability";
  sessionStorage.setItem(key, await loginStateFingerprint("x".repeat(43)));
  window.history.replaceState(null, "", "/connect/instagram/callback?state=" + "x".repeat(43) + "&code=private-proof");
  const fetch = vi.fn().mockResolvedValue(response(kind === "contract" ? { status: "CONTRACT_PROBE_RECORDED" } : recorded));
  vi.stubGlobal("fetch", fetch);
  render(<InstagramConfirmation />);
  const ru = probeDictionary("ru"), en = probeDictionary("en");
  const confirmRu = kind === "contract" ? ru.completeContract : ru.identityConfirm;
  await screen.findByRole("button", { name: confirmRu });
  expect(window.location.search).toBe("");
  expect(fetch).not.toHaveBeenCalled();
  expect(sessionStorage.length).toBe(0);
  await userEvent.selectOptions(screen.getByRole("combobox", { name: "Язык" }), "en");
  const confirmEn = kind === "contract" ? en.completeContract : en.identityConfirm;
  await userEvent.click(screen.getByRole("button", { name: confirmEn }));
  const successEn = kind === "contract" ? en.recorded : en.identityRecorded;
  expect(await screen.findByRole("status")).toHaveProperty("textContent", successEn);
  await userEvent.selectOptions(screen.getByRole("combobox", { name: "Language" }), "ru");
  expect(screen.getByRole("status").textContent).toBe(kind === "contract" ? ru.recorded : ru.identityRecorded);
  expect(screen.queryByText(successEn)).toBeNull();
  expect(document.body.textContent).not.toContain("private-proof");
});

it("remount/reload uses selected locale and storage event honors a new preferred locale", async () => {
  localStorage.setItem(languageStorageKey, "ru");
  vi.stubGlobal("fetch", vi.fn().mockImplementation(() => Promise.resolve(response(recorded))));
  const rendered = render(<><LanguageControl /><InstagramIdentityStabilityPanel /></>);
  await screen.findByRole("region", { name: probeDictionary("ru").identityTitle });
  await userEvent.selectOptions(screen.getByRole("combobox", { name: "Язык" }), "en");
  rendered.unmount();
  render(<><LanguageControl /><InstagramIdentityStabilityPanel /></>);
  await screen.findByRole("region", { name: probeDictionary("en").identityTitle });
  act(() => { localStorage.setItem(languageStorageKey, "ru"); window.dispatchEvent(new StorageEvent("storage", { key: languageStorageKey, newValue: "ru" })); });
  expect(screen.getByRole("region", { name: probeDictionary("ru").identityTitle })).toBeTruthy();
  cleanup();
  window.history.replaceState(null, "", "/connect/instagram/callback");
  render(<InstagramConfirmation />);
  await waitFor(() => expect(screen.getByRole("combobox", { name: "Язык" })).toBeTruthy());
});

it.each(["production", "test"])("excludes all diagnostic proxy actions and UI in %s", async mode => {
  vi.stubEnv("NODE_ENV", mode);
  const fetch = vi.fn(); vi.stubGlobal("fetch", fetch);
  render(<InstagramIdentityStabilityPanel />);
  expect(screen.queryByRole("region")).toBeNull();
  for (const endpoint of ["status", "advance", "start", "complete", "reset"]) {
    const path = ["instagram-contract-probe", "identity", endpoint];
    const params = { params: Promise.resolve({ path }) };
    const url = "https://app.test/api/auth/" + path.join("/");
    expect((await GET(new NextRequest(url), params)).status).toBe(404);
    expect((await POST(new NextRequest(url, { method: "POST" }), params)).status).toBe(404);
  }
  expect(fetch).not.toHaveBeenCalled();
});

it("switches immediately when saved EN is readable but saving RU fails", async () => {
  vi.stubGlobal("fetch", vi.fn().mockImplementation(() => Promise.resolve(response(recorded))));
  render(<><LanguageControl /><InstagramIdentityStabilityPanel /></>);
  await screen.findByRole("region", { name: probeDictionary("en").identityTitle });
  const writes = vi.spyOn(Object.getPrototypeOf(localStorage), "setItem").mockImplementation(() => { throw new Error("Storage unavailable"); });
  await userEvent.selectOptions(screen.getByRole("combobox", { name: "Language" }), "ru");
  expect(screen.getByRole("region", { name: probeDictionary("ru").identityTitle })).toBeTruthy();
  expect(localStorage.getItem(languageStorageKey)).toBe("en");
  writes.mockRestore();
  await userEvent.selectOptions(screen.getByRole("combobox", { name: "Язык" }), "en");
});
