import { cleanup, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, expect, it, vi } from "vitest";
import { NextRequest } from "next/server";
import { Trends } from "../app/trends";
import { GET, POST } from "../app/api/workspace/[...path]/route";
import { libraryCopy } from "../lib/trend-library";
import type { SavedTrend } from "../lib/trend-library";
import { readOnlyRoute, realPilotRoute } from "../lib/pilot-policy";

const item: SavedTrend = { id: "11111111-1111-1111-1111-111111111111", platform: "instagram", original_url: "https://www.instagram.com/reel/SBtest001/?igsh=fixture", canonical_url: "https://www.instagram.com/reel/SBtest001/", category: "study", topic: "My exams", hashtags: ["study"], description: "My own observation", technique: "Contrast", version: 1, created_at: "2026-11-08T10:00:00Z", updated_at: "2026-11-08T10:00:00Z" };
const props = { language: "en" as const, csrf: "a".repeat(64), writable: true, account: "22222222-2222-2222-2222-222222222222", onOpen: vi.fn(async () => {}) };
afterEach(() => { cleanup(); vi.unstubAllGlobals(); vi.unstubAllEnvs(); vi.clearAllMocks(); });
const response = (body: unknown, status = 200) => Response.json(body, { status });

it.each(["ru", "en"] as const)("shows %s library with no media, metrics or YouTube; filters server queries", async language => {
  const requests: string[] = [];
  vi.stubGlobal("fetch", vi.fn(async (url: string) => { requests.push(url); return response({ items: [item], total: 1, offset: 0 }); }));
  render(<Trends {...props} language={language} />);
  const t = libraryCopy[language], user = userEvent.setup();
  await screen.findByRole("heading", { name: item.topic });
  expect(screen.getByRole("link", { name: new RegExp(t.original) }).getAttribute("href")).toBe(item.canonical_url);
  expect(document.querySelector("video, audio, img, iframe")).toBeNull();
  expect(screen.queryByText(/YouTube/)).toBeNull();
  await user.type(screen.getByLabelText(t.search), "contrast");
  await user.selectOptions(screen.getByLabelText(t.platform), "tiktok");
  await user.selectOptions(screen.getByLabelText(t.sort), "oldest");
  await user.click(within(screen.getByRole("group", { name: t.category })).getByRole("button", { name: t.categories.work }));
  await waitFor(() => expect(requests.some(url => url.includes("search=contrast") && url.includes("platform=tiktok") && url.includes("order=oldest") && url.includes("category=work"))).toBe(true));
});

it("saves full links and user notes without requiring a connected account", async () => {
  const posts: { url: string; body: Record<string, unknown> }[] = [];
  vi.stubGlobal("fetch", vi.fn(async (url: string, options: RequestInit) => {
    if (options.method === "POST") { posts.push({ url, body: JSON.parse(options.body as string) }); return response(item, 201); }
    return response({ items: [], total: 0, offset: 0 });
  }));
  render(<Trends {...props} account={undefined} canCreate={false} />);
  const user = userEvent.setup();
  await user.click(screen.getByRole("button", { name: "+ Save trend" }));
  await user.type(screen.getByLabelText("Video link"), item.original_url);
  await user.type(screen.getByLabelText("Topic"), "My exams");
  await user.type(screen.getByLabelText("Hashtags"), "#study #exam");
  await user.type(screen.getByLabelText("Why I liked this video"), "My observation");
  await user.type(screen.getByLabelText("Creative technique"), "Contrast");
  await user.click(screen.getByRole("button", { name: "Save" }));
  await screen.findByText("Trend saved");
  expect(posts).toEqual([{ url: "/api/workspace/trends/library", body: { url: item.original_url, category: "other", topic: "My exams", hashtags: ["#study", "#exam"], description: "My observation", technique: "Contrast" } }]);
  expect(props.onOpen).not.toHaveBeenCalled();
});

it("edits before opening Generation and deletes only after explicit confirmation", async () => {
  const posts: { url: string; body: unknown }[] = [];
  vi.stubGlobal("fetch", vi.fn(async (url: string, options: RequestInit) => {
    if (options.method === "POST") {
      posts.push({ url, body: options.body ? JSON.parse(options.body as string) : undefined });
      return url.endsWith("/ideas") ? response({ id: "note-id" }, 201) : url.endsWith("/delete") ? new Response(null, { status: 204 }) : response({ ...item, version: 2 });
    }
    return response({ items: [item], total: 1, offset: 0 });
  }));
  const view = render(<Trends {...props} />), user = userEvent.setup();
  await user.click(await screen.findByRole("button", { name: /Create my version/ }));
  expect(posts).toHaveLength(0);
  await user.clear(screen.getByLabelText("Why I liked this video"));
  await user.type(screen.getByLabelText("Why I liked this video"), "My revised idea");
  await user.click(within(document.querySelector("form")!).getByRole("button", { name: "Create my version" }));
  await waitFor(() => expect(props.onOpen).toHaveBeenCalledWith("note-id"));
  expect(posts[0]).toEqual({ url: `/api/workspace/trends/library/${item.id}/save`, body: { category: "study", topic: "My exams", hashtags: ["#study"], description: "My revised idea", technique: "Contrast", version: 1 } });
  expect(posts[1]).toEqual({ url: `/api/workspace/trends/library/${item.id}/ideas`, body: { language: "en", version: 2 } });
  view.unmount(); render(<Trends {...props} />);
  await user.click(await screen.findByRole("button", { name: "Delete" }));
  expect(posts).toHaveLength(2);
  await user.click(within(screen.getByRole("group", { name: "Delete this link from Silver Bullet?" })).getByRole("button", { name: "Delete" }));
  await screen.findByText("Link deleted from your library");
  expect(posts[2].url).toBe(`/api/workspace/trends/library/${item.id}/delete`);
});

it("keeps failed save input and supports retry/load errors and empty results", async () => {
  let failed = true;
  vi.stubGlobal("fetch", vi.fn(async (_url: string, options: RequestInit) => options.method === "POST" ? response({}, 422) : failed ? response({}, 503) : response({ items: [], total: 0, offset: 0 })));
  render(<Trends {...props} />);
  await screen.findByText("Your library could not be loaded.");
  failed = false;
  const user = userEvent.setup();
  await user.click(screen.getByRole("button", { name: "Try again" }));
  await screen.findByRole("heading", { name: "Your collection starts here" });
  await user.click(screen.getByRole("button", { name: "+ Save trend" }));
  await user.type(screen.getByLabelText("Video link"), "https://evil.invalid/test");
  await user.type(screen.getByLabelText("Why I liked this video"), "Keep this note");
  await user.click(screen.getByRole("button", { name: "Save" }));
  await screen.findByText(/Could not save/);
  expect((screen.getByLabelText("Why I liked this video") as HTMLTextAreaElement).value).toBe("Keep this note");
});

it.each(["ru", "en"] as const)("explains unsupported publication links in %s and keeps the draft", async language => {
  const t = libraryCopy[language];
  vi.stubGlobal("fetch", vi.fn(async (_url: string, options: RequestInit) => options.method === "POST"
    ? response({ code: "invalid_publication_url" }, 422)
    : response({ items: [], total: 0, offset: 0 })));
  render(<Trends {...props} language={language} />);
  const user = userEvent.setup();
  await user.click(screen.getByRole("button", { name: `+ ${t.add}` }));
  await user.type(screen.getByLabelText(t.url), "https://vm.tiktok.com/synthetic/");
  await user.type(screen.getByLabelText(t.description), "Keep my original idea");
  await user.click(screen.getByRole("button", { name: t.save }));
  expect((await screen.findByRole("alert")).textContent).toBe(t.urlError);
  expect((screen.getByLabelText(t.description) as HTMLTextAreaElement).value).toBe("Keep my original idea");
});

it.each([201, 401, 403, 409, 422, 500])("proxy preserves library status %s and sanitizes validation errors", async status => {
  const body = status === 422 ? { detail: [{ loc: ["body", "url"], input: "private-input", ctx: { error: "private-context" } }] } : { id: item.id };
  vi.stubGlobal("fetch", vi.fn(async () => response(body, status)));
  vi.stubEnv("DECISION_API_URL", "http://127.0.0.1:18151");
  const result = await POST(new NextRequest("http://localhost/api/workspace/trends/library", {
    method: "POST", body: JSON.stringify({ url: item.original_url }),
  }), { params: Promise.resolve({ path: ["trends", "library"] }) });
  expect(result.status).toBe(status);
  if (status === 201) expect(await result.json()).toEqual(body);
  else if (status === 422) expect(await result.json()).toEqual({ detail: "Invalid publication URL", code: "invalid_publication_url" });
  else expect(await result.json()).toEqual({ detail: "Workspace is unavailable" });
});

it("disables library mutations in read-only mode", async () => {
  vi.stubGlobal("fetch", vi.fn(async () => response({ items: [item], total: 1, offset: 0 })));
  render(<Trends {...props} writable={false} />);
  await screen.findByRole("heading", { name: item.topic });
  for (const name of ["+ Save trend", "Edit note", "Delete", "Create my version ↗"]) expect((screen.getByRole("button", { name }) as HTMLButtonElement).disabled).toBe(true);
  expect(readOnlyRoute("GET", "/api/workspace/trends/library")).toBe(true);
  expect(readOnlyRoute("POST", "/api/workspace/trends/library")).toBe(false);
  expect(realPilotRoute("POST", "/api/workspace/trends/library", true)).toBe(true);
  expect(realPilotRoute("POST", "/api/workspace/trends/library", false)).toBe(false);
});

it("proxy forwards only allowlisted library commands, filters and credentials", async () => {
  const fetch = vi.fn(async () => response({ items: [] }));
  vi.stubGlobal("fetch", fetch); vi.stubEnv("DECISION_API_URL", "http://127.0.0.1:18151");
  const args = { params: Promise.resolve({ path: ["trends", "library"] }) };
  expect((await GET(new NextRequest("http://localhost/api/workspace/trends/library?platform=tiktok&search=exam&order=oldest&offset=24&limit=24"), args)).status).toBe(200);
  for (const query of ["platform=youtube", "url=https://localhost", "search=a&search=b", "offset=-1", "limit=1000", "category=foreign", "order=views"]) expect((await GET(new NextRequest(`http://localhost/api/workspace/trends/library?${query}`), args)).status).toBe(400);
  expect((await POST(new NextRequest("http://localhost/api/workspace/trends/library", { method: "POST", headers: { Origin: "http://localhost", "X-CSRF-Token": props.csrf, Cookie: "synthetic=session", Authorization: "Bearer do-not-forward" }, body: JSON.stringify({ url: item.original_url }) }), args)).status).toBe(200);
  expect(fetch.mock.calls[1]).toEqual(["http://127.0.0.1:18151/api/v1/workspace/trends/library", expect.objectContaining({ redirect: "error", headers: { Origin: "http://localhost", "X-CSRF-Token": props.csrf, Cookie: "synthetic=session", "Content-Type": "application/json" } })]);
  expect((await POST(new NextRequest("http://localhost/api/workspace/trends/library/collect", { method: "POST" }), { params: Promise.resolve({ path: ["trends", "library", "collect"] }) })).status).toBe(404);
});
