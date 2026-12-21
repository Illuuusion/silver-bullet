"use client";
import { useContext, useEffect, useRef, useState } from "react";
import type { Session } from "@/lib/auth";
import type { Language } from "@/lib/i18n";
import { instagramApi, InstagramRequestError, providerDestination } from "@/lib/instagram";
import { importFailureMessage } from "@/lib/instagram-i18n";
import { workspaceApi, type Workspace } from "@/lib/workspace";
import { catalogRefreshState, metricValue, studioApi, visibleProgress, type Capabilities, type CatalogImportStatus, type Reel, type ReelCatalog } from "@/lib/studio";
import { studioCopy } from "@/lib/studio-i18n";
import { workspaceDictionary } from "@/lib/workspace-i18n";
import { useReadOnly } from "./account-context";
import { ReelCard } from "./reel-card";
import { StudioEditor } from "./studio-editor";
import { Trends } from "./trends";
import { TrendsPreviewContext } from "./trends-preview-context";

const disabled: Capabilities = { generation: false, processing: false, model: "gemma4:12b", import_depths: [10] };
export function CreatorHome({ session, language, realPilot = false, accountId }: { session: Session; language: Language; realPilot?: boolean; accountId?: string }) {
  const t = studioCopy[language];
  const readOnly = useReadOnly();
  const trendsPreview = useContext(TrendsPreviewContext);
  const [tab, setTab] = useState<"statistics" | "studio" | "trends">("studio");
  const [workspace, setWorkspace] = useState<Workspace | null>(null);
  const [capabilities, setCapabilities] = useState(disabled);
  const [items, setItems] = useState<Reel[]>([]), [selected, setSelected] = useState<string[]>([]);
  const [importStatus, setImportStatus] = useState<CatalogImportStatus | null>(null);
  const [refreshRequest, setRefreshRequest] = useState<"idle" | "requesting" | "unknown" | "unavailable">("idle");
  const refreshLock = useRef(false);
  const uncertainImport = useRef<string | null | undefined>(undefined);
  const [knownReels, setKnownReels] = useState(new Map<string, Reel>());
  const [totals, setTotals] = useState<ReelCatalog | null>(null);
  const [sort, setSort] = useState("newest"), [period, setPeriod] = useState("all");
  const [count, setCount] = useState(10);
  const [syncMode, setSyncMode] = useState("recent");
  const [observedNow, setObservedNow] = useState(() => Date.now());
  const [offset, setOffset] = useState(0);
  const resultsHeading = useRef<HTMLHeadingElement>(null);
  const pageIntent = useRef<{ key: string; keyboard: boolean } | null>(null);
  const [renderedPage, setRenderedPage] = useState<{ key: string } | null>(null);
  const [loadingCatalog, setLoadingCatalog] = useState(true);
  const [pending, setPending] = useState(false), [error, setError] = useState(false), [refresh, setRefresh] = useState(0);
  const [reviewSelection, setReviewSelection] = useState(false);
  const [importError, setImportError] = useState<string | null>(null);
  useEffect(() => {
    function navigate() {
      const statistics = window.location.hash === "#statistics" || window.location.hash.startsWith("#reel-");
      if (!statistics) pageIntent.current = null;
      setTab(statistics ? "statistics" : trendsPreview && window.location.hash === "#trends" ? "trends" : "studio");
    }
    navigate(); window.addEventListener("hashchange", navigate);
    return () => window.removeEventListener("hashchange", navigate);
  }, [trendsPreview]);
  useEffect(() => {
    if (tab === "statistics" && window.location.hash.startsWith("#reel-")) {
      requestAnimationFrame(() => document.getElementById(window.location.hash.slice(1))?.scrollIntoView());
    }
  }, [tab]);
  useEffect(() => {
    const intent = pageIntent.current, heading = resultsHeading.current;
    if (tab !== "statistics" || !heading || !intent || intent.key !== renderedPage?.key) return;
    pageIntent.current = null;
    // Native scrolling follows the actual scroll ancestors, including an inner
    // scroller if the shell changes. Focus never causes a second scroll.
    if (intent.keyboard) heading.focus({ preventScroll: true });
    heading.scrollIntoView({ block: "start", behavior: window.matchMedia?.("(prefers-reduced-motion: reduce)").matches ? "instant" : "smooth" });
  }, [renderedPage, tab]);
  useEffect(() => {
    const controller = new AbortController(); let timer: ReturnType<typeof setTimeout>;
    async function load() {
      try {
        const value = await workspaceApi(controller.signal, accountId);
        const candidate = await studioApi<Capabilities>("capabilities", undefined, undefined, undefined, controller.signal).catch(() => disabled);
        const caps = typeof candidate.generation === "boolean" && typeof candidate.processing === "boolean" && Array.isArray(candidate.import_depths) && candidate.import_depths.length > 0 && candidate.import_depths.every(value => Number.isInteger(value) && value >= 1 && value <= 50) ? candidate : disabled;
        if (controller.signal.aborted) return;
        setWorkspace(value); setCapabilities(caps); setObservedNow(Date.now());
        const account = value.connection.social_account_id;
        if (account) {
          const status = readOnly ? { state: "idle" } : await instagramApi<CatalogImportStatus>(`${account}/import-status`).catch(() => null);
          if (controller.signal.aborted) return;
          setImportStatus(status);
          setRefreshRequest(current => current === "requesting" ? current : status === null ? "unavailable" : current === "unknown" && uncertainImport.current === status.import_id && status.state !== "importing" ? current : "idle");
          if (caps.history || caps.processing || caps.generation) {
            const query = new URLSearchParams({ limit: String(count), sort, period, offset: String(offset) });
            const reels = await studioApi<ReelCatalog>(`reels?${query}`, undefined, undefined, account, controller.signal);
            if (!controller.signal.aborted) {
              setKnownReels(current => new Map([...current, ...reels.items.map(item => [item.content_id, item] as const)]));
              setItems(reels.items); setTotals(reels);
              setRenderedPage({ key: `${offset}:${count}:${sort}:${period}` });
              setSelected(current => current.filter(id => !reels.items.some(item => item.content_id === id && (item.retry_available === false || ["queued", "processing", "completed"].includes(item.analysis_state)))));
            }
          } else {
            const fallback = value.content.map(item => ({ content_id: item.content_id!, caption: item.caption, published_at: item.published_at, permalink: item.permalink ?? null, analysis_state: item.representation_available ? "partial" : item.analysis_state, profile_id: null, profile: null, metrics: {} }));
            if (realPilot) {
              const response = await fetch("/api/workspace/insights", { headers: { "X-Social-Account-Id": account }, credentials: "same-origin", cache: "no-store", signal: controller.signal });
              if (response.ok) { const reels: Reel[] = await response.json(); setItems(reels.map(item => ({ ...item, analysis_state: "waiting", profile_id: null, profile: null }))); }
              else setItems(fallback);
            } else setItems(fallback);
          }
        } else { setItems([]); setTotals(null); setSelected([]); setImportStatus(null); setKnownReels(new Map()); }
        if (!controller.signal.aborted) setError(false);
      } catch { if (!controller.signal.aborted) { setError(true); setRefreshRequest(current => current === "requesting" ? current : "unavailable"); } }
      finally { if (!controller.signal.aborted) { setLoadingCatalog(false); if (!readOnly) timer = setTimeout(() => { void load(); }, 5000); } }
    }
    void load(); return () => { controller.abort(); clearTimeout(timer); };
  }, [refresh, realPilot, offset, count, sort, period, accountId, readOnly]);
  async function connectionAction(action: "connect" | "disconnect") {
    if (pending || readOnly) return;
    setPending(true); setError(false);
    try {
      if (action === "connect") {
        const result = await instagramApi<{ authorization_url: string }>("start", session.csrf_token, undefined, undefined, accountId);
        if (!providerDestination(result.authorization_url)) throw Error("Invalid destination");
        window.location.assign(result.authorization_url);
      } else if (action === "disconnect") {
        await instagramApi(`${workspace!.connection.connection_id}/disconnect`, session.csrf_token);
      }
      setRefresh(value => value + 1);
    } catch { setError(true); } finally { setPending(false); }
  }
  async function refreshData(continueOlder = false) {
    const account = workspace?.connection.social_account_id;
    if (!account || refreshLock.current || readOnly) return;
    refreshLock.current = true;
    setImportError(null);
    setRefreshRequest("requesting");
    let submitted = false;
    try {
      // Recheck durable state before every explicit command, including other tabs.
      const status = await instagramApi<CatalogImportStatus>(`${account}/import-status`);
      setImportStatus(status);
      if (status.state !== "importing" || status.recovery_available) {
        uncertainImport.current = status.import_id;
        submitted = true;
        const result = await instagramApi<CatalogImportStatus>(`${account}/import`, session.csrf_token, {
          max_items: Math.max(...capabilities.import_depths),
          ...(syncMode === "full" ? { full_history: true } : {}),
          catalog_only: true,
          ...(continueOlder ? { continue_older: true } : {}),
        });
        setImportStatus(result);
      }
      setRefreshRequest("idle"); setError(false); setRefresh(value => value + 1);
    } catch (failure) {
      // A lost command response is uncertain. Poll persisted status, never replay it.
      if (failure instanceof InstagramRequestError && !failure.uncertain) {
        setImportError(failure.kind); setRefreshRequest("idle");
      } else setRefreshRequest(submitted ? "unknown" : "unavailable");
      setRefresh(value => value + 1);
    } finally { refreshLock.current = false; }
  }
  async function pauseScan() {
    if (!workspace?.connection.social_account_id || pending) return;
    setPending(true);
    try {
      const status = await instagramApi<CatalogImportStatus>(`${workspace.connection.social_account_id}/import-pause`, session.csrf_token);
      setImportStatus(status); setRefresh(value => value + 1);
    } catch { setError(true); } finally { setPending(false); }
  }
  async function analyze() {
    if (!selected.length || !workspace?.connection.social_account_id) return;
    setPending(true); setError(false);
    const started = performance.now();
    try { await studioApi("analyze", session.csrf_token, { content_ids: selected }, workspace.connection.social_account_id); visibleProgress("processing", started); setSelected([]); setReviewSelection(false); setRefresh(value => value + 1); }
    catch { setError(true); } finally { setPending(false); }
  }
  async function analyzeMetrics(id: string) {
    if (pending || readOnly || !accountId) return;
    setPending(true); setError(false);
    try {
      await studioApi("analyze", session.csrf_token, { content_ids: [id] }, accountId);
      setRefresh(value => value + 1);
    } catch { setError(true); } finally { setPending(false); }
  }
  async function scenarioFromReel(item: Reel) {
    if (pending || readOnly || !accountId) return;
    setPending(true); setError(false);
    try {
      const note = await studioApi<{ id: string }>("notes", session.csrf_token, {
        note: (language === "ru" ? "Создай новый сценарий по теме моей публикации: " : "Create a new script on the topic of my publication: ") + (item.caption ?? "").slice(0, 5800),
        language, version: 0,
      }, accountId);
      const waits: Promise<unknown>[] = [];
      window.dispatchEvent(new CustomEvent("silver-bullet:open-studio-note", { detail: { id: note.id, waits } }));
      await Promise.all(waits);
    } catch { setError(true); } finally { setPending(false); }
  }
  const catalog = totals?.catalog;
  const matching = totals?.matching ?? totals?.total_imported ?? 0;
  const retryAt = importStatus?.retry_at ?? catalog?.retry_at;
  const cooldown = !!retryAt && Date.parse(retryAt) > observedNow;
  const refreshState = catalogRefreshState(importStatus);
  const refreshing = refreshState === "updating";
  function filterChanged() { pageIntent.current = null; setReviewSelection(false); setOffset(0); }
  function changePage(next: number, keyboard: boolean) {
    pageIntent.current = { key: `${next}:${count}:${sort}:${period}`, keyboard };
    setLoadingCatalog(true);
    setOffset(next);
  }
  return <>
    {readOnly && <p className="help-copy" role="status">{language === "ru" ? "Режим просмотра · Генерация и обновление данных временно отключены." : "View mode · Generation and data updates are temporarily disabled."}</p>}
    <div hidden={tab !== "statistics"}>
      {!workspace && !error && <p role="status">{t.load}</p>}
      {workspace && <><section className="workspace-card catalog-control" aria-label={t.accountStatus}>
        <div className="catalog-account-heading"><h2>{workspace.connection.username ? `@${workspace.connection.username}` : workspace.connection.display_name ?? "Instagram"}</h2><span>{workspace.connection.state === "connected" ? t.connected : capabilities.metrics_analysis && ["requires_credential_upgrade", "upgrading", "upgrade_retry"].includes(workspace.state) ? (language === "ru" ? "Требуется подключение публикаций" : "Connect access to posts") : workspaceDictionary(language)[workspace.state]}</span></div>
        {["requires_credential_upgrade", "upgrading", "upgrade_retry"].includes(workspace.state) && <h3>{capabilities.metrics_analysis ? (language === "ru" ? "Подключите доступ к публикациям кнопкой ниже" : "Connect access to your posts using the button below") : workspaceDictionary(language)[workspace.state]}</h3>}
        <dl className="creator-counts">
          <div><dt>{t.found}</dt><dd>{totals?.total_imported ?? items.length}</dd></div>
          <div><dt>{t.downloaded}</dt><dd>{totals?.downloaded ?? t.noData}</dd></div>
          <div><dt>{t.profiles}</dt><dd>{totals?.completed ?? t.noData}</dd></div>
        </dl>
        <dl className="catalog-timestamps"><div><dt>{t.catalogUpdated}</dt><dd>{catalog?.catalog_updated_at ? <time dateTime={catalog.catalog_updated_at}>{new Date(catalog.catalog_updated_at).toLocaleString(language)}</time> : t.noData}</dd></div>
          {(!catalog?.metrics_updated_at || catalog.metrics_updated_at !== catalog.catalog_updated_at) && <div><dt>{t.metricsUpdated}</dt><dd>{catalog?.metrics_updated_at ? <time dateTime={catalog.metrics_updated_at}>{new Date(catalog.metrics_updated_at).toLocaleString(language)}</time> : t.noData}</dd></div>}
        </dl>
        <p className="help-copy">{t.analysisHelp}{totals?.partially_analyzed ? ` ${t.states.partial}: ${totals.partially_analyzed}` : ""}</p>
        {capabilities.metrics_analysis && <p className="help-copy">{language === "ru" ? "Доступен анализ сохранённых метрик выбранного Reel. Видео, речь и титры не обрабатываются: OCR/STT выключены. Импорт запускается только вашей кнопкой, до 20 Reels за раз. Обычные VIDEO и неизвестные типы пропускаются." : "Analyze stored metrics of a selected Reel. Video, speech and titles are not processed: OCR/STT are disabled. Import starts only when you press the button, up to 20 Reels at a time. Other VIDEO and unknown types are skipped."}</p>}
        {capabilities.metrics_analysis && <p className="help-copy">{language === "ru" ? "Официальный API поддерживает профессиональные аккаунты Creator и Business. Для Personal импорт недоступен: сначала переключите свой аккаунт в профессиональный в Instagram и подключите доступ заново." : "The official API supports Creator and Business professional accounts. Personal account import is unavailable: switch your account to professional in Instagram and reconnect."}</p>}
        <div className="actions">
          <label>{t.refreshMode}<select value={syncMode} disabled={readOnly || refreshing || refreshRequest === "requesting"} onChange={event => setSyncMode(event.target.value)}><option value="recent">{t.recentRefresh}</option><option value="full" disabled={!capabilities.full_history}>{t.fullRefresh}{!capabilities.full_history ? ` (${t.updateRequired})` : ""}</option></select></label>
          {workspace.connection.social_account_id && <button disabled={readOnly || pending || refreshRequest === "requesting" || cooldown || !["connected", "permission_incomplete"].includes(workspace.connection.state) || refreshing} onClick={() => { void refreshData(); }}>{capabilities.metrics_analysis ? (language === "ru" ? "Загрузить мои Reels" : "Load my Reels") : t.refreshCatalog}</button>}
          {capabilities.metrics_analysis && importStatus?.continuation_available && <button className="secondary" disabled={readOnly || pending || refreshing || cooldown || refreshRequest === "requesting"} onClick={() => { void refreshData(true); }}>{language === "ru" ? "Загрузить следующие Reels" : "Load next Reels"}</button>}
          {refreshing && importStatus?.full_history && <button className="secondary" disabled={readOnly || pending} onClick={() => { void pauseScan(); }}>{t.pauseScan}</button>}
          {workspace.connection.state !== "connected" && <button className="secondary" disabled={readOnly || pending} onClick={() => { void connectionAction("connect"); }}>{workspace.connection.social_account_id ? t.reconnect : t.connect}</button>}
          {capabilities.metrics_analysis && workspace.connection.state === "connected" && <button className="secondary" disabled={pending} onClick={() => { void connectionAction("connect"); }}>{language === "ru" ? "Обновить разрешения Instagram" : "Renew Instagram permissions"}</button>}
          {workspace.connection.connection_id && <button className="secondary" disabled={readOnly || pending || refreshing || refreshRequest === "requesting"} onClick={() => { void connectionAction("disconnect"); }}>{t.disconnect}</button>}
        </div>
        <div role="status" aria-live="polite">
          {importError && <p>{importFailureMessage(importError, language)}</p>}
          {importStatus?.error && <p>{importFailureMessage(importStatus.error, language)}</p>}
          {capabilities.metrics_analysis && !workspace.connection.insights_access && <p>{language === "ru" ? "Нет instagram_business_manage_insights: доступны публикации и предоставленные Meta лайки/комментарии. Если Meta отклоняет permission, владелец приложения должен проверить Instagram → API setup with Instagram login → Permissions и допуск тестировщика в App roles; для внешних аккаунтов требуется одобренный Advanced Access. Обхода через Facebook-токен нет." : "instagram_business_manage_insights is missing: posts and likes/comments supplied by Meta remain available. If Meta rejects this permission, the app owner must check Instagram → API setup with Instagram login → Permissions and tester access in App roles; external accounts require approved Advanced Access."}</p>}
          {refreshRequest === "requesting" ? <p>{t.finding}…</p> : refreshRequest === "unknown" ? <p>{t.refreshUnknown}</p> : refreshRequest === "unavailable" ? <p>{t.refreshUnavailable}</p> : refreshing ? <p>{t.finding} · {t.updatingMetrics}…</p> : refreshState !== "idle" && <p>{refreshState === "updated" ? t.updated : refreshState === "partial" ? t.partiallyUpdated : refreshState === "stalled" ? t.refreshStalled : refreshState === "paused" ? t.paused : t.refreshFailed}</p>}
          {(importStatus?.full_history || catalog?.full_history) && <div className="scan-progress">
            <p>{t.scanPages}: {importStatus?.pages ?? 0} · {t.found}: {totals?.total_imported ?? 0}</p>
            <p>{t.oldestFound}: {(catalog?.oldest_found_at ?? importStatus?.oldest_found_at) ? new Date((catalog?.oldest_found_at ?? importStatus?.oldest_found_at)!).toLocaleDateString(language) : t.noData}</p>
            <p>{(importStatus?.pages ?? 0) === 0 ? t.scanningUnknown : importStatus?.continuation_available || catalog?.has_more ? t.nextPages : refreshing ? t.catalogScanning : t.noNextPages}</p>
            <p>{t.checkpoint}: {importStatus?.checkpoint_at ? new Date(importStatus.checkpoint_at).toLocaleString(language) : t.noData}</p>
            {importStatus?.error && <p>{t.stopReasons[importStatus.error] ?? t.syncWarning}</p>}
          </div>}
          {cooldown && <p>{t.rateLimited} {new Date(retryAt!).toLocaleString(language)}</p>}
        </div>
        {!readOnly && <p className="help-copy">{t.refreshScope}</p>}
        <details className="catalog-details"><summary>{t.catalogTitle}</summary>
          <p>{catalog?.history_complete ? t.historyComplete : t.historyPartial}</p>
          {!catalog?.history_complete && <p>{t.remainingUnknown}</p>}<p>{t.apiLimit}</p>
          {catalog && !catalog.metrics_available && <p>{t.insightsLimited}</p>}
          {catalog?.error && <p>{t.syncWarning}</p>}
        </details>
      </section>
      <section className="workspace-card" aria-busy={loadingCatalog}><h2 className="catalog-results-heading" ref={resultsHeading} tabIndex={-1}>{t.statistics}</h2>
        {loadingCatalog && <p role="status">{t.load}</p>}
        <div className="actions catalog-filters" role="group" aria-label={t.filters}><label>{t.count}<select value={count} disabled={pending} onChange={event => { setCount(Number(event.target.value)); filterChanged(); }}>{[5, 10, 20, 50].map(value => <option key={value} value={value}>{value}</option>)}</select></label>
          <label>{t.sort}<select value={sort} disabled={pending} onChange={event => { setSort(event.target.value); filterChanged(); }}><option value="newest">{t.newest}</option><option value="views">{t.mostViews}</option><option value="likes">{t.mostLikes}</option><option value="comments">{t.mostComments}</option><option value="engagement">{t.engagement}</option><option value="views_7d">{t.efficiency}</option></select></label>
          <label>{t.period}<select value={period} disabled={pending} onChange={event => { setPeriod(event.target.value); filterChanged(); }}><option value="30d">{t.days30}</option><option value="year">{t.year}</option><option value="all">{t.allTime}</option></select></label></div>
        <details className="catalog-details"><summary>{t.rankingDetails}</summary><p className="help-copy">{t.observations}</p><p className="help-copy">{sort === "engagement" ? t.engagementHelp : sort === "views_7d" ? t.efficiencyHelp : t.rawRanking}</p></details>
        {totals?.ranking?.available === false && <p role="status">{t.rankingMissing}</p>}
        {!catalog?.history_complete && sort !== "newest" && totals?.ranking?.available && <p>{language === "ru" ? `Топ-${count} среди ${totals.total_imported} найденных публикаций` : `Top ${count} among ${totals.total_imported} discovered publications`}</p>}
        {totals?.ranking && sort !== "newest" && <p className="help-copy">{t.rankingCoverage}: {totals.ranking.eligible} / {matching}. {t.rankingScope}</p>}
        {!items.length && <p>{t.empty}</p>}
        {(!!items.length || !!selected.length) && <div className="actions"><button className="secondary" disabled={readOnly || !capabilities.processing} onClick={() => setSelected(current => [...new Set([...current, ...items.filter(item => item.retry_available !== false && !["queued", "processing", "completed"].includes(item.analysis_state)).map(item => item.content_id)])].slice(0, 50))}>{t.all}</button><button className="secondary" disabled={readOnly || !capabilities.processing} onClick={() => setSelected([])}>{t.none}</button>{!!selected.length && <button disabled={pending || !capabilities.processing} onClick={() => setReviewSelection(true)}>{t.analyze} ({selected.length})</button>}{!readOnly && <small>{t.selectionLimit}</small>}</div>}
        {!capabilities.processing && !capabilities.metrics_analysis && <p className="help-copy">{t.processingOff}</p>}
        {!readOnly && items.some(item => ["queued", "processing"].includes(item.analysis_state)) && <p role="status">{t.processingHelp}</p>}
        <div className="creator-reels">{items.map(item => <article className="creator-reel" id={`reel-${item.content_id}`} key={item.content_id}>
          <label className="reel-selection"><input type="checkbox" aria-label={(item.caption || "Reel").slice(0, 100)} checked={selected.includes(item.content_id)} disabled={pending || !capabilities.processing || selected.length >= 50 && !selected.includes(item.content_id) || item.retry_available === false || ["queued", "processing", "completed"].includes(item.analysis_state)} onChange={event => setSelected(current => event.target.checked ? [...current, item.content_id] : current.filter(id => id !== item.content_id))} /><span>{t.states[item.analysis_state] ?? t.states.waiting}</span></label>
          <ReelCard id={item.content_id} caption={item.caption} published={item.published_at} permalink={item.permalink} language={language} />
          {capabilities.metrics_analysis && <div className="actions"><button disabled={pending || readOnly} onClick={() => { void analyzeMetrics(item.content_id); }}>{language === "ru" ? "Анализировать метрики Reel" : "Analyze Reel metrics"}</button>{item.profile && <button className="secondary" disabled={pending || readOnly || !capabilities.generation} onClick={() => { void scenarioFromReel(item); }}>{language === "ru" ? "Создать сценарий по этому Reel" : "Create a script from this Reel"}</button>}</div>}
          <dl className="reel-metrics">{Object.entries(item.metrics).map(([name, metric]) => <div key={name}><dt>{t.metrics[name] ?? name}</dt><dd>{metricValue(metric?.value, name, language)}{metric && <small><time dateTime={metric.observed_at}>{new Date(metric.observed_at).toLocaleDateString(language)}</time></small>}</dd></div>)}</dl>
          {sort === "engagement" && <p>{t.engagement}: {item.engagement_percent == null ? t.noData : `${metricValue(item.engagement_percent, "engagement", language)}%`}</p>}
          {sort === "views_7d" && <p>{t.efficiency}: {metricValue(item.views_7d, "views", language)}</p>}
          {item.profile && <details><summary>{t.facts}</summary><p className="help-copy">{item.analysis_state === "metadata_only" ? (language === "ru" ? "Доступны сохранённые метрики, подпись и метаданные. Содержание видео не проанализировано." : "Stored metrics, caption and metadata are available. Video content has not been analyzed.") : t.personalized}</p><StoredMetricsAnalysis profile={item.profile} language={language} />{item.analysis_state !== "completed" && <p className="help-copy">{language === "ru" ? "Анализ неполный: часть речи, титров или изображения может быть недоступна." : "Analysis is incomplete: some speech, titles or visuals may be unavailable."}</p>}</details>}
        </article>)}</div>
        {matching > count && <div className="actions"><button className="secondary" disabled={!offset || pending} onClick={event => changePage(Math.max(0, offset - count), event.detail === 0)}>{t.previous}</button><span>{offset + 1}–{Math.min(offset + count, matching)} / {matching}</span><button className="secondary" disabled={offset + count >= matching || pending} onClick={event => changePage(offset + count, event.detail === 0)}>{t.next}</button></div>}
      </section></>}
    </div>
    {trendsPreview && tab === "trends" && <Trends language={language} csrf={session.csrf_token} account={accountId ?? workspace?.connection.social_account_id ?? undefined} writable={!readOnly} canCreate={!readOnly && capabilities.notes_write === true && !!workspace?.connection.social_account_id} onOpen={async id => {
      const waits: Promise<unknown>[] = [];
      window.dispatchEvent(new CustomEvent("silver-bullet:open-studio-note", { detail: { id, waits } }));
      if (!waits.length) throw Error("editor_unavailable");
      await Promise.all(waits);
    }} />}
    <div hidden={tab !== "studio"}><StudioEditor hasReelHistory={(totals?.total_imported ?? 0) > 0} language={language} csrf={session.csrf_token} enabled={capabilities.generation && !!workspace?.connection.social_account_id} readable={capabilities.history} readOnly={readOnly || capabilities.notes_write === false} /></div>
    {error && <div role="alert"><p>{t.error}</p><button className="secondary" onClick={() => { setError(false); setRefresh(value => value + 1); }}>{t.retry}</button></div>}
    {reviewSelection && <section className="workspace-card processing-consent" role="dialog" aria-labelledby="processing-title">
      <h2 id="processing-title">{language === "ru" ? `Обработать выбранные Reels (${selected.length})?` : `Process selected Reels (${selected.length})?`}</h2>
      <p>{language === "ru" ? "Будут локально обработаны видео, речь и титры только выбранных публикаций. AI сохранит интерпретации для ваших сценариев. Они могут содержать ошибки; неполный анализ будет отмечен. Для первой проверки выберите 3–5 Reels." : "Only the selected videos, speech and titles will be processed locally. AI interpretations will be saved for your scripts. They may contain errors; incomplete analysis will be marked. Select 3–5 Reels for your first review."}</p>
      <ul>{selected.map(id => <li key={id}>{knownReels.get(id)?.caption?.slice(0, 100) || "Reel"}</li>)}</ul>
      <div className="actions"><button disabled={pending} onClick={() => { void analyze(); }}>{language === "ru" ? "Подтвердить обработку" : "Confirm processing"}</button><button className="secondary" disabled={pending} onClick={() => setReviewSelection(false)}>{t.cancel}</button></div>
    </section>}
  </>;
}

function StoredMetricsAnalysis({ profile, language }: { profile: Record<string, unknown>; language: Language }) {
  const observations = profile.observations as { analysis?: string; ratios?: Record<string, string> } | undefined;
  if (observations?.analysis !== "stored_metrics_only") return null;
  const labels: Record<string, string> = language === "ru" ? { saves_per_reach_percent: "Сохранения / охват", shares_per_reach_percent: "Репосты / охват" } : { saves_per_reach_percent: "Saves / reach", shares_per_reach_percent: "Shares / reach" };
  return <><dl>{Object.entries(observations.ratios ?? {}).map(([name, value]) => <div key={name}><dt>{labels[name] ?? name}</dt><dd>{metricValue(value, "ratio", language)}%</dd></div>)}</dl><p className="help-copy">{language === "ru" ? "Доли рассчитаны только при наличии охвата > 0 и одинакового времени наблюдений. Это текущие суммарные значения: они не доказывают успешность приёма или причину результата. При генерации используются релевантные сохранённые профили вашего аккаунта." : "Ratios require reach > 0 and matching observation times. These are current lifetime values; they do not establish successful patterns or causes. Generation uses relevant saved profiles from your account."}</p></>;
}
