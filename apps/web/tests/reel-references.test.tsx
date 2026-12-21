import { afterEach, expect, it, vi } from "vitest";
import { cleanup, fireEvent, render, screen, within } from "@testing-library/react";
import { DraftEditor } from "../app/draft-editor";
import { briefCopy, draftCopy, Draft, emptyContext, referenceCopy, ReelReferenceCandidate } from "../lib/drafts";

const id = "09856c70-1234-4567-8901-123456789012";
const old: Draft = { id, version: 3, concept: "My manual title", objective: "My own message", hook: "My own opening", intended_content_format: "Short video", idea: "Explain a common process", explanation: "", uncertainty_kinds: [], creator_context: { ...emptyContext, topic: "My previous topic" }, readiness: { state: "INCOMPLETE", unresolved: ["audience"] } };
const scope = { accountId: id, token: "", csrf: "a".repeat(64) };
const candidate: ReelReferenceCandidate = { content_item_id: id, reference_identity: "b".repeat(64), published_at: "2026-10-08T12:00:00Z", permalink: null };
afterEach(() => { cleanup(); vi.unstubAllGlobals(); });

it.each(["en", "ru"] as const)("confirms reference subject, previews, saves and reopens without publication in %s", async language => {
  const r = referenceCopy[language], b = briefCopy[language], t = draftCopy[language];
  let persisted = old;
  const fetch = vi.fn(async (url: string, init?: RequestInit) => {
    if (url.includes("/references?")) return Response.json([candidate]);
    const body = JSON.parse(init!.body as string);
    if (url.endsWith("/prepare")) return Response.json({ concept: body.creator_context.reel_reference.topic_confirmed ? body.creator_context.reel_reference.topic : "[Choose a specific topic]", objective: "[Write your message]", hook: "[Choose audience]", intended_content_format: "[Choose format]", creator_context: body.creator_context, production_plan: { sequence: "[Choose example]", visual_plan: "[Choose format]", filming_instructions: "Record three takes", ending: "[Choose message]", cta: "", creator_reviewed: false }, readiness: { state: "INCOMPLETE", unresolved: body.creator_context.reel_reference.topic_confirmed ? ["message"] : ["topic", "message"] } });
    persisted = { ...persisted, ...body, version: 4, reference_state: "available" };
    return Response.json(persisted);
  });
  vi.stubGlobal("fetch", fetch);
  const view = render(<DraftEditor draft={old} scope={scope} language={language} onSaved={vi.fn()} onBack={vi.fn()} />);
  expect(fetch).not.toHaveBeenCalled();
  fireEvent.click(screen.getByRole("button", { name: r.choose }));
  const region = screen.getByRole("region", { name: r.title });
  fireEvent.click(await within(region).findByRole("radio"));
  expect(screen.getByLabelText(r.confirm)).toHaveProperty("disabled", true);
  expect(screen.queryByLabelText(b.topic)).toBeNull();
  const topic = language === "ru" ? "Как сложить бумажный конверт" : "Folding a paper envelope";
  fireEvent.change(screen.getByLabelText(r.topic), { target: { value: topic } });
  fireEvent.click(screen.getByRole("button", { name: b.prepare }));
  const unresolved = await screen.findByRole("region", { name: b.preview });
  expect(within(unresolved).getByText(b.topic)).toBeTruthy();
  expect(screen.getByLabelText(t.concept)).toHaveProperty("value", old.concept);
  fireEvent.click(screen.getByRole("button", { name: b.cancel }));
  fireEvent.click(screen.getByLabelText(r.confirm));
  fireEvent.click(screen.getByRole("button", { name: b.prepare }));
  const preview = await screen.findByRole("region", { name: b.preview });
  expect(within(preview).getByText(topic)).toBeTruthy();
  expect(within(preview).getByText(b.warning)).toBeTruthy();
  fireEvent.click(screen.getByRole("button", { name: b.replace }));
  fireEvent.click(screen.getByRole("button", { name: t.save }));
  await screen.findByText(t.saved);
  expect(persisted.id).toBe(old.id);
  expect(persisted.creator_context?.reel_reference?.topic_confirmed).toBe(true);
  expect(persisted.publication).toBeUndefined();
  expect(fetch.mock.calls.some(call => /link-publication|import|refresh|accept/.test(call[0]))).toBe(false);
  const saveCall = fetch.mock.calls.find(call => call[0].endsWith("/save"))!;
  expect(saveCall[1]!.headers).toMatchObject({ "X-CSRF-Token": scope.csrf });
  view.unmount(); render(<DraftEditor draft={persisted} scope={scope} language={language} onSaved={vi.fn()} onBack={vi.fn()} />);
  expect(screen.getByLabelText(r.topic)).toHaveProperty("value", topic);
  fireEvent.change(screen.getByLabelText(r.topic), { target: { value: "A different subject" } });
  expect(screen.getByLabelText(r.confirm)).toHaveProperty("checked", false);
  fireEvent.click(screen.getByRole("button", { name: r.remove }));
  expect(screen.getByLabelText(b.topic)).toHaveProperty("value", old.creator_context!.topic);
});

it("retains stale descriptions, restores reference selection after reload, and protects linked drafts", async () => {
  const draft: Draft = { ...old, reference_state: "unavailable", creator_context: { ...emptyContext, reel_reference: { ...candidate, kind: "creator_reel_reference", topic: "A retained subject", topic_confirmed: true } }, readiness: { state: "INCOMPLETE", unresolved: ["reel_reference"] } };
  vi.stubGlobal("fetch", vi.fn()
    .mockResolvedValueOnce(Response.json([]))
    .mockResolvedValueOnce(new Response("{}", { status: 409 }))
    .mockResolvedValueOnce(Response.json(draft))
    .mockResolvedValueOnce(Response.json([{ ...candidate, reference_identity: "c".repeat(64) }])));
  const view = render(<DraftEditor draft={draft} scope={scope} language="en" onSaved={vi.fn()} onBack={vi.fn()} />);
  expect(screen.getByLabelText(referenceCopy.en.topic)).toHaveProperty("value", "A retained subject");
  expect(screen.getAllByText(referenceCopy.en.unavailable).length).toBe(2);
  fireEvent.click(screen.getByRole("button", { name: referenceCopy.en.choose }));
  expect(await screen.findByText(referenceCopy.en.empty)).toBeTruthy();
  fireEvent.click(screen.getByRole("button", { name: draftCopy.en.save }));
  await screen.findByText(draftCopy.en.conflict);
  fireEvent.click(screen.getByRole("button", { name: draftCopy.en.reload }));
  const choose = await screen.findByRole("button", { name: referenceCopy.en.choose });
  expect(choose).toHaveProperty("disabled", false);
  fireEvent.click(choose);
  fireEvent.click(await within(screen.getByRole("region", { name: referenceCopy.en.title })).findByRole("radio"));
  expect(screen.getByLabelText(referenceCopy.en.confirm)).toHaveProperty("checked", false);
  expect(screen.getByLabelText(referenceCopy.en.topic)).toHaveProperty("value", "");
  view.unmount();
  render(<DraftEditor draft={{ ...draft, publication: { content_item_id: id, published_at: candidate.published_at, permalink: null, publication_identity: "a".repeat(64) } }} scope={scope} language="en" onSaved={vi.fn()} onBack={vi.fn()} />);
  expect(screen.queryByRole("button", { name: referenceCopy.en.choose })).toBeNull();
  expect(screen.getByLabelText(referenceCopy.en.topic).closest("fieldset")).toHaveProperty("disabled", true);
});
