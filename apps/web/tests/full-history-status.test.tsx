import { cleanup, render, screen, waitFor } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import { CreatorHome } from "../app/creator-home";
import { studioCopy } from "../lib/studio-i18n";
import { workspaceFixture } from "./workspace-fixtures";

afterEach(() => { cleanup(); vi.unstubAllGlobals(); window.history.replaceState(null, "", "/"); });
const reply = (value: unknown) => new Response(JSON.stringify(value), { status: 200 });
it.each([403, 503])("keeps stored own Reels visible when import status returns %s", async status => {
  const fetch = vi.fn(async (url: string) => {
    if (url.endsWith("/status")) return reply(workspaceFixture("connected_no_import"));
    if (url.endsWith("/capabilities")) return reply({ generation: true, processing: false, history: true, import_depths: [10] });
    if (url.endsWith("/history")) return reply({ notes: [], jobs: [] });
    if (url.endsWith("/import-status")) return new Response("{}", { status });
    if (url.includes("/reels?")) return reply({ items: [{ content_id: "11111111-1111-1111-1111-111111111111", caption: "Stored own Reel", published_at: null, analysis_state: "waiting", metrics: { views: { value: "1250", observed_at: "2026-11-09" } } }], total_imported: 1, matching: 1 });
    throw Error(`Unexpected command: ${url}`);
  });
  vi.stubGlobal("fetch", fetch);
  window.history.replaceState(null, "", "#statistics");
  render(<CreatorHome language="en" session={{ user_id: "u", creator_id: "c", display_name: "Creator", csrf_token: "a".repeat(64), expires_at: "2030-01-01" }} />);
  expect(await screen.findByText("Stored own Reel")).toBeTruthy();
  expect(screen.getByText("1,250")).toBeTruthy();
  expect(screen.getByText(studioCopy.en.refreshUnavailable)).toBeTruthy();
  expect(fetch.mock.calls.every(([url]) => !url.endsWith("/import") && !url.endsWith("/analyze"))).toBe(true);
});
it.each(["empty", "partial", "completed"])("reads the %s full-history checkpoint without starting import or AI", async state => {
  const complete = state === "completed", empty = state === "empty", t = studioCopy.en;
  const fetch = vi.fn(async (url: string) => {
    if (url.endsWith("/status")) return reply(workspaceFixture("connected_no_import"));
    if (url.endsWith("/capabilities")) return reply({ generation: true, processing: true, full_history: true, import_depths: [10, 50] });
    if (url.endsWith("/history")) return reply({ notes: [], jobs: [] });
    if (url.endsWith("/import-status")) return reply({ state: empty ? "importing" : state, full_history: true, pages: empty ? 0 : 22, continuation_available: !complete, checkpoint_at: empty ? null : "2026-10-28T10:00:00Z", oldest_found_at: empty ? null : "2020-01-01T10:00:00Z", history_complete: complete });
    if (url.includes("/reels?")) return reply({ items: [], total_imported: empty ? 0 : 72, matching: 0, catalog: { full_history: true, history_complete: complete, has_more: !complete } });
    throw Error(`Unexpected command: ${url}`);
  });
  vi.stubGlobal("fetch", fetch);
  window.history.replaceState(null, "", "#statistics");
  render(<CreatorHome language="en" session={{ user_id: "u", creator_id: "c", display_name: "Creator", csrf_token: "a".repeat(64), expires_at: "2030-01-01" }} />);
  await waitFor(() => expect(screen.getByText(complete ? t.historyComplete : t.historyPartial)).toBeTruthy());
  expect((screen.getByRole("option", { name: t.fullRefresh }) as HTMLOptionElement).disabled).toBe(false);
  expect(screen.getByText(empty ? t.scanningUnknown : complete ? t.noNextPages : t.nextPages)).toBeTruthy();
  expect(screen.getByText(`${t.scanPages}: ${empty ? 0 : 22} · ${t.found}: ${empty ? 0 : 72}`)).toBeTruthy();
  expect(screen.getByText(new RegExp(`^${t.checkpoint}:`))).toBeTruthy();
  expect(fetch.mock.calls.every(([url]) => !url.endsWith("/import") && !url.endsWith("/analyze") && !url.endsWith("/generate"))).toBe(true);
});
