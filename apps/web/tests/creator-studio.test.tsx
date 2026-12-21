import { AppShell } from "../app/app-shell";
import { cleanup, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, expect, it, vi } from "vitest";
import { CreatorHome as ProductCreatorHome } from "../app/creator-home";
import { StudioEditor } from "../app/studio-editor";
import { metricValue, type NoteDetail, type Script } from "../lib/studio";
import { studioCopy } from "../lib/studio-i18n";
import { workspaceFixture } from "./workspace-fixtures";

const id = "11111111-1111-1111-1111-111111111111", other = "22222222-2222-2222-2222-222222222222";
function CreatorHome(props: Parameters<typeof ProductCreatorHome>[0]) { return <AppShell language={props.language} authenticated creatorNavigation languageControl={null} controls={null}><ProductCreatorHome {...props} /></AppShell>; }
const reply = (body: unknown) => new Response(JSON.stringify(body), { status: 200 });
const script: Script = { title: "Plant", concept: "Fictional scene", hook: "Oops", duration_seconds: 20, scenes: [{ start: 0, end: 20, action: "Water", voiceover: "Hi", shot: "Close", on_screen_text: "Hello" }], camera: "Tripod", lighting: "Window", sound: "Quiet", editing: "Cut", cta: "Try", checklist: ["Charge camera"], creative_assumptions: ["Fictional scene"], reference_ids: [], reference_change_reason: "" };
afterEach(() => { cleanup(); vi.unstubAllGlobals(); window.history.replaceState(null, "", "/"); });

it.each(["ru", "en"] as const)("%s shows sealed own-source facts and sparse evidence separately from adaptation", async language => {
  const t = studioCopy[language];
  const detail: NoteDetail = { id, note: "Synthetic personal idea", language, version: 1, created_at: "2026-11-09", revisions: [{ id, version: 1, script: { ...script, reference_ids: [other], reference_uses: [{ content_id: other, field: "caption", quote: "stack the papers", scene_index: 0, application: "Adapt the three actions" }] }, personalization: "not_personalized_by_video", feedback: "", original_note: "Synthetic personal idea", provenance: { model: "gemma4:12b", digest: "a".repeat(64) }, reference_sources: [{ content_id: other, caption: "Own desk Reel", published_at: "2026-05-01", readiness: "metadata_only", performance: { metrics: [{ metric: "save_rate", value: "0.1", observed_at: "2026-05-08", cohort_size: 8, median: "0.0002", above_median: true }, { metric: "share_rate", value: "0", observed_at: "2026-05-08", cohort_size: 3, median: null, above_median: null }] } }] }] };
  vi.stubGlobal("fetch", vi.fn(async (url: string) => reply(url.endsWith("/history") ? { notes: [detail], jobs: [] } : detail)));
  render(<StudioEditor language={language} csrf={"a".repeat(64)} enabled />);
  await userEvent.setup().click(await screen.findByRole("button", { name: detail.note }));
  expect(await screen.findByText(/Own desk Reel/)).toBeTruthy();
  expect(screen.getByText(t.sourceCaptionOnly)).toBeTruthy();
  expect(screen.getByText(t.sourceNoCause)).toBeTruthy();
  expect(screen.getByText(/10%/)).toBeTruthy();
  expect(screen.getByText(new RegExp(`^${t.sourceRates.share_rate}: 0%;`))).toBeTruthy();
  expect(screen.getByText(language === "ru" ? /0,02%/ : /0\.02%/)).toBeTruthy();
  expect(screen.getByText(/Adapt the three actions/)).toBeTruthy();
  expect(screen.queryByRole("link", { name: `${t.references} 1` })).toBeNull();
});

it("formats counts, missingness, milliseconds and only explicit fractions", () => {
  expect(metricValue("24300.000000", "views", "ru")).toBe("24 300");
  expect(metricValue("1500", "likes", "ru")).toBe("1 500");
  expect(metricValue("0", "likes", "ru")).toBe("0");
  expect(metricValue(null, "likes", "ru")).toBe("Нет данных");
  expect(metricValue("1500", "watch_time_average_ms", "en")).toBe("1.5 s");
  expect(metricValue("0.42", "silence_fraction", "ru")).toBe("42%");
  expect(metricValue("0.42", "unknown_ratio", "en")).not.toContain("%");
});

it.each(["ru", "en"] as const)("%s shows semantic review as pending after reopening", async language => {
  const t = studioCopy[language];
  const detail: NoteDetail = { id, note: "Synthetic note", language, version: 1, created_at: "2026-11-04", revisions: [{ id, version: 1, script, personalization: "not_personalized_by_video", feedback: "", original_note: "Synthetic note", provenance: { model: "gemma4:12b", digest: "a".repeat(64), intent_review: { status: "needs_editorial_review", semantic: "unverified", requirements: [{ id: "R1", source: "note", quote: "Выключить звук телефона", kind: "action_or_topic" }] } } }] };
  const calls: string[] = [];
  vi.stubGlobal("fetch", vi.fn(async (url: string) => {
    calls.push(url);
    return reply(url.endsWith("/history") ? { notes: [detail], jobs: [] } : detail);
  }));
  render(<StudioEditor language={language} csrf={"a".repeat(64)} enabled />);
  await userEvent.setup().click(await screen.findByRole("button", { name: "Synthetic note" }));
  expect(await screen.findByText(t.intentReview)).toBeTruthy();
  expect(screen.getByText("Выключить звук телефона")).toBeTruthy();
  expect(calls.some(url => url.endsWith("/generate"))).toBe(false);
});

it.each(["ru", "en"] as const)("%s saves a note, generates, edits the same script and reopens history", async language => {
  const t = studioCopy[language];
  let detail: NoteDetail = { id, note: "", language, version: 1, created_at: "2026-10-27", revisions: [] };
  const requests: Record<string, unknown>[] = [];
  vi.stubGlobal("fetch", vi.fn(async (url: string, options?: RequestInit) => {
    if (url.endsWith("/history")) return reply({ notes: detail.note ? [detail] : [], jobs: [] });
    if (url.endsWith("/generate")) {
      const body = JSON.parse(options!.body as string); requests.push(body);
      const version = detail.revisions.length + 1;
      detail = { ...detail, revisions: [...detail.revisions, { id: version === 1 ? id : other, version, script: { ...script, title: `Plant ${version}` }, personalization: "not_personalized_by_video", feedback: body.feedback, original_note: detail.note, provenance: { model: "gemma4:12b", digest: "a".repeat(64) } }] };
      return reply({ id: other, target_id: id, kind: "script", state: "completed" });
    }
    if (options?.method === "POST") { const body = JSON.parse(options.body as string); detail = { ...detail, ...body, version: body.version + 1 }; return reply(detail); }
    return reply(detail);
  }));
  const user = userEvent.setup();
  render(<StudioEditor language={language} csrf={"a".repeat(64)} enabled />);
  await user.type(screen.getByRole("textbox", { name: t.prompt }), "Хочу снять видео о цветке");
  await user.click(screen.getByRole("button", { name: t.create }));
  await screen.findByRole("heading", { name: "Plant 1" });
  expect(requests[0]).toMatchObject({ version: 1, parent_revision: null, feedback: "" });
  await user.type(screen.getByRole("textbox", { name: t.feedback }), "Сделай смешнее");
  await user.click(screen.getByRole("button", { name: t.edit }));
  await screen.findByRole("heading", { name: "Plant 2" });
  expect(requests[1]).toMatchObject({ version: 1, parent_revision: id, feedback: "Сделай смешнее" });
  await user.click(screen.getByRole("combobox", { name: t.version }));
  await user.click(screen.getByRole("option", { name: /Plant 1/ }));
  expect(screen.getByText(t.olderVersion)).toBeTruthy();
  expect(screen.getByRole("heading", { name: "Plant 1" })).toBeTruthy();
  expect(detail.revisions).toHaveLength(2);
});

it("selects owned Reels and preserves the Studio note across tabs", async () => {
  const workspace = workspaceFixture("connected_no_import"), t = studioCopy.ru;
  const fetch = vi.fn(async (url: string, options?: RequestInit) => {
    if (url.endsWith("/status")) return reply(workspace);
    if (url.endsWith("/capabilities")) return reply({ generation: true, processing: true, import_depths: [10, 20, 50], model: "gemma4:12b" });
    if (url.endsWith("/history")) return reply({ notes: [], jobs: [] });
    if (url.split("?")[0].endsWith("/reels")) return reply({ total_imported: 2, completed: 0, incomplete: 2, items: [id, other].map((value, i) => ({ content_id: value, caption: `Reel ${i + 1}`, published_at: null, analysis_state: "waiting", metrics: { views: { value: "24300.000000", observed_at: "2026-10-27" } } })) });
    if (url.endsWith("/import-status")) return reply({ continuation_available: true });
    return reply(options?.body ? JSON.parse(options.body as string) : {});
  });
  vi.stubGlobal("fetch", fetch);
  const user = userEvent.setup();
  render(<CreatorHome language="ru" session={{ user_id: "u", creator_id: "c", display_name: "Creator", csrf_token: "a".repeat(64), expires_at: "2030-01-01" }} />);
  expect(screen.getByRole("link", { name: t.studio }).getAttribute("aria-current")).toBe("page");
  await user.click(screen.getByRole("link", { name: t.statistics }));
  await screen.findByRole("checkbox", { name: "Reel 1" });
  expect(screen.getAllByText("24 300")).toHaveLength(2);
  await user.click(screen.getByRole("button", { name: t.all }));
  await user.click(screen.getByRole("button", { name: `${t.analyze} (2)` }));
  expect(fetch.mock.calls.some(([url]) => url.endsWith("/analyze"))).toBe(false);
  await user.click(screen.getByRole("button", { name: "Подтвердить обработку" }));
  await waitFor(() => expect(fetch.mock.calls.some(([url, options]) => url.endsWith("/analyze") && options?.body === JSON.stringify({ content_ids: [id, other] }))).toBe(true));
  const navigation = screen.getByRole("navigation");
  await user.click(within(navigation).getByRole("link", { name: t.studio }));
  await user.type(screen.getByRole("textbox", { name: t.prompt }), "Незаконченная мысль");
  await user.click(within(navigation).getByRole("link", { name: t.statistics }));
  await user.click(within(navigation).getByRole("link", { name: t.studio }));
  expect((screen.getByRole("textbox", { name: t.prompt }) as HTMLTextAreaElement).value).toBe("Незаконченная мысль");
});

it.each(["ru", "en"] as const)("%s deletes only after confirmation and restores after remount", async language => {
  const t = studioCopy[language];
  const detail: NoteDetail = { id, note: "Saved idea", language, version: 1, created_at: "2026-10-27", revisions: [] };
  let deleted = false;
  const fetch = vi.fn(async (url: string, options?: RequestInit) => {
    if (url.endsWith("/history")) return reply({ notes: deleted ? [] : [detail], deleted_notes: deleted ? [detail] : [], jobs: [] });
    if (url.endsWith("/delete")) { deleted = true; return reply({ ...detail, deleted_at: "2026-10-27" }); }
    if (url.endsWith("/restore")) { deleted = false; return reply(detail); }
    if (options?.method === "GET" && deleted) return new Response(null, { status: 403 });
    return reply(detail);
  });
  vi.stubGlobal("fetch", fetch);
  const user = userEvent.setup();
  const first = render(<StudioEditor language={language} csrf={"a".repeat(64)} enabled />);
  await user.click(await screen.findByRole("button", { name: "Saved idea" }));
  await user.click(screen.getByLabelText(t.noteActions));
  await user.click(screen.getByRole("menuitem", { name: t.delete }));
  expect(fetch.mock.calls.some(([url]) => url.endsWith("/delete"))).toBe(false);
  await user.click(within(screen.getByRole("dialog")).getByRole("button", { name: t.cancel }));
  expect(deleted).toBe(false);
  await user.click(screen.getByLabelText(t.noteActions));
  await user.click(screen.getByRole("menuitem", { name: t.delete }));
  expect(screen.getByRole("dialog").textContent).toContain(t.deleteDescription);
  await user.click(within(screen.getByRole("dialog")).getByRole("button", { name: t.delete }));
  await waitFor(() => expect(screen.queryByRole("button", { name: "Saved idea" })).toBeNull());
  first.unmount();
  render(<StudioEditor language={language} csrf={"a".repeat(64)} enabled />);
  await user.click(await screen.findByRole("button", { name: `${t.trash} (1)` }));
  await user.click(await screen.findByRole("button", { name: "Saved idea" }));
  await user.click(screen.getByRole("button", { name: t.restore }));
  await user.click(screen.getByRole("button", { name: t.backToEditor }));
  expect(await screen.findByRole("button", { name: "Saved idea" })).toBeTruthy();
  expect(fetch.mock.calls.find(([url]) => url.endsWith("/delete"))?.[1]?.headers).toMatchObject({ "X-CSRF-Token": "a".repeat(64) });
});

it.each(["ru", "en"] as const)("%s filters cached catalog and requires explicit content confirmation", async language => {
  const t = studioCopy[language], workspace = workspaceFixture("connected_no_import");
  const fetch = vi.fn(async (url: string, options?: RequestInit) => {
    if (url.endsWith("/status")) return reply(workspace);
    if (url.endsWith("/capabilities")) return reply({ generation: true, processing: true, import_depths: [10, 20, 50] });
    if (url.endsWith("/history")) return reply({ notes: [], jobs: [], deleted_notes: [] });
    if (url.includes("/reels?")) return reply({ items: [{ content_id: id, caption: "Real catalog card", published_at: "2026-10-01", analysis_state: "waiting", metrics: { views: null, likes: { value: "0", observed_at: "2026-10-27" }, comments: null } }], total_imported: 12, matching: 1, completed: 0, incomplete: 12, catalog: { history_complete: false, has_more: true, remaining: null, metrics_updated_at: "2026-10-27", metrics_available: false, state: "completed", error: null }, ranking: { available: false, eligible: 0, sort: "views" } });
    if (url.endsWith("/import-status")) return reply({ catalog_only: true, continuation_available: true });
    return reply(options?.body ? JSON.parse(options.body as string) : {});
  });
  vi.stubGlobal("fetch", fetch);
  const user = userEvent.setup();
  render(<CreatorHome language={language} session={{ user_id: "u", creator_id: "c", display_name: "Creator", csrf_token: "a".repeat(64), expires_at: "2030-01-01" }} />);
  await user.click(screen.getByRole("link", { name: t.statistics }));
  await screen.findByRole("checkbox", { name: "Real catalog card" });
  expect(screen.getByText(t.historyPartial)).toBeTruthy();
  expect(screen.getByText(t.rankingMissing)).toBeTruthy();
  await user.selectOptions(screen.getByRole("combobox", { name: t.count }), "5");
  await user.selectOptions(screen.getByRole("combobox", { name: t.sort }), "views");
  await user.selectOptions(screen.getByRole("combobox", { name: t.period }), "year");
  await waitFor(() => expect(fetch.mock.calls.some(([url]) => url.includes("limit=5&sort=views&period=year"))).toBe(true));
  expect(fetch.mock.calls.some(([url, options]) => url.endsWith("/import") && options?.method === "POST")).toBe(false);
  expect(fetch.mock.calls.some(([url]) => url.endsWith("/analyze"))).toBe(false);
  await user.click(screen.getByRole("button", { name: t.refreshCatalog }));
  await waitFor(() => expect(fetch.mock.calls.some(([url, options]) => url.endsWith("/import") && JSON.parse(options?.body as string).catalog_only === true)).toBe(true));
  expect(fetch.mock.calls.some(([url]) => url.endsWith("/analyze"))).toBe(false);
});
