import { CreatorDecision } from "./decisions";
import { InstagramStatus } from "./instagram";

export type AnalysisState = "queued" | "running" | "completed" | "failed" | "waiting";
export type WorkspaceState = "requires_credential_upgrade" | "upgrading" | "upgrade_retry" | "no_instagram" | "connection_error" | "connecting" | "connected_no_import" | "importing" | "analysis_queued" | "analyzing" | "partially_analyzed" | "analysis_failed" | "analysis_waiting" | "analysis_complete" | "ready_for_results" | "import_failed" | "no_eligible_content";
export type Workspace = {
  state: WorkspaceState;
  connection: InstagramStatus;
  import_status: { state: "idle" | "importing" | "completed" | "partial" | "failed"; recovery_available?: boolean; error?: string | null; metrics_available?: boolean; discovered_count: number; imported_count: number; skipped_count: number; last_completed_at: string | null };
  analysis: { scope: "recent_account_content"; limit: 50; total_imported: number; queued_count: number; running_count: number; completed_count: number; failed_count: number; waiting_count: number; latest_completed_at: string | null };
  results: { decision_available: boolean; representation_count: number; decision: CreatorDecision | null; decision_preparing?: boolean };
  content: { content_id?: string; source_token?: string | null; permalink?: string | null; caption: string | null; published_at: string | null; analysis_state: AnalysisState; failure_category: "acquisition" | "analysis" | null; retry_available: boolean; representation_available: boolean }[];
  next_action: string;
  poll_after_seconds: number | null;
};
export async function workspaceApi(signal?: AbortSignal, account?: string): Promise<Workspace> {
  const response = await fetch("/api/workspace/status", { credentials: "same-origin", cache: "no-store", headers: account ? { "X-Social-Account-Id": account } : {}, signal: signal ? AbortSignal.any([signal, AbortSignal.timeout(15000)]) : AbortSignal.timeout(15000) });
  if (!response.ok) throw new Error("Workspace unavailable");
  return response.json();
}

export type AnalysisRetryOutcome = "STARTED" | "ALREADY_IN_PROGRESS" | "ALREADY_COMPLETE" | "NOT_RETRYABLE" | "STALE";
export async function retryAnalysis(item: Workspace["content"][number], account: string, csrf: string): Promise<AnalysisRetryOutcome> {
  if (!item.content_id || !item.source_token) throw new Error("Retry unavailable");
  const response = await fetch("/api/workspace/content/" + item.content_id + "/retry-analysis", {
    method: "POST", credentials: "same-origin", cache: "no-store", signal: AbortSignal.timeout(15000),
    headers: { "X-CSRF-Token": csrf, "X-Social-Account-Id": account, "If-Match": item.source_token },
  });
  if (!response.ok) throw new Error("Retry unavailable");
  return (await response.json()).outcome;
}
