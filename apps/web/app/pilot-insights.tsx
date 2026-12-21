"use client";
import { ReelCard } from "./reel-card";
import { useState } from "react";
import type { Language } from "@/lib/i18n";
type Reel = { content_id: string; media_id: string; permalink?: string | null; caption: string | null; published_at: string | null; metrics: Record<string, { value: string; observed_at: string } | null> };
export function PilotInsights({ account, language }: { account: string; language: Language }) {
  const [items, setItems] = useState<Reel[] | null>(null), [pending, setPending] = useState(false), [error, setError] = useState(false);
  const ru = language === "ru";
  async function load() {
    setPending(true); setError(false);
    try {
      const response = await fetch("/api/workspace/insights", { headers: { "X-Social-Account-Id": account }, credentials: "same-origin", cache: "no-store" });
      if (!response.ok) throw Error("Unavailable");
      setItems(await response.json());
    } catch { setError(true); } finally { setPending(false); }
  }
  return <section className="workspace-card"><h2>{ru ? "Мои Reels и метрики" : "My Reels and metrics"}</h2><p>{ru ? "До 10 импортированных Reels. Последние сохранённые наблюдения; это не сравнение эффективности. «Нет данных» отличается от нуля. Просмотр не обращается к Instagram." : "Up to 10 imported Reels. Latest stored observations, not a performance comparison. Unavailable differs from zero. Viewing does not call Instagram."}</p><button className="secondary" disabled={pending} onClick={() => { void load(); }}>{pending ? (ru ? "Загрузка…" : "Loading…") : (ru ? "Показать сохранённые метрики" : "Show stored metrics")}</button>{error && <p role="alert">{ru ? "Метрики недоступны. Повторите позже." : "Metrics unavailable. Try later."}</p>}{items && !items.length && <p>{ru ? "Импортированных Reels пока нет." : "No imported Reels yet."}</p>}{items?.map(item => <article key={item.content_id}><ReelCard id={item.content_id} permalink={item.permalink} caption={item.caption} published={item.published_at} language={language} /><dl>{Object.entries(item.metrics).map(([name, metric]) => <div key={name}><dt>{name}</dt><dd>{metric ? <>{metric.value} <small>({new Date(metric.observed_at).toLocaleString(language)})</small></> : (ru ? "Нет данных" : "Unavailable")}</dd></div>)}</dl></article>)}</section>;
}
