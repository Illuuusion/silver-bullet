"use client";
import { useEffect, useRef, useState } from "react";
import { Session } from "@/lib/auth";
import { CreatorDecision, decisionApi } from "@/lib/decisions";
import { dictionary, format, Language } from "@/lib/i18n";
import { instagramApi, providerDestination } from "@/lib/instagram";
import { importFailureMessage, instagramDictionary } from "@/lib/instagram-i18n";
import { Workspace, workspaceApi, retryAnalysis } from "@/lib/workspace";
import { workspaceDictionary } from "@/lib/workspace-i18n";
import { Draft, draftApi, draftCopy } from "@/lib/drafts";
import { DraftEditor } from "./draft-editor";
import { DecisionCard } from "./decision-card";
import { ReelCard } from "./reel-card";
import { PilotInsights } from "./pilot-insights";

export function AnalysisStateCard({ workspace, language, retryPending, onRetry }: { workspace: Workspace; language: Language; retryPending?: string | null; onRetry?: (item: Workspace["content"][number]) => void }) {
  const t = workspaceDictionary(language), a = workspace.analysis;
  if (!a.total_imported) return null;
  return <section className="workspace-analysis" aria-label={t.partially_analyzed}>
    <div role="status" aria-live="polite">
      <p>{format(t.imported, { total: a.total_imported })}</p>
      <p className="analysis-count">{format(t.analyzed, { completed: a.completed_count, total: a.total_imported })}</p>
      {a.total_imported > a.completed_count + a.failed_count && <p>{format(t.remaining, { total: a.total_imported - a.completed_count - a.failed_count })}</p>}
      {a.failed_count > 0 && <p>{format(t.failed, { total: a.failed_count })}</p>}
    </div>
    {a.failed_count > 0 && <p className="help-copy">{t.failureHelp}</p>}
    {a.waiting_count > 0 && <p className="help-copy">{t.waitingHelp}</p>}
    <h3>{t.recent}</h3>
    <ul className="workspace-content">{workspace.content.map((item, index) => <li key={item.content_id || index}>
      <ReelCard id={item.content_id} permalink={item.permalink} caption={item.caption} published={item.published_at} language={language} />
      <span className="status-badge">{item.analysis_state === "failed" ? item.failure_category === "acquisition" ? t.acquisitionFailure : t.analysisFailure : t[item.analysis_state]}</span>
      {item.analysis_state === "failed" && (item.retry_available && onRetry ? <button className="secondary" disabled={!!retryPending} onClick={() => onRetry(item)}>{retryPending && retryPending === item.content_id ? dictionary(language).loading : t.retryAnalysis}</button> : !item.retry_available && <p className="help-copy">{t.permanentFailure}</p>)}
    </li>)}</ul>
  </section>;
}

export function WorkspaceOverview({ workspace, language, pending, attemptError, onConnect, onDisconnect, onImport, retryPending, onRetry }: {
  workspace: Workspace; language: Language; pending: boolean; attemptError: "connect" | "disconnect" | "import" | null;
  onConnect: () => void; onDisconnect: () => void; onImport: () => void; retryPending?: string | null; onRetry?: (item: Workspace["content"][number]) => void;
}) {
  const t = workspaceDictionary(language), i = instagramDictionary(language);
  const connected = ["connected", "permission_incomplete"].includes(workspace.connection.state);
  const preparing = ["requires_credential_upgrade", "upgrading", "upgrade_retry"].includes(workspace.state);
  const importState = workspace.import_status;
  const title = attemptError === "connect" ? t.connection_error : t[workspace.state];
  return <section className="workspace-card" aria-labelledby="workspace-state">
    <h2 id="workspace-state">{title}</h2>
    {preparing && <><p>{i.requires_credential_upgrade}</p><p>{workspace.connection.username ? `@${workspace.connection.username}` : workspace.connection.display_name}</p></>}
    {connected && <p>{i.connected}{workspace.connection.username ? ` · @${workspace.connection.username}` : workspace.connection.display_name ? ` · ${workspace.connection.display_name}` : ""}</p>}
    {connected && <p className="help-copy">{language === "ru" ? `Доступно: профиль и Reels. Метрики: ${workspace.connection.insights_access ? "разрешены, доступность проверяется при импорте" : "нет разрешения"}.` : `Available: profile and Reels. Insights: ${workspace.connection.insights_access ? "permitted; availability is checked during import" : "permission missing"}.`}</p>}
    {workspace.state === "no_instagram" && !attemptError && <p className="lead">{t.connectHelp}</p>}
    {workspace.state === "connection_error" && <p>{i.reconnect_required}</p>}
    {workspace.state === "connected_no_import" && <p className="lead">{t.importHelp}</p>}
    {workspace.state === "analysis_complete" && <p className="lead">{workspace.results.decision_preparing ? t.preparingHelp : t.completeHelp}</p>}
    {workspace.state === "no_eligible_content" && <p>{t.emptyHelp}</p>}
    {attemptError && <p role="alert">{attemptError === "connect" ? t.connectFailure : attemptError === "disconnect" ? t.disconnectFailure : t.importFailure}</p>}
    {connected && <>
      {workspace.connection.state === "permission_incomplete" && <p className="help-copy">{t.permission}</p>}
      {importState.state !== "idle" && <div className="import-progress" role="status">
        <p>{t.latestImport} · {format(t.found, { total: importState.discovered_count })} · {format(t.imported, { total: importState.imported_count })} · {format(t.skipped, { total: importState.skipped_count })}</p>
        {["partial", "failed"].includes(importState.state) && <p>{t.importFailure}</p>}
        {importState.error && <p>{importState.error.startsWith("insights_") ? i.metricsMissing : importFailureMessage(importState.error, language)}</p>}
        {importState.recovery_available && <p>{language === "ru" ? "Импорт не подтвердил прогресс. Можно запустить его заново; сохранённые публикации останутся." : "Import has not confirmed progress. You can restart it; saved publications are retained."}</p>}
        {importState.state === "importing" && <p>{language === "ru" ? "Получаем публикации, сохраняем Reels и доступные метрики. Обработка видео идёт отдельно." : "Fetching publications, saving Reels and available metrics. Video processing runs separately."}</p>}
      </div>}

    </>}
    <AnalysisStateCard workspace={workspace} language={language} retryPending={retryPending} onRetry={onRetry} />
    <div className="actions">
      {!connected && !preparing && <button disabled={pending || workspace.state === "connecting"} onClick={onConnect}>{workspace.state === "connection_error" || attemptError === "connect" ? i.reconnect : i.connect}</button>}
      {connected && <>
        {(importState.state !== "importing" || importState.recovery_available) && <button className={workspace.analysis.total_imported ? "secondary" : undefined} disabled={pending} onClick={onImport}>{i.importContent}</button>}
        {workspace.connection.state === "permission_incomplete" && <button className="secondary" disabled={pending} onClick={onConnect}>{i.reconnect}</button>}
        <button className="secondary" disabled={pending} onClick={onDisconnect}>{i.disconnect}</button>
      </>}
    </div>
    {(pending || workspace.state === "connecting") && <p role="status">{dictionary(language).loading}</p>}
  </section>;
}

export function CreatorWorkspace({ session, language, pilot = false, realPilot = false }: { session: Session; language: Language; pilot?: boolean; realPilot?: boolean }) {
  const [draft, setDraft] = useState<Draft | null>(null);
  const [drafts, setDrafts] = useState<Draft[]>([]);
  const useInFlight = useRef(false);
  const [usePending, setUsePending] = useState(false);
  const [draftError, setDraftError] = useState(false);
  const [workspace, setWorkspace] = useState<Workspace | null>(null);
  const [error, setError] = useState<"status" | "decision" | null>(null), [pending, setPending] = useState(false);
  const [attemptError, setAttemptError] = useState<"connect" | "disconnect" | "import" | null>(null);
  const retryRequestInFlight = useRef(false);
  const retryTarget = useRef<string | null>(null);
  const [retryPending, setRetryPending] = useState<string | null>(null);
  const [retryNotice, setRetryNotice] = useState<"queued" | "error" | null>(null);
  const [refresh, setRefresh] = useState(0);
  const [statusPending, setStatusPending] = useState(false);
  const t = workspaceDictionary(language), d = dictionary(language);
  useEffect(() => {
    let active = true, timer: ReturnType<typeof setTimeout> | undefined;
    const controller = new AbortController();
    async function load() {
      try {
        const value = await workspaceApi(controller.signal);
        if (!active) return;
        setWorkspace(value); setError(null); setAttemptError(null);
        if (!retryRequestInFlight.current) setRetryPending(null);
        if (!retryRequestInFlight.current && retryTarget.current) {
          const item = value.content.find(item => item.content_id === retryTarget.current);
          if (item && item.analysis_state !== "queued") {
            setRetryNotice(current => current === "queued" ? null : current);
            retryTarget.current = null;
          }
        }
        if (value.poll_after_seconds !== null) timer = setTimeout(() => { void load(); }, Math.max(10, value.poll_after_seconds) * 1000);
      } catch { if (active) { setError("status"); if (!retryRequestInFlight.current) setRetryPending(null); } } // Pause polling on errors; retry is explicit.
      finally { if (active) setStatusPending(false); }
    }
    void load();
    return () => { active = false; controller.abort(); if (timer) clearTimeout(timer); };
  }, [refresh]);
  async function action(kind: "connect" | "disconnect" | "import") {
    if (!workspace) return;
    setPending(true); setAttemptError(null);
    try {
      if (kind === "connect") {
        const result = await instagramApi<{ authorization_url: string }>("start", session.csrf_token);
        if (!providerDestination(result.authorization_url)) throw new Error("Invalid destination");
        window.location.assign(result.authorization_url);
      } else {
        const id = kind === "disconnect" ? workspace.connection.connection_id : workspace.connection.social_account_id;
        if (!id) throw new Error("Unavailable");
        await instagramApi(`${id}/${kind}`, session.csrf_token);
        setRefresh(value => value + 1);
      }
    } catch { setAttemptError(kind); } finally { setPending(false); }
  }
  async function retry(item: Workspace["content"][number]) {
    if (retryRequestInFlight.current || retryPending || !item.content_id || !workspace?.connection.social_account_id) return;
    retryRequestInFlight.current = true;
    retryTarget.current = item.content_id;
    setRetryPending(item.content_id); setRetryNotice(null);
    try {
      const outcome = await retryAnalysis(item, workspace.connection.social_account_id, session.csrf_token);
      retryRequestInFlight.current = false;
      setRetryNotice(outcome === "STARTED" ? "queued" : outcome === "NOT_RETRYABLE" ? "error" : null);
      setRefresh(value => value + 1);
    } catch { retryRequestInFlight.current = false; setRetryNotice("error"); setRetryPending(null); }
  }
  const decision = workspace?.results.decision;
  const scope = { token: "", accountId: workspace?.connection.social_account_id ?? "", csrf: session.csrf_token };
  useEffect(() => {
    if (!scope.accountId) return;
    let active = true;
    void draftApi<Draft[]>({ token: "", accountId: scope.accountId, csrf: scope.csrf }, "drafts").then(values => { if (active) setDrafts(values); }).catch(() => { if (active) setDraftError(true); });
    return () => { active = false; };
  }, [scope.accountId, scope.csrf, refresh]);
  function saved(value: Draft) { setDraft(value); setDrafts(current => [value, ...current.filter(item => item.id !== value.id)]); }
  async function startDraft() {
    if (!decision || useInFlight.current) return;
    useInFlight.current = true; setUsePending(true); setDraftError(false);
    try { const value = decision.draft_id ? await draftApi<Draft>(scope, `drafts/${decision.draft_id}`) : await decisionApi<Draft>(scope, `${decision.decision_id}/use`, "POST"); saved(value); updateDecision({ ...decision, draft_id: value.id }); }
    catch { setDraftError(true); } finally { useInFlight.current = false; setUsePending(false); }
  }
  async function openDraft(id: string) {
    setDraftError(false);
    try { setDraft(await draftApi<Draft>(scope, `drafts/${id}`)); } catch { setDraftError(true); }
  }
  async function prepareNeutralIdea() {
    if (!scope.accountId || pending) return;
    setPending(true); setError(null);
    try {
      const response = await fetch("/api/workspace/ideas/prepare", { method: "POST", credentials: "same-origin", headers: { "X-CSRF-Token": session.csrf_token, "X-Social-Account-Id": scope.accountId }, cache: "no-store" });
      if (!response.ok) throw Error("Unavailable");
      setRefresh(value => value + 1);
    } catch { setError("decision"); } finally { setPending(false); }
  }
  function updateDecision(value: CreatorDecision) { setWorkspace(current => current ? { ...current, results: { ...current.results, decision: value } } : current); }
  async function decide(kind: "accept" | "reject" | "abandon") {
    if (!decision) return;
    setPending(true); setError(null);
    try { updateDecision(await decisionApi<CreatorDecision>(scope, `${decision.decision_id}/${kind}`, "POST")); }
    catch { setError("decision"); } finally { setPending(false); }
  }
  if (draft) return <DraftEditor key={draft.id} draft={draft} scope={scope} language={language} onSaved={saved} onBack={() => setDraft(null)} />;
  return <>
    {realPilot && scope.accountId && !decision && <section className="workspace-card"><strong>EXPERIMENTAL</strong><p>{language === "ru" ? "Создайте черновик из нейтральной идеи. Это не персонализированная рекомендация и не результат анализа ваших Reels. AI не используется." : "Start a draft from a neutral idea. This is not personalized advice or an analysis of your Reels. No AI is used."}</p><button disabled={pending} onClick={() => { void prepareNeutralIdea(); }}>{language === "ru" ? "Подготовить нейтральную идею" : "Prepare a neutral idea"}</button></section>}
    {!workspace && !error && <p role="status">{d.loading}</p>}
    {decision && <section className="workspace-decision" aria-label={d.recommendation}><h2>{d.recommendation}</h2><DecisionCard key={decision.decision_id} decision={decision} language={language} pending={pending} scope={scope} onUseIdea={() => { void startDraft(); }} usePending={usePending} hasDraft={!!decision.draft_id} onAction={decide} onLinked={updateDecision} onPending={setPending} onRefresh={() => setRefresh(value => value + 1)} /></section>}
    {draftError && <p role="alert">{d.requestError}</p>}
    {drafts.length > 0 && <section className="workspace-card"><h2>{draftCopy[language].history}</h2>{drafts.map(item => <button className="secondary" key={item.id} onClick={() => { void openDraft(item.id); }}>{item.concept}</button>)}</section>}
    {workspace && !pilot && <WorkspaceOverview workspace={workspace} language={language} pending={pending} attemptError={attemptError} onConnect={() => { void action("connect"); }} onDisconnect={() => { void action("disconnect"); }} onImport={() => { void action("import"); }} retryPending={retryPending} onRetry={item => { void retry(item); }} />}
    {realPilot && scope.accountId && <PilotInsights key={scope.accountId} account={scope.accountId} language={language} />}
    {retryNotice && <p role={retryNotice === "error" ? "alert" : "status"}>{retryNotice === "queued" ? t.retryQueued : t.retryError}</p>}
    {error && <div className="state-panel" role="alert"><p>{error === "decision" ? d.requestError : workspace ? t.statusError : t.loadError}</p><button className="secondary" onClick={() => setRefresh(value => value + 1)}>{d.retry}</button></div>}
    {workspace && !["no_instagram", "requires_credential_upgrade", "upgrading", "upgrade_retry"].includes(workspace.state) && <div className="actions"><button className="secondary" disabled={pending || statusPending} onClick={() => { setStatusPending(true); setRefresh(value => value + 1); }}>{statusPending ? t.refreshingStatus : workspace.state === "requires_credential_upgrade" ? t.refreshStatus : d.refresh}</button></div>}
  </>;
}
