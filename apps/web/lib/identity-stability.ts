export const phases = ["INITIAL_AUTH", "REPEAT_AUTH", "RECONNECT", "REVOKE_REAUTHORIZE", "USERNAME_RENAME"] as const;
export type Phase = typeof phases[number];
export type IdentityField = "token_response_user_id" | "profile_id" | "profile_user_id";
export type Evidence = {
  phase: Phase; successful: boolean;
  fields: Record<IdentityField, { present: boolean; json_type: "string" | "number" | "boolean" | "null" | "array" | "object" | "unknown" }>;
  comparisons: Record<string, boolean | null>;
};
export type Diagnostic = { current_phase: Phase | null; completed_phases: Phase[]; evidence: Evidence[]; pending: boolean; long_lived_token: "NOT TESTED"; refresh: "NOT TESTED" };
