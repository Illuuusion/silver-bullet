import { cleanup, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, expect, it, vi } from "vitest";
import { NextRequest } from "next/server";
import { InstagramVideoSearch, type VideoSearchResult } from "../app/instagram-video-search";
import { Trends } from "../app/trends";
import { GET, POST } from "../app/api/workspace/[...path]/route";
import { realPilotRoute } from "../lib/pilot-policy";

const ready: VideoSearchResult = { status: "ready", synthetic: true, can_search: true, items: [] };
const item = { id: "123", type: "video", permalink: "https://www.instagram.com/p/SBmanual/", published_at: "2026-11-10T09:00:00Z", fetched_at: "2026-11-10T10:00:00Z", caption: "Source caption", cover: null, like_count: null, comments_count: 0 };
const props = { language: "ru" as const, csrf: "a".repeat(64), writable: true, onSave: vi.fn() };
afterEach(() => { cleanup(); vi.unstubAllGlobals(); vi.unstubAllEnvs(); vi.clearAllMocks(); });

it.each(["ru", "en"] as const)("%s search only submits explicitly; deduplicates VIDEO and keeps missing metrics unknown", async language => {
  const calls: RequestInit[] = [], user = userEvent.setup(), save = vi.fn();
  vi.stubGlobal("fetch", vi.fn(async (_url: string, options: RequestInit) => {
    calls.push(options);
    return Response.json(options.method === "POST" ? { ...ready, status: "ok", items: [item, item, { ...item, id: "image", type: "image" }] } : ready);
  }));
  render(<InstagramVideoSearch {...props} language={language} onSave={save} />);
  const button = await screen.findByRole("button", { name: language === "ru" ? "Найти" : "Find" });
  await waitFor(() => expect(button.hasAttribute("disabled")).toBe(false));
  const input = screen.getByLabelText(language === "ru" ? "Хештег" : "Hashtag");
  await user.clear(input); await user.type(input, "#study");
  expect(calls.filter(call => call.method === "POST")).toHaveLength(0);
  await user.click(button);
  expect(await screen.findAllByRole("heading", { name: language === "ru" ? "Видео" : "Video" })).toHaveLength(1);
  expect(screen.getByText("Source caption")).toBeTruthy();
  expect(screen.getByText(language === "ru" ? /Лайки: Нет данных · Комментарии: 0/ : /Likes: Unavailable · Comments: 0/)).toBeTruthy();
  expect(screen.getByText(language === "ru" ? "Обложка недоступна" : "Cover unavailable")).toBeTruthy();
  expect(document.querySelector("img,video,audio,iframe")).toBeNull();
  expect(JSON.parse(calls.find(call => call.method === "POST")!.body as string)).toEqual({ hashtag: "#study", confirm: true });
  await user.click(screen.getByRole("button", { name: language === "ru" ? "Сохранить в библиотеку" : "Save to library" }));
  expect(save).toHaveBeenCalledWith(item.permalink);
});

it.each(["public_content_disabled", "operator_only", "team_only", "manual_search_disabled", "reconnect_required"])("blocks %s without a POST", async status => {
  const fetcher = vi.fn(async () => Response.json({ ...ready, synthetic: false, can_search: false, status }));
  vi.stubGlobal("fetch", fetcher);
  render(<InstagramVideoSearch {...props} />);
  await waitFor(() => expect(screen.getByRole("button", { name: "Найти" }).hasAttribute("disabled")).toBe(true));
  await screen.findByRole("status");
  await userEvent.click(screen.getByRole("button", { name: "Найти" }));
  expect(fetcher).toHaveBeenCalledTimes(1);
  expect(screen.queryByText(/SYNTHETIC/)).toBeNull();
});

it.each([
  ["empty", /Свежих VIDEO/], ["permissions_denied", /Meta отказала/],
  ["meta_rate_limit", /Достигнут лимит запросов/], ["hashtag_limit", /30 уникальных хештегов за 7 дней/],
] as const)("handles %s without automatic retries", async (status, message) => {
  const fetcher = vi.fn(async (_url: string, options: RequestInit) => Response.json(options.method === "POST" ? { ...ready, status } : ready));
  vi.stubGlobal("fetch", fetcher);
  render(<InstagramVideoSearch {...props} />);
  await screen.findByText(/Введите один хештег/);
  await userEvent.click(screen.getByRole("button", { name: "Найти" }));
  await screen.findByText(message);
  expect(fetcher).toHaveBeenCalledTimes(2);
});

it("caps the UI at 20 videos and locks concurrent submissions", async () => {
  let resolve!: (value: Response) => void;
  const fetcher = vi.fn((_url: string, options: RequestInit) => options.method === "POST" ? new Promise<Response>(done => { resolve = done; }) : Promise.resolve(Response.json(ready)));
  vi.stubGlobal("fetch", fetcher);
  render(<InstagramVideoSearch {...props} />);
  await screen.findByText(/Введите один хештег/);
  const user = userEvent.setup(); await user.dblClick(screen.getByRole("button", { name: "Найти" }));
  expect(fetcher).toHaveBeenCalledTimes(2);
  resolve(Response.json({ ...ready, status: "ok", items: Array.from({ length: 25 }, (_, i) => ({ ...item, id: String(i) })) }));
  await waitFor(() => expect(screen.getAllByRole("heading", { name: "Видео" })).toHaveLength(20));
});

it("opens the existing note editor with URL only; saving never copies the API caption", async () => {
  const writes: { url: string; body: Record<string, unknown> }[] = [];
  vi.stubGlobal("fetch", vi.fn(async (url: string, options: RequestInit) => {
    if (url.endsWith("/instagram-search")) return Response.json(options.method === "POST" ? { ...ready, status: "ok", items: [item] } : ready);
    if (options.method === "POST") { writes.push({ url, body: JSON.parse(options.body as string) }); return Response.json({ id: "saved", version: 1 }); }
    return Response.json({ items: [], total: 0 });
  }));
  render(<Trends language="ru" csrf={props.csrf} writable canCreate onOpen={vi.fn()} />);
  const user = userEvent.setup();
  await screen.findByText(/Введите один хештег/);
  const section = screen.getByRole("heading", { name: "Поиск свежих Instagram-видео" }).closest("section")!;
  await user.click(within(section).getByRole("button", { name: "Найти" }));
  await user.click(await within(section).findByRole("button", { name: "Сохранить в библиотеку" }));
  const input = screen.getByLabelText("Почему видео понравилось") as HTMLTextAreaElement;
  expect(input.value).toBe("");
  await user.type(input, "Моя заметка");
  await user.click(screen.getByRole("button", { name: "Сохранить" }));
  await waitFor(() => expect(writes).toHaveLength(1));
  expect(writes[0].body.url).toBe(item.permalink);
  expect(writes[0].body.description).toBe("Моя заметка");
  expect(JSON.stringify(writes)).not.toContain("Source caption");
});

it("proxy forwards session/CSRF only on the exact manual route; rejects query credentials", async () => {
  const fetcher = vi.fn<(url: string, options: RequestInit) => Promise<Response>>(async () => Response.json(ready)); vi.stubGlobal("fetch", fetcher); vi.stubEnv("DECISION_API_URL", "http://127.0.0.1:8000");
  const params = Promise.resolve({ path: ["trends", "instagram-search"] });
  const url = "http://localhost/api/workspace/trends/instagram-search";
  expect((await GET(new NextRequest(url), { params })).status).toBe(200);
  expect((await POST(new NextRequest(url, { method: "POST", headers: { Origin: "http://localhost", Cookie: "session=fake", "X-CSRF-Token": props.csrf }, body: JSON.stringify({ hashtag: "study", confirm: true }) }), { params })).status).toBe(200);
  const headers = fetcher.mock.calls[1][1].headers as Record<string, string>;
  expect(headers.Cookie).toBe("session=fake"); expect(headers["X-CSRF-Token"]).toBe(props.csrf);
  expect(headers.Authorization).toBeUndefined();
  expect((await GET(new NextRequest(url + "?token=secret"), { params })).status).toBe(400);
  expect(fetcher).toHaveBeenCalledTimes(2);
  expect(realPilotRoute("GET", "/api/workspace/trends/instagram-search", true)).toBe(true);
  expect(realPilotRoute("POST", "/api/workspace/trends/instagram-search", true)).toBe(true);
  expect(realPilotRoute("POST", "/api/workspace/trends/instagram-search", false)).toBe(false);
});
