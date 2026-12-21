"use client";
import { ReelCard } from "./reel-card";
import { useEffect, useRef, useState } from "react";
import { CreatorScope } from "@/lib/decisions";
import { Draft, DraftPublication, draftApi, draftCopy, publicationCopy, briefCopy, emptyContext, PreparedBrief, ReelReferenceCandidate, referenceCopy } from "@/lib/drafts";
import { dictionary, ideas, Language, limitation } from "@/lib/i18n";

export function DraftEditor({ draft, scope, language, onSaved, onBack }: { draft: Draft; scope: CreatorScope; language: Language; onSaved: (value: Draft) => void; onBack: () => void }) {
  const [value, setValue] = useState(draft), [busy, setBusy] = useState(false);
  const [notice, setNotice] = useState<"saved" | "error" | "conflict" | null>(null);
  const inFlight = useRef(false);
  const [clean, setClean] = useState(draft), [publications, setPublications] = useState<DraftPublication[] | null>(null);
  const [selected, setSelected] = useState<DraftPublication | null>(null), [confirmed, setConfirmed] = useState(false);
  const [publicationError, setPublicationError] = useState<"error" | "conflict" | null>(null), [more, setMore] = useState(false);
  const p = publicationCopy[language], b = briefCopy[language];
  const [preview, setPreview] = useState<PreparedBrief | null>(null);
  const [references, setReferences] = useState<ReelReferenceCandidate[] | null>(null), [referenceMore, setReferenceMore] = useState(false);
  const r = referenceCopy[language], reference = value.creator_context?.reel_reference;
  const dirty = (["concept", "objective", "hook", "intended_content_format"] as const).some(field => value[field] !== clean[field]) || JSON.stringify(value.creator_context ?? emptyContext) !== JSON.stringify(clean.creator_context ?? emptyContext) || JSON.stringify(value.production_plan) !== JSON.stringify(clean.production_plan);
  const t = draftCopy[language];
  useEffect(() => {
    if (!dirty) return;
    function warnBeforeUnload(event: BeforeUnloadEvent) {
      event.preventDefault();
      event.returnValue = "";
    }
    window.addEventListener("beforeunload", warnBeforeUnload);
    return () => window.removeEventListener("beforeunload", warnBeforeUnload);
  }, [dirty]);
  function back() {
    if (!dirty || window.confirm(language === "ru" ? "Уйти без сохранения? Ваши правки будут потеряны." : "Leave without saving? Your edits will be lost.")) onBack();
  }
  function edit(patch: Partial<Draft>) {
    setValue(current => ({ ...current, ...patch, production_plan: patch.production_plan ?? (current.production_plan ? { ...current.production_plan, creator_reviewed: false } : null) }));
    setNotice(null); setPreview(null); setPublications(null); setSelected(null); setConfirmed(false);
  }
  function contextInput(field: "topic" | "audience" | "goal" | "message" | "example" | "cta") {
    return <label key={field} style={{ display: "block", marginBlock: "1rem" }}>{b[field]}<textarea aria-label={b[field]} style={{ display: "block", width: "100%" }} maxLength={field === "example" ? 800 : field === "goal" ? 300 : field === "message" || field === "cta" ? 400 : 200} value={(value.creator_context ?? emptyContext)[field]} onChange={event => edit({ creator_context: { ...(value.creator_context ?? emptyContext), [field]: event.target.value } })} /></label>;
  }
  async function prepare() {
    if (inFlight.current || value.publication) return;
    inFlight.current = true; setBusy(true); setNotice(null); setPreview(null);
    try { setPreview(await draftApi<PreparedBrief>(scope, `drafts/${value.id}/prepare`, { version: value.version, language, creator_context: value.creator_context ?? emptyContext })); }
    catch (error) { setNotice(error instanceof Error && error.message === "conflict" ? "conflict" : "error"); }
    finally { inFlight.current = false; setBusy(false); }
  }
  async function loadReferences() {
    if (inFlight.current || value.publication) return;
    inFlight.current = true; setBusy(true); setNotice(null);
    try {
      const rows = await draftApi<ReelReferenceCandidate[]>(scope, `drafts/${value.id}/references?offset=${references?.length ?? 0}`);
      setReferences(current => [...(current ?? []), ...rows]); setReferenceMore(rows.length === 50);
    } catch { setNotice("error"); } finally { inFlight.current = false; setBusy(false); }
  }
  async function save() {
    if (inFlight.current) return;
    inFlight.current = true; setBusy(true); setNotice(null);
    try {
      const saved = await draftApi<Draft>(scope, `drafts/${value.id}/save`, { version: value.version, objective: value.objective, concept: value.concept, hook: value.hook, intended_content_format: value.intended_content_format, ...(value.creator_context ? { creator_context: value.creator_context } : {}), ...(value.production_plan ? { production_plan: value.production_plan } : {}) });
      setValue(saved); setClean(saved); setPreview(null); onSaved(saved); setNotice("saved");
      setReferences(null); setReferenceMore(false);
      setPublications(null); setSelected(null); setConfirmed(false);
    } catch (error) { setNotice(error instanceof Error && error.message === "conflict" ? "conflict" : "error"); }
    finally { inFlight.current = false; setBusy(false); }
  }
  async function reload() {
    setBusy(true);
    try { const saved = await draftApi<Draft>(scope, `drafts/${value.id}`); setValue(saved); setClean(saved); setPreview(null); onSaved(saved); setNotice(null); setPublications(null); setSelected(null); setConfirmed(false); setPublicationError(null); setReferences(null); setReferenceMore(false); }
    catch { setNotice("error"); } finally { setBusy(false); }
  }
  async function loadPublications() {
    if (inFlight.current || dirty) return;
    inFlight.current = true; setBusy(true); setPublicationError(null);
    try {
      const rows = await draftApi<DraftPublication[]>(scope, `drafts/${value.id}/publications?offset=${publications?.length ?? 0}`);
      setPublications(current => [...(current ?? []), ...rows]); setMore(rows.length === 50);
    } catch { setPublicationError("error"); } finally { inFlight.current = false; setBusy(false); }
  }
  async function linkPublication() {
    if (inFlight.current || dirty || !selected || !confirmed) return;
    inFlight.current = true; setBusy(true); setPublicationError(null);
    try {
      const saved = await draftApi<Draft>(scope, `drafts/${value.id}/link-publication`, { content_item_id: selected.content_item_id, publication_identity: selected.publication_identity, version: value.version, confirmed: true });
      setValue(saved); setClean(saved); onSaved(saved); setPublications(null); setSelected(null); setConfirmed(false);
    } catch (error) { setPublicationError(error instanceof Error && error.message === "conflict" ? "conflict" : "error"); }
    finally { inFlight.current = false; setBusy(false); }
  }
  return <section className="workspace-card" aria-label={t.title}>
    <h2>{t.title}</h2><p>{ideas[language][draft.idea as keyof typeof ideas.en] ?? draft.idea}</p><p>{dictionary(language).genericWhy}</p>
    <p className="help-copy">{t.note}</p><ul>{draft.uncertainty_kinds.map(kind => <li key={kind}>{limitation(language, kind)}</li>)}</ul>
    <p aria-live="polite">{dirty ? b.unsaved : value.publication ? `${p.linked} · ${b.saved}` : value.readiness?.state === "READY_TO_FILM" ? b.ready : b.incomplete}{!dirty && !value.publication ? ` · ${b.saved}` : ""}</p>
    {!dirty && !value.publication && !!value.readiness?.unresolved.length && <div><h3>{b.choices}</h3><ul>{value.readiness.unresolved.map(key => <li key={key}>{key === "reel_reference" ? r.unavailable : b[key as keyof typeof b] ?? b.production_plan}</li>)}</ul></div>}
    <section aria-label={b.intro}><h3>{b.intro}</h3><p>{b.source}</p><p>{b.hint}</p>
      <fieldset disabled={busy || !!value.publication}>
        <section aria-label={r.title}><h4>{r.title}</h4><p>{r.hint}</p>
          {reference && <>
            <p>{new Date(reference.published_at).toLocaleString(language)}</p>
            {value.reference_state === "unavailable" && <p role="alert">{r.unavailable}</p>}
            <label>{r.topic}<textarea aria-label={r.topic} maxLength={200} value={reference.topic} onChange={event => edit({ creator_context: { ...(value.creator_context ?? emptyContext), reel_reference: { ...reference, topic: event.target.value, topic_confirmed: false } } })} /></label>
            <label><input type="checkbox" disabled={!reference.topic.trim()} checked={reference.topic_confirmed} onChange={event => edit({ creator_context: { ...(value.creator_context ?? emptyContext), reel_reference: { ...reference, topic_confirmed: event.target.checked } } })} />{r.confirm}</label>
            <p>{reference.topic_confirmed ? r.saved : r.unresolved}</p>
            <button type="button" onClick={() => edit({ creator_context: { ...(value.creator_context ?? emptyContext), reel_reference: null }, reference_state: null })}>{r.remove}</button>
          </>}
          {!value.publication && <button type="button" onClick={() => { void loadReferences(); }} disabled={references !== null && !referenceMore}>{references === null ? r.choose : r.more}</button>}
          {references && <>
            {!references.length && <p>{r.empty}</p>}
            {references.map(item => <div key={item.content_item_id}><ReelCard id={item.content_item_id} caption={item.caption} published={item.published_at} language={language} permalink={item.permalink} /><label><input type="radio" name="reference" checked={reference?.content_item_id === item.content_item_id && reference.reference_identity === item.reference_identity} onChange={() => edit({ creator_context: { ...(value.creator_context ?? emptyContext), reel_reference: { kind: "creator_reel_reference", content_item_id: item.content_item_id, reference_identity: item.reference_identity, published_at: item.published_at, topic: "", topic_confirmed: false } }, reference_state: "available" })} />{new Date(item.published_at).toLocaleString(language)}</label>{item.permalink && <a href={item.permalink} target="_blank" rel="noopener noreferrer">{p.open}</a>}</div>)}
          </>}
        </section>
        {!reference && contextInput("topic")}
        {(["audience", "goal"] as const).map(contextInput)}
        <label>{b.recording_format}<select aria-label={b.recording_format} value={value.creator_context?.recording_format ?? ""} onChange={event => edit({ creator_context: { ...(value.creator_context ?? emptyContext), recording_format: event.target.value as typeof emptyContext.recording_format } })}>{(["", "talking", "hands", "screen"] as const).map(format => <option key={format} value={format}>{format ? b[format] : b.unspecified}</option>)}</select></label>
        <details><summary>{b.details}</summary>{(["message", "example", "cta"] as const).map(contextInput)}</details>
        {!value.publication && <button type="button" onClick={() => { void prepare(); }}>{b.prepare}</button>}
      </fieldset>
    </section>
    {preview && <section aria-label={b.preview}><h3>{b.preview}</h3><p>{b.warning}</p>
      <dl>{(["concept", "objective", "hook", "intended_content_format"] as const).map(field => <div key={field}><dt>{t[field]}</dt><dd style={{ whiteSpace: "pre-wrap", overflowWrap: "anywhere" }}>{preview[field]}</dd></div>)}
      {(["sequence", "visual_plan", "filming_instructions", "ending", "cta"] as const).map(field => <div key={field}><dt>{field === "cta" ? b.planCta : b[field]}</dt><dd style={{ whiteSpace: "pre-wrap", overflowWrap: "anywhere" }}>{preview.production_plan[field] || b.unspecified}</dd></div>)}</dl>
      <h4>{b.choices}</h4><ul>{preview.readiness.unresolved.map(key => <li key={key}>{b[key as keyof typeof b] ?? b.production_plan}</li>)}</ul>
      <button disabled={busy} onClick={() => { edit(preview); }}>{b.replace}</button><button className="secondary" disabled={busy} onClick={() => setPreview(null)}>{b.cancel}</button>
    </section>}
    <form onSubmit={event => { event.preventDefault(); void save(); }}>
      <fieldset disabled={busy}>{(["concept", "objective", "hook", "intended_content_format"] as const).map(field => <label key={field} style={{ display: "block", marginBlock: "1rem" }}>{t[field]}<textarea readOnly={!!value.publication} aria-label={t[field]} style={{ display: "block", width: "100%" }} required={field !== "hook"} maxLength={field === "concept" ? 2000 : field === "intended_content_format" ? 128 : 500} value={value[field]} onChange={event => { edit({ [field]: event.target.value }); }} /></label>)}
      {value.production_plan && <>
        {(["sequence", "visual_plan", "filming_instructions", "ending", "cta"] as const).map(field => <label key={field} style={{ display: "block", marginBlock: "1rem" }}>{field === "cta" ? b.planCta : b[field]}<textarea readOnly={!!value.publication} aria-label={field === "cta" ? b.planCta : b[field]} style={{ display: "block", width: "100%" }} maxLength={field === "sequence" ? 2000 : field === "ending" || field === "cta" ? 500 : 1000} value={value.production_plan![field]} onChange={event => edit({ production_plan: { ...value.production_plan!, [field]: event.target.value, creator_reviewed: false } })} /></label>)}
        <label><input type="checkbox" disabled={!!value.publication} checked={value.production_plan.creator_reviewed} onChange={event => edit({ production_plan: { ...value.production_plan!, creator_reviewed: event.target.checked } })} />{b.review}</label>
      </>}
      <div className="actions">{!value.publication && <button type="submit" className={dirty ? undefined : "secondary"}>{busy ? dictionary(language).saving : t.save}</button>}<button type="button" className="secondary" onClick={back}>{t.back}</button></div></fieldset>
    </form>
    {notice && <p role={notice === "saved" ? "status" : "alert"}>{t[notice]}</p>}
    {notice === "conflict" && <button className="secondary" disabled={busy} onClick={() => { void reload(); }}>{t.reload}</button>}
    <section aria-label={p.title}><h3>{value.publication ? p.linked : p.title}</h3>
      {value.publication ? <>
        <p>{new Date(value.publication.published_at).toLocaleString(language)}</p>
        {value.publication.permalink ? <a href={value.publication.permalink} target="_blank" rel="noopener noreferrer">{p.open}</a> : <p>{p.noLink}</p>}
        <ul>{value.observations?.map(observation => <li key={observation.horizon}>{observation.horizon} · {p[observation.state]}</li>)}</ul>
        <p className="help-copy">{p.note}</p>
        <button disabled={busy} onClick={() => { void reload(); }}>{p.refresh}</button>
      </> : dirty ? <p>{p.unsaved}</p> : <>
        {publications === null ? <button disabled={busy} onClick={() => { void loadPublications(); }}>{p.choose}</button> : <>
          {!publications.length && <p>{p.empty}</p>}
          <fieldset disabled={busy}><legend>{p.choose}</legend>
            {publications.map(item => <div key={item.content_item_id}><ReelCard id={item.content_item_id} caption={item.caption} published={item.published_at} language={language} permalink={item.permalink} />
              <label><input type="radio" name="publication" checked={selected?.content_item_id === item.content_item_id} onChange={() => { setSelected(item); setConfirmed(false); }} />{new Date(item.published_at).toLocaleString(language)}</label>
              {item.permalink && <a href={item.permalink} target="_blank" rel="noopener noreferrer">{p.open}</a>}
            </div>)}
            {more && <button className="secondary" onClick={() => { void loadPublications(); }}>{p.more}</button>}
            {selected && <><p>{r.publication}</p><label><input type="checkbox" checked={confirmed} onChange={event => setConfirmed(event.target.checked)} />{p.confirm}</label><button disabled={!confirmed} onClick={() => { void linkPublication(); }}>{p.link}</button></>}
          </fieldset>
        </>}
      </>}
      {publicationError && <><p role="alert">{p[publicationError]}</p><button className="secondary" disabled={busy} onClick={() => { void reload(); }}>{t.reload}</button></>}
    </section>
  </section>;
}
