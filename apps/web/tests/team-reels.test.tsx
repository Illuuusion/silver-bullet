import { cleanup, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, expect, it, vi } from "vitest";
import { CreatorHome } from "../app/creator-home";
import { workspaceFixture } from "./workspace-fixtures";

afterEach(() => { cleanup(); vi.unstubAllGlobals(); window.history.replaceState(null, "", "/"); });

it("team statistics imports only by click and analyzes one selected Reel without media consent", async () => {
  window.location.hash = "#statistics";
  const workspace = workspaceFixture("connected_no_import");
  const account = workspace.connection.social_account_id!;
  const id = "11111111-1111-4111-8111-111111111111";
  const reply = (body: unknown) => new Response(JSON.stringify(body));
  const fetch = vi.fn(async (url: string, options?: RequestInit) => {
    if (url.endsWith("/capabilities")) return reply({ history: true, generation: true, processing: false, metrics_analysis: true, import_depths: [10, 20], full_history: false });
    if (url.endsWith("/import-status")) return reply({ state: "idle" });
    if (url.endsWith("/status")) return reply(workspace);
    if (url.includes("/reels?")) return reply({ items: [{ content_id: id, caption: "Мой Reel", published_at: null, metrics: { views: null }, analysis_state: "waiting", profile: null }], total_imported: 1 });
    if (url.endsWith("/history")) return reply({ notes: [], jobs: [] });
    if (options?.method === "POST") return reply({ state: "completed" });
    return reply({});
  });
  vi.stubGlobal("fetch", fetch);
  render(<CreatorHome session={{ user_id: "u", creator_id: "c", display_name: "Creator", csrf_token: "a".repeat(64), expires_at: "2030-01-01" }} language="ru" accountId={account} />);
  const load = await screen.findByRole("button", { name: "Загрузить мои Reels" });
  expect(fetch.mock.calls.filter(([, options]) => options?.method === "POST")).toHaveLength(0);
  await userEvent.click(load);
  await waitFor(() => expect(fetch.mock.calls.some(([url]) => url.endsWith("/import"))).toBe(true));
  const command = fetch.mock.calls.find(([url]) => url.endsWith("/import"))![1]!;
  expect(JSON.parse(command.body as string)).toEqual({ max_items: 20, catalog_only: true });
  await userEvent.click(await screen.findByRole("button", { name: "Анализировать метрики Reel" }));
  const analysis = fetch.mock.calls.find(([url]) => url.endsWith("/analyze"))![1]!;
  expect(JSON.parse(analysis.body as string)).toEqual({ content_ids: [id] });
  expect(analysis.headers).toMatchObject({ "X-Social-Account-Id": account, "X-CSRF-Token": "a".repeat(64) });
  expect(screen.queryByRole("dialog")).toBeNull();
});
