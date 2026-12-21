import { Workspace, WorkspaceState } from "../lib/workspace";

export function workspaceFixture(state: WorkspaceState = "no_instagram"): Workspace {
  const connected = state !== "no_instagram" && state !== "connection_error";
  const value: Workspace = {
    state, connection: { provider: "instagram", state: connected ? "connected" : state === "connection_error" ? "reconnect_required" : "not_connected", connection_id: connected ? "11111111-1111-1111-1111-111111111111" : null, social_account_id: connected ? "22222222-2222-2222-2222-222222222222" : null, username: connected ? "creator" : null, display_name: null, insights_access: true },
    import_status: { state: "idle", discovered_count: 0, imported_count: 0, skipped_count: 0, last_completed_at: null },
    analysis: { scope: "recent_account_content", limit: 50, total_imported: 0, completed_count: 0, queued_count: 0, running_count: 0, failed_count: 0, waiting_count: 0, latest_completed_at: null },
    results: { decision_available: false, representation_count: 0, decision: null }, content: [], next_action: connected ? "import_content" : "connect_instagram", poll_after_seconds: null,
  };
  if (["analysis_queued", "analyzing", "partially_analyzed", "analysis_complete", "analysis_failed", "analysis_waiting"].includes(state)) {
    value.import_status = { ...value.import_status, state: "completed", discovered_count: 7, imported_count: 4, skipped_count: 3 };
    value.analysis.total_imported = 4;
    const itemState = state === "analysis_queued" ? "queued" : state === "analysis_failed" ? "failed" : state === "analysis_complete" ? "completed" : state === "analysis_waiting" ? "waiting" : "running";
    value.content = Array.from({ length: 4 }, (_, n) => ({ caption: `Post ${n + 1}`, published_at: "2026-09-30T07:00:00Z", analysis_state: state === "partially_analyzed" && n < 2 ? "completed" : itemState, representation_available: itemState === "completed" || state === "partially_analyzed" && n < 2, failure_category: itemState === "failed" ? "acquisition" : null, retry_available: false }));
    for (const item of value.content) value.analysis[`${item.analysis_state === "completed" ? "completed" : item.analysis_state}_count`]++;
    value.results.representation_count = value.analysis.completed_count;
    value.poll_after_seconds = value.analysis.running_count || value.analysis.queued_count ? 10 : null;
  }
  if (state === "importing") { value.import_status.state = "importing"; value.poll_after_seconds = 10; }
  return value;
}
