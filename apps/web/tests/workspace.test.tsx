import { afterEach, describe, expect, it, vi } from "vitest";
import { act, cleanup, fireEvent, render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { CreatorWorkspace, WorkspaceOverview } from "../app/creator-workspace";
import { dictionary } from "../lib/i18n";
import { instagramDictionary } from "../lib/instagram-i18n";
import { WorkspaceState } from "../lib/workspace";
import { workspaceDictionary } from "../lib/workspace-i18n";
import { workspaceFixture } from "./workspace-fixtures";

vi.mock("../lib/drafts", async importOriginal => ({ ...(await importOriginal<typeof import("../lib/drafts")>()), draftApi: vi.fn().mockResolvedValue([]) }));

const session = { user_id: "u", creator_id: "c", csrf_token: "a".repeat(64), expires_at: "2026-10-07", display_name: "Pilot" };
const response = (value: unknown) => new Response(JSON.stringify(value), { headers: { "Content-Type": "application/json" } });
afterEach(() => { cleanup(); vi.unstubAllGlobals(); vi.useRealTimers(); });

describe.each(["en", "ru"] as const)("creator workspace %s", language => {
  const t = workspaceDictionary(language), i = instagramDictionary(language), d = dictionary(language);
  it.each(["no_instagram", "connection_error", "connected_no_import", "importing", "analysis_queued", "analyzing", "partially_analyzed", "analysis_failed", "analysis_waiting", "analysis_complete", "no_eligible_content", "import_failed"] as WorkspaceState[])("presents %s without fabricated results", state => {
    const fixture = workspaceFixture(state);
    const { container } = render(<WorkspaceOverview workspace={fixture} language={language} pending={false} attemptError={null} onConnect={vi.fn()} onDisconnect={vi.fn()} onImport={vi.fn()} />);
    expect(screen.getByRole("heading", { name: t[state] })).toBeTruthy();
    expect(container.textContent).not.toContain("%");
    expect(screen.queryByText(d.recommendation)).toBeNull();
    expect(container.textContent).not.toMatch(/REFERENCED|STORED|workflow|outbox|representation/);
    if (state === "no_instagram") { expect(screen.getAllByRole("button")).toHaveLength(1); expect(screen.getByRole("button", { name: i.connect })).toBeTruthy(); expect(screen.queryByText(i.error)).toBeNull(); }
    if (state === "analysis_complete") expect(screen.getByText(t.completeHelp)).toBeTruthy();
    if (state === "partially_analyzed") expect(screen.getByText(language === "en" ? "2 of 4 analyzed" : "Проанализировано 2 из 4")).toBeTruthy();
  });
  it("separates partial import and analysis failures and preserves success", () => {
    const fixture = workspaceFixture("partially_analyzed");
    fixture.import_status.state = "partial"; fixture.analysis.running_count = 1; fixture.analysis.failed_count = 1;
    fixture.content[3].analysis_state = "failed"; fixture.content[3].failure_category = "analysis";
    render(<WorkspaceOverview workspace={fixture} language={language} pending={false} attemptError={null} onConnect={vi.fn()} onDisconnect={vi.fn()} onImport={vi.fn()} />);
    expect(screen.getByText(t.importFailure)).toBeTruthy(); expect(screen.getByText(t.analysisFailure)).toBeTruthy();
    expect(screen.getByText(t.failureHelp)).toBeTruthy(); expect(screen.queryByText(i.error)).toBeNull();
  });
  it("keeps zero-content creators connected and offers another import", () => {
    render(<WorkspaceOverview workspace={workspaceFixture("no_eligible_content")} language={language} pending={false} attemptError={null} onConnect={vi.fn()} onDisconnect={vi.fn()} onImport={vi.fn()} />);
    expect(screen.getByText(i.connected, { exact: false })).toBeTruthy();
    expect(screen.getByText(t.emptyHelp)).toBeTruthy();
    expect(screen.queryByRole("button", { name: i.reconnect })).toBeNull();
  });
  it("keeps results usable with three analyzed items and one parked failure", async () => {
    const fixture = workspaceFixture("partially_analyzed");
    fixture.analysis = { ...fixture.analysis, completed_count: 3, failed_count: 1, running_count: 0 };
    fixture.results = { decision_available: true, representation_count: 3, decision: {
      schema_version: 1, presentation_policy: "creator-decision-view-v1",
      decision_id: "09856c70-1234-4567-8901-123456789012", social_account_id: fixture.connection.social_account_id!,
      available_at: "2026-10-07T10:00:00Z", canonical_status: "generic_ideation",
      status_label: "", headline: "", evidence_summary: "", evidence: [], uncertainties: [],
      uncertainty_kinds: [], limitations: [], limitation_kinds: [], action: null, experiment: null,
      abstention_reason: null, disposition: null, can_accept: false, can_reject: false,
      execution_id: null, execution_protocol: null, trials: [], linked_trials: 0, outcome: null,
    } };
    fixture.content = fixture.content.map((item, index) => ({ ...item,
      analysis_state: index < 3 ? "completed" : "failed", representation_available: index < 3,
      failure_category: index < 3 ? null : "analysis", retry_available: false,
    }));
    fixture.poll_after_seconds = null;
    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(response(fixture)));
    const { container } = render(<CreatorWorkspace session={session} language={language} />);
    expect(await screen.findByText(language === "en" ? "3 of 4 analyzed" : "Проанализировано 3 из 4")).toBeTruthy();
    expect(screen.getByText(t.failureHelp)).toBeTruthy();
    expect(screen.getByText(t.permanentFailure)).toBeTruthy();
    expect(screen.getByText(i.connected, { exact: false })).toBeTruthy();
    expect(screen.queryByRole("button", { name: t.retryAnalysis })).toBeNull();
    expect(screen.queryByRole("button", { name: i.reconnect })).toBeNull();
    expect(screen.queryByRole("heading", { name: t.ready_for_results })).toBeNull();
    expect(screen.getByText(d.recommendation)).toBeTruthy();
    expect(container.textContent).not.toMatch(/whisper|timestamp|PCM|EOF|segment timing/i);
  });
  it("scopes a failed connect attempt, offers one action, and clears it after canonical reload", async () => {
    const fetch = vi.fn().mockResolvedValueOnce(response(workspaceFixture())).mockRejectedValueOnce(new Error("offline")).mockResolvedValueOnce(response(workspaceFixture()));
    vi.stubGlobal("fetch", fetch); const user = userEvent.setup();
    const { unmount } = render(<CreatorWorkspace session={session} language={language} />);
    await user.click(await screen.findByRole("button", { name: i.connect }));
    expect(await screen.findByText(t.connectFailure)).toBeTruthy();
    expect(screen.getByRole("heading", { name: t.connection_error })).toBeTruthy();
    expect(screen.queryByRole("heading", { name: t.no_instagram })).toBeNull();
    expect(screen.getAllByRole("button")).toHaveLength(1);
    unmount(); render(<CreatorWorkspace session={session} language={language} />);
    expect(await screen.findByRole("heading", { name: t.no_instagram })).toBeTruthy();
    expect(screen.queryByText(t.connectFailure)).toBeNull();
  });
  it("distinguishes status outages from connection failure and retries GET explicitly", async () => {
    const fetch = vi.fn().mockRejectedValueOnce(new Error("offline")).mockResolvedValueOnce(response(workspaceFixture("connected_no_import")));
    vi.stubGlobal("fetch", fetch); const user = userEvent.setup(); render(<CreatorWorkspace session={session} language={language} />);
    expect(await screen.findByText(t.loadError)).toBeTruthy(); expect(screen.queryByText(t.connectFailure)).toBeNull();
    await user.click(screen.getByRole("button", { name: d.retry }));
    expect(await screen.findByRole("heading", { name: t.connected_no_import })).toBeTruthy();
    expect(fetch).toHaveBeenCalledTimes(2); expect(fetch.mock.calls.every(call => call[0] === "/api/workspace/status")).toBe(true);
  });
});
it("polls serially, pauses on errors, and tears down timers", async () => {
  vi.useFakeTimers();
  let finish!: (value: Response) => void;
  const fetch = vi.fn().mockResolvedValueOnce(response(workspaceFixture("analyzing"))).mockImplementationOnce(() => new Promise(resolve => { finish = resolve; })).mockRejectedValueOnce(new Error("offline"));
  vi.stubGlobal("fetch", fetch);
  const { unmount } = render(<CreatorWorkspace session={session} language="en" />);
  await act(async () => { await Promise.resolve(); });
  await act(async () => { await vi.advanceTimersByTimeAsync(10000); });
  expect(fetch).toHaveBeenCalledTimes(2);
  await act(async () => { await vi.advanceTimersByTimeAsync(30000); });
  expect(fetch).toHaveBeenCalledTimes(2);
  await act(async () => { finish(response(workspaceFixture("analyzing"))); await Promise.resolve(); });
  await act(async () => { await vi.advanceTimersByTimeAsync(10000); });
  expect(fetch).toHaveBeenCalledTimes(3);
  await act(async () => { await vi.advanceTimersByTimeAsync(60000); });
  expect(fetch).toHaveBeenCalledTimes(3);
  unmount(); expect(vi.getTimerCount()).toBe(0);
});
it("stops polling when canonical completion arrives", async () => {
  vi.useFakeTimers(); const fetch = vi.fn().mockResolvedValueOnce(response(workspaceFixture("analyzing"))).mockResolvedValueOnce(response(workspaceFixture("analysis_complete")));
  vi.stubGlobal("fetch", fetch); render(<CreatorWorkspace session={session} language="en" />);
  await act(async () => { await Promise.resolve(); });
  await act(async () => { await vi.advanceTimersByTimeAsync(10000); });
  expect(screen.getByRole("heading", { name: "Analysis complete" })).toBeTruthy();
  await act(async () => { await vi.advanceTimersByTimeAsync(60000); }); expect(fetch).toHaveBeenCalledTimes(2);
});
it("stops polling when a timed-out execution is reconciled to failure", async () => {
  vi.useFakeTimers();
  const terminal = workspaceFixture("partially_analyzed");
  terminal.analysis = { ...terminal.analysis, completed_count: 0, running_count: 0, queued_count: 0, failed_count: 1, waiting_count: 3 };
  terminal.poll_after_seconds = null;
  const fetch = vi.fn().mockResolvedValueOnce(response(workspaceFixture("analyzing"))).mockResolvedValueOnce(response(terminal));
  vi.stubGlobal("fetch", fetch); render(<CreatorWorkspace session={session} language="en" />);
  await act(async () => { await Promise.resolve(); });
  await act(async () => { await vi.advanceTimersByTimeAsync(10000); });
  expect(screen.queryByRole("heading", { name: "Analyzing content" })).toBeNull();
  expect(screen.getByText("1 could not be analyzed")).toBeTruthy();
  await act(async () => { await vi.advanceTimersByTimeAsync(60000); });
  expect(fetch).toHaveBeenCalledTimes(2);
});
describe.each(["en", "ru"] as const)("analysis retry %s", language => {
  it.each(["analyzing", "analysis_complete", "analysis_failed"] as const)("clears queued notice when canonical polling reaches %s", async state => {
    vi.useFakeTimers();
    const t = workspaceDictionary(language), failed = workspaceFixture("analysis_failed"), queued = workspaceFixture("analysis_queued"), next = workspaceFixture(state);
    const id = "11111111-1111-1111-1111-111111111111";
    failed.content[0] = { ...failed.content[0], content_id: id, source_token: "b".repeat(64), retry_available: true };
    queued.content[0].content_id = next.content[0].content_id = id;
    const fetch = vi.fn().mockResolvedValueOnce(response(failed)).mockResolvedValueOnce(response({ outcome: "STARTED" })).mockResolvedValueOnce(response(queued)).mockResolvedValueOnce(response(next));
    vi.stubGlobal("fetch", fetch); render(<CreatorWorkspace session={session} language={language} />);
    await act(async () => { await Promise.resolve(); });
    await act(async () => { fireEvent.click(screen.getByRole("button", { name: t.retryAnalysis })); });
    expect(screen.getByText(t.retryQueued)).toBeTruthy();
    await act(async () => { await vi.advanceTimersByTimeAsync(10000); });
    expect(screen.queryByText(t.retryQueued)).toBeNull();
    expect(fetch).toHaveBeenCalledTimes(4);
  });
  it("enables retry after an accepted attempt immediately fails again", async () => {
    const t = workspaceDictionary(language), failed = workspaceFixture("analysis_failed");
    failed.content[0] = { ...failed.content[0], content_id: "11111111-1111-1111-1111-111111111111", source_token: "b".repeat(64), retry_available: true };
    let refresh!: (value: Response) => void;
    const fetch = vi.fn().mockResolvedValueOnce(response(failed)).mockResolvedValueOnce(response({ outcome: "STARTED" })).mockImplementationOnce(() => new Promise(resolve => { refresh = resolve; }));
    vi.stubGlobal("fetch", fetch); const user = userEvent.setup();
    render(<CreatorWorkspace session={session} language={language} />);
    await user.click(await screen.findByRole("button", { name: t.retryAnalysis }));
    expect(screen.queryByRole("button", { name: t.retryAnalysis })).toBeNull();
    await act(async () => { refresh(response(failed)); });
    expect((await screen.findByRole("button", { name: t.retryAnalysis }) as HTMLButtonElement).disabled).toBe(false);
    expect(screen.queryByText(t.retryQueued)).toBeNull();
    expect(fetch).toHaveBeenCalledTimes(3);
  });
  it("disables pending clicks, sends POST, and reloads canonical queued state", async () => {
    const t = workspaceDictionary(language), failed = workspaceFixture("analysis_failed");
    failed.content[0] = { ...failed.content[0], content_id: "11111111-1111-1111-1111-111111111111", source_token: "b".repeat(64), retry_available: true };
    let finish!: (value: Response) => void;
    const fetch = vi.fn().mockResolvedValueOnce(response(failed)).mockImplementationOnce(() => new Promise(resolve => { finish = resolve; })).mockResolvedValueOnce(response(workspaceFixture("analysis_queued")));
    vi.stubGlobal("fetch", fetch); const user = userEvent.setup();
    render(<CreatorWorkspace session={session} language={language} />);
    await user.click(await screen.findByRole("button", { name: t.retryAnalysis }));
    expect(fetch.mock.calls[1][1]).toMatchObject({ method: "POST", headers: { "If-Match": "b".repeat(64), "X-CSRF-Token": session.csrf_token } });
    expect(screen.queryByRole("button", { name: t.retryAnalysis })).toBeNull();
    expect(fetch).toHaveBeenCalledTimes(2);
    await act(async () => { finish(response({ outcome: "STARTED" })); });
    expect(await screen.findByRole("heading", { name: t.analysis_queued })).toBeTruthy();
    expect(screen.queryByRole("button", { name: t.retryAnalysis })).toBeNull();
    expect(screen.queryByText(t.completeHelp)).toBeNull();
  });
  it("shows bounded copy for permanent failure and allows stored local retry during reconnect", () => {
    const t = workspaceDictionary(language), failed = workspaceFixture("analysis_failed");
    failed.connection.state = "reconnect_required"; failed.state = "connection_error";
    failed.content[0].retry_available = true;
    render(<WorkspaceOverview workspace={failed} language={language} pending={false} attemptError={null} onConnect={vi.fn()} onDisconnect={vi.fn()} onImport={vi.fn()} onRetry={vi.fn()} />);
    expect(screen.getByRole("button", { name: t.retryAnalysis })).toBeTruthy();
    expect(screen.getAllByText(t.permanentFailure)).toHaveLength(3);
  });
});

describe.each(["en", "ru"] as const)("decision preparation %s", language => {
  it("uses preparing copy only for persisted backend preparation", () => {
    const fixture = workspaceFixture("analysis_complete"), t = workspaceDictionary(language);
    fixture.results.decision_preparing = true;
    const { rerender } = render(<WorkspaceOverview workspace={fixture} language={language} pending={false} attemptError={null} onConnect={vi.fn()} onDisconnect={vi.fn()} onImport={vi.fn()} />);
    expect(screen.getByText(t.preparingHelp)).toBeTruthy();
    expect(screen.queryByText(t.completeHelp)).toBeNull();
    fixture.results.decision_preparing = false;
    rerender(<WorkspaceOverview workspace={fixture} language={language} pending={false} attemptError={null} onConnect={vi.fn()} onDisconnect={vi.fn()} onImport={vi.fn()} />);
    expect(screen.getByText(t.completeHelp)).toBeTruthy();
    expect(screen.queryByText(t.preparingHelp)).toBeNull();
  });
  it("continues the existing polling while preparation is pending and stops at a terminal backend state", async () => {
    vi.useFakeTimers();
    const preparing = workspaceFixture("analysis_complete"), finished = workspaceFixture("analysis_complete");
    preparing.results.decision_preparing = true; preparing.poll_after_seconds = 10;
    finished.results.decision_preparing = false; finished.poll_after_seconds = null;
    const fetch = vi.fn().mockResolvedValueOnce(response(preparing)).mockResolvedValueOnce(response(finished));
    vi.stubGlobal("fetch", fetch); render(<CreatorWorkspace session={session} language={language} />);
    await act(async () => { await Promise.resolve(); });
    await act(async () => { await vi.advanceTimersByTimeAsync(10000); });
    expect(screen.getByText(workspaceDictionary(language).completeHelp)).toBeTruthy();
    await act(async () => { await vi.advanceTimersByTimeAsync(60000); });
    expect(fetch).toHaveBeenCalledTimes(2);
  });
});
