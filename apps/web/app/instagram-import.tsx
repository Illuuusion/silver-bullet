"use client";
import { ReelCard } from "./reel-card";
import { useEffect, useState } from "react";
import { Session } from "@/lib/auth";
import { Language } from "@/lib/i18n";
import { instagramApi, ImportStatus } from "@/lib/instagram";
import { importFailureMessage, instagramDictionary } from "@/lib/instagram-i18n";

export function InstagramImport({ accountId, session, language }: { accountId: string; session: Session; language: Language }) {
  const t = instagramDictionary(language);
  const [status, setStatus] = useState<ImportStatus | null>(null);
  const [error, setError] = useState(false), [starting, setStarting] = useState(false);
  const [refresh, setRefresh] = useState(0);
  const [content, setContent] = useState<{ id: string; caption: string | null; published_at: string | null }[]>([]);
  const running = status?.state === "importing";
  useEffect(() => {
    let active = true;
    async function load() {
      try { const value = await instagramApi<ImportStatus>(`${accountId}/import-status`); if (active) { setStatus(value); setError(false); } }
      catch { if (active) setError(true); }
    }
    void load();
    const timer = running ? setInterval(() => { void load(); }, 2000) : undefined;
    return () => { active = false; if (timer) clearInterval(timer); };
  }, [accountId, running, refresh]);
  useEffect(() => {
    let active = true;
    instagramApi<typeof content>(`${accountId}/imported-content`).then(items => { if (active) setContent(items); }).catch(() => { if (active) setError(true); });
    return () => { active = false; };
  }, [accountId, status?.state, status?.imported, refresh]);
  async function start() {
    setStarting(true); setError(false);
    try { setStatus(await instagramApi<ImportStatus>(`${accountId}/import`, session.csrf_token)); }
    catch { setError(true); } finally { setStarting(false); }
  }
  return <div aria-label={t.importContent}>
    {(!status || status.state === "idle") && <p>{t.next}</p>}
    {running && <p role="status">{t.importing}</p>}
    {status && status.state !== "idle" && <div role="status">
      <p>{status.discovered} {t.found} · {status.imported} {t.imported}</p>
      <p>{status.queued_for_analysis} {t.queued}</p>
      {status.queued_for_analysis > 0 && <p>{t.analysisPending}</p>}
      {status.state === "completed" && status.imported === 0 && <p>{t.empty}</p>}
      {status.state === "partial" && <p>{t.partial}</p>}
      {status.state === "failed" && <p>{t.importError}</p>}
      {status.error && !status.error.startsWith("insights_") && <p>{importFailureMessage(status.error, language)}</p>}
      {!status.metrics_available && <p>{t.metricsMissing}</p>}
    </div>}
    <button disabled={(running && !status?.recovery_available) || starting} onClick={start}>{t.importContent}</button>
    {content.length > 0 && <div><h4>{t.importedContent}</h4><ul>{content.map(item => <li key={item.id}><ReelCard id={item.id} caption={item.caption} published={item.published_at} language={language} /></li>)}</ul></div>}
    {error && <div role="alert"><p>{t.importError}</p><button className="secondary" onClick={() => setRefresh(value => value + 1)}>{t.retry}</button></div>}
  </div>;
}
