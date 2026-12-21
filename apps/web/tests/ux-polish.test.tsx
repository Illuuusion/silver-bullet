import { cleanup, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, expect, it, vi } from "vitest";
import { CreatorHome as ProductCreatorHome } from "../app/creator-home";
import { AppShell } from "../app/app-shell";
import { StudioEditor } from "../app/studio-editor";
import { catalogRefreshState, type CatalogImportStatus } from "../lib/studio";
import { studioCopy } from "../lib/studio-i18n";
import { workspaceFixture } from "./workspace-fixtures";

const session = { user_id: "u", creator_id: "c", display_name: "Creator", csrf_token: "a".repeat(64), expires_at: "2030-01-01" };
function CreatorHome(props: Parameters<typeof ProductCreatorHome>[0]) { return <AppShell language={props.language} authenticated creatorNavigation languageControl={null} controls={null}><ProductCreatorHome {...props} /></AppShell>; }
const reply = (body: unknown) => new Response(JSON.stringify(body));
afterEach(() => { cleanup(); vi.unstubAllGlobals(); window.history.replaceState(null, "", "/"); });

it.each(["ru", "en"] as const)("%s labels primary and sidebar navigation Generation, keeping #studio", async language => {
  const t = studioCopy[language], name = language === "ru" ? "Генерация" : "Generation";
  vi.stubGlobal("fetch", vi.fn(async (url: string) => reply(url.endsWith("/status") ? workspaceFixture("connected_no_import") : url.endsWith("/capabilities") ? { generation: true, processing: true, import_depths: [10] } : url.includes("/reels?") ? { items: [], total_imported: 0 } : url.endsWith("/history") ? { notes: [], jobs: [] } : { state: "idle" })));
  render(<AppShell language={language} authenticated creatorNavigation languageControl={null} controls={null}><ProductCreatorHome language={language} session={session} /></AppShell>);
  const tab = screen.getByRole("link", { name });
  expect(tab.getAttribute("aria-current")).toBe("page");
  expect(screen.getByRole("link", { name }).getAttribute("href")).toBe("#studio");
  await userEvent.click(screen.getByRole("link", { name: t.statistics }));
  await userEvent.click(tab);
  expect(window.location.hash).toBe("#studio");
  expect(screen.queryByRole("button", { name: /^(Studio|Студия)$/ })).toBeNull();
});

it("portals long-title history actions, handles keyboard/outside, and restores confirmation focus", async () => {
  const t = studioCopy.ru, note = { id: "note-1", note: "ОченьДлинноеНазвание".repeat(40), created_at: new Date().toISOString(), version: 1, language: "ru", revisions: [] };
  const fetch = vi.fn(async (url: string) => reply(url.endsWith("/history") ? { notes: [note], jobs: [] } : note));
  vi.stubGlobal("fetch", fetch);
  const user = userEvent.setup(); render(<StudioEditor language="ru" csrf={session.csrf_token} enabled />);
  const trigger = await screen.findByRole("button", { name: t.noteActions });
  const sidebar = screen.getByRole("region", { name: t.history });
  expect(within(sidebar).getByRole("heading", { name: t.historyGroups.today })).toBeTruthy();
  expect(sidebar.querySelector(".studio-note-row details")).toBeNull();
  expect(screen.getByTitle(note.note).textContent).toBe(note.note);
  trigger.focus(); await user.keyboard("{ArrowDown}");
  const menu = screen.getByRole("menu");
  expect(menu.parentElement).toBe(document.body);
  expect(sidebar.contains(menu)).toBe(false);
  expect(document.activeElement).toBe(screen.getByRole("menuitem"));
  await user.keyboard("{End}{ArrowUp}{Home}{Escape}");
  expect(screen.queryByRole("menu")).toBeNull(); expect(document.activeElement).toBe(trigger);
  await user.click(trigger); await user.click(screen.getByRole("textbox", { name: t.prompt }));
  expect(screen.queryByRole("menu")).toBeNull();
  await user.click(trigger); await user.keyboard("{Tab}"); expect(screen.queryByRole("menu")).toBeNull();
  await user.click(trigger); await user.click(screen.getByRole("menuitem", { name: t.delete }));
  expect(document.activeElement).toBe(within(screen.getByRole("dialog")).getByRole("button", { name: t.cancel }));
  await user.keyboard("{Escape}");
  expect(screen.queryByRole("dialog")).toBeNull(); expect(document.activeElement).toBe(trigger);
  expect(fetch.mock.calls.every(([url]) => !url.endsWith("/delete"))).toBe(true);
});

it.each([
  [{ state: "importing" }, "updating"], [{ state: "importing", recovery_available: true }, "stalled"],
  [{ state: "completed", history_complete: true, metrics_available: true }, "updated"],
  [{ state: "completed", history_complete: false, metrics_available: true }, "partial"],
  [{ state: "completed", history_complete: true, metrics_available: true, error: "permission_denied" }, "partial"],
  [{ state: "partial", error: "rate_limited" }, "partial"], [{ state: "failed" }, "failed"],
] as const)("projects persisted refresh outcome %j as %s", (status, expected) => {
  expect(catalogRefreshState(status)).toBe(expected);
});

it.each(["ru", "en"] as const)("%s refreshes a bounded catalog once, preserves selection/filters, and starts no AI", async language => {
  const t = studioCopy[language];
  let status: CatalogImportStatus = { state: "completed", catalog_only: true, continuation_available: true, history_complete: false, metrics_available: true };
  const fetch = vi.fn(async (url: string, options?: RequestInit) => {
    if (url.endsWith("/status")) return reply(workspaceFixture("connected_no_import"));
    if (url.endsWith("/capabilities")) return reply({ generation: true, processing: true, import_depths: [10, 20, 50] });
    if (url.endsWith("/history")) return reply({ notes: [], jobs: [] });
    if (url.endsWith("/import-status")) return reply(status);
    if (url.endsWith("/import")) { status = { ...status, state: "importing" }; return reply(status); }
    if (url.includes("/reels?")) return reply({ items: new URL(url, "http://local").searchParams.get("sort") === "views" ? [] : [{ content_id: "reel-1", caption: "Selected fixture", analysis_state: "waiting", metrics: {} }], total_imported: 1, matching: 1, downloaded: 0, profiles: 0, completed: 0, catalog: { history_complete: false, metrics_updated_at: "2026-10-26T10:00:00Z", catalog_updated_at: "2026-10-27T11:00:00Z", metrics_available: true } });
    throw Error(`Unexpected request ${options?.method} ${url}`);
  });
  vi.stubGlobal("fetch", fetch);
  const user = userEvent.setup(); render(<CreatorHome language={language} session={session} />);
  await user.click(screen.getByRole("link", { name: t.statistics }));
  await user.click(await screen.findByRole("checkbox", { name: "Selected fixture" }));
  await user.selectOptions(screen.getByRole("combobox", { name: t.sort }), "views");
  await waitFor(() => expect(screen.queryByRole("checkbox", { name: "Selected fixture" })).toBeNull());
  // The contextual action stays available even when filters hide every selected Reel.
  await user.click(screen.getByRole("button", { name: `${t.analyze} (1)` }));
  expect(within(screen.getByRole("dialog")).getByText("Selected fixture")).toBeTruthy();
  await user.click(within(screen.getByRole("dialog")).getByRole("button", { name: t.cancel }));
  await user.click(screen.getByRole("button", { name: t.refreshCatalog }));
  await waitFor(() => expect(fetch.mock.calls.filter(([url]) => url.endsWith("/import"))).toHaveLength(1));
  const command = fetch.mock.calls.find(([url]) => url.endsWith("/import"))![1]!;
  expect(JSON.parse(command.body as string)).toEqual({ max_items: 50, catalog_only: true });
  expect(command.headers).toMatchObject({ "X-CSRF-Token": session.csrf_token });
  await waitFor(() => expect(screen.getByText(`${t.finding} · ${t.updatingMetrics}…`)).toBeTruthy());
  expect((screen.getByRole("button", { name: t.refreshCatalog }) as HTMLButtonElement).disabled).toBe(true);
  await user.click(screen.getByRole("link", { name: t.studio })); await user.click(screen.getByRole("link", { name: t.statistics }));
  expect((screen.getByRole("combobox", { name: t.sort }) as HTMLSelectElement).value).toBe("views");
  expect(screen.getByRole("button", { name: `${t.analyze} (1)` })).toBeTruthy();
  expect(fetch.mock.calls.some(([url]) => /\/(analyze|generate|metrics\/sync)$/.test(url))).toBe(false);
});

it("does not claim a completed refresh after a lost command response or replay it automatically", async () => {
  const t = studioCopy.en;
  const fetch = vi.fn(async (url: string) => {
    if (url.endsWith("/status")) return reply(workspaceFixture("connected_no_import"));
    if (url.endsWith("/capabilities")) return reply({ generation: true, processing: true, import_depths: [10] });
    if (url.endsWith("/history")) return reply({ notes: [], jobs: [] });
    if (url.endsWith("/import-status")) return reply({ import_id: "old", state: "completed", history_complete: true, metrics_available: true });
    if (url.includes("/reels?")) return reply({ items: [], total_imported: 0 });
    if (url.endsWith("/import")) throw Error("Lost response");
    throw Error(`Unexpected ${url}`);
  });
  vi.stubGlobal("fetch", fetch); render(<CreatorHome language="en" session={session} />);
  await userEvent.click(screen.getByRole("link", { name: t.statistics }));
  await userEvent.click(await screen.findByRole("button", { name: t.refreshCatalog }));
  await screen.findByText(t.refreshUnknown);
  await waitFor(() => expect(fetch.mock.calls.filter(([url]) => url.endsWith("/import-status")).length).toBeGreaterThan(2));
  expect(screen.getByText(t.refreshUnknown)).toBeTruthy();
  expect(screen.queryByText(t.updated, { exact: true })).toBeNull();
  expect(fetch.mock.calls.filter(([url]) => url.endsWith("/import"))).toHaveLength(1);
});

it("observes an active job from another tab without starting a competing import", async () => {
  const t = studioCopy.en;
  let active = false;
  const fetch = vi.fn(async (url: string) => {
    if (url.endsWith("/status")) return reply(workspaceFixture("connected_no_import"));
    if (url.endsWith("/capabilities")) return reply({ generation: true, processing: true, import_depths: [10] });
    if (url.endsWith("/history")) return reply({ notes: [], jobs: [] });
    if (url.endsWith("/import-status")) return reply({ state: active ? "importing" : "idle" });
    if (url.includes("/reels?")) return reply({ items: [], total_imported: 0 });
    throw Error(`Unexpected ${url}`);
  });
  vi.stubGlobal("fetch", fetch); render(<CreatorHome language="en" session={session} />);
  await userEvent.click(screen.getByRole("link", { name: t.statistics }));
  const button = await screen.findByRole("button", { name: t.refreshCatalog });
  active = true; await userEvent.click(button);
  await screen.findByText(`${t.finding} · ${t.updatingMetrics}…`);
  expect(fetch.mock.calls.some(([url]) => url.endsWith("/import"))).toBe(false);
});
