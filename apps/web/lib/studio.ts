import type { Language } from "./i18n";

export type Capabilities = { read_only?: boolean; history?: boolean; imports?: boolean; notes_write?: boolean; generation: boolean; processing: boolean; metrics_analysis?: boolean; model: string; full_history?: boolean; import_depths: number[] };
export type StudioJob = { id: string; target_id: string; kind: "profile" | "script"; state: string; stage?: string | null; error: string | null; result_id: string | null; created_at?: string; started_at?: string | null; finished_at?: string | null };
export type Note = { id: string; note: string; language: Language; version: number; created_at: string; deleted_at?: string | null };
export type Scene = { start: number; end: number; action: string; voiceover: string; shot: string; on_screen_text: string };
export type Script = { title: string; concept: string; hook: string; duration_seconds: number; scenes: Scene[]; camera: string; lighting: string; sound: string; editing: string; cta: string; checklist: string[]; reference_ids: string[]; reference_uses?: { content_id: string; field: "caption" | "transcript" | "ocr"; quote: string; scene_index: number; application: string }[]; creative_assumptions: string[]; reference_change_reason: string };
export type ReferenceSource = { content_id: string; caption: string; published_at: string | null; readiness: string; performance: { metrics: { metric: string; value: string; observed_at: string; cohort_size: number; median: string | null; above_median: boolean | null }[] } | null };
export type Revision = { id: string; version: number; created_at?: string; script: Script; personalization: string; reference_sources?: ReferenceSource[]; feedback: string; original_note: string; provenance: { model: string; digest: string; intent_review?: { status: "needs_editorial_review"; semantic: "unverified"; requirements: { id: string; source: string; quote: string; kind: string }[] } } };
export type NoteDetail = Note & { revisions: Revision[] };
export type Reel = { content_id: string; caption: string | null; published_at: string | null; permalink: string | null; analysis_state: string; profile_id: string | null; profile: Record<string, unknown> | null; retry_available?: boolean; metrics: Record<string, { value: string; observed_at: string } | null>; engagement_percent?: string | null; views_7d?: string | null };
export type Catalog = { history_complete: boolean; has_more: boolean; full_history?: boolean; oldest_found_at?: string | null; checkpoint_at?: string | null; remaining: number | null; catalog_updated_at?: string | null; metrics_updated_at: string | null; state: string; error: string | null; metrics_available: boolean; retry_at: string | null };
export type ReelCatalog = { items: Reel[]; total_imported: number; completed: number; incomplete: number; downloaded?: number; profiles?: number; matching?: number; ranking?: { available: boolean; eligible: number; sort: string }; partially_analyzed?: number; catalog?: Catalog };

export type CatalogImportStatus = {
  import_id?: string | null; state: string; catalog_only?: boolean; continuation_available?: boolean;
  recovery_available?: boolean; history_complete?: boolean; metrics_available?: boolean;
  full_history?: boolean; oldest_found_at?: string | null; checkpoint_at?: string | null;
  error?: string | null; retry_at?: string | null; pages?: number; imported?: number;
};

// Discovery and Insights run together inside each bounded page activity. Do not
// invent separate provider phases or treat HTTP 202 as a completed refresh.
export function catalogRefreshState(status: CatalogImportStatus | null): "idle" | "updating" | "updated" | "partial" | "failed" | "stalled" | "paused" {
  if (!status || status.state === "idle") return "idle";
  if (status.state === "importing") return status.recovery_available ? "stalled" : "updating";
  if (status.state === "paused") return "paused";
  if (status.state === "failed") return "failed";
  if (status.state === "partial" || status.error || status.metrics_available === false || !status.history_complete) return "partial";
  return status.state === "completed" ? "updated" : "idle";
}

// Browser-local measurements contain no content, account IDs or provider secrets.
export function visibleProgress(kind: "generation" | "edit" | "processing", started: number) {
  requestAnimationFrame(() => requestAnimationFrame(() => {
    if (typeof performance.measure === "function") performance.measure(`studio.${kind}.first_visible_progress`, { start: started, end: performance.now() });
  }));
}

// Includes polling and transfer. Cross-host values require synchronized clocks.
// Only a duration is recorded; no note, revision or account identifiers.
export function visibleResult(finishedAt: string) {
  const finished = Date.parse(finishedAt);
  if (!Number.isFinite(finished)) return;
  requestAnimationFrame(() => requestAnimationFrame(() => {
    const elapsed = Date.now() - finished;
    const end = performance.now();
    if (elapsed >= 0 && elapsed <= end && typeof performance.measure === "function") performance.measure("studio.generation.result_delivery", { end, duration: elapsed });
  }));
}

export async function studioApi<T>(path: string, csrf?: string, body?: unknown, account?: string, signal?: AbortSignal): Promise<T> {
  const headers: Record<string, string> = {};
  if (csrf) { headers["X-CSRF-Token"] = csrf; headers["Content-Type"] = "application/json"; }
  if (account) headers["X-Social-Account-Id"] = account;
  const response = await fetch(`/api/workspace/studio/${path}`, {
    method: csrf ? "POST" : "GET", credentials: "same-origin", cache: "no-store", headers,
    body: body === undefined ? undefined : JSON.stringify(body),
    signal: signal ? AbortSignal.any([signal, AbortSignal.timeout(15000)]) : AbortSignal.timeout(15000),
  });
  if (!response.ok) throw Error(`studio_${response.status}`);
  return response.json();
}

export function metricValue(value: string | null | undefined, name: string, language: Language): string {
  if (value === null || value === undefined || value.trim() === "" || !Number.isFinite(Number(value))) return language === "ru" ? "Нет данных" : "No data";
  const number = Number(value);
  const milliseconds = name.endsWith("_ms");
  const ratio = name.endsWith("_fraction");
  const count = ["views", "reach", "likes", "comments", "shares", "saves"].includes(name);
  const formatted = new Intl.NumberFormat(language === "ru" ? "ru-RU" : "en-GB", { maximumFractionDigits: count ? 0 : milliseconds || ratio ? 1 : 2 }).format(milliseconds ? number / 1000 : ratio ? number * 100 : number).replace(/[\u00a0\u202f]/g, " ");
  return `${formatted}${milliseconds ? (language === "ru" ? " с" : " s") : ratio ? "%" : ""}`;
}

// Calendar dates in the browser's timezone; setDate handles DST and month boundaries.
export function historyGroup(created: string, now = Date.now()): "today" | "yesterday" | "week" | "earlier" {
  const today = new Date(now); today.setHours(0, 0, 0, 0);
  const yesterday = new Date(today); yesterday.setDate(yesterday.getDate() - 1);
  const week = new Date(today); week.setDate(week.getDate() - 7);
  const date = Date.parse(created);
  return date >= today.getTime() ? "today" : date >= yesterday.getTime() ? "yesterday" : date >= week.getTime() ? "week" : "earlier";
}
