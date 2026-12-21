import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, expect, it, vi } from "vitest";
import { CreatorHome } from "../app/creator-home";
import { workspaceFixture } from "./workspace-fixtures";

const reply = (body: unknown, status = 200) => new Response(JSON.stringify(body), { status });
const session = { user_id: "u", creator_id: "c", display_name: "Creator", csrf_token: "a".repeat(64), expires_at: "2030-01-01" };
afterEach(() => { cleanup(); vi.restoreAllMocks(); vi.unstubAllGlobals(); window.history.replaceState(null, "", "/"); });

function setup(reduced = false) {
  const requests: { offset: number; resolve: (response: Response) => void; signal?: AbortSignal | null }[] = [];
  vi.stubGlobal("matchMedia", vi.fn(() => ({ matches: reduced })));
  const scroll = vi.fn();
  const polls: (() => void)[] = [];
  const schedule = window.setTimeout;
  vi.spyOn(globalThis, "setTimeout").mockImplementation(((callback: () => void, delay?: number) => {
    if (delay === 5000) polls.push(callback);
    return schedule(callback, delay);
  }) as typeof setTimeout);
  vi.stubGlobal("fetch", vi.fn(async (url: string, options?: RequestInit) => {
    if (url.endsWith("/status")) return reply(workspaceFixture("connected_no_import"));
    if (url.endsWith("/capabilities")) return reply({ generation: true, processing: true, import_depths: [10] });
    if (url.endsWith("/import-status")) return reply({ state: "completed" });
    if (url.endsWith("/history")) return reply({ notes: [], jobs: [] });
    if (url.includes("/reels?")) return new Promise<Response>(resolve => requests.push({ offset: Number(new URL(url, "http://localhost").searchParams.get("offset")), resolve, signal: options?.signal }));
    throw Error(url);
  }));
  const complete = async (index: number, status = 200) => {
    await act(async () => requests[index].resolve(reply({ items: [{ content_id: `reel-${requests[index].offset}`, caption: `Reel ${requests[index].offset}`, analysis_state: "waiting", published_at: null, metrics: {} }], total_imported: 40, matching: 40 }, status)));
  };
  window.history.replaceState(null, "", "#statistics");
  render(<CreatorHome language="en" session={session} />);
  return { requests, complete, scroll, polls, attach: () => { const heading = screen.getByRole("heading", { name: "Statistics" }); heading.scrollIntoView = scroll; return heading; } };
}

it.each([false, true])("waits for committed cards, preserves cross-page selection and focuses once for keyboard (reduced=%s)", async reduced => {
  const test = setup(reduced), user = userEvent.setup();
  await waitFor(() => expect(test.requests).toHaveLength(1)); await test.complete(0);
  const heading = test.attach(), focus = vi.spyOn(heading, "focus");
  await user.click(screen.getByRole("checkbox", { name: "Reel 0" }));
  const next = screen.getByRole("button", { name: "Next" });
  next.focus(); await user.keyboard("{Enter}");
  await waitFor(() => expect(test.requests).toHaveLength(2));
  expect(test.scroll).not.toHaveBeenCalled(); expect(screen.getByRole("checkbox", { name: "Reel 0" })).toBeTruthy();
  await test.complete(1);
  expect(screen.getByRole("checkbox", { name: "Reel 10" })).toBeTruthy();
  expect(focus).toHaveBeenCalledWith({ preventScroll: true });
  expect(document.activeElement).toBe(heading);
  expect(test.scroll).toHaveBeenCalledExactlyOnceWith({ block: "start", behavior: reduced ? "instant" : "smooth" });
  expect(screen.getByRole("button", { name: "Analyze selected (1)" })).toBeTruthy();
  // A normal polling refresh on the same page must leave focus/scroll alone.
  await act(async () => test.polls.at(-1)!());
  await waitFor(() => expect(test.requests).toHaveLength(3)); await test.complete(2);
  expect(focus).toHaveBeenCalledTimes(1);
  expect(test.scroll).toHaveBeenCalledTimes(1);
});

it("ignores stale responses, errors and superseded page intents; pointer navigation keeps focus", async () => {
  const test = setup(); await waitFor(() => expect(test.requests).toHaveLength(1)); await test.complete(0);
  const heading = test.attach(), focus = vi.spyOn(heading, "focus");
  fireEvent.click(screen.getByRole("button", { name: "Next" }), { detail: 1 });
  await waitFor(() => expect(test.requests).toHaveLength(2));
  fireEvent.click(screen.getByRole("button", { name: "Next" }), { detail: 1 });
  await waitFor(() => expect(test.requests).toHaveLength(3));
  expect(test.requests[1].signal?.aborted).toBe(true);
  await test.complete(2, 500); expect(test.scroll).not.toHaveBeenCalled();
  await test.complete(1); expect(test.scroll).not.toHaveBeenCalled();
  expect(screen.queryByRole("checkbox", { name: "Reel 10" })).toBeNull();
  fireEvent.click(screen.getByRole("button", { name: "Refresh" }));
  await waitFor(() => expect(test.requests).toHaveLength(4)); await test.complete(3);
  expect(screen.getByRole("checkbox", { name: "Reel 20" })).toBeTruthy();
  expect(test.scroll).toHaveBeenCalledTimes(1); expect(focus).not.toHaveBeenCalled();
});

it("cancels pending scrolling when filters or the visible section change", async () => {
  const test = setup(); await waitFor(() => expect(test.requests).toHaveLength(1)); await test.complete(0); test.attach();
  fireEvent.click(screen.getByRole("button", { name: "Next" }));
  await waitFor(() => expect(test.requests).toHaveLength(2));
  fireEvent.change(screen.getByRole("combobox", { name: "Sort" }), { target: { value: "views" } });
  await waitFor(() => expect(test.requests).toHaveLength(3)); await test.complete(2); await test.complete(1);
  expect(test.scroll).not.toHaveBeenCalled();
  fireEvent.click(screen.getByRole("button", { name: "Next" }));
  await waitFor(() => expect(test.requests).toHaveLength(4));
  act(() => { window.history.replaceState(null, "", "#studio"); window.dispatchEvent(new HashChangeEvent("hashchange")); });
  await test.complete(3); expect(test.scroll).not.toHaveBeenCalled();
});
