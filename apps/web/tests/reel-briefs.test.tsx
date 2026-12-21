import { afterEach, expect, it, vi } from "vitest";
import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { DraftEditor } from "../app/draft-editor";
import { briefCopy, draftCopy, Draft, emptyContext, PreparedBrief, publicationCopy } from "../lib/drafts";

const id = "09856c70-1234-4567-8901-123456789012";
const old: Draft = { id, version: 3, concept: "Explain a common process", objective: "Explain a common process", hook: "", intended_content_format: "Short video", idea: "Explain a common process", explanation: "", uncertainty_kinds: [], readiness: { state: "INCOMPLETE", unresolved: ["topic", "audience", "production_plan"] } };
const scope = { accountId: id, token: "", csrf: "a".repeat(64) };
afterEach(() => { cleanup(); vi.unstubAllGlobals(); vi.restoreAllMocks(); });

it.each(["en", "ru"] as const)("protects dirty navigation and removes unload protection after saving in %s", async language => {
  const onBack = vi.fn(), confirm = vi.spyOn(window, "confirm").mockReturnValue(false);
  vi.stubGlobal("fetch", vi.fn(async (_url: string, init: RequestInit) => Response.json({ ...old, ...JSON.parse(init.body as string), version: 4 })));
  const view = render(<DraftEditor draft={old} scope={scope} language={language} onSaved={vi.fn()} onBack={onBack} />);
  const unload = () => { const event = new Event("beforeunload", { cancelable: true }); window.dispatchEvent(event); return event.defaultPrevented; };
  expect(unload()).toBe(false);
  fireEvent.click(screen.getByRole("button", { name: draftCopy[language].back }));
  expect(onBack).toHaveBeenCalledTimes(1); expect(confirm).not.toHaveBeenCalled();
  onBack.mockClear();
  fireEvent.change(screen.getByLabelText(briefCopy[language].topic), { target: { value: "A specific unsaved topic" } });
  expect(unload()).toBe(true);
  fireEvent.click(screen.getByRole("button", { name: draftCopy[language].back }));
  expect(onBack).not.toHaveBeenCalled();
  expect(screen.getByLabelText(briefCopy[language].topic)).toHaveProperty("value", "A specific unsaved topic");
  expect(confirm).toHaveBeenCalledWith(language === "ru" ? "Уйти без сохранения? Ваши правки будут потеряны." : "Leave without saving? Your edits will be lost.");
  confirm.mockReturnValue(true);
  fireEvent.click(screen.getByRole("button", { name: draftCopy[language].back }));
  expect(onBack).toHaveBeenCalledTimes(1);
  fireEvent.click(screen.getByRole("button", { name: draftCopy[language].save }));
  await screen.findByText(draftCopy[language].saved);
  await waitFor(() => expect(unload()).toBe(false));
  fireEvent.change(screen.getByLabelText(briefCopy[language].topic), { target: { value: "Another unsaved topic" } });
  expect(unload()).toBe(true);
  view.unmount(); expect(unload()).toBe(false);
});

it.each(["en", "ru"] as const)("clarifies, previews, explicitly replaces, saves and reopens the existing draft in %s", async language => {
  const b = briefCopy[language], t = draftCopy[language];
  const prepared: PreparedBrief = { concept: "Folding a paper envelope", objective: "Fold the corners inward", hook: "Paper crafters: here is my envelope", intended_content_format: "Hands-only demonstration", creator_context: { ...emptyContext, topic: "Folding a paper envelope", audience: "Beginner paper crafters", goal: "Make an envelope", recording_format: "hands", message: "Fold the corners inward", example: "Fold the corners, then close the flap" }, production_plan: { sequence: "1. Show the sheet\n2. Fold corners\n3. Close the flap", visual_plan: "Frame hands closely", filming_instructions: "Record three short takes", ending: "Fold the corners inward", cta: "", creator_reviewed: false }, readiness: { state: "INCOMPLETE", unresolved: ["creator_review"] } };
  let persisted = old;
  const fetch = vi.fn(async (url: string, init?: RequestInit) => {
    if (url.endsWith("/prepare")) return Response.json(prepared);
    if (url.endsWith("/save")) {
      const body = JSON.parse(init!.body as string);
      persisted = { ...persisted, ...body, version: persisted.version + 1, readiness: { state: body.production_plan.creator_reviewed ? "READY_TO_FILM" : "INCOMPLETE", unresolved: body.production_plan.creator_reviewed ? [] : ["creator_review"] } };
    }
    return Response.json(persisted);
  });
  vi.stubGlobal("fetch", fetch);
  const view = render(<DraftEditor draft={old} scope={scope} language={language} onSaved={vi.fn()} onBack={vi.fn()} />);
  expect(fetch).not.toHaveBeenCalled();
  expect(screen.getByLabelText(t.concept)).toHaveProperty("value", old.concept);
  expect(screen.getByText(b.source)).toBeTruthy();
  for (const field of ["topic", "audience", "goal", "message", "example"] as const) fireEvent.change(screen.getByLabelText(b[field]), { target: { value: prepared.creator_context[field] } });
  fireEvent.change(screen.getByLabelText(b.recording_format), { target: { value: "hands" } });
  fireEvent.click(screen.getByRole("button", { name: b.prepare }));
  const preview = await screen.findByRole("region", { name: b.preview });
  expect(within(preview).getByText(b.warning)).toBeTruthy();
  expect(screen.getByLabelText(t.concept)).toHaveProperty("value", old.concept);
  expect(fetch.mock.calls.filter(call => call[0].endsWith("/save"))).toHaveLength(0);
  fireEvent.click(within(preview).getByRole("button", { name: b.cancel }));
  expect(screen.getByLabelText(t.concept)).toHaveProperty("value", old.concept);
  fireEvent.click(screen.getByRole("button", { name: b.prepare }));
  fireEvent.click(await screen.findByRole("button", { name: b.replace }));
  expect(screen.getByLabelText(t.concept)).toHaveProperty("value", prepared.concept);
  expect(screen.getByText(b.unsaved)).toBeTruthy();
  fireEvent.click(screen.getByLabelText(b.review));
  fireEvent.click(screen.getByRole("button", { name: t.save }));
  await screen.findByText(t.saved);
  expect(screen.getByText(`${b.ready} · ${b.saved}`)).toBeTruthy();
  expect(persisted.id).toBe(id); expect(persisted.version).toBe(4);
  view.unmount(); render(<DraftEditor draft={persisted} scope={scope} language={language} onSaved={vi.fn()} onBack={vi.fn()} />);
  expect(screen.getByLabelText(b.sequence)).toHaveProperty("value", prepared.production_plan.sequence);
  fireEvent.change(screen.getByLabelText(t.hook), { target: { value: "My revised opening" } });
  expect(screen.getByLabelText(b.review)).toHaveProperty("checked", false);
  expect(screen.queryByText(`${b.ready} · ${b.saved}`)).toBeNull();
  expect(fetch.mock.calls.some(call => /import|refresh|instagram|accept/.test(call[0]))).toBe(false);
});

it.each(["en", "ru"] as const)("keeps unknown context unresolved in %s", async language => {
  const b = briefCopy[language];
  const prepared = { concept: "[Choose a topic]", objective: "[Choose a message]", hook: "[Choose an opening]", intended_content_format: "[Choose format]", creator_context: emptyContext, production_plan: { sequence: "[Choose your example]", visual_plan: "[Choose format]", filming_instructions: "Record three takes", ending: "[Choose ending]", cta: "", creator_reviewed: false }, readiness: { state: "INCOMPLETE", unresolved: ["topic", "audience", "goal", "recording_format", "message", "example", "creator_review"] } };
  vi.stubGlobal("fetch", vi.fn().mockResolvedValue(Response.json(prepared)));
  render(<DraftEditor draft={old} scope={scope} language={language} onSaved={vi.fn()} onBack={vi.fn()} />);
  fireEvent.click(screen.getByRole("button", { name: b.prepare }));
  const preview = await screen.findByRole("region", { name: b.preview });
  for (const key of prepared.readiness.unresolved) expect(within(preview).getByText(b[key as keyof typeof b])).toBeTruthy();
  expect(screen.queryByText(b.ready)).toBeNull();
});

it("retains manual edits after a preparation conflict or error and protects publication history", async () => {
  vi.stubGlobal("fetch", vi.fn().mockResolvedValueOnce(new Response("{}", { status: 409 })).mockResolvedValueOnce(new Response("{}", { status: 503 })));
  const b = briefCopy.en;
  const view = render(<DraftEditor draft={old} scope={scope} language="en" onSaved={vi.fn()} onBack={vi.fn()} />);
  fireEvent.change(screen.getByLabelText(draftCopy.en.hook), { target: { value: "My own hook" } });
  fireEvent.click(screen.getByRole("button", { name: b.prepare }));
  expect(await screen.findByRole("alert")).toHaveProperty("textContent", draftCopy.en.conflict);
  expect(screen.getByLabelText(draftCopy.en.hook)).toHaveProperty("value", "My own hook");
  fireEvent.click(screen.getByRole("button", { name: b.prepare }));
  expect(await screen.findByRole("alert")).toHaveProperty("textContent", draftCopy.en.error);
  view.unmount();
  render(<DraftEditor draft={{ ...old, publication: { content_item_id: id, published_at: "2026-10-08T12:00:00Z", permalink: null, publication_identity: "b".repeat(64) } }} scope={scope} language="en" onSaved={vi.fn()} onBack={vi.fn()} />);
  expect(screen.queryByRole("button", { name: b.prepare })).toBeNull();
  expect(screen.queryByRole("button", { name: draftCopy.en.save })).toBeNull();
  expect(screen.getByLabelText(b.topic).closest("fieldset")).toHaveProperty("disabled", true);
  expect(screen.getByRole("heading", { name: publicationCopy.en.linked })).toBeTruthy();
});
