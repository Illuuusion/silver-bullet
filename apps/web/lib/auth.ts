export type Session = { user_id: string; creator_id: string; display_name: string; csrf_token: string; expires_at: string };
export type Onboarding = { display_name: string; preferred_language: "ru" | "en"; onboarding_completed_at: string | null };

export async function authApi<T>(path: string, method = "GET", body?: object, csrf?: string): Promise<T> {
  const response = await fetch(`/api/auth/${path}`, {
    method, credentials: "same-origin", cache: "no-store",
    headers: { ...(body ? { "Content-Type": "application/json" } : {}), ...(csrf ? { "X-CSRF-Token": csrf } : {}) },
    ...(body ? { body: JSON.stringify(body) } : {}),
  });
  if (!response.ok) throw new Error("Request unavailable");
  return response.status === 204 ? undefined as T : response.json();
}

export function callbackToken(search: string): string | null {
  const params = new URLSearchParams(search);
  const tokens = params.getAll("token");
  return tokens.length === 1 && [...params.keys()].every(key => key === "token") && /^[A-Za-z0-9_-]{43}$/.test(tokens[0]) ? tokens[0] : null;
}
