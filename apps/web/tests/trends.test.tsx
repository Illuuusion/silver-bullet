import { cleanup, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, expect, it, vi } from "vitest";
import { Trends } from "../app/trend-discovery";
import type { TrendFeed } from "../lib/trends";

const feed: TrendFeed = {
  provider: { id: "synthetic", name: "Synthetic Studio", synthetic: true, active: true, popular_metric: "likes" },
  categories: [{ id: "study", label: { ru: "Учёба", en: "Study" }, hashtags: ["studygram"] }],
  tags: ["studygram"], modes: { fresh: true, popular: true, rising: false }, mode: "fresh", as_of: "2026-11-06T10:00:00Z",
  items: [{ id: "synthetic-01", title: { ru: "Учебная идея", en: "Study idea" }, description: { ru: "Описание источника", en: "Source description" },
    categories: ["study"], hashtags: ["studygram"], published_at: "2026-11-06T08:00:00Z", updated_at: "2026-11-06T10:00:00Z", provider: "synthetic", cover: null, permalink: null, can_save: true,
    metrics: { views: { value: null, observed_at: null }, likes: { value: 0, observed_at: "2026-11-06T10:00:00Z" }, comments: { value: null, observed_at: null } }, growth_per_hour: null,
  }],
};
const props = { language: "ru" as const, csrf: "a".repeat(64), account: "11111111-1111-1111-1111-111111111111", writable: true, onOpen: vi.fn(async () => {}) };
afterEach(() => { cleanup(); vi.unstubAllGlobals(); vi.clearAllMocks(); });
const response = (body: unknown, status = 200) => new Response(JSON.stringify(body), { status });

it("retries a failed feed without displaying stale cards", async () => {
  let failed = true;
  vi.stubGlobal("fetch", vi.fn(async () => response(feed, failed ? 503 : 200)));
  render(<Trends {...props} />);
  expect((await screen.findByRole("alert")).textContent).toContain("Не удалось загрузить");
  expect(screen.queryByRole("article")).toBeNull();
  failed = false;
  await userEvent.setup().click(screen.getByRole("button", { name: "Повторить" }));
  await screen.findByRole("heading", { name: "Учебная идея" });
  expect(screen.getByText("0")).toBeTruthy();
  expect(screen.getByText("Без обложки")).toBeTruthy();
  expect(screen.queryByRole("link", { name: /Instagram/ })).toBeNull();
});

it("explains unavailable momentum without substituting another ranking", async () => {
  vi.stubGlobal("fetch", vi.fn(async (url: string) => response(url.includes("mode=rising") ? { ...feed, items: [], mode: "rising" } : feed)));
  render(<Trends {...props} />);
  await screen.findByRole("heading", { name: "Учебная идея" });
  await userEvent.setup().click(screen.getByRole("button", { name: /Набирают популярность/ }));
  await screen.findByText(/Режим недоступен/);
  await waitFor(() => expect(screen.queryByRole("article")).toBeNull());
});

it("saves only item identity/language and opens an editable note without generating", async () => {
  const posts: { url: string; body: unknown; account: string | undefined }[] = [];
  vi.stubGlobal("fetch", vi.fn(async (url: string, options: RequestInit) => {
    if (options.method === "POST") {
      posts.push({ url, body: JSON.parse(options.body as string), account: (options.headers as Record<string, string>)["X-Social-Account-Id"] });
      return response({ id: "note-id" }, 201);
    }
    return response(feed);
  }));
  render(<Trends {...props} />);
  const user = userEvent.setup();
  await user.click(await screen.findByRole("button", { name: /Сохранить идею/ }));
  await user.click(await screen.findByRole("button", { name: /Открыть заметку/ }));
  await waitFor(() => expect(props.onOpen).toHaveBeenCalledWith("note-id"));
  expect(posts).toEqual([{ url: "/api/workspace/trends/ideas", body: { item_id: "synthetic-01", language: "ru" }, account: props.account }]);
});

it("requires YouTube consent, renders attribution and passes the source filter", async () => {
  const requests: string[] = [];
  const youtube = { ...feed, provider: { ...feed.provider, id: "youtube-data-v3", name: "YouTube", popular_metric: "views" as const }, items: [{ ...feed.items[0], id: "youtube-demo", platform: "youtube" as const, channel_title: "Synthetic channel", channel_url: "https://www.youtube.com/channel/UCSSSSSSSSSSSSSSSSSSSSSS", duration_seconds: 45, permalink: "https://www.youtube.com/watch?v=SBdemo00000" }] };
  vi.stubGlobal("fetch", vi.fn(async (url: string) => { requests.push(url); return response(url.includes("youtube_consent=true") ? youtube : { ...youtube, items: [] }); }));
  render(<Trends {...props} />);
  await userEvent.setup().selectOptions(screen.getByLabelText("Источник", { exact: true }), "youtube");
  await screen.findByRole("heading", { name: "Пока ничего не нашлось" });
  await userEvent.setup().click(screen.getByRole("checkbox", { name: /Я принимаю условия YouTube/ }));
  await screen.findByRole("heading", { name: "Учебная идея" });
  expect(screen.getByText("YouTube · короткое видео")).toBeTruthy();
  expect(screen.getByRole("link", { name: /Открыть на YouTube/ }).getAttribute("href")).toBe(youtube.items[0].permalink);
  expect(screen.getByRole("link", { name: "Условия YouTube" }).getAttribute("href")).toBe("https://www.youtube.com/t/terms");
  expect(requests.some(url => url.includes("source=youtube") && url.includes("youtube_consent=true"))).toBe(true);
});

it("clears saved note identities when the selected account changes", async () => {
  let posts = 0;
  vi.stubGlobal("fetch", vi.fn(async (_url: string, options: RequestInit) => options.method === "POST" ? response({ id: `note-${++posts}` }, 201) : response(feed)));
  const view = render(<Trends {...props} />), user = userEvent.setup();
  await user.click(await screen.findByRole("button", { name: /Сохранить идею/ }));
  await screen.findByRole("button", { name: /Открыть заметку/ });
  view.rerender(<Trends {...props} account="22222222-2222-2222-2222-222222222222" />);
  await user.click(await screen.findByRole("button", { name: /Создать свой вариант/ }));
  await waitFor(() => expect(props.onOpen).toHaveBeenCalledWith("note-2"));
  expect(posts).toBe(2);
});
