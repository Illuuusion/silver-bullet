import { afterEach, expect, it, vi } from "vitest";
import { cleanup, render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import Home from "../app/page";
import { InstagramConfirmation } from "../app/connect/instagram/callback/confirmation";
import { instagramAuthDictionary } from "../lib/instagram-auth-i18n";
import { languageStorageKey } from "../lib/i18n";
afterEach(() => { cleanup(); vi.unstubAllGlobals(); vi.unstubAllEnvs(); localStorage.clear(); window.history.replaceState(null, "", "/"); });
it.each(["en", "ru"] as const)("public onboarding is Instagram only in %s", async language => {
  vi.stubEnv("NEXT_PUBLIC_EMAIL_AUTH_RECOVERY_ENABLED", "false");
  localStorage.setItem(languageStorageKey, language);
  vi.stubGlobal("fetch", vi.fn().mockImplementation((url: string) => Promise.resolve(
    new Response(JSON.stringify(url.endsWith("availability") ? { enabled: true } : {}), { status: url.endsWith("session") ? 401 : 200 })
  )));
  render(<Home />);
  expect(await screen.findByRole("button", { name: instagramAuthDictionary(language).continue })).toBeTruthy();
  expect(screen.queryByRole("textbox")).toBeNull();
  expect(screen.queryByText(/email|почт|diagnostic|диагностик/i)).toBeNull();
  const other = language === "en" ? "ru" : "en";
  await userEvent.selectOptions(screen.getByRole("combobox"), other);
  expect(await screen.findByRole("button", { name: instagramAuthDictionary(other).continue })).toBeTruthy();
  expect(screen.queryByText(instagramAuthDictionary(language).help)).toBeNull();
});
it.each(["access_denied", "user_cancelled"])("localizes safe callback failure %s", async error => {
  window.history.replaceState(null, "", `/connect/instagram/callback?error=${error}`);
  const fetch = vi.fn(); vi.stubGlobal("fetch", fetch);
  localStorage.setItem(languageStorageKey, "en");
  render(<InstagramConfirmation />);
  const key = error === "access_denied" ? "oauth_denied" : "oauth_cancelled";
  expect(await screen.findByText(instagramAuthDictionary("en").errors[key])).toBeTruthy();
  await userEvent.selectOptions(screen.getByRole("combobox"), "ru");
  expect(await screen.findByText(instagramAuthDictionary("ru").errors[key])).toBeTruthy();
  expect(window.location.search).toBe(""); expect(fetch).not.toHaveBeenCalled();
});

it.each(["en", "ru"] as const)("known incomplete account is visible without an import action in %s", async language => {
  const { WorkspaceOverview } = await import("../app/creator-workspace");
  const { workspaceFixture } = await import("./workspace-fixtures");
  const { instagramDictionary } = await import("../lib/instagram-i18n");
  const fixture = workspaceFixture("requires_credential_upgrade");
  fixture.connection.state = "requires_credential_upgrade";
  fixture.connection.insights_access = false;
  render(<WorkspaceOverview workspace={fixture} language={language} pending={false} attemptError={null} onConnect={vi.fn()} onImport={vi.fn()} onDisconnect={vi.fn()} />);
  expect(screen.getByText(instagramDictionary(language).requires_credential_upgrade)).toBeTruthy();
  expect(screen.queryByRole("button", { name: instagramDictionary(language).importContent })).toBeNull();
});

it.each(["en", "ru"] as const)("preparation and retry states are localized and import stays unavailable in %s", async language => {
  const { WorkspaceOverview } = await import("../app/creator-workspace");
  const { workspaceFixture } = await import("./workspace-fixtures");
  const { workspaceDictionary } = await import("../lib/workspace-i18n");
  const { instagramDictionary } = await import("../lib/instagram-i18n");
  for (const state of ["upgrading", "upgrade_retry"] as const) {
    const fixture = workspaceFixture(state);
    fixture.connection.state = state;
    const view = render(<WorkspaceOverview workspace={fixture} language={language} pending={false} attemptError={null} onConnect={vi.fn()} onImport={vi.fn()} onDisconnect={vi.fn()} />);
    expect(screen.getByRole("heading", { name: workspaceDictionary(language)[state] })).toBeTruthy();
    expect(screen.queryByRole("button", { name: instagramDictionary(language).importContent })).toBeNull();
    expect(screen.queryByRole("button", { name: instagramDictionary(language).reconnect })).toBeNull();
    view.unmount();
  }
});
