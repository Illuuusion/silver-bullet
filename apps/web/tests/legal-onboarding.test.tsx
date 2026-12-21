import { afterEach, describe, expect, it, vi } from "vitest";
import { cleanup, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { LegalConfirmation } from "../app/legal-confirmation";
import LegalPage from "../app/legal/page";
import type { LegalDocument } from "../lib/legal";

const docs: LegalDocument[] = ["agreement", "privacy"].map(kind => ({
  document_id: kind === "agreement" ? "user-agreement" : "privacy-policy", kind: kind as "agreement" | "privacy",
  version: "synthetic-1", language: "ru", sha256: "a".repeat(64), title: kind, content: "Синтетический полный текст <script>не HTML</script>",
  status: "active", effective_at: "2026-11-06T00:00:00Z",
}));
const response = (data: unknown) => new Response(JSON.stringify(data), { headers: { "Content-Type": "application/json" } });
afterEach(() => { cleanup(); vi.unstubAllGlobals(); window.history.replaceState(null, "", "/"); window.localStorage.clear(); });

describe.each(["ru", "en"] as const)("legal onboarding %s", language => {
  it("requires independent unchecked confirmations and pins the text, with no optional marketing", async () => {
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(response({ enabled: true, documents: docs })));
    const changed = vi.fn(), user = userEvent.setup();
    render(<LegalConfirmation language={language} onChange={changed} />);
    const checks = await screen.findAllByRole("checkbox");
    expect(checks.length).toBe(2);
    expect(checks.every(el => !(el as HTMLInputElement).checked)).toBe(true);
    expect(changed).toHaveBeenLastCalledWith(null, true);
    expect(screen.getAllByRole("link")[0].getAttribute("href")).toContain("version=synthetic-1");
    await user.click(checks[0]);
    expect(changed).toHaveBeenLastCalledWith(null, true);
    await user.click(checks[1]);
    expect(changed).toHaveBeenLastCalledWith(expect.objectContaining({
      accepted: true, privacy_acknowledged: true,
      agreement: { document_id: "user-agreement", language: "ru", version: "synthetic-1", sha256: "a".repeat(64) },
    }), true);
    await user.click(checks[0]);
    expect(changed).toHaveBeenLastCalledWith(null, true);
  });
  it("shows drafts without obtaining acceptance", async () => {
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(response({ enabled: false, documents: docs.map(d => ({ ...d, status: "draft" })) })));
    const changed = vi.fn(); render(<LegalConfirmation language={language} onChange={changed} />);
    await waitFor(() => expect(changed).toHaveBeenLastCalledWith(null, false));
    expect(screen.queryByRole("checkbox")).toBeNull();
  });
  it("does not permit confirmation if documents fail to load", async () => {
    vi.stubGlobal("fetch", vi.fn().mockRejectedValue(Error("offline")));
    const changed = vi.fn(); render(<LegalConfirmation language={language} onChange={changed} />);
    expect(await screen.findByRole("alert")).toBeTruthy();
    expect(changed).toHaveBeenLastCalledWith(null, true);
    expect(screen.queryByRole("checkbox")).toBeNull();
  });
});

it("opens an exact archived version without authentication and renders text safely", async () => {
  window.history.replaceState(null, "", "/legal?document=user-agreement&version=synthetic-1&language=ru");
  const fetch = vi.fn().mockResolvedValue(response({ ...docs[0], status: "retired" }));
  vi.stubGlobal("fetch", fetch); render(<LegalPage />);
  expect(await screen.findByText(docs[0].content)).toBeTruthy();
  expect(document.querySelector("article script")).toBeNull();
  expect(fetch.mock.calls[0][0]).toBe("/api/auth/legal/documents/user-agreement/synthetic-1/ru");
});
