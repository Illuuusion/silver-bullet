import { cleanup, render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, expect, it, vi } from "vitest";
import { StudioEditor } from "../app/studio-editor";
import { generationError, studioCopy } from "../lib/studio-i18n";
import { visibleResult } from "../lib/studio";

afterEach(() => { cleanup(); vi.unstubAllGlobals(); });

it.each(["ru", "en"] as const)("%s preserves a note after a typed failure and retries with a new command", async language => {
  const t = studioCopy[language], id = "11111111-1111-4111-8111-111111111111";
  const note = { id, note: "Synthetic original idea", language, version: 1, created_at: "2026-11-04", revisions: [] };
  const commands: { command_id: string }[] = [];
  let failed = false;
  const job = { id, target_id: id, kind: "script", state: "failed", error: "model_timeout", result_id: null };
  vi.stubGlobal("fetch", vi.fn(async (url: string, options?: RequestInit) => {
    let body: unknown = note;
    if (url.endsWith("/history")) body = { notes: failed ? [note] : [], jobs: failed ? [job] : [] };
    if (url.endsWith("/generate")) { commands.push(JSON.parse(options!.body as string)); failed = true; body = job; }
    return new Response(JSON.stringify(body), { status: 200 });
  }));
  const user = userEvent.setup();
  render(<StudioEditor language={language} csrf={"a".repeat(64)} enabled />);
  await user.type(screen.getByRole("textbox", { name: t.prompt }), note.note);
  await user.click(screen.getByRole("button", { name: t.create }));
  await screen.findByText(generationError(language, "model_timeout"));
  expect((screen.getByRole("textbox", { name: t.prompt }) as HTMLTextAreaElement).value).toBe(note.note);
  expect(screen.queryByRole("article")).toBeNull();
  await user.click(screen.getByRole("button", { name: t.create }));
  expect(commands).toHaveLength(2);
  expect(commands[0].command_id).not.toBe(commands[1].command_id);
});

it("does not expose unknown diagnostic text to the user", () => {
  expect(generationError("ru", "private transport or source text")).toBe(studioCopy.ru.error);
  expect(generationError("en", "private transport or source text")).toBe(studioCopy.en.error);
});

it("measures actual result delivery and excludes timestamps before this page or in the future", () => {
  const measure = vi.fn(), now = vi.spyOn(Date, "now").mockReturnValue(10000);
  vi.stubGlobal("performance", { now: () => 1000, measure });
  vi.stubGlobal("requestAnimationFrame", (callback: FrameRequestCallback) => { callback(1000); return 1; });
  try {
    visibleResult(new Date(9500).toISOString());
    expect(measure).toHaveBeenCalledWith("studio.generation.result_delivery", { end: 1000, duration: 500 });
    visibleResult(new Date(1000).toISOString());
    visibleResult(new Date(11000).toISOString());
    visibleResult("invalid");
    expect(measure).toHaveBeenCalledTimes(1);
  } finally { now.mockRestore(); }
});

it.each(["resource_wait", "context_preparation", "generation", "validation", "saving"])("restores factual %s status from history after remount and allows cancellation", async stage => {
  const t = studioCopy.ru, id = "11111111-1111-4111-8111-111111111111";
  const note = { id, note: "Синтетическая идея для проверки статуса", language: "ru", version: 1, created_at: "2026-11-04", revisions: [] };
  let canceled = false;
  const calls: string[] = [];
  vi.stubGlobal("fetch", vi.fn(async (url: string) => {
    calls.push(url);
    if (url.endsWith("/cancel")) canceled = true;
    const job = { id, target_id: id, kind: "script", state: canceled ? "canceled" : "processing", stage: canceled ? null : stage, error: null, result_id: null };
    return new Response(JSON.stringify(url.endsWith("/history") ? { notes: [note], jobs: [job] } : note), { status: 200 });
  }));
  const user = userEvent.setup();
  const first = render(<StudioEditor language="ru" csrf={"a".repeat(64)} enabled />);
  await user.click(await screen.findByRole("button", { name: note.note }));
  expect(await screen.findByText(t.generationStages[stage])).toBeTruthy();
  first.unmount();
  render(<StudioEditor language="ru" csrf={"a".repeat(64)} enabled />);
  await user.click(await screen.findByRole("button", { name: note.note }));
  expect(await screen.findByText(t.generationStages[stage])).toBeTruthy();
  expect((screen.getByRole("button", { name: t.create }) as HTMLButtonElement).disabled).toBe(true);
  expect(screen.getByRole("status").textContent).not.toContain("%");
  await user.click(screen.getByRole("button", { name: t.cancel }));
  expect(calls.some(url => url.endsWith("/cancel"))).toBe(true);
  expect(screen.queryByText(t.generationStages[stage])).toBeNull();
  expect((screen.getByRole("textbox", { name: t.prompt }) as HTMLTextAreaElement).value).toBe(note.note);
  expect(calls.some(url => url.endsWith("/generate"))).toBe(false);
});
