import { afterEach, expect, it, vi } from "vitest";
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { CreatorWorkspace } from "../app/creator-workspace";
import { DraftEditor } from "../app/draft-editor";
import { Draft, draftCopy } from "../lib/drafts";
import { dictionary } from "../lib/i18n";
import { workspaceDictionary } from "../lib/workspace-i18n";
import { workspaceFixture } from "./workspace-fixtures";
import { CreatorDecision } from "../lib/decisions";

const session = { user_id: "u", creator_id: "c", csrf_token: "a".repeat(64), expires_at: "2026-10-07", display_name: "Pilot" };
const id = "09856c70-1234-4567-8901-123456789012";
const brief: Draft = { id, version: 1, objective: "General idea without measured expectation", concept: "Working concept", hook: "", intended_content_format: "short_video", idea: "Explain a common process", explanation: "General idea", uncertainty_kinds: ["semantic_unmeasured"] };
const decision: CreatorDecision = { schema_version: 1, presentation_policy: "v1", decision_id: id, social_account_id: id, available_at: "2026-10-07T10:00:00Z", canonical_status: "generic_ideation", status_label: "", headline: brief.idea, evidence_summary: "", evidence: [], uncertainties: [], uncertainty_kinds: ["semantic_unmeasured"], limitations: [], limitation_kinds: [], action: brief.idea, experiment: null, abstention_reason: null, disposition: null, can_accept: false, can_reject: false, execution_id: null, execution_protocol: null, trials: [], linked_trials: 0, outcome: null };
afterEach(() => { cleanup(); vi.unstubAllGlobals(); });

it.each(["en", "ru"] as const)("uses, saves and resumes one generic draft in %s", async language => {
  const fixture = workspaceFixture("partially_analyzed"); fixture.poll_after_seconds = null;
  fixture.results.decision = { ...decision }; fixture.results.decision_available = true;
  let persisted = { ...brief, concept: language === "ru" ? "Объясните привычный процесс" : brief.idea, objective: language === "ru" ? "Объясните привычный процесс" : brief.idea, intended_content_format: language === "ru" ? "Короткое видео" : "Short video" }; let created = false;
  const fetch = vi.fn(async (url: string, init?: RequestInit) => {
    if (url.endsWith("/status")) return Response.json(fixture);
    if (url.endsWith("/use")) { created = true; fixture.results.decision = { ...decision, draft_id: id }; return Response.json(persisted); }
    if (url.endsWith("/drafts")) return Response.json(created ? [persisted] : []);
    if (url.endsWith("/save")) { persisted = { ...persisted, ...JSON.parse(init!.body as string), version: persisted.version + 1 }; return Response.json(persisted); }
    return Response.json(persisted);
  });
  vi.stubGlobal("fetch", fetch); const user = userEvent.setup();
  const t = draftCopy[language], d = dictionary(language), w = workspaceDictionary(language);
  const view = render(<CreatorWorkspace session={session} language={language} />);
  const use = await screen.findByRole("button", { name: t.use });
  const recommendation = screen.getByRole("region", { name: d.recommendation });
  const analysis = screen.getAllByRole("region", { name: w.partially_analyzed })[0];
  expect(recommendation.compareDocumentPosition(analysis) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
  expect(screen.getAllByRole("button", { name: d.refresh }).every(button => button.classList.contains("secondary"))).toBe(true);
  fireEvent.click(use); fireEvent.click(use);
  await screen.findByRole("heading", { name: t.title });
  expect(fetch.mock.calls.filter(call => call[0].endsWith("/use"))).toHaveLength(1);
  expect(screen.getByText(t.note)).toBeTruthy();
  expect(screen.getByLabelText(t.concept)).toHaveProperty("value", persisted.concept);
  expect(screen.getByLabelText(t.objective)).toHaveProperty("value", persisted.objective);
  expect(screen.getByLabelText(t.intended_content_format)).toHaveProperty("value", persisted.intended_content_format);
  expect(screen.queryByText(id)).toBeNull();
  await user.clear(screen.getByLabelText(t.concept)); await user.type(screen.getByLabelText(t.concept), "Edited concept");
  await user.click(screen.getByRole("button", { name: t.save }));
  expect(await screen.findByText(t.saved)).toBeTruthy();
  await user.click(screen.getByRole("button", { name: t.back }));
  await user.click(screen.getByRole("button", { name: t.continue }));
  expect(await screen.findByDisplayValue("Edited concept")).toBeTruthy();
  view.unmount(); render(<CreatorWorkspace session={session} language={language} />);
  await user.click(await screen.findByRole("button", { name: t.continue }));
  expect(await screen.findByDisplayValue("Edited concept")).toBeTruthy();
  expect(fetch.mock.calls.filter(call => call[0].endsWith("/use"))).toHaveLength(1);
  expect(fetch.mock.calls.some(call => /instagram|import|refresh/.test(call[0]))).toBe(false);
});
it("keeps unsaved edits on conflict and explicitly reloads", async () => {
  vi.stubGlobal("fetch", vi.fn().mockResolvedValueOnce(new Response("{}", { status: 409 })).mockResolvedValueOnce(Response.json({ ...brief, version: 3, concept: "Saved elsewhere" })));
  render(<DraftEditor draft={brief} scope={{ accountId: id, token: "", csrf: session.csrf_token }} language="en" onSaved={vi.fn()} onBack={vi.fn()} />);
  fireEvent.change(screen.getByLabelText(draftCopy.en.concept), { target: { value: "My unsaved edits" } });
  fireEvent.click(screen.getByRole("button", { name: draftCopy.en.save }));
  expect(await screen.findByRole("alert")).toHaveProperty("textContent", draftCopy.en.conflict);
  expect(screen.getByDisplayValue("My unsaved edits")).toBeTruthy();
  fireEvent.click(screen.getByRole("button", { name: draftCopy.en.reload }));
  await waitFor(() => expect(screen.getByDisplayValue("Saved elsewhere")).toBeTruthy());
});

it.each(["en", "ru"] as const)("requires explicit saved-draft publication confirmation in %s", async language => {
  const { publicationCopy } = await import("../lib/drafts");
  const p = publicationCopy[language];
  const publication = { content_item_id: id, published_at: "2026-10-08T12:00:00Z", permalink: "https://www.instagram.com/reel/synthetic-test/", publication_identity: "b".repeat(64) };
  const linked: Draft = { ...brief, version: 2, publication, observations: [ { horizon: "24h", state: "pending" }, { horizon: "72h", state: "available" }, { horizon: "7d", state: "unavailable" } ] };
  const fetch = vi.fn(async (url: string) => url.includes("/publications?") ? Response.json([publication]) : Response.json(linked));
  vi.stubGlobal("fetch", fetch);
  render(<DraftEditor draft={brief} scope={{ accountId: id, token: "", csrf: session.csrf_token }} language={language} onSaved={vi.fn()} onBack={vi.fn()} />);
  expect(fetch).not.toHaveBeenCalled();
  fireEvent.click(screen.getByRole("button", { name: p.choose }));
  fireEvent.click(await screen.findByRole("radio"));
  expect(screen.getByRole("checkbox")).not.toHaveProperty("checked", true);
  expect(screen.getByRole("button", { name: p.link })).toHaveProperty("disabled", true);
  expect(fetch.mock.calls.filter(call => call[0].endsWith("/link-publication"))).toHaveLength(0);
  fireEvent.click(screen.getByRole("checkbox"));
  fireEvent.click(screen.getByRole("button", { name: p.link }));
  fireEvent.click(screen.getByRole("button", { name: p.link }));
  expect(await screen.findByText(p.linked)).toBeTruthy();
  expect(fetch.mock.calls.filter(call => call[0].endsWith("/link-publication"))).toHaveLength(1);
  expect(screen.getByText(`24h · ${p.pending}`)).toBeTruthy();
  expect(screen.getByText(`72h · ${p.available}`)).toBeTruthy();
  expect(screen.getByText(`7d · ${p.unavailable}`)).toBeTruthy();
  expect(screen.getByText(p.note)).toBeTruthy();
  expect(screen.getByLabelText(draftCopy[language].concept)).toHaveProperty("readOnly", true);
  expect(screen.queryByRole("button", { name: draftCopy[language].save })).toBeNull();
  expect(screen.getByRole("link", { name: p.open }).getAttribute("rel")).toBe("noopener noreferrer");
});

it("requires saving local edits before selecting a publication and preserves them on link conflicts", async () => {
  const { publicationCopy } = await import("../lib/drafts");
  const p = publicationCopy.en;
  vi.stubGlobal("fetch", vi.fn().mockResolvedValue(new Response("{}", { status: 409 })));
  render(<DraftEditor draft={brief} scope={{ accountId: id, token: "", csrf: session.csrf_token }} language="en" onSaved={vi.fn()} onBack={vi.fn()} />);
  fireEvent.change(screen.getByLabelText(draftCopy.en.concept), { target: { value: "Unsaved concept" } });
  expect(screen.queryByRole("button", { name: p.choose })).toBeNull();
  expect(screen.getByText(p.unsaved)).toBeTruthy();
  fireEvent.click(screen.getByRole("button", { name: draftCopy.en.save }));
  expect(await screen.findByText(draftCopy.en.conflict)).toBeTruthy();
  expect(screen.getByDisplayValue("Unsaved concept")).toBeTruthy();
});

it("shows one reload action when the publication conflicts", async () => {
  const { publicationCopy } = await import("../lib/drafts");
  const p = publicationCopy.en;
  const publication = { content_item_id: id, published_at: "2026-10-08T12:00:00Z", permalink: null, publication_identity: "b".repeat(64) };
  vi.stubGlobal("fetch", vi.fn().mockResolvedValueOnce(Response.json([publication])).mockResolvedValueOnce(new Response("{}", { status: 409 })));
  render(<DraftEditor draft={brief} scope={{ accountId: id, token: "", csrf: session.csrf_token }} language="en" onSaved={vi.fn()} onBack={vi.fn()} />);
  fireEvent.click(screen.getByRole("button", { name: p.choose }));
  fireEvent.click(await screen.findByRole("radio"));
  fireEvent.click(screen.getByRole("checkbox"));
  fireEvent.click(screen.getByRole("button", { name: p.link }));
  expect(await screen.findByRole("alert")).toHaveProperty("textContent", p.conflict);
  expect(screen.getAllByRole("button", { name: draftCopy.en.reload })).toHaveLength(1);
  expect(screen.getByDisplayValue(brief.concept)).toBeTruthy();
});
