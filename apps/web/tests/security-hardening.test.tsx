import { afterEach, expect, it, vi } from "vitest";
import { cleanup, render, screen, act } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { NextRequest } from "next/server";
import { AccountContext } from "../app/account-context";
import { InstagramConnection } from "../app/instagram-connection";
import { StudioEditor } from "../app/studio-editor";
import { realPilotRoute, pilotRoute } from "../lib/pilot-policy";
import { GET } from "../app/api/workspace/[...path]/route";

afterEach(() => { cleanup(); vi.unstubAllGlobals(); vi.unstubAllEnvs(); });
const a = "11111111-1111-1111-1111-111111111111", b = "22222222-2222-2222-2222-222222222222";
const session = { user_id: "u", creator_id: "c", csrf_token: "a".repeat(64), display_name: "Creator", expires_at: "2030-01-01" };

it("allows only the exact restricted Pause POST", () => {
  const path = `/api/instagram/${a}/import-pause`;
  expect(realPilotRoute("POST", path)).toBe(true);
  expect(pilotRoute("POST", path)).toBe(false);
  for (const method of ["GET", "DELETE", "PUT", "PATCH"]) expect(realPilotRoute(method, path)).toBe(false);
  for (const suffix of ["/", "-all", "/other"]) expect(realPilotRoute("POST", path + suffix)).toBe(false);
});

it("pins connection reads and ignores a late response from the previous account", async () => {
  let finishA!: (response: Response) => void;
  const fetch = vi.fn().mockImplementationOnce(() => new Promise<Response>(resolve => { finishA = resolve; }))
    .mockResolvedValueOnce(Response.json({ state: "connected", username: "beta", connection_id: "b" }));
  vi.stubGlobal("fetch", fetch);
  const view = render(<AccountContext.Provider value={a}><InstagramConnection session={session} language="en" /></AccountContext.Provider>);
  view.rerender(<AccountContext.Provider value={b}><InstagramConnection session={session} language="en" /></AccountContext.Provider>);
  expect(await screen.findByText("@beta")).toBeTruthy();
  await act(async () => finishA(Response.json({ state: "connected", username: "alpha", connection_id: "a" })));
  expect(screen.queryByText("@alpha")).toBeNull();
  expect(fetch.mock.calls[0][1].headers["X-Social-Account-Id"]).toBe(a);
  expect(fetch.mock.calls[1][1].headers["X-Social-Account-Id"]).toBe(b);
});

it("pages history and trash without accumulating all notes in the sidebar", async () => {
  const user = userEvent.setup();
  const fetch = vi.fn().mockImplementation(async (path: string, options: RequestInit) => {
    expect(new Headers(options.headers).get("X-Social-Account-Id")).toBe(a);
    const url = new URL(path, "http://localhost");
    const page2 = url.searchParams.has("cursor"), trash2 = url.searchParams.has("deleted_cursor");
    return Response.json({ notes: [{ id: page2 ? b : a, note: page2 ? "Old note" : "New note", created_at: "2026-10-29" }],
      deleted_notes: [{ id: trash2 ? b : a, note: trash2 ? "Old deleted" : "New deleted", created_at: "2026-10-29" }], jobs: [], next_cursor: page2 ? null : "page2", next_deleted_cursor: trash2 ? null : "trash2" });
  });
  vi.stubGlobal("fetch", fetch);
  render(<AccountContext.Provider value={a}><StudioEditor csrf={session.csrf_token} enabled language="en" /></AccountContext.Provider>);
  expect(await screen.findByRole("button", { name: "New note" })).toBeTruthy();
  await user.click(screen.getByRole("button", { name: "Next" }));
  expect(await screen.findByRole("button", { name: "Old note" })).toBeTruthy();
  expect(screen.queryByRole("button", { name: "New note" })).toBeNull();
  await user.click(screen.getByRole("button", { name: "Trash (1)" }));
  const next = screen.getAllByRole("button", { name: "Next" }).at(-1)!;
  await user.click(next);
  expect(await screen.findByRole("button", { name: "Old deleted" })).toBeTruthy();
  expect(screen.queryByRole("button", { name: "New deleted" })).toBeNull();
});

it("allows bounded history queries and rejects duplicates and unrelated parameters", async () => {
  vi.stubEnv("DECISION_API_URL", "http://127.0.0.1:8000");
  const fetch = vi.fn().mockResolvedValue(Response.json({ notes: [], deleted_notes: [], jobs: [], next_cursor: null }));
  vi.stubGlobal("fetch", fetch);
  const args = { params: Promise.resolve({ path: ["studio", "history"] }) };
  const response = await GET(new NextRequest("http://localhost/api/workspace/studio/history?cursor=abc&limit=50&search=old", { headers: { "X-Social-Account-Id": a } }), args);
  expect(response.status).toBe(200);
  for (const query of ["cursor=a&cursor=b", "limit=51", "account=foreign", "search=" + "x".repeat(201)]) {
    expect((await GET(new NextRequest("http://localhost/api/workspace/studio/history?" + query), args)).status).toBe(400);
  }
  expect(fetch).toHaveBeenCalledOnce();
});
