export type InstagramStatus = {
  state: "requires_credential_upgrade" | "upgrading" | "upgrade_retry" | "not_connected" | "connecting" | "connected" | "permission_incomplete" | "reconnect_required" | "disconnected";
  provider: "instagram"; connection_id: string | null; social_account_id: string | null;
  username: string | null; display_name: string | null; insights_access: boolean;
};
export type ImportStatus = {
  import_id: string | null; state: "idle" | "importing" | "completed" | "partial" | "failed";
  discovered: number; imported: number; created: number; skipped: number; queued_for_analysis: number;
  recovery_available?: boolean; pages: number; metrics_available: boolean; error: string | null; last_success_at: string | null;
};
export class InstagramRequestError extends Error {
  constructor(public kind: string, public uncertain = false) { super(kind); }
}
export async function instagramApi<T>(path: string, csrf?: string, body?: object, operation?: string, account?: string): Promise<T> {
  const response = await fetch(`/api/instagram/${path}`, {
    signal: AbortSignal.timeout(50000), method: csrf ? "POST" : "GET", credentials: "same-origin", cache: "no-store",
    headers: { ...(account ? { "X-Social-Account-Id": account } : {}), ...(operation ? { "X-OAuth-Operation": operation } : {}), ...(csrf ? { "X-CSRF-Token": csrf } : {}), ...(body ? { "Content-Type": "application/json" } : {}) },
    ...(body ? { body: JSON.stringify(body) } : {}),
  });
  if (!response.ok) {
    const detail = await response.json().catch(() => ({}));
    const known = ["import_queue_full", "authorization_required", "continuation_unavailable", "session_conflict", "session_expired", "invalid_state", "connection_conflict", "timeout", "network_failure", "provider_unavailable", "rate_limited", "invalid_token", "permission_denied", "missing_profile_permission", "invalid_authorization_code", "account_restricted", "authentication_or_permission_failure"];
    throw new InstagramRequestError(detail.detail ?? "provider_failure", response.status >= 500 && !known.includes(detail.detail));
  }
  return response.json();
}
export function instagramCallback(search: string): { code: string; state: string } | null {
  if (search.length > 4096) return null;
  const params = new URLSearchParams(search);
  if ([...params.keys()].some(key => !["code", "state"].includes(key))) return null;
  const codes = params.getAll("code"), states = params.getAll("state");
  if (codes.length !== 1 || states.length !== 1 || !/^[A-Za-z0-9_-]{43}$/.test(states[0]) || !/^[A-Za-z0-9_.~-]{1,2048}$/.test(codes[0])) return null;
  return { code: codes[0], state: states[0] };
}
export function providerDestination(url: string): boolean {
  const target = new URL(url);
  return !target.username && !target.password && !target.hash && (
    (target.protocol === "https:" && target.host === "www.instagram.com") ||
    (target.origin === window.location.origin && target.pathname === "/connect/instagram/mock")
  );
}
