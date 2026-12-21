import type { Language } from "./i18n";
export type TrendMode = "fresh" | "popular" | "rising";
export type TrendSource = "all" | "instagram" | "youtube";
type Text = Record<Language, string>;
export type TrendItem = {
  id: string; title: Text; description: Text; categories: string[]; hashtags: string[];
  published_at: string | null; updated_at: string; provider: string; cover: string | null;
  permalink: string | null; can_save: boolean; growth_per_hour: number | null;
  metrics: Record<"views" | "likes" | "comments", { value: number | null; observed_at: string | null }>;
  platform?: "instagram" | "youtube"; channel_title?: string | null; channel_url?: string | null; duration_seconds?: number | null;
};
type TrendProvider = { id: string; name: string; synthetic: boolean; active: boolean; popular_metric: "views" | "likes" | "comments" | null;
  platform?: "instagram" | "youtube"; status?: string; last_success_at?: string | null; retry_at?: string | null };
export type TrendFeed = {
  provider: TrendProvider; providers?: TrendProvider[]; source?: TrendSource; last_success_at?: string | null;
  categories: { id: string; label: Text; hashtags: string[] }[];
  tags: string[]; modes: Record<TrendMode, boolean>; mode: TrendMode; as_of: string; items: TrendItem[];
};

export async function trendsApi<T>(path = "", options: { signal?: AbortSignal; csrf?: string; account?: string; body?: unknown } = {}): Promise<T> {
  const headers: Record<string, string> = {};
  if (options.csrf) { headers["X-CSRF-Token"] = options.csrf; headers["Content-Type"] = "application/json"; }
  if (options.account) headers["X-Social-Account-Id"] = options.account;
  const response = await fetch(`/api/workspace/trends${path}`, {
    method: options.csrf ? "POST" : "GET", credentials: "same-origin", cache: "no-store", headers,
    signal: options.signal ? AbortSignal.any([options.signal, AbortSignal.timeout(path === "/instagram-hashtags/search" || path === "/instagram-search" ? 30000 : 15000)]) : AbortSignal.timeout(path === "/instagram-search" ? 30000 : 15000),
    body: options.body ? JSON.stringify(options.body) : undefined,
  });
  if (!response.ok) {
    if (response.status === 422) {
      const body = await response.json().catch(() => null);
      if (body?.code === "invalid_publication_url") throw Error("trends_invalid_publication_url");
    }
    throw Error(`trends_${response.status}`);
  }
  if (response.status === 204) return undefined as T;
  return response.json();
}
