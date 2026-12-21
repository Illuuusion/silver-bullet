// Server-only policy discovery. The backend is the sole capability authority.
import { pilotUpstream } from "./pilot-upstream";

export type PilotPolicy = { enabled: boolean; origin: string | null; real_user?: boolean; accepting?: boolean; read_only?: boolean; canary_auth?: boolean; studio_local?: boolean };
export async function pilotPolicy(): Promise<PilotPolicy> {
  const base = new URL(process.env.DECISION_API_URL ?? "http://127.0.0.1:8000");
  if (!["http:", "https:"].includes(base.protocol) || base.username || base.password || base.pathname !== "/" || base.search || base.hash) throw Error("Invalid local API");
  const options: RequestInit = { cache: "no-store", redirect: "error", signal: AbortSignal.timeout(3000) };
  const response = process.env.PILOT_API_SOCKET !== undefined
    ? await pilotUpstream(`${base.origin}/api/v1/auth/pilot-policy`, options, "localhost")
    : await fetch(`${base.origin}/api/v1/auth/pilot-policy`, options);
  if (!response.ok) throw Error("Policy unavailable");
  const policy = await response.json();
  if (typeof policy.enabled !== "boolean" || (policy.enabled && (typeof policy.origin !== "string" || new URL(policy.origin).protocol !== "https:"))) throw Error("Invalid policy");
  if (policy.real_user === true && typeof policy.accepting !== "boolean") throw Error("Invalid real-user policy");
  if (policy.enabled && (base.protocol !== "http:" || !["127.0.0.1", "localhost"].includes(base.hostname))) throw Error("Pilot requires loopback API");
  return policy;
}

export function realPilotRoute(method: string, path: string, studioLocal = false): boolean {
  if (path === "/api/workspace/trends/instagram-search" && (method === "GET" || studioLocal && method === "POST")) return true;
  if (method === "GET" && path === "/api/workspace/trends/library") return true;
  if (studioLocal && method === "POST" && (path === "/api/workspace/trends/library" || new RegExp(`^/api/workspace/trends/library/${uuid}/(?:save|delete|ideas)$`).test(path))) return true;
  if (method === "GET" && (path === "/api/workspace/trends" || /^\/trends\/[a-z0-9_-]+\.(?:svg|png|webp|jpg)$/.test(path))) return true;
  if (studioLocal && method === "POST" && path === "/api/workspace/trends/ideas") return true;
  if (method === "GET" && (path === "/api/workspace/accounts" || new RegExp(`^/api/workspace/accounts/${uuid}/avatar$`).test(path))) return true;
  if (method === "POST" && (path === "/api/instagram/add" || new RegExp("^/api/workspace/accounts/" + uuid + "/select$").test(path))) return true;
  if (method === "GET" && path === "/api/workspace/studio/capabilities") return true;
  if (studioLocal && (method === "GET" ? /^\/api\/workspace\/studio\/(capabilities|history|reels)$/.test(path) || new RegExp("^/api/workspace/studio/notes/" + uuid + "$").test(path) : method === "POST" && (/^\/api\/workspace\/studio\/(notes|analyze)$/.test(path) || new RegExp("^/api/workspace/studio/(?:notes/" + uuid + "/(?:save|generate|delete|restore)|jobs/" + uuid + "/cancel)$").test(path)))) return true;
  if (pilotRoute(method, path)) return true;
  if (method === "GET") return ["/connect/instagram/callback", "/api/instagram/status", "/api/workspace/insights"].includes(path) || new RegExp("^/api/(?:instagram/" + uuid + "/(?:imported-content|import-status)|workspace/content/" + uuid + "/thumbnail|workspace/drafts/" + uuid + "/publications|workspace/decisions/" + uuid + "/trials/(?:[1-9]|10)/candidate-content)$").test(path);
  return method === "POST" && (["/api/instagram/start", "/api/instagram/complete", "/api/workspace/ideas/prepare"].includes(path) || new RegExp("^/api/(?:instagram/" + uuid + "/(?:disconnect|import|import-pause)|workspace/content/" + uuid + "/retry-analysis|workspace/drafts/" + uuid + "/link-publication|workspace/decisions/" + uuid + "/(?:accept|reject|abandon|trials/(?:[1-9]|10)/link-content))$").test(path));
}

const uuid = "[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}";
export function pilotRoute(method: string, path: string): boolean {
  if (method === "GET" && legalReadRoute(path)) return true;
  if (method === "GET") return ["/", "/api/auth/session", "/api/auth/onboarding", "/api/auth/pilot-availability", "/api/workspace/status", "/api/workspace/drafts", "/brand/silver-bullet-wordmark.png", "/silver-bullet-sb-sidebar-transparent.png", "/favicon.ico"].includes(path) || /^\/_next\/static\/[a-zA-Z0-9_./%-]+$/.test(path) || new RegExp(`^/api/workspace/drafts/${uuid}(?:/references)?$`).test(path);
  return method === "POST" && (["/api/auth/pilot/redeem", "/api/auth/pilot/login", "/api/auth/logout", "/api/auth/logout-all", "/api/auth/onboarding"].includes(path) || new RegExp(`^/api/workspace/(?:decisions/${uuid}/use|drafts/${uuid}/(?:save|prepare))$`).test(path));
}

// Mirrors the backend only to avoid presenting unavailable proxy routes.
export function readOnlyRoute(method: string, path: string, canaryAuth = false): boolean {
  if (method === "GET" && path === "/api/workspace/trends/library") return true;
  if (method === "GET" && (path === "/api/workspace/trends" || /^\/trends\/[a-z0-9_-]+\.(?:svg|png|webp|jpg)$/.test(path))) return true;
  if (method === "GET" && legalReadRoute(path)) return true;
  if (method === "POST" && canaryAuth && ["/api/auth/pilot/redeem", "/api/auth/pilot/login"].includes(path)) return true;
  if (method === "POST") return ["/api/auth/logout", "/api/auth/logout-all"].includes(path);
  if (method !== "GET") return false;
  return ["/", "/api/auth/session", "/api/auth/onboarding", "/api/auth/pilot-availability", "/api/workspace/accounts", "/api/workspace/status", "/api/workspace/insights", "/api/workspace/drafts", "/api/workspace/studio/capabilities", "/api/workspace/studio/history", "/api/workspace/studio/reels", "/brand/silver-bullet-wordmark.png", "/silver-bullet-sb-sidebar-transparent.png", "/favicon.ico"].includes(path)
    || /^\/_next\/static\/[a-zA-Z0-9_./%-]+$/.test(path)
    || new RegExp(`^/api/workspace/(?:studio/notes/${uuid}|drafts/${uuid}|content/${uuid}/thumbnail|accounts/${uuid}/avatar)$`).test(path);
}

function legalReadRoute(path: string): boolean {
  return path === "/legal" || path === "/legal/terms" || path === "/legal/privacy" || path === "/operator/access" || path === "/api/auth/legal/documents" || /^\/api\/auth\/legal\/documents\/[a-z][a-z0-9-]{0,63}\/[a-zA-Z0-9._-]{1,64}\/(ru|en)$/.test(path);
}
