export type Evidence = {
  kind: string;
  description: string;
  artifact_id: string;
  metric: string | null;
  horizon: string | null;
  direction: string | null;
  validation: string | null;
};

export type Experiment = {
  variable: string;
  variable_label: string;
  control_condition: string;
  control_label: string;
  treatment_condition: string;
  treatment_label: string;
  success_metric: string;
  horizon: string;
  success_measure_label: string;
  trial_count: number;
  review_rule: string;
  review_rule_label: string;
};

export type Outcome = {
  lifecycle_status: string;
  message: string;
  descriptive_only: true;
  metric: string;
  horizon: string;
  measured_trials: number;
  control_median: string | null;
  treatment_median: string | null;
  difference: string | null;
  ratio: string | null;
  direction: string;
  direction_label: string | null;
  evaluation_id: string | null;
  evaluation_at: string | null;
  available_at: string | null;
  snapshot_ids: string[];
  pinned_publication_times: string[];
  measurement_policy: string | null;
};

export type CreatorDecision = {
  draft_id?: string | null;
  schema_version: 1;
  presentation_policy: string;
  decision_id: string;
  social_account_id: string;
  available_at: string;
  canonical_status: string;
  status_label: string;
  headline: string;
  evidence_summary: string;
  evidence: Evidence[];
  uncertainties: string[];
  uncertainty_kinds: string[];
  limitations: string[];
  limitation_kinds: string[];
  action: string | null;
  experiment: Experiment | null;
  abstention_reason: string | null;
  disposition: string | null;
  can_accept: boolean;
  can_reject: boolean;
  execution_id: string | null;
  execution_protocol: { status: "on_protocol" | "deviated" | "abandoned"; message: string; deviation_available_at: string | null } | null;
  trials: { trial_number: number; condition: string; presence: string; content_item_id: string | null; published_at: string | null; platform?: string | null; caption?: string | null }[];
  linked_trials: number;
  outcome: Outcome | null;
};

export type CurrentDecision = {
  schema_version: 1;
  selection_policy: string;
  state: "decision" | "no_decision";
  message: string | null;
  decision: CreatorDecision | null;
};

export type CreatorScope = { token: string; accountId: string; csrf?: string };
export type OwnedAccount = { social_account_id: string; platform: string; username: string | null };
export type CandidateContent = { content_item_id: string; published_at: string; platform: string; caption: string | null };
export type CandidatePage = { items: CandidateContent[]; next_offset: number | null };

export async function decisionApi<T>(scope: CreatorScope, path: string, method: "GET" | "POST" = "GET", body?: { content_item_id: string }): Promise<T> {
  const response = await fetch(`${scope.csrf ? "/api/workspace/decisions" : "/api/decisions"}/${path}`, {
    method,
    headers: {
      ...(scope.csrf ? (method === "POST" ? { "X-CSRF-Token": scope.csrf } : {}) : { "Authorization": `Bearer ${scope.token}` }),
      "X-Social-Account-Id": scope.accountId,
      ...(body ? { "Content-Type": "application/json" } : {}),
    },
    body: body ? JSON.stringify(body) : undefined,
    credentials: scope.csrf ? "same-origin" : "omit",
    cache: "no-store",
  });
  if (!response.ok) {
    const body = await response.json().catch(() => ({})) as { detail?: string };
    throw new Error(body.detail ?? `Request failed (${response.status})`);
  }
  return response.json() as Promise<T>;
}
