import { afterEach, expect, it, vi } from "vitest";
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { readOnlyRoute } from "../lib/pilot-policy";
import { AccountContext, ReadOnlyContext } from "../app/account-context";
import { ReelCard } from "../app/reel-card";

const id = "11111111-1111-1111-1111-111111111111";
afterEach(() => { cleanup(); vi.useRealTimers(); });
it("admits only exact private image GETs in view mode", () => {
  for (const path of [`/api/workspace/content/${id}/thumbnail`, `/api/workspace/accounts/${id}/avatar`]) {
    expect(readOnlyRoute("GET", path)).toBe(true);
    for (const method of ["POST", "PUT", "DELETE", "HEAD"]) expect(readOnlyRoute(method, path)).toBe(false);
    expect(readOnlyRoute("GET", path + "/refresh")).toBe(false);
  }
  for (const path of [`/api/workspace/content/${id}/video`, "/api/instagram/start", "/api/instagram/status"]) expect(readOnlyRoute("GET", path)).toBe(false);
});
it("reads a local cover and keeps a stable placeholder on a missing image", () => {
  vi.useFakeTimers();
  const { container } = render(<ReadOnlyContext value={true}><AccountContext value={id}><ReelCard id={id} published={null} language="ru" permalink="https://www.instagram.com/reel/synthetic/" /></AccountContext></ReadOnlyContext>);
  const image = container.querySelector("img")!;
  expect(image.getAttribute("src")).toContain(`/api/workspace/content/${id}/thumbnail?account=${id}`);
  expect(container.querySelector("a")).toBeNull();
  fireEvent.error(image);
  expect(screen.getByLabelText("Обложка недоступна")).toBeTruthy();
  vi.advanceTimersByTime(120000);
  expect(container.querySelector("img")).toBeNull();
  expect(vi.getTimerCount()).toBe(0);
});
