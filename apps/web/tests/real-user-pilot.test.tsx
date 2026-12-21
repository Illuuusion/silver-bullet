import { afterEach, expect, it, vi } from "vitest";
import { cleanup, render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { pilotRoute, realPilotRoute } from "../lib/pilot-policy";
import { PilotInsights } from "../app/pilot-insights";
it("serves the approved sidebar emblem without admitting other public files or writes", () => {
  for (const route of [pilotRoute, realPilotRoute]) {
    expect(route("GET", "/silver-bullet-sb-sidebar-transparent.png")).toBe(true);
    expect(route("GET", "/other-branding.png")).toBe(false);
    for (const method of ["POST", "PUT", "DELETE"]) expect(route(method, "/silver-bullet-sb-sidebar-transparent.png")).toBe(false);
  }
});
it("gates note deletion and restoration behind the enabled local Studio profile", () => {
  const id = "00000000-0000-0000-0000-000000000001";
  for (const action of ["delete", "restore"]) {
    const path = `/api/workspace/studio/notes/${id}/${action}`;
    expect(realPilotRoute("POST", path, true)).toBe(true);
    expect(realPilotRoute("POST", path, false)).toBe(false);
    expect(realPilotRoute("GET", path, true)).toBe(false);
  }
});
afterEach(() => { cleanup(); vi.unstubAllGlobals(); });
it("admits callback/import only in real profile and keeps all operator routes denied", () => {
  const uuid = "00000000-0000-0000-0000-000000000001";
  for (const [method, path] of [["GET", "/connect/instagram/callback"], ["POST", "/api/instagram/start"], ["POST", `/api/instagram/${uuid}/import`], ["GET", "/api/workspace/insights"]]) {
    expect(realPilotRoute(method, path)).toBe(true); expect(pilotRoute(method, path)).toBe(false);
  }
  for (const method of ["GET", "POST", "PUT", "DELETE"]) for (const path of ["/dev/operator", "/__dev/mail", "/docs", "/api/auth/dev-login", "/api/auth/instagram/start", "/api/auth/email/start", "/api/instagram/mock/consent", "/api/recommendations/generate"]) expect(realPilotRoute(method, path)).toBe(false);
});
it("reads stored metrics only on request and distinguishes unavailable from zero", async () => {
  const fetch = vi.fn().mockResolvedValue(new Response(JSON.stringify([{ content_id: "owned", media_id: "media", caption: "Test caption", published_at: null, metrics: { views: { value: "0", observed_at: "2026-10-19T00:00:00Z" }, reach: null } }])));
  vi.stubGlobal("fetch", fetch); render(<PilotInsights account="owned" language="ru" />);
  expect(fetch).not.toHaveBeenCalled();
  await userEvent.click(screen.getByRole("button"));
  expect(await screen.findByText("Нет данных")).toBeTruthy();
  expect(screen.getByText(/^0/)).toBeTruthy();
  expect(fetch.mock.calls[0][0]).toBe("/api/workspace/insights");
});
