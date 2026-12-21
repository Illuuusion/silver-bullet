"use client";
import { useEffect, useRef, useState } from "react";
import type { Language } from "@/lib/i18n";
import { trendsApi, type TrendFeed, type TrendItem, type TrendMode, type TrendSource } from "@/lib/trends";
import { trendsCopy } from "@/lib/trends-i18n";
import { metricValue, type Note } from "@/lib/studio";

type TrendsProps = {
  language: Language; csrf: string; account?: string; writable: boolean; onOpen: (id: string) => Promise<void>;
};
export function Trends(props: TrendsProps) {
  return <AccountTrends key={props.account ?? "workspace"} {...props} />;
}
function AccountTrends({ language, csrf, account, writable, onOpen }: TrendsProps) {
  const t = trendsCopy[language];
  const [feed, setFeed] = useState<TrendFeed | null>(null), [loading, setLoading] = useState(true), [error, setError] = useState(false);
  const [category, setCategory] = useState("all"), [tag, setTag] = useState(""), [mode, setMode] = useState<TrendMode>("fresh");
  const [days, setDays] = useState(7), [metricsOnly, setMetricsOnly] = useState(false), [refresh, setRefresh] = useState(0);
  const [pending, setPending] = useState<string | null>(null), [saveError, setSaveError] = useState(false);
  const [saved, setSaved] = useState<Record<string, string>>({}), [notice, setNotice] = useState(false);
  const [source, setSource] = useState<TrendSource>("all"), [youtubeConsent, setYoutubeConsent] = useState(false);
  const locked = useRef(false), alive = useRef(true);
  useEffect(() => { alive.current = true; return () => { alive.current = false; }; }, []);
  useEffect(() => {
    const controller = new AbortController();
    const timer = setTimeout(() => {
      setLoading(true); setError(false);
      const query = new URLSearchParams({ category, tag, mode, days: String(days), metrics_only: String(metricsOnly), source, youtube_consent: String(youtubeConsent) });
      void trendsApi<TrendFeed>(`?${query}`, { signal: controller.signal }).then(value => {
        if (!controller.signal.aborted) setFeed(value);
      }).catch(() => { if (!controller.signal.aborted) setError(true); }).finally(() => { if (!controller.signal.aborted) setLoading(false); });
    }, 180);
    return () => { clearTimeout(timer); controller.abort(); };
  }, [category, tag, mode, days, metricsOnly, refresh, source, youtubeConsent]);
  async function save(item: TrendItem, open: boolean) {
    if (locked.current || !writable) return;
    locked.current = true; setPending(item.id); setSaveError(false); setNotice(false);
    try {
      let id = saved[item.id];
      if (!id) {
        const note = await trendsApi<Note>("/ideas", { csrf, account, body: { item_id: item.id, language, ...(item.platform === "youtube" ? { youtube_consent: youtubeConsent } : {}) } });
        id = note.id;
        if (alive.current) setSaved(current => ({ ...current, [item.id]: id }));
      }
      if (alive.current) { if (open) await onOpen(id); else setNotice(true); }
    } catch { if (alive.current) setSaveError(true); }
    finally { locked.current = false; if (alive.current) setPending(null); }
  }
  function reset() { setCategory("all"); setTag(""); setDays(7); setMetricsOnly(false); setMode("fresh"); }
  const date = (value: string) => new Date(value).toLocaleString(language === "ru" ? "ru-RU" : "en-GB", { day: "numeric", month: "short", hour: "2-digit", minute: "2-digit" });
  const available = feed?.modes[mode];
  const providers = feed?.providers ?? (feed ? [feed.provider] : []);
  const hasYouTube = source !== "instagram";
  return <section className="trends-page" aria-labelledby="trends-title">
    <header className="trends-heading"><div><p className="eyebrow">{t.eyebrow}</p><h2 id="trends-title">{t.title}</h2><p className="trends-intro">{t.intro}</p><p className="help-copy">{t.description}</p></div><span className="trends-heading-symbol" aria-hidden="true">↗</span></header>
    <div className="trends-tools">
      <div className="trends-categories" role="group" aria-label={language === "ru" ? "Темы" : "Topics"}>
        <button className="secondary" aria-pressed={category === "all"} onClick={() => setCategory("all")}>{t.all}</button>
        {feed?.categories.map(item => <button className="secondary" key={item.id} aria-pressed={category === item.id} onClick={() => setCategory(item.id)}>{item.label[language]}</button>)}
      </div>
      <div className="trends-filters"><label>{t.sourceFilter}<select aria-label={t.sourceFilter} value={source} onChange={event => { setSource(event.target.value as TrendSource); setMode("fresh"); }}>{(["all", "instagram", "youtube"] as const).map(value => <option value={value} key={value}>{value === "all" ? t.allSources : value === "youtube" ? "YouTube" : "Instagram"}</option>)}</select></label><label className="trends-search">{t.search}<input type="search" maxLength={64} list="trend-tags" value={tag} placeholder={t.searchPlaceholder} onChange={event => setTag(event.target.value)} /></label><datalist id="trend-tags">{feed?.tags.map(value => <option key={value} value={`#${value}`} />)}</datalist>
        <label>{t.period}<select value={days} onChange={event => setDays(Number(event.target.value))}>{[1, 7, 30, 0].map((value, index) => <option value={value} key={value}>{t.periods[index]}</option>)}</select></label>
        <label className="trends-checkbox"><input type="checkbox" checked={metricsOnly} onChange={event => setMetricsOnly(event.target.checked)} />{t.metricsOnly}</label>
      </div>
      <div className="trends-mode-row"><div className="trends-modes" role="group" aria-label={language === "ru" ? "Режим ленты" : "Feed mode"}>{(["fresh", "popular", "rising"] as const).map(value => <button className="secondary" aria-pressed={value === mode} key={value} onClick={() => setMode(value)}>{t[value]}{value === "rising" && <span aria-hidden="true"> ↗</span>}</button>)}</div><span className="help-copy" role="status">{loading ? t.loading : `${t.results}: ${error ? "—" : feed?.items.length ?? 0}`}</span></div>
      <p className="help-copy trends-mode-help">{feed && !available ? t.unavailable : mode === "fresh" ? t.freshHelp : mode === "popular" ? t.popularHelp.replace("{metric}", t[feed?.provider.popular_metric ?? "likes"]) : t.risingHelp}</p>
    </div>
    {hasYouTube && <div className="trends-source youtube-policy"><p>{t.youtubeHelp}</p><p>{t.youtubePrivacy}</p><p><a href="https://www.youtube.com/t/terms" target="_blank" rel="noopener noreferrer">{t.youtubeTerms}</a> · <a href="https://policies.google.com/privacy" target="_blank" rel="noopener noreferrer">{t.googlePrivacy}</a> · <a href="/legal/youtube" target="_blank" rel="noopener noreferrer">{t.ourPrivacy}</a></p><label className="trends-checkbox"><input type="checkbox" checked={youtubeConsent} onChange={event => setYoutubeConsent(event.target.checked)} />{t.youtubeConsent}</label><p>{t.topicLabel} {t.rawMetrics}</p></div>}
    {providers.map(provider => provider.status && !["ready", "synthetic"].includes(provider.status) && <p className="help-copy" role="status" key={provider.id}>{provider.name}: {provider.status === "disabled" ? t.providerDisabled : ["not_configured", "policy_required"].includes(provider.status) ? t.providerConfig : provider.status === "quota_exceeded" ? t.providerQuota : provider.status === "empty" ? t.providerEmpty : t.providerError}{provider.last_success_at && <> {t.updated}: {date(provider.last_success_at)}</>}{provider.retry_at && <> · {date(provider.retry_at)}</>}</p>)}
    {source === "all" && providers.filter(provider => provider.active).length > 1 && <p className="help-copy">{t.mixedSort}</p>}
    {notice && <p className="trends-notice" role="status">{t.saved}. {t.savedHelp}</p>}
    {saveError && <p className="trends-notice" role="alert">{t.saveError}</p>}
    {!writable && <p className="help-copy">{t.writeUnavailable}</p>}
    {error ? <div className="state-panel" role="alert"><p>{t.error}</p><button className="secondary" onClick={() => setRefresh(value => value + 1)}>{t.retry}</button></div> : loading ? <div className="trends-skeleton" aria-label={t.loading} aria-busy="true">{[1, 2, 3].map(value => <div key={value} />)}</div> : !feed?.items.length ? <div className="trends-empty"><span aria-hidden="true">⌕</span><h3>{t.empty}</h3><p>{t.emptyHelp}</p><button className="secondary" onClick={reset}>{t.reset}</button></div> :
      <div className="trends-grid">{feed.items.map(item => <article className={`trend-card ${item.platform === "youtube" ? "youtube-trend" : ""}`} key={item.id}>
        <div className="trend-cover">{item.cover ? <Cover src={item.cover} fallback={t.noCover} /> : <div className="trend-cover-placeholder"><span aria-hidden="true">▧</span><p>{t.noCover}</p></div>}<span className="trend-topic">{feed.categories.find(category => item.categories.includes(category.id))?.label[language]}</span><span className="trend-format">{item.platform === "youtube" ? `YouTube · ${t.shortVideo}` : "Instagram · Reel"}</span><div className="trend-cover-title"><span>{String(feed.items.indexOf(item) + 1).padStart(2, "0")} /</span><h3>{item.title[language]}</h3></div></div>
        <div className="trend-body"><p className="trend-description">{item.description[language]}</p>{item.channel_title && <p className="trend-channel">{item.channel_url ? <a href={item.channel_url} target="_blank" rel="noopener noreferrer">{item.channel_title}</a> : item.channel_title}{item.duration_seconds != null && ` · ${Math.floor(item.duration_seconds / 60)}:${String(item.duration_seconds % 60).padStart(2, "0")}`}</p>}<div className="trend-tags">{item.hashtags.map(value => <button key={value} className="secondary" onClick={() => setTag(value)}>#{value}</button>)}</div>
          <dl className="trend-metrics">{(["views", "likes", "comments"] as const).map(name => <div key={name}><dt>{t[name]}</dt><dd title={item.metrics[name].observed_at ? `${item.metrics[name].value?.toLocaleString(language)} · ${t.updated}: ${date(item.metrics[name].observed_at!)}` : undefined}>{metricValue(item.metrics[name].value?.toString(), name, language)}</dd></div>)}</dl>
          <div className="trend-dates"><p>{t.published}: {item.published_at ? <time dateTime={item.published_at}>{date(item.published_at)}</time> : t.noData}</p><p>{t.updated}: <time dateTime={item.updated_at}>{date(item.updated_at)}</time></p></div>
          <div className="trend-origin"><span>{item.platform === "youtube" ? "YouTube" : "Instagram"}</span>{item.permalink ? <a href={item.permalink} target="_blank" rel="noopener noreferrer">{item.platform === "youtube" && <YouTubeBrand />}{item.platform === "youtube" ? t.openYouTube : t.open} ↗</a> : <span title={t.noOriginal} aria-label={t.noOriginal}>{t.open} ↗ <span aria-hidden="true">—</span></span>}</div>
          <div className="trend-actions"><button disabled={!!pending || !writable || !item.can_save || item.platform === "youtube" && !youtubeConsent} onClick={() => { void save(item, true); }}>{pending === item.id ? t.saving : saved[item.id] ? t.edit : t.create}<span aria-hidden="true"> ↗</span></button><button className="secondary" disabled={!!pending || !writable || !item.can_save || !!saved[item.id] || item.platform === "youtube" && !youtubeConsent} onClick={() => { void save(item, false); }}>{saved[item.id] ? `✓ ${t.saved}` : `+ ${t.save}`}</button></div>
        </div>
      </article>)}</div>}
    <details className="trends-source"><summary>{t.source}{feed ? ` · ${feed.provider.name}` : ""}</summary>{feed?.provider.synthetic && <p>{t.synthetic}</p>}<p>{t.scope}</p></details>
  </section>;
}

function Cover({ src, fallback }: { src: string; fallback: string }) {
  const [failed, setFailed] = useState(false);
  // Remote images are restricted to API-provided YouTube thumbnails by the backend.
  // eslint-disable-next-line @next/next/no-img-element
  return failed ? <div className="trend-cover-placeholder"><span aria-hidden="true">▧</span><p>{fallback}</p></div> : <img src={src} alt="" loading="lazy" referrerPolicy="no-referrer" width="360" height="640" onError={() => setFailed(true)} />;
}

function YouTubeBrand() {
  // Unmodified official branding asset; original link wraps this logo.
  // eslint-disable-next-line @next/next/no-img-element
  return <img className="youtube-brand" src="/brands/youtube-logo.svg" alt="YouTube" width="90" height="21" />;
}
