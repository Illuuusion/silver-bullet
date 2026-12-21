// Per-tab routing hint only. Backend OAuth state and HttpOnly binding authorize
// completion. Persist a fingerprint, never raw callback fields or proofs.
export async function loginStateFingerprint(state: string): Promise<string> {
  const hash = await crypto.subtle.digest("SHA-256", new TextEncoder().encode(state));
  return Array.from(new Uint8Array(hash), byte => byte.toString(16).padStart(2, "0")).join("");
}

export function openWorkspace() { window.location.replace("/"); }
