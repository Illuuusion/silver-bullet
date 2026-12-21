import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, expect, it, vi } from "vitest";
import { AccountWorkspace, type ConnectedAccount } from "../app/account-center";
import { AppShell } from "../app/app-shell";
import { studioCopy } from "../lib/studio-i18n";
import { workspaceFixture } from "./workspace-fixtures";

const a = "11111111-1111-1111-1111-111111111111", b = "22222222-2222-2222-2222-222222222222";
const session = { user_id: "u", creator_id: "c", display_name: "Creator", csrf_token: "a".repeat(64), expires_at: "2030-01-01" };
const accounts: ConnectedAccount[] = [a, b].map((id, index) => ({ social_account_id: id, connection_id: id, platform: "instagram", username: index ? "beta" : "alpha", state: "connected", avatar_url: null, last_sync_at: null, reconnect_required: false }));
afterEach(() => { cleanup(); vi.unstubAllGlobals(); window.history.replaceState(null, "", "/"); });

it("uses initials without requesting a provider avatar URL", async () => {
  vi.stubGlobal("fetch", vi.fn(async (url: string) => {
    if (url === "/api/workspace/accounts") return Response.json({ active_account_id: a, accounts: accounts.map(account => ({ ...account, avatar_url: "https://cdn.example/private.jpg" })) });
    if (url.endsWith("/capabilities")) return Response.json({ read_only: true, generation: false, processing: false, import_depths: [10] });
    return Response.json(workspaceFixture("connected_no_import"));
  }));
  render(<AccountWorkspace session={session} language="ru" realPilot />);
  const trigger = screen.getByRole("button", { name: "Переключить аккаунт" });
  await within(trigger).findByText("AL");
  expect(trigger.querySelector("img")).toBeNull();
});

it.each(["ru", "en"] as const)("%s shows provider avatars, falls back on failure, and dismisses the switcher accessibly", async language => {
  vi.stubGlobal("fetch", vi.fn(async (url: string) => {
    if (url === "/api/workspace/accounts") return Response.json({ active_account_id: a, accounts: accounts.map(account => ({ ...account, avatar_url: `/api/workspace/accounts/${account.social_account_id}/avatar` })) });
    if (url.endsWith("/capabilities")) return Response.json({ generation: false, processing: false, import_depths: [10] });
    return Response.json(workspaceFixture("connected_no_import"));
  }));
  const user = userEvent.setup();
  render(<><AccountWorkspace session={session} language={language} realPilot /><button>Outside</button></>);
  const trigger = screen.getByRole("button", { name: language === "ru" ? "Переключить аккаунт" : "Switch account" });
  await waitFor(() => expect(trigger.querySelector("img")?.getAttribute("src")).toBe(`http://localhost:3000/api/workspace/accounts/${a}/avatar`));
  fireEvent.error(trigger.querySelector("img")!);
  expect(within(trigger).getByText("AL")).toBeTruthy();
  expect(within(trigger).getByText(language === "ru" ? "Подключён" : "Connected")).toBeTruthy();
  await user.click(trigger);
  expect(trigger.getAttribute("aria-expanded")).toBe("true");
  const options = screen.getByRole("group", { name: trigger.getAttribute("aria-label")! });
  expect(trigger.getAttribute("aria-controls")).toBe(options.id);
  await user.tab();
  await user.keyboard("{Escape}");
  expect(trigger.getAttribute("aria-expanded")).toBe("false");
  expect(document.activeElement).toBe(trigger);
  await user.click(trigger);
  await user.click(screen.getByRole("button", { name: "Outside" }));
  expect(trigger.getAttribute("aria-expanded")).toBe("false");
});

it.each(["ru", "en"] as const)("%s switches account scope, keeps pending results in A, and restores the server preference", async language => {
  let selected = a, release: (() => void) | undefined;
  const writes: { account: string | undefined; path: string }[] = [];
  const fetch = vi.fn(async (url: string, options?: RequestInit) => {
    const path = url.split("?")[0], account = (options?.headers as Record<string, string>)?.["X-Social-Account-Id"];
    if (path === "/api/workspace/accounts") return Response.json({ active_account_id: selected, accounts });
    if (path.endsWith("/select")) { selected = path.includes(b) ? b : a; return Response.json({ social_account_id: selected }); }
    if (path.endsWith("/status")) return Response.json({ ...workspaceFixture("connected_no_import"), connection: { state: "connected", social_account_id: account, connection_id: account, username: account === b ? "beta" : "alpha", insights_access: true } });
    if (path.endsWith("/capabilities")) return Response.json({ generation: true, processing: true, import_depths: [10] });
    if (path.endsWith("/history")) return Response.json({ notes: [{ id: account, note: account === b ? "Note B" : "Note A", language, version: 1, created_at: "2026-10-28", revisions: [] }], jobs: [] });
    if (path.includes("/studio/notes/") && !options?.method?.includes("POST")) return Response.json({ id: account, note: account === b ? "Note B" : "Note A", language, version: 1, created_at: "2026-10-28", revisions: [] });
    if (path.endsWith("/reels")) return Response.json({ items: [], total_imported: 0, incomplete: 0, completed: 0 });
    if (path.endsWith("/import-status")) return Response.json({ state: "idle" });
    if (path.endsWith("/generate")) { writes.push({ account, path }); await new Promise<void>(resolve => { release = resolve; }); return Response.json({ id: "job-a", target_id: a, kind: "script", state: "queued" }); }
    if (path.endsWith("/save")) { writes.push({ account, path }); return Response.json({ id: account, social_account_id: account, ...JSON.parse(options!.body as string), version: 2, created_at: "2026-10-28" }); }
    throw Error(`Unexpected ${url}`);
  });
  vi.stubGlobal("fetch", fetch);
  const user = userEvent.setup();
  const tree = () => <AppShell language={language} authenticated creatorNavigation languageControl={null} controls={null}><AccountWorkspace session={session} language={language} realPilot /></AppShell>;
  const view = render(tree());
  await user.click(await screen.findByRole("button", { name: "Note A" }));
  await user.type(screen.getByRole("textbox", { name: studioCopy[language].prompt }), " edited");
  await user.click(screen.getByRole("button", { name: language === "ru" ? "Переключить аккаунт" : "Switch account" }));
  await user.click(screen.getByRole("button", { name: /@beta/ }));
  await screen.findByRole("button", { name: "Note B" });
  expect(screen.queryByRole("button", { name: "Note A" })).toBeNull();
  expect(writes[0]).toMatchObject({ account: a, path: `/api/workspace/studio/notes/${a}/save` });
  await user.click(screen.getByRole("button", { name: language === "ru" ? "Переключить аккаунт" : "Switch account" }));
  await user.click(screen.getByRole("button", { name: /@alpha/ }));
  await user.click(await screen.findByRole("button", { name: "Note A" }));
  await user.click(screen.getByRole("button", { name: studioCopy[language].create }));
  await waitFor(() => expect(release).toBeTypeOf("function"));
  // A command still crossing HTTP must settle before a switch can discard its UI.
  await act(async () => { release?.(); });
  await user.click(screen.getByRole("button", { name: language === "ru" ? "Переключить аккаунт" : "Switch account" }));
  await user.click(screen.getByRole("button", { name: /@beta/ }));
  await screen.findByRole("button", { name: "Note B" });
  expect(writes.at(-1)?.account).toBe(a);
  view.unmount(); render(tree());
  await screen.findByRole("button", { name: "Note B" });
  expect(screen.queryByRole("button", { name: "Note A" })).toBeNull();
});

it("shows disconnect consequences and sends only the selected connection ID", async () => {
  const calls: string[] = [];
  vi.stubGlobal("fetch", vi.fn(async (url: string) => {
    calls.push(url);
    if (url === "/api/workspace/accounts") return Response.json({ active_account_id: a, accounts });
    if (url.endsWith("/disconnect")) return Response.json({ state: "disconnected" });
    if (url.endsWith("capabilities")) return Response.json({ generation: false, processing: false, import_depths: [10] });
    return Response.json({ ...workspaceFixture("connected_no_import"), connection: { social_account_id: a, state: "connected", connection_id: a } });
  }));
  const user = userEvent.setup();
  render(<AccountWorkspace session={session} language="ru" realPilot />);
  await user.click(await screen.findByRole("button", { name: "Переключить аккаунт" }));
  await user.click(screen.getByRole("button", { name: "Центр аккаунтов" }));
  const beta = screen.getByRole("heading", { name: "@beta" }).closest("article")!;
  await user.click(within(beta).getByRole("button", { name: "Отключить аккаунт" }));
  const dialog = screen.getByRole("dialog");
  expect(within(dialog).getByText(/История публикаций, заметки и сценарии сохранятся/)).toBeTruthy();
  expect(calls.some(path => path.endsWith("disconnect"))).toBe(false);
  await user.click(within(dialog).getByRole("button", { name: "Отключить аккаунт" }));
  await waitFor(() => expect(calls).toContain(`/api/instagram/${b}/disconnect`));
  expect(calls).not.toContain(`/api/instagram/${a}/disconnect`);
});

it("ignores a late history response from the previous account", async () => {
  let release: (() => void) | undefined;
  vi.stubGlobal("fetch", vi.fn(async (url: string, options?: RequestInit) => {
    const account = (options?.headers as Record<string, string>)?.["X-Social-Account-Id"];
    if (url === "/api/workspace/accounts") return Response.json({ active_account_id: a, accounts });
    if (url.endsWith("/select")) return Response.json({ social_account_id: b });
    if (url.endsWith("/history")) {
      if (account === a) await new Promise<void>(resolve => { release = resolve; });
      return Response.json({ notes: [{ id: account, note: account === a ? "Late A" : "Current B", language: "en", version: 1, created_at: "2026-10-28", revisions: [] }], jobs: [] });
    }
    if (url.endsWith("/capabilities")) return Response.json({ generation: true, processing: true, import_depths: [10] });
    if (url.split("?")[0].endsWith("/reels")) return Response.json({ items: [], total_imported: 0, incomplete: 0, completed: 0 });
    return Response.json(workspaceFixture("connected_no_import"));
  }));
  const user = userEvent.setup();
  render(<AccountWorkspace session={session} language="en" realPilot />);
  await waitFor(() => expect(release).toBeTypeOf("function"));
  await user.click(screen.getByRole("button", { name: "Switch account" }));
  await user.click(screen.getByRole("button", { name: /@beta/ }));
  await screen.findByRole("button", { name: "Current B" });
  await act(async () => { release?.(); });
  expect(screen.queryByRole("button", { name: "Late A" })).toBeNull();
  expect(screen.getByRole("button", { name: "Current B" })).toBeTruthy();
});

it.each(["ru", "en"] as const)("%s keeps each avatar through A/B switching, account center and reload", async language => {
  let selected = a;
  vi.stubGlobal("fetch", vi.fn(async (url: string) => {
    if (url === "/api/workspace/accounts") return Response.json({ active_account_id: selected, accounts: accounts.map(account => ({ ...account, avatar_url: `/api/workspace/accounts/${account.social_account_id}/avatar` })) });
    if (url.endsWith("/select")) { selected = url.includes(b) ? b : a; return Response.json({ social_account_id: selected }); }
    if (url.endsWith("/capabilities")) return Response.json({ generation: false, processing: false, import_depths: [10] });
    return Response.json(workspaceFixture("connected_no_import"));
  }));
  const user = userEvent.setup(), label = language === "ru" ? "Переключить аккаунт" : "Switch account";
  const tree = () => <AccountWorkspace session={session} language={language} realPilot />;
  const view = render(tree());
  const photo = (id: string) => `http://localhost:3000/api/workspace/accounts/${id}/avatar`;
  await waitFor(() => expect(screen.getByRole("button", { name: label }).querySelector("img")?.src).toBe(photo(a)));
  await user.click(screen.getByRole("button", { name: label }));
  expect(screen.getByRole("button", { name: /@beta/ }).querySelector("img")?.src).toBe(photo(b));
  await user.click(screen.getByRole("button", { name: /@beta/ }));
  expect(screen.getByRole("button", { name: label }).querySelector("img")?.src).toBe(photo(b));
  await user.click(screen.getByRole("button", { name: label }));
  await user.click(screen.getByRole("button", { name: /@alpha/ }));
  expect(screen.getByRole("button", { name: label }).querySelector("img")?.src).toBe(photo(a));
  await user.click(screen.getByRole("button", { name: label }));
  await user.click(screen.getByRole("button", { name: language === "ru" ? "Центр аккаунтов" : "Account center" }));
  for (const [id, name] of [[a, "@alpha"], [b, "@beta"]]) expect(screen.getByRole("heading", { name }).closest("article")?.querySelector("img")?.src).toBe(photo(id));
  view.unmount(); render(tree());
  await waitFor(() => expect(screen.getByRole("button", { name: label }).querySelector("img")?.src).toBe(photo(a)));
});
