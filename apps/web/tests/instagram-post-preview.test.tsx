import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { InstagramVideoSearch } from "../app/instagram-video-search";
import { instagramPostPermalink, processInstagramEmbeds } from "../lib/instagram-embed";

vi.mock("../lib/instagram-embed", async importOriginal => ({
  ...await importOriginal<typeof import("../lib/instagram-embed")>(),
  processInstagramEmbeds: vi.fn(async () => {}),
}));
const item = { id: "123", type: "video", permalink: "https://www.instagram.com/p/OfficialPost/", published_at: null,
  fetched_at: "2026-11-10T10:00:00Z", caption: "First line\n" + "Full caption ".repeat(40), like_count: null, comments_count: 0 };
const ready = { status: "ready", synthetic: false, can_search: true, items: [] };
const props = { language: "ru" as const, csrf: "a".repeat(64), writable: true, onSave: vi.fn() };
beforeEach(() => {
  Object.defineProperty(HTMLDialogElement.prototype, "showModal", { configurable: true, value: function (this: HTMLDialogElement) { this.open = true; } });
  Object.defineProperty(HTMLDialogElement.prototype, "close", { configurable: true, value: function (this: HTMLDialogElement) { this.open = false; } });
});
afterEach(() => { cleanup(); vi.useRealTimers(); vi.unstubAllGlobals(); vi.clearAllMocks(); });

async function results(language: "ru" | "en" = "ru", synthetic = false, permalink: string | null = item.permalink) {
  const fetcher = vi.fn(async (_url: string, options: RequestInit) => Response.json(options.method === "POST"
    ? { ...ready, synthetic, status: "ok", items: [{ ...item, permalink }] } : { ...ready, synthetic }));
  vi.stubGlobal("fetch", fetcher);
  render(<InstagramVideoSearch {...props} language={language} />);
  const user = userEvent.setup();
  await screen.findByText(language === "ru" ? /Введите один хештег/ : /Enter one hashtag/);
  await user.click(screen.getByRole("button", { name: language === "ru" ? "Найти" : "Find" }));
  await screen.findByText(/First line/, { selector: ".hashtag-caption" });
  return { user, fetcher };
}

it.each(["ru", "en"] as const)("%s opens only the selected official post on click, keeps original and closes with focus restored", async language => {
  const ru = language === "ru", { user, fetcher } = await results(language);
  expect(processInstagramEmbeds).not.toHaveBeenCalled();
  expect(document.querySelector("iframe,script[src*='instagram']")).toBeNull();
  const trigger = screen.getByRole("button", { name: ru ? "Просмотреть публикацию" : "Preview publication" });
  await user.click(trigger);
  const dialog = screen.getByRole("dialog");
  await waitFor(() => expect(processInstagramEmbeds).toHaveBeenCalledTimes(1));
  expect(dialog.querySelector("blockquote")?.dataset.instgrmPermalink).toBe(item.permalink);
  expect(within(dialog).getByRole("link", { name: ru ? /Открыть оригинал/ : /Open original/ }).getAttribute("href")).toBe(item.permalink);
  const frame = document.createElement("iframe");
  dialog.querySelector(".instagram-preview-content")!.appendChild(frame);
  await waitFor(() => expect(frame.title).toBe(ru ? "Публикация в Instagram" : "Instagram publication"));
  fireEvent.load(frame);
  await waitFor(() => expect(within(dialog).queryByRole("status")).toBeNull());
  await user.click(within(dialog).getByRole("button", { name: ru ? "Закрыть просмотр" : "Close preview" }));
  expect(screen.queryByRole("dialog")).toBeNull();
  expect(document.activeElement).toBe(trigger);
  expect(fetcher).toHaveBeenCalledTimes(2); // status + explicit search, no new Graph command
});

it("falls back on SDK failure and leaves caption, metrics and original available", async () => {
  vi.mocked(processInstagramEmbeds).mockRejectedValueOnce(new Error("blocked"));
  const { user, fetcher } = await results();
  await user.click(screen.getByRole("button", { name: "Просмотреть публикацию" }));
  await screen.findByText(/Встроенный просмотр недоступен/);
  expect(document.querySelector("blockquote,iframe")).toBeNull();
  fireEvent(screen.getByRole("dialog"), new Event("cancel", { cancelable: true }));
  expect(screen.queryByRole("dialog")).toBeNull();
  expect(screen.getByText(/Лайки: Нет данных · Комментарии: 0/)).toBeTruthy();
  await user.click(screen.getByText("Полная подпись"));
  expect(screen.getByText(item.caption, { exact: true, normalizer: value => value })).toBeTruthy();
  expect(fetcher).toHaveBeenCalledTimes(2);
});

it("falls back after a bounded wait when no iframe loads; closing cancels pending work", async () => {
  const { user } = await results();
  await user.click(screen.getByRole("button", { name: "Просмотреть публикацию" }));
  fireEvent(screen.getByRole("dialog"), new Event("cancel", { cancelable: true }));
  vi.useFakeTimers();
  fireEvent.click(screen.getByRole("button", { name: "Просмотреть публикацию" }));
  const { act } = await import("react");
  await act(() => vi.advanceTimersByTimeAsync(15000));
  expect(screen.getByText(/Встроенный просмотр недоступен/)).toBeTruthy();
  expect(document.querySelector("iframe,blockquote")).toBeNull();
});

it.each([true, false])("never embeds synthetic posts or invalid permalinks (synthetic=%s)", async synthetic => {
  await results("ru", synthetic, synthetic ? item.permalink : "https://example.com/p/evil/");
  expect(screen.queryByRole("button", { name: "Просмотреть публикацию" })).toBeNull();
  expect(processInstagramEmbeds).not.toHaveBeenCalled();
});

it.each([null, "http://www.instagram.com/p/x/", "https://www.instagram.com.evil/p/x/", "https://www.instagram.com/p/x/?token=secret", "https://www.instagram.com/stories/x/", "https://www.instagram.com/p/%22/"])("rejects noncanonical embed URL %s", url => {
  expect(instagramPostPermalink(url)).toBeNull();
});
