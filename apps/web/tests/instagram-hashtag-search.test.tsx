import { cleanup, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, expect, it, vi } from "vitest";
import { NextRequest } from "next/server";
import { InstagramHashtagSearch } from "../app/instagram-hashtag-search";
import { GET, POST } from "../app/api/workspace/[...path]/route";

const item = { id: "12345", type: "video", permalink: "https://www.instagram.com/p/SBoffline001/", published_at: null,
  caption: "SYNTHETIC · Caption must not enter notes", like_count: null, comments_count: 0, cover: null,
  fetched_at: "2026-11-08T00:00:00Z", source: "instagram-hashtag-facebook" };
const empty = { popular: [], recent: [] };
afterEach(() => { cleanup(); vi.unstubAllGlobals(); vi.unstubAllEnvs(); });

it.each(["ru", "en"] as const)("requires explicit search in %s; modes and save do not fetch", async language => {
  const posts: unknown[] = [], onSave = vi.fn();
  const fetch = vi.fn(async (_url: string, options: RequestInit) => {
    if (options.method === "POST") { posts.push(JSON.parse(options.body as string)); return Response.json({ status: "ok", synthetic: true, items: { popular: [item], recent: [] } }); }
    return Response.json({ status: "synthetic", synthetic: true, items: { popular: [item], recent: [] } });
  });
  vi.stubGlobal("fetch", fetch);
  render(<InstagramHashtagSearch language={language} csrf={"a".repeat(64)} writable onSave={onSave} />);
  const user = userEvent.setup(), ru = language === "ru";
  await screen.findByText(ru ? "Работает offline-preview на synthetic-ответах." : "Offline-preview uses synthetic responses.");
  expect(posts).toHaveLength(0);
  expect(screen.queryByText(item.caption)).toBeNull();
  await user.click(screen.getByRole("button", { name: ru ? "Запустить поиск" : "Run search" }));
  await screen.findByText(ru ? "Видео · Reel не подтверждён" : "Video · Reel unconfirmed");
  expect(posts).toEqual([{ hashtag: "study", confirm: true }]);
  expect(screen.queryByText(/^(Views|Просмотры):/)).toBeNull();
  await user.click(screen.getByRole("button", { name: ru ? "Сохранить идею" : "Save idea" }));
  expect(onSave).toHaveBeenCalledExactlyOnceWith(item.permalink);
  await user.click(screen.getByRole("button", { name: ru ? "Свежие" : "Recent" }));
  expect(screen.getByText(ru ? "В этом режиме публикаций нет." : "No posts in this mode.")).toBeTruthy();
  expect(fetch).toHaveBeenCalledTimes(2);
});

it("keeps disabled access and permission diagnostics distinct", async () => {
  vi.stubGlobal("fetch", vi.fn(async () => Response.json({ status: "missing_credentials", items: empty })));
  const view = render(<InstagramHashtagSearch language="ru" csrf="" writable onSave={vi.fn()} />);
  await screen.findByText(/Не выполнен — отсутствуют credentials/);
  expect((screen.getByRole("button", { name: "Запустить поиск" }) as HTMLButtonElement).disabled).toBe(true);
  view.unmount();
  vi.stubGlobal("fetch", vi.fn(async () => Response.json({ status: "permissions_denied", items: empty, error: { code: 10, subcode: 33, http_status: 400 } })));
  render(<InstagramHashtagSearch language="ru" csrf="" writable onSave={vi.fn()} />);
  await screen.findByText(/Meta отклонила запрос из-за разрешений/);
  expect(screen.getByText(/Meta HTTP 400 · code 10 · subcode 33/)).toBeTruthy();
});

it("labels live data and uses original links without loading external covers", async () => {
  const fetch = vi.fn(async (_url: string, options: RequestInit) => Response.json(
    options.method === "POST"
      ? { status: "ok", synthetic: false, items: { popular: [{ ...item, cover: "https://scontent.cdninstagram.com/image.jpg" }], recent: [] } }
      : { status: "ready_for_probe", synthetic: false, items: empty },
  ));
  vi.stubGlobal("fetch", fetch);
  const view = render(<InstagramHashtagSearch language="ru" csrf="a" writable onSave={vi.fn()} />);
  await screen.findByText(/Готова ограниченная проба/);
  await userEvent.setup().click(screen.getByRole("button", { name: "Запустить поиск" }));
  await screen.findByText(/Instagram API · Реальные данные/);
  expect(view.container.querySelector("img, video, iframe, audio")).toBeNull();
  expect(screen.getByRole("link", { name: /Открыть оригинал/ }).getAttribute("href")).toBe(item.permalink);
});

it("shows the cached live result on reload without another search", async () => {
  const fetch = vi.fn(async () => Response.json({ status: "ok", synthetic: false, cache_hit: true, items: { popular: [item], recent: [] } }));
  vi.stubGlobal("fetch", fetch);
  render(<InstagramHashtagSearch language="ru" csrf="a" writable onSave={vi.fn()} />);
  await screen.findByText(/Instagram API · Реальные данные/);
  expect(screen.getByRole("link", { name: /Открыть оригинал/ })).toBeTruthy();
  expect(fetch).toHaveBeenCalledExactlyOnceWith("/api/workspace/trends/instagram-hashtags", expect.objectContaining({ method: "GET" }));
});

it("proxy permits only the bounded search path and forwards CSRF without bearer", async () => {
  const upstream = vi.fn(async () => Response.json({ status: "missing_credentials", items: empty }));
  vi.stubGlobal("fetch", upstream); vi.stubEnv("DECISION_API_URL", "http://127.0.0.1:18152");
  const args = { params: Promise.resolve({ path: ["trends", "instagram-hashtags", "search"] }) };
  const result = await POST(new NextRequest("http://localhost/api/workspace/trends/instagram-hashtags/search", { method: "POST",
    headers: { Origin: "http://localhost", "X-CSRF-Token": "a".repeat(64), Authorization: "Bearer must-not-forward" },
    body: JSON.stringify({ hashtag: "study", confirm: true }) }), args);
  expect(result.status).toBe(200);
  const forwarded = upstream.mock.calls[0] as unknown as [string, RequestInit];
  expect(forwarded[0]).toBe("http://127.0.0.1:18152/api/v1/workspace/trends/instagram-hashtags/search");
  expect(forwarded[1].headers).not.toHaveProperty("Authorization");
  expect(forwarded[1].headers).toHaveProperty("X-CSRF-Token", "a".repeat(64));
  expect((await GET(new NextRequest("http://localhost/api/workspace/trends/instagram-hashtags?access_token=must-not-forward"),
    { params: Promise.resolve({ path: ["trends", "instagram-hashtags"] }) })).status).toBe(400);
  expect(upstream).toHaveBeenCalledTimes(1);
});

it("blocks repeated clicks while a request is pending", async () => {
  let resolve!: (value: Response) => void;
  const fetch = vi.fn((_url: string, options: RequestInit) => options.method === "POST"
    ? new Promise<Response>(done => { resolve = done; }) : Promise.resolve(Response.json({ status: "synthetic", items: empty })));
  vi.stubGlobal("fetch", fetch);
  render(<InstagramHashtagSearch language="en" csrf="a" writable onSave={vi.fn()} />);
  const user = userEvent.setup(); await screen.findByText("Offline-preview uses synthetic responses.");
  await user.dblClick(screen.getByRole("button", { name: "Run search" }));
  expect(fetch).toHaveBeenCalledTimes(2);
  resolve(Response.json({ status: "empty", items: empty }));
  await waitFor(() => expect(screen.getByText("Meta returned no results.")).toBeTruthy());
});

it.each(["ru", "en"] as const)("filters each cached edge and stably puts videos first in %s without fetching", async language => {
  const post = (id: string, type: string) => ({ ...item, id, type });
  const popular = [post("i1", "image"), post("v2", "video"), post("c3", "carousel"), post("v4", "video"), post("u5", "unknown")];
  const fetch = vi.fn(async () => Response.json({ status: "ok", synthetic: false, cache_hit: true, items: { popular, recent: [post("r1", "video")] } }));
  vi.stubGlobal("fetch", fetch);
  const view = render(<InstagramHashtagSearch language={language} csrf="a" writable onSave={vi.fn()} />);
  const ru = language === "ru", user = userEvent.setup();
  await screen.findByText(/Instagram API/);
  const ids = () => [...view.container.querySelectorAll("article")].map(card => card.getAttribute("data-publication-id"));
  expect(ids()).toEqual(["v2", "v4", "i1", "c3", "u5"]);
  await user.click(screen.getByRole("checkbox", { name: ru ? "Видео в первую очередь" : "Video first" }));
  expect(ids()).toEqual(["i1", "v2", "c3", "v4", "u5"]);
  await user.click(screen.getByRole("button", { name: ru ? "Видео" : "Videos" }));
  expect(ids()).toEqual(["v2", "v4"]);
  await user.click(screen.getByRole("button", { name: ru ? "Изображения и карусели" : "Images and carousels" }));
  expect(ids()).toEqual(["i1", "c3"]);
  await user.click(screen.getByRole("button", { name: ru ? "Свежие" : "Recent" }));
  expect(ids()).toEqual([]);
  await user.click(screen.getByRole("button", { name: ru ? "Видео" : "Videos" }));
  expect(ids()).toEqual(["r1"]);
  expect(fetch).toHaveBeenCalledTimes(1);
});

it.each(["ru", "en"] as const)("honestly shows no popular videos and missing metrics in %s", async language => {
  const fetch = vi.fn(async () => Response.json({ status: "ok", synthetic: false, cache_hit: true, items: {
    popular: [{ ...item, type: "image" }], recent: [{ ...item, published_at: "bad-date", returned_fields: ["timestamp"] }],
  } }));
  vi.stubGlobal("fetch", fetch);
  const view = render(<InstagramHashtagSearch language={language} csrf="a" writable onSave={vi.fn()} />);
  const ru = language === "ru", user = userEvent.setup();
  await screen.findByText(/Instagram API/);
  await user.click(screen.getByRole("button", { name: ru ? "Видео" : "Videos" }));
  expect(screen.getByText(ru ? "В этой популярной выборке видео нет. Свежие публикации доступны в отдельном режиме." : "There are no videos in this popular selection. Recent posts are available in their separate mode.")).toBeTruthy();
  expect(view.container.querySelectorAll("article")).toHaveLength(0);
  await user.click(screen.getByRole("button", { name: ru ? "Свежие" : "Recent" }));
  expect(screen.getByText(ru ? "Лайки: Нет данных · Комментарии: 0" : "Likes: Unavailable · Comments: 0")).toBeTruthy();
  expect(screen.getByText(ru ? "Дата недоступна: timestamp получен, но не нормализован." : "Date unavailable: timestamp was returned but could not be normalized.")).toBeTruthy();
  expect(view.container.textContent).not.toContain("Invalid Date");
  expect(fetch).toHaveBeenCalledTimes(1);
});
