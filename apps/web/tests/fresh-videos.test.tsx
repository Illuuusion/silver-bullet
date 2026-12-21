import { cleanup, render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, expect, it, vi } from "vitest";
import { NextRequest } from "next/server";
import { FreshVideos, type FreshPage } from "../app/fresh-videos";
import { GET, POST } from "../app/api/workspace/[...path]/route";

const data: FreshPage = { status: "ok", synthetic: true, connection: "synthetic", topics: { study: ["study", "studywithme"], work: ["work"], humor: ["humor"] }, hashtags: [], last_updated_at: "2026-11-09T08:00:00Z", items: [{ id: "1", type: "video", permalink: "https://www.instagram.com/p/SBfresh001/", published_at: "2026-11-09T07:00:00Z", fetched_at: "2026-11-09T08:00:00Z", like_count: null, comments_count: 0 }] };
afterEach(() => { cleanup(); vi.unstubAllGlobals(); vi.unstubAllEnvs(); });
it.each(["ru", "en"] as const)("reads %s cached video feed and selects a note link without POST or media fetch", async language => {
  const calls: string[] = [], onSave = vi.fn(), user = userEvent.setup();
  vi.stubGlobal("fetch", vi.fn(async (url: string, options: RequestInit) => { calls.push(url); expect(options.method).not.toBe("POST"); return Response.json(data); }));
  render(<FreshVideos language={language} writable onSave={onSave} />);
  await screen.findByRole("heading", { name: language === "ru" ? "Видео" : "Video" });
  expect(document.querySelector("img,video,iframe")).toBeNull();
  expect(screen.getByText(language === "ru" ? /Лайки: Нет данных · Комментарии: 0/ : /Likes: Unavailable · Comments: 0/)).toBeTruthy();
  await user.click(within(screen.getByRole("group", { name: language === "ru" ? "Тема видео" : "Video topic" })).getByRole("button", { name: language === "ru" ? "Работа" : "Work" }));
  await screen.findByRole("button", { name: "#work" });
  await user.click(screen.getByRole("button", { name: language === "ru" ? "Сохранить в библиотеку" : "Save to library" }));
  expect(onSave).toHaveBeenCalledWith(data.items[0].permalink, "work");
  expect(calls.every(url => url.startsWith("/api/workspace/trends/fresh-videos?"))).toBe(true);
});
it("shows reconnect, empty and expiry warnings", async () => {
  vi.stubGlobal("fetch", vi.fn(async () => Response.json({ ...data, synthetic: false, connection: "reconnect_required", warning: true, items: [] })));
  render(<FreshVideos language="ru" writable={false} onSave={vi.fn()} />);
  await screen.findByText("Служебный Instagram: требуется повторное подключение.");
  expect(screen.queryByRole("button", { name: "Сохранить в библиотеку" })).toBeNull();
  expect(screen.getByText(/В каталоге пока нет видео/)).toBeTruthy();
});
it("proxy allows only bounded cached-read filters and refuses collection writes", async () => {
  const fetcher = vi.fn(async () => Response.json(data)); vi.stubGlobal("fetch", fetcher); vi.stubEnv("DECISION_API_URL", "http://127.0.0.1:8000");
  const params = Promise.resolve({ path: ["trends", "fresh-videos"] });
  expect((await GET(new NextRequest("http://localhost/api/workspace/trends/fresh-videos?category=study&tag=study"), { params })).status).toBe(200);
  expect(fetcher).toHaveBeenCalledTimes(1);
  for (const query of ["token=secret", "category=unknown", "tag=a&tag=b", "tag=" + "a".repeat(101)]) expect((await GET(new NextRequest("http://localhost/api/workspace/trends/fresh-videos?" + query), { params })).status).toBe(400);
  expect((await POST(new NextRequest("http://localhost/api/workspace/trends/fresh-videos", { method: "POST" }), { params })).status).toBe(404);
  expect(fetcher).toHaveBeenCalledTimes(1);
});
