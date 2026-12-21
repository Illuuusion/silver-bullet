import { act, cleanup, fireEvent, render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, expect, it, vi } from "vitest";
import { RevisionPicker } from "../app/revision-picker";
import { GenerationFlow } from "../app/generation-flow";
import type { Revision } from "../lib/studio";
import { studioCopy } from "../lib/studio-i18n";

afterEach(() => { cleanup(); vi.useRealTimers(); vi.unstubAllGlobals(); });
const revisions = [1, 2, 3].map(version => ({ id: `revision-${version}`, version, script: { title: `Idea ${version} ${"Long title ".repeat(25)}` }, created_at: version === 1 ? undefined : "2026-11-09T10:30:00Z" })) as Revision[];

it.each(["ru", "en"] as const)("%s navigates versions without changing selection until confirmation; Escape and outside preserve selection", async language => {
  const onChange = vi.fn(), user = userEvent.setup();
  render(<><RevisionPicker revisions={revisions} selected={revisions[2]} language={language} onChange={onChange} /><button>Outside</button></>);
  const trigger = screen.getByRole("combobox", { name: studioCopy[language].version });
  await user.click(trigger);
  expect(screen.getAllByRole("option")).toHaveLength(3);
  expect(screen.getByRole("option", { selected: true }).textContent).toContain("v3");
  await user.keyboard("{Home}{ArrowDown}");
  expect(trigger.getAttribute("aria-activedescendant")).toContain("revision-2");
  expect(onChange).not.toHaveBeenCalled();
  await user.keyboard("{Enter}");
  expect(onChange).toHaveBeenCalledWith("revision-2");
  expect(screen.queryByRole("listbox")).toBeNull();
  expect(document.activeElement).toBe(trigger);
  await user.keyboard("{ArrowUp}{Home}{Escape}");
  expect(screen.queryByRole("listbox")).toBeNull();
  expect(onChange).toHaveBeenCalledTimes(1);
  await user.click(trigger); await user.click(screen.getByRole("button", { name: "Outside" }));
  expect(screen.queryByRole("listbox")).toBeNull();
  expect(document.activeElement?.textContent).toBe("Outside");
  await user.click(trigger); await user.tab();
  expect(screen.queryByRole("listbox")).toBeNull();
  expect(document.activeElement?.textContent).toBe("Outside");
  await user.click(trigger); await user.keyboard("{End}{ArrowUp}v1");
  expect(trigger.getAttribute("aria-activedescendant")).toContain("revision-1");
  await user.keyboard(" ");
  expect(onChange).toHaveBeenLastCalledWith("revision-1");
});

it("omits unavailable dates and keeps the selected version correct when revisions change", async () => {
  const user = userEvent.setup(), onChange = vi.fn();
  const view = render(<RevisionPicker revisions={revisions} selected={revisions[0]} language="en" onChange={onChange} />);
  expect(screen.getByRole("combobox").querySelector("time")).toBeNull();
  view.rerender(<RevisionPicker revisions={revisions} selected={revisions[2]} language="en" onChange={onChange} />);
  expect(screen.getByRole("combobox").querySelector("time")?.getAttribute("datetime")).toBe(revisions[2].created_at);
  await user.click(screen.getByRole("combobox"));
  expect(screen.getByRole("combobox").getAttribute("aria-activedescendant")).toContain("revision-3");
});

it.each(["ru", "en"] as const)("%s rotates cues separately from factual job status, excludes absent Reels, and clears timers", language => {
  vi.useFakeTimers();
  const t = studioCopy[language], onCancel = vi.fn();
  const props = { language, job: { id: "job", target_id: "note", state: "processing", stage: "generation", kind: "script" as const, error: null, result_id: null }, hasReelHistory: false, longWait: true, readOnly: false, canceling: false, onCancel };
  const view = render(<GenerationFlow {...props} />);
  expect(screen.getByRole("status").textContent).toContain(t.generationStages.generation);
  expect(screen.getByRole("status").textContent).toContain(t.longWait);
  expect(screen.getByRole("status").textContent).not.toContain("%");
  act(() => vi.advanceTimersByTime(4400));
  expect(screen.queryByText(t.flow.hints[1])).toBeNull();
  expect(screen.getByText(t.flow.hints[2])).toBeTruthy();
  fireEvent.click(screen.getByRole("button", { name: t.cancel }));
  expect(onCancel).toHaveBeenCalledOnce();
  view.rerender(<GenerationFlow {...props} canceling />);
  expect(vi.getTimerCount()).toBe(0);
  expect(screen.getByRole("status").textContent).toBe(t.flow.canceling);
  view.rerender(<GenerationFlow {...props} hasReelHistory />);
  expect(screen.getByText(t.flow.hints[1])).toBeTruthy();
  view.unmount();
  expect(vi.getTimerCount()).toBe(0);
});

it("responds to reduced-motion changes without accumulating intervals or listeners", () => {
  vi.useFakeTimers();
  const motion = { matches: true, addEventListener: vi.fn(), removeEventListener: vi.fn() };
  vi.stubGlobal("matchMedia", () => motion);
  const view = render(<GenerationFlow language="en" hasReelHistory={false} longWait={false} readOnly={false} canceling={false} onCancel={vi.fn()} />);
  expect(vi.getTimerCount()).toBe(0);
  act(() => vi.advanceTimersByTime(44000));
  expect(screen.getByText(studioCopy.en.flow.hints[0])).toBeTruthy();
  const change = motion.addEventListener.mock.calls[0][1];
  act(() => { motion.matches = false; change(); change(); });
  expect(vi.getTimerCount()).toBe(1);
  act(() => { motion.matches = true; change(); });
  expect(vi.getTimerCount()).toBe(0);
  view.unmount();
  expect(motion.removeEventListener).toHaveBeenCalledWith("change", change);
});
