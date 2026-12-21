"use client";
import { useCallback, useEffect, useRef, useState } from "react";
import { createPortal } from "react-dom";
import type { Language } from "@/lib/i18n";
import { historyGroup, metricValue, studioApi, visibleProgress, visibleResult, type Note, type NoteDetail, type ReferenceSource, type Revision, type StudioJob } from "@/lib/studio";
import { generationError, studioCopy } from "@/lib/studio-i18n";
import { useSocialAccount } from "./account-context";
import { useSidebar } from "./sidebar-context";
import { GenerationFlow } from "./generation-flow";
import { RevisionPicker } from "./revision-picker";
import { ScenarioActions } from "./scenario-actions";
import { SidebarIcon, SidebarTooltip } from "./sidebar-controls";

export function StudioEditor({ language, csrf, enabled, readable = enabled, readOnly = false, hasReelHistory = false }: { language: Language; csrf: string; enabled: boolean; readable?: boolean; readOnly?: boolean; hasReelHistory?: boolean }) {
  const accountId = useSocialAccount();
  const t = studioCopy[language];
  const sidebar = useSidebar();
  const [showTrash, setShowTrash] = useState(false);
  const [trashNote, setTrashNote] = useState<string | null>(null);
  useEffect(() => {
    function navigate() { setShowTrash(window.location.hash === "#trash"); }
    navigate(); window.addEventListener("hashchange", navigate);
    return () => window.removeEventListener("hashchange", navigate);
  }, []);
  const [note, setNote] = useState("");
  const [saved, setSaved] = useState<NoteDetail | null>(null);
  const [history, setHistory] = useState<Note[]>([]);
  const [trash, setTrash] = useState<Note[]>([]);
  const [historyPages, setHistoryPages] = useState<(string | null)[]>([null]);
  const [trashPages, setTrashPages] = useState<(string | null)[]>([null]);
  const [nextHistory, setNextHistory] = useState<string | null>(null);
  const [nextTrash, setNextTrash] = useState<string | null>(null);
  const [historySearch, setHistorySearch] = useState("");
  const historyCursor = historyPages.at(-1), trashCursor = trashPages.at(-1);
  const [deleteTarget, setDeleteTarget] = useState<Note | null>(null);
  const deleteTrigger = useRef<HTMLButtonElement | null>(null);
  const historyHeading = useRef<HTMLHeadingElement>(null);
  useEffect(() => {
    if (!deleteTarget && deleteTrigger.current) {
      (deleteTrigger.current.isConnected ? deleteTrigger.current : historyHeading.current)?.focus();
      deleteTrigger.current = null;
    }
  }, [deleteTarget]);
  const [observedNow, setObservedNow] = useState(() => Date.now());
  const [jobs, setJobs] = useState<StudioJob[]>([]);
  const [revisionId, setRevisionId] = useState<string | null>(null);
  const [feedback, setFeedback] = useState("");
  const [pending, setPending] = useState(false), [error, setError] = useState(false), [notice, setNotice] = useState(false);
  const [submitting, setSubmitting] = useState(false), [canceling, setCanceling] = useState(false);
  const [refresh, setRefresh] = useState(0);
  const command = useRef<{ command_id: string; version: number; feedback: string; parent_revision: string | null } | null>(null);
  const savedId = useRef<string | null>(null);
  const activeJob = readOnly ? undefined : jobs.find(job => job.target_id === saved?.id && ["queued", "processing"].includes(job.state));
  const latest = saved?.revisions.at(-1);
  const revision = saved?.revisions.find(item => item.id === revisionId) ?? latest;
  const observedRevision = useRef<string | null>(null);
  const observedActiveJobs = useRef(new Set<string>());
  useEffect(() => {
    for (const job of jobs) if (["queued", "processing"].includes(job.state)) observedActiveJobs.current.add(job.id);
  }, [jobs]);
  useEffect(() => {
    if (!revision || observedRevision.current === revision.id) return;
    const completed = jobs.find(job => job.result_id === revision.id && job.state === "completed");
    if (completed?.finished_at && observedActiveJobs.current.has(completed.id)) {
      observedRevision.current = revision.id;
      visibleResult(completed.finished_at);
    }
  }, [revision, jobs]);
  const dirty = note !== (saved?.note ?? "");
  useEffect(() => {
    if (!dirty) return;
    function preventLoss(event: BeforeUnloadEvent) { event.preventDefault(); }
    window.addEventListener("beforeunload", preventLoss);
    return () => window.removeEventListener("beforeunload", preventLoss);
  }, [dirty]);
  const refreshHistory = useCallback(async (signal?: AbortSignal) => {
    const query = new URLSearchParams();
    if (historyCursor) query.set("cursor", historyCursor);
    if (trashCursor) query.set("deleted_cursor", trashCursor);
    if (historySearch) query.set("search", historySearch);
    const result = await studioApi<{ notes: Note[]; jobs: StudioJob[]; deleted_notes?: Note[]; next_cursor?: string | null; next_deleted_cursor?: string | null }>(`history${query.size ? `?${query}` : ""}`, undefined, undefined, accountId, signal);
    if (signal?.aborted) return;
    setNextHistory(result.next_cursor ?? null); setNextTrash(result.next_deleted_cursor ?? null);
    setHistory(result.notes); setJobs(result.jobs); setTrash(result.deleted_notes ?? []); setObservedNow(Date.now());
    const id = savedId.current;
    if (id && result.deleted_notes?.some(item => item.id === id)) {
      savedId.current = null; setSaved(null); setNote(""); setRevisionId(null); setFeedback(""); command.current = null;
    } else if (id) {
      const detail = await studioApi<NoteDetail>(`notes/${id}`, undefined, undefined, accountId, signal);
      if (savedId.current === id) setSaved(current => current ? { ...current, revisions: detail.revisions } : current);
    }
  }, [accountId, historyCursor, trashCursor, historySearch]);
  useEffect(() => {
    if (!readable) return;
    const controller = new AbortController();
    let timer: ReturnType<typeof setTimeout>;
    async function load() {
      try { await refreshHistory(controller.signal); }
      catch { if (!controller.signal.aborted) setError(true); }
      finally { if (!controller.signal.aborted && !readOnly) timer = setTimeout(() => { void load(); }, 5000); }
    }
    void load();
    return () => { controller.abort(); clearTimeout(timer); };
  }, [readable, readOnly, refresh, refreshHistory]);
  async function saveNote(): Promise<NoteDetail> {
    if (readOnly) throw Error("read_only");
    const value = await studioApi<Note>(saved ? `notes/${saved.id}/save` : "notes", csrf, { note, language, version: saved?.version ?? 0 }, accountId);
    const detail = { ...value, revisions: saved?.revisions ?? [] };
    savedId.current = value.id; setSaved(detail); setNotice(true);
    setHistoryPages([null]); setHistorySearch("");
    setHistory(current => [value, ...current.filter(item => item.id !== value.id)].slice(0, 50));
    return detail;
  }
  useEffect(() => {
    function prepare(event: Event) {
      const waits = (event as CustomEvent<Promise<unknown>[]>).detail;
      waits.push(pending ? Promise.reject(Error("command_pending")) : dirty ? saveNote() : Promise.resolve());
    }
    window.addEventListener("silver-bullet:account-switch", prepare);
    return () => window.removeEventListener("silver-bullet:account-switch", prepare);
  });
  async function save() {
    setPending(true); setError(false); setNotice(false);
    try { await saveNote(); } catch { setError(true); } finally { setPending(false); }
  }
  async function generate(started: number) {
    if (!note.trim() || pending || activeJob) return;
    setSubmitting(true);
    setPending(true); setError(false); setNotice(false);
    try {
      const detail = !saved || dirty || saved.language !== language ? await saveNote() : saved;
      const parent = detail.revisions.at(-1);
      command.current ??= { command_id: crypto.randomUUID(), version: detail.version, feedback: parent ? feedback : "", parent_revision: parent?.id ?? null };
      const job = await studioApi<StudioJob>(`notes/${detail.id}/generate`, csrf, command.current, accountId);
      setJobs(current => [job, ...current.filter(item => item.id !== job.id)]);
      visibleProgress(parent ? "edit" : "generation", started);
      command.current = null; setRevisionId(null); setRefresh(value => value + 1);
    } catch { setError(true); } finally { setSubmitting(false); setPending(false); }
  }
  async function open(id: string) {
    if (pending) return false;
    setPending(true); setError(false);
    try {
      if (dirty) await saveNote();
      const detail = await studioApi<NoteDetail>(`notes/${id}`, undefined, undefined, accountId);
      savedId.current = id; setSaved(detail); setNote(detail.note); setRevisionId(null); setFeedback(""); command.current = null;
      setShowTrash(false); sidebar?.openStudio(); setRefresh(value => value + 1);
      return true;
    } catch { setError(true); return false; } finally { setPending(false); }
  }
  useEffect(() => {
    function receive(event: Event) {
      const { id, waits } = (event as CustomEvent<{ id: string; waits: Promise<unknown>[] }>).detail;
      waits.push(open(id).then(success => {
        if (!success) throw Error("note_unavailable");
        requestAnimationFrame(() => document.getElementById("studio-note")?.focus());
      }));
    }
    window.addEventListener("silver-bullet:open-studio-note", receive);
    return () => window.removeEventListener("silver-bullet:open-studio-note", receive);
  });
  async function newNote() {
    setPending(true); setError(false);
    try { if (dirty) await saveNote(); savedId.current = null; setSaved(null); setNote(""); setFeedback(""); setRevisionId(null); command.current = null; setShowTrash(false); sidebar?.openStudio(); }
    catch { setError(true); } finally { setPending(false); }
  }
  async function cancel() {
    if (!activeJob || canceling) return;
    setCanceling(true);
    try {
      await studioApi(`jobs/${activeJob.id}/cancel`, csrf, undefined, accountId);
      setJobs(current => current.map(job => job.id === activeJob.id ? { ...job, state: "canceled" } : job));
      await refreshHistory();
    } catch { setError(true); } finally { setCanceling(false); }
  }
  async function removeNote() {
    if (!deleteTarget || pending) return;
    setPending(true); setError(false);
    try {
      await studioApi(`notes/${deleteTarget.id}/delete`, csrf, undefined, accountId);
      if (savedId.current === deleteTarget.id) {
        savedId.current = null; setSaved(null); setNote(""); setFeedback(""); setRevisionId(null); command.current = null; setNotice(false);
      }
      setHistory(current => current.filter(item => item.id !== deleteTarget.id));
      setDeleteTarget(null); setRefresh(value => value + 1);
    } catch { setError(true); } finally { setPending(false); }
  }
  async function restoreNote(id: string) {
    setPending(true); setError(false);
    try { await studioApi(`notes/${id}/restore`, csrf, undefined, accountId); await refreshHistory(); setTrashNote(null); setRefresh(value => value + 1); }
    catch { setError(true); } finally { setPending(false); }
  }
  if (!readable) return <p className="state-panel">{t.unavailable}</p>;
  const historyView = <section className="studio-history" aria-label={t.history} inert={!!deleteTarget}>
      <h2 ref={historyHeading} tabIndex={-1}>{t.history}</h2>{!history.length && <p className="help-copy">{t.noHistory}</p>}
      <input type="search" aria-label={language === "ru" ? "Поиск в истории" : "Search history"} placeholder={language === "ru" ? "Поиск в истории" : "Search history"} value={historySearch} maxLength={200} onChange={event => { setHistorySearch(event.target.value); setHistoryPages([null]); setTrashPages([null]); }} />
      {(["today", "yesterday", "week", "earlier"] as const).map(group => {
        const notes = [...new Map(history.map(item => [item.id, item])).values()].filter(item => historyGroup(item.created_at, observedNow) === group).sort((a, b) => Date.parse(b.created_at) - Date.parse(a.created_at));
        return notes.length ? <section className="history-group" key={group} aria-label={t.historyGroups[group]}><h3>{t.historyGroups[group]}</h3>{notes.map(item => <div className={`studio-note-row${saved?.id === item.id ? " active" : ""}`} key={item.id}><div className="studio-note-label"><button className="secondary" disabled={pending} title={item.note} aria-current={saved?.id === item.id ? "true" : undefined} onClick={() => { void open(item.id); }}>{item.note.trim().replace(/\s+/g, " ") || t.newNote}</button></div><ScenarioActions label={t.noteActions} deleteLabel={t.delete} disabled={pending || readOnly} onDelete={trigger => { deleteTrigger.current = trigger; setDeleteTarget(item); }} /></div>)}</section> : null;
      })}
      {(historyPages.length > 1 || nextHistory) && <div className="actions"><button className="secondary" disabled={pending || historyPages.length === 1} onClick={() => setHistoryPages(pages => pages.slice(0, -1))}>{language === "ru" ? "Назад" : "Previous"}</button><button className="secondary" disabled={pending || !nextHistory} onClick={() => { if (nextHistory) setHistoryPages(pages => [...pages, nextHistory]); }}>{language === "ru" ? "Далее" : "Next"}</button></div>}
    </section>;
  const newButton = <SidebarTooltip label={t.newNote}><button aria-label={t.newNote} disabled={pending || readOnly} onClick={() => { void newNote(); }}><SidebarIcon name="new" /><span className="sidebar-label">{t.newNote}</span></button></SidebarTooltip>;
  const trashButton = <SidebarTooltip label={t.trash}><button className="secondary sidebar-trash" aria-label={`${t.trash}${trash.length ? ` (${trash.length})` : ""}`} aria-pressed={showTrash} onClick={() => { setShowTrash(true); sidebar?.openStudio("trash"); }}><SidebarIcon name="trash" /><span className="sidebar-label">{t.trash}{!!trash.length && <span> ({trash.length})</span>}</span></button></SidebarTooltip>;
  return <div className="studio-layout">
    {sidebar?.historyHost ? createPortal(historyView, sidebar.historyHost) : historyView}
    {sidebar?.newHost ? createPortal(newButton, sidebar.newHost) : newButton}
    {sidebar?.trashHost ? createPortal(trashButton, sidebar.trashHost) : trashButton}
    {showTrash && <section className="workspace-card studio-trash" aria-label={t.trash}>
      <div className="section-heading"><h2>{t.trash}</h2><button className="secondary" onClick={() => { setShowTrash(false); sidebar?.openStudio(); }}>{t.backToEditor}</button></div>
      <p className="help-copy">{t.trashHelp}</p>{!trash.length && <p>{t.trashEmpty}</p>}
      <div className="trash-list">{trash.map(item => <button className="secondary" key={item.id} title={item.note} aria-pressed={trashNote === item.id} onClick={() => setTrashNote(item.id)}>{item.note || t.newNote}</button>)}</div>
      {(trashPages.length > 1 || nextTrash) && <div className="actions"><button className="secondary" disabled={pending || trashPages.length === 1} onClick={() => { setTrashNote(null); setTrashPages(pages => pages.slice(0, -1)); }}>{language === "ru" ? "Назад" : "Previous"}</button><button className="secondary" disabled={pending || !nextTrash} onClick={() => { if (nextTrash) { setTrashNote(null); setTrashPages(pages => [...pages, nextTrash]); } }}>{language === "ru" ? "Далее" : "Next"}</button></div>}
      {trashNote && trash.find(item => item.id === trashNote) && <article><p className="trash-preview">{trash.find(item => item.id === trashNote)?.note}</p><button disabled={pending || readOnly} onClick={() => { void restoreNote(trashNote); }}>{t.restore}</button></article>}
    </section>}
    <section hidden={showTrash} className="workspace-card studio-composer" aria-busy={pending && !submitting} inert={!!deleteTarget}>
      <h2><label htmlFor="studio-note">{t.prompt}</label></h2>
      <textarea id="studio-note" readOnly={readOnly} rows={6} maxLength={6000} placeholder={t.placeholder} value={note} onChange={event => { setNote(event.target.value); setNotice(false); command.current = null; }} />
      <div className="actions"><button disabled={pending || !enabled || readOnly || !!activeJob || !note.trim() || !!latest} onClick={event => { void generate(event.timeStamp); }}>{t.create}</button><button className="secondary" disabled={pending || readOnly || !dirty && !!saved} onClick={() => { void save(); }}>{t.save}</button></div>
      {notice && <p role="status">{t.saved}</p>}
      {(activeJob || submitting) && <GenerationFlow key={activeJob?.id ?? "submitting"} language={language} job={activeJob} hasReelHistory={hasReelHistory} longWait={!!activeJob?.created_at && observedNow - Date.parse(activeJob.created_at) > 120000} readOnly={readOnly} canceling={canceling} onCancel={() => { void cancel(); }} />}
      {jobs.find(job => job.target_id === saved?.id)?.state === "failed" && !activeJob && <p role="alert">{generationError(language, jobs.find(job => job.target_id === saved?.id)?.error)}</p>}
      {error && <div role="alert"><p>{t.error}</p><button className="secondary" onClick={() => { setError(false); setRefresh(value => value + 1); }}>{t.retry}</button></div>}
      {revision && <><RevisionPicker key={saved?.id} revisions={saved?.revisions ?? []} selected={revision} language={language} onChange={setRevisionId} /><ScriptView key={revision.id} revision={revision} language={language} />
        {revision.id !== latest?.id ? <p>{t.olderVersion}</p> : <><label htmlFor="studio-feedback">{t.feedback}</label><textarea id="studio-feedback" readOnly={readOnly} rows={3} maxLength={3000} placeholder={t.feedbackPlaceholder} value={feedback} onChange={event => { setFeedback(event.target.value); command.current = null; }} /><button disabled={pending || !enabled || readOnly || !!activeJob || !feedback.trim()} onClick={event => { void generate(event.timeStamp); }}>{t.edit}</button></>}
      </>}
    </section>
    {deleteTarget && createPortal(<div className="studio-dialog-backdrop"><section className="workspace-card studio-delete-confirmation" role="dialog" aria-modal="true" aria-labelledby="delete-note-title" aria-describedby="delete-note-description" onKeyDown={event => { if (event.key === "Escape" && !pending) setDeleteTarget(null); if (event.key === "Tab") { const buttons = Array.from(event.currentTarget.querySelectorAll<HTMLButtonElement>("button:not(:disabled)")); const first = buttons[0], last = buttons.at(-1); if (event.shiftKey && document.activeElement === first) { event.preventDefault(); last?.focus(); } else if (!event.shiftKey && document.activeElement === last) { event.preventDefault(); first?.focus(); } } }}><h2 id="delete-note-title">{t.deleteTitle}</h2><p>{deleteTarget.note.slice(0, 100)}</p><p id="delete-note-description">{t.deleteDescription}</p>{error && <p role="alert">{t.error}</p>}<div className="actions"><button className="secondary" autoFocus disabled={pending} onClick={() => setDeleteTarget(null)}>{t.cancel}</button><button disabled={pending} onClick={() => { void removeNote(); }}>{t.delete}</button></div></section></div>, document.body)}
  </div>;
}

function ScriptView({ revision, language }: { revision: Revision; language: Language }) {
  const t = studioCopy[language], script = revision.script;
  const referenceReason = script.reference_change_reason && !/^(none|null|n\/a)$/i.test(script.reference_change_reason.trim()) ? script.reference_change_reason : "";
  return <article className="studio-script">
    <h2>{script.title}</h2><p className="help-copy">{t.proposal}</p><h3>{t.concept}</h3><p>{script.concept}</p><p><strong>{t.hook}: </strong>{script.hook}</p><p>{script.duration_seconds} {t.seconds}</p>
    {revision.provenance.intent_review && <div role="status"><p>{t.intentReview}</p><ul>{revision.provenance.intent_review.requirements.map(item => <li key={item.id}>{item.quote}</li>)}</ul></div>}
    <h3>{t.fullScript}</h3>
    <ol className="studio-scenes">{script.scenes.map((scene, index) => <li key={index}><strong>{scene.start}–{scene.end} {t.seconds}</strong><p>{scene.action}</p><p><strong>{t.shot}: </strong>{scene.shot}</p>{scene.voiceover && <p><strong>{t.voiceover}: </strong>{scene.voiceover}</p>}{scene.on_screen_text && <p><strong>{t.titles}: </strong>{scene.on_screen_text}</p>}</li>)}</ol>
    <h3>{t.voiceover}</h3><p>{script.scenes.map(scene => scene.voiceover).filter(Boolean).join(" ")}</p>
    <h3>{t.filmingPlan}</h3><dl>{(["camera", "lighting", "sound", "editing", "cta"] as const).map(field => <div key={field}><dt>{t[field]}</dt><dd>{script[field]}</dd></div>)}</dl>
    <h3>{t.checklist}</h3><ul>{script.checklist.map((item, index) => <li key={index}>{item}</li>)}</ul>
    {!!script.creative_assumptions.length && <><h3>{t.assumptions}</h3><ul>{script.creative_assumptions.map((item, index) => <li key={index}>{item}</li>)}</ul></>}
    <h3>{t.personalization}</h3><p className="help-copy">{script.reference_uses?.length ? t.personalized : t.generic}</p>
    {!!script.reference_ids.length && <><h3>{t.references}</h3><ul>{script.reference_ids.map((id, index) => <li key={id}><strong>{t.references} {index + 1}</strong><SourceFacts source={revision.reference_sources?.find(source => source.content_id === id)} language={language} />{script.reference_uses?.filter(use => use.content_id === id).map((use, i) => <p key={i}>«{use.quote}» — {use.application} ({language === "ru" ? "сцена" : "scene"} {use.scene_index + 1})</p>)}</li>)}</ul>{referenceReason && <p>{referenceReason}</p>}</>}
  </article>;
}

function SourceFacts({ source, language }: { source?: ReferenceSource; language: Language }) {
  const t = studioCopy[language];
  const date = (value: string | null) => value && Number.isFinite(Date.parse(value)) ? new Date(value).toLocaleDateString(language === "ru" ? "ru-RU" : "en-GB") : t.noData;
  const value = (number: string, metric: string) => {
    if (metric === "views") return metricValue(number, metric, language);
    if (!number.trim() || !Number.isFinite(Number(number))) return t.noData;
    const rate = Number(number) * 100;
    const format = new Intl.NumberFormat(language === "ru" ? "ru-RU" : "en-GB", { maximumFractionDigits: 3 });
    return `${rate > 0 && rate < 0.001 ? `<${format.format(0.001)}` : format.format(rate)}%`;
  };
  const metrics = source?.performance?.metrics ?? [];
  return <div className="help-copy">
    {source && <><p>{source.caption || t.noData} · {date(source.published_at)}</p>{source.readiness === "metadata_only" && <p>{t.sourceCaptionOnly}</p>}</>}
    {metrics.length > 0 && <><p>{t.sourceStats}</p><ul>{metrics.map(metric => <li key={metric.metric}>{t.sourceRates[metric.metric] ?? metric.metric}: {value(metric.value, metric.metric)}; {t.sourceMedian}: {metric.median === null ? t.noData : value(metric.median, metric.metric)} ({metric.cohort_size} {t.sourceCohort}). {t.sourceObserved}: {date(metric.observed_at)}</li>)}</ul></>}
    {!metrics.some(metric => metric.median !== null) && <p>{t.sourceSparse}</p>}<p>{t.sourceNoCause}</p>
  </div>;
}
