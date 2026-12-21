import { afterEach, describe, expect, it, vi } from "vitest";
import { cleanup, render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { InstagramImport } from "../app/instagram-import";
import { instagramDictionary } from "../lib/instagram-i18n";
const session = { user_id: "u", creator_id: "c", csrf_token: "a".repeat(64), display_name: "Creator", expires_at: "2026-10-07" };
const accountId = "12345678-1234-1234-1234-123456789abc";
const status = { state: "idle", discovered: 0, imported: 0, created: 0, skipped: 0, queued_for_analysis: 0, metrics_available: true };
afterEach(() => { cleanup(); vi.unstubAllGlobals(); });
describe.each(["en", "ru"] as const)("content import %s", language => {
  const t = instagramDictionary(language);
  it("starts explicitly with session CSRF and shows honest counts", async () => {
    const fetch = vi.fn().mockImplementation((url: string, options: { method: string }) => Promise.resolve(Response.json(url.endsWith("imported-content") ? [] : options.method === "POST" ? { ...status, state: "completed", discovered: 7, imported: 4, queued_for_analysis: 4 } : status)));
    vi.stubGlobal("fetch", fetch);
    render(<InstagramImport accountId={accountId} session={session} language={language} />);
    expect(await screen.findByText(t.next)).toBeTruthy();
    await userEvent.setup().click(screen.getByRole("button", { name: t.importContent }));
    expect(await screen.findByText(`4 ${t.queued}`)).toBeTruthy();
    expect(screen.getByText(t.analysisPending)).toBeTruthy();
    expect(fetch.mock.calls.find(call => call[0].endsWith("/import"))?.[1]).toMatchObject({ method: "POST", headers: { "X-CSRF-Token": session.csrf_token } });
  });
  it.each(["completed", "partial", "failed"])("renders %s and missing insights without technical errors", async state => {
    vi.stubGlobal("fetch", vi.fn().mockImplementation((url: string) => Promise.resolve(Response.json(url.endsWith("imported-content") ? [{ id: "internal-id", caption: null, published_at: "2026-09-30T07:00:00Z" }] : { ...status, state, metrics_available: false, error: "private technical details" }))));
    render(<InstagramImport accountId={accountId} session={session} language={language} />);
    expect(await screen.findByText(t.metricsMissing)).toBeTruthy();
    expect(screen.getByText(state === "completed" ? t.empty : state === "partial" ? t.partial : t.importError)).toBeTruthy();
    expect(await screen.findByText(t.importedContent)).toBeTruthy();
    expect(screen.queryByText("private technical details")).toBeNull();
  });
});
