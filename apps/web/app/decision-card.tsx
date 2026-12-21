"use client";
import { draftCopy } from "@/lib/drafts";
import { useState } from "react";
import { CandidatePage, CreatorDecision, CreatorScope, decisionApi } from "@/lib/decisions";
import { abstention, dictionary, format, ideas, Language, limitation } from "@/lib/i18n";
import { conditionLabel, evidenceCopy, horizonLabel, lifecycle, metricLabel, platformLabel, publicationDate } from "@/lib/presentation";

export function PublicationCard({ language, platform, caption, publishedAt }: { language: Language; platform?: string | null; caption?: string | null; publishedAt: string | null }) {
  const t = dictionary(language);
  return <div className="publication"><strong>{platformLabel(platform)}</strong><p>{caption || t.noCaption}</p>{publishedAt && <small>{format(t.published, { date: publicationDate(language, publishedAt) })}</small>}</div>;
}
function ContentPicker({ scope, decision, trialNumber, pending, onLinked, onPending, language }: {
  scope: CreatorScope; decision: CreatorDecision; trialNumber: number; pending: boolean; language: Language;
  onLinked: (decision: CreatorDecision) => void; onPending: (pending: boolean) => void;
}) {
  const t = dictionary(language);
  const [page, setPage] = useState<CandidatePage | null>(null);
  const [selected, setSelected] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState(false);
  const path = `${decision.decision_id}/trials/${trialNumber}`;
  async function candidates(offset = 0) {
    setBusy(true); onPending(true); setError(false); setSelected("");
    try { setPage(await decisionApi<CandidatePage>(scope, `${path}/candidate-content?offset=${offset}`)); }
    catch { setError(true); }
    finally { setBusy(false); onPending(false); }
  }
  async function link() {
    setBusy(true); onPending(true); setError(false);
    try { onLinked(await decisionApi<CreatorDecision>(scope, `${path}/link-content`, "POST", { content_item_id: selected })); }
    catch { setError(true); }
    finally { setBusy(false); onPending(false); }
  }
  return <div className="publication-picker">
    <button className="secondary" disabled={pending || busy} onClick={() => candidates()}>{t.choose}</button>
    {busy && <p role="status">{selected ? t.saving : t.loadingPosts}</p>}
    {page && <>
      <fieldset disabled={pending || busy}><legend>{t.candidates}</legend>
        {page.items.map(item => <label className="candidate" key={item.content_item_id}>
          <input type="radio" name={`trial-${trialNumber}`} value={item.content_item_id} checked={selected === item.content_item_id} onChange={() => setSelected(item.content_item_id)} />
          <PublicationCard language={language} platform={item.platform} caption={item.caption} publishedAt={item.published_at} />
        </label>)}
      </fieldset>
      {!page.items.length && <p>{t.noCandidates}</p>}
      {selected && <div className="confirmation" role="group" aria-label={t.link}><p id={`permanent-${trialNumber}`}>{t.permanent}</p><button aria-describedby={`permanent-${trialNumber}`} disabled={pending || busy} onClick={link}>{t.link}</button><button className="secondary" disabled={pending || busy} onClick={() => setSelected("")}>{t.cancel}</button></div>}
      {page.next_offset !== null && <button className="secondary" disabled={pending || busy} onClick={() => candidates(page.next_offset!)}>{t.more}</button>}
    </>}
    {error && <p role="alert">{t.requestError}</p>}
  </div>;
}
export function DecisionCard({ decision, pending, onAction, onRefresh, scope, onLinked, onPending, language, onUseIdea, usePending, hasDraft }: {
  onUseIdea?: () => void; usePending?: boolean; hasDraft?: boolean;
  decision: CreatorDecision; pending: boolean; language: Language;
  onAction: (action: "accept" | "reject" | "abandon") => void; onRefresh: () => void;
  scope: CreatorScope; onLinked: (decision: CreatorDecision) => void; onPending: (pending: boolean) => void;
}) {
  const t = dictionary(language);
  const [confirmStop, setConfirmStop] = useState(false);
  const experiment = decision.experiment;
  const outcome = decision.outcome;
  const state = lifecycle(language, decision);
  const hasProgress = decision.trials.length > 0 || Boolean(outcome);
  const forming = decision.execution_protocol?.status === "on_protocol" && outcome !== null && ["pending_publication", "pending_maturity", "evaluation_pending", "missing_observation", "partially_evaluated"].includes(outcome.lifecycle_status);
  const allLinked = decision.trials.length > 0 && decision.linked_trials === decision.trials.length;
  const progressNote = outcome?.lifecycle_status === "pending_maturity" ? format(t.observationPending, { horizon: horizonLabel(language, outcome.horizon) }) : outcome?.lifecycle_status === "evaluation_pending" ? t.processingPending : t.metricsPending;
  const status = ({ weak_evidence_experiment: t.weak, personalized_experiment: t.personalized, generic_ideation: t.generic, abstain: t.abstain } as Record<string, string>)[decision.canonical_status] ?? t.recommendation;
  const headline = experiment ? (experiment.variable === "hook_presence" ? t.testHook : t.testCta) : decision.canonical_status === "generic_ideation" ? (ideas[language][decision.headline as keyof typeof ideas.en] ?? t.generic) : t.abstain;
  const why = experiment ? (decision.canonical_status === "weak_evidence_experiment" ? t.weakWhy : t.personalizedWhy) : decision.canonical_status === "generic_ideation" ? t.genericWhy : abstention(language, decision.abstention_reason);
  return <article className="decision">
    <header className="decision-heading"><span className="status-badge">{status}</span><h2>{headline}</h2><p className="lead">{experiment ? t.compare : why}</p>
      {decision.trials.length > 0 && <a className="decision-jump" href="#experiment-progress">{t.viewProgress}<span aria-hidden="true">↓</span></a>}
    </header>
    <section className="decision-section" id="experiment-review" tabIndex={-1}><h3>{experiment ? t.why : t.whyDecision}</h3><p>{why}</p>{decision.evidence.length > 0 && <ul>{decision.evidence.map((item, index) => <li key={index}>{evidenceCopy(language, item)}</li>)}</ul>}</section>
    {experiment && <section className="decision-section experiment-terms"><h3>{t.experiment}</h3><dl>
      <div><dt>{t.variable}</dt><dd>{experiment.variable === "hook_presence" ? t.hook : t.cta}</dd></div>
      <div className="condition-term control"><dt>{t.variantA}</dt><dd>{conditionLabel(language, experiment.variable, experiment.control_condition)}</dd></div>
      <div className="condition-term treatment"><dt>{t.variantB}</dt><dd>{conditionLabel(language, experiment.variable, experiment.treatment_condition)}</dd></div>
      <div><dt>{t.measure}</dt><dd>{metricLabel(language, experiment.success_metric)}</dd></div>
      <div><dt>{t.horizon}</dt><dd>{horizonLabel(language, experiment.horizon)}</dd></div>
      <div><dt>{t.trials}</dt><dd>{experiment.trial_count}</dd></div>
    </dl><p>{t.review}</p></section>}
    <section className="decision-section caution"><h3>{t.confidence}</h3>{experiment && <p>{t.noCause}</p>}<ul>{decision.uncertainty_kinds.map((kind, index) => <li key={index}>{limitation(language, kind)}</li>)}</ul>
      {decision.limitation_kinds.length > 0 && <><h4>{t.limitations}</h4><ul>{decision.limitation_kinds.map(kind => <li key={kind}>{limitation(language, kind)}</li>)}</ul></>}
    </section>
    {decision.canonical_status === "generic_ideation" && onUseIdea && <div className="actions"><button disabled={pending || usePending} onClick={onUseIdea}>{hasDraft ? draftCopy[language].continue : draftCopy[language].use}</button></div>}
    <section className="next-step"><h3>{t.next}</h3><p className="status next-title" role="status">{state.title}</p><p>{state.next}</p>
      {(decision.can_accept || decision.can_reject) && <div className="actions">
        {decision.can_accept && <button disabled={pending} onClick={() => onAction("accept")}>{t.accept}</button>}
        {decision.can_reject && <button className="secondary" disabled={pending} onClick={() => onAction("reject")}>{t.reject}</button>}
      </div>}{pending && <p role="status">{t.saving}</p>}
      {!hasProgress && <button className="secondary quiet refresh" onClick={onRefresh} disabled={pending}>{t.refresh}</button>}
    </section>
    {hasProgress && <section className="execution-section" id="experiment-progress" tabIndex={-1}><div className="section-heading"><h3>{t.progress}</h3><div className="progress-controls"><span className="linked-count">{format(t.linked, { linked: decision.linked_trials, total: decision.trials.length })}</span><button className="secondary quiet refresh" onClick={onRefresh} disabled={pending}>{t.refresh}</button></div></div>
      {decision.execution_protocol && <p>{({ on_protocol: t.onProtocol, abandoned: t.abandoned, deviated: t.notEvaluable })[decision.execution_protocol.status]}</p>}
      {forming && allLinked && <p className="progress-next">{progressNote}</p>}
      <ol className="trials">{decision.trials.map(trial => <li className={`trial-card ${trial.condition === "control" ? "control" : "treatment"}`} key={trial.trial_number}>
        <div className="trial-heading"><span className="variant-label">{trial.condition === "control" ? t.variantA : t.variantB}</span><span className="trial-number">{format(t.trial, { number: trial.trial_number })}</span></div>
        <h4>{conditionLabel(language, experiment?.variable ?? "", trial.presence)}</h4>
        {trial.content_item_id ? <><p className="trial-status">{t.linkedPost}</p><PublicationCard language={language} platform={trial.platform} caption={trial.caption} publishedAt={trial.published_at} /></> : <><p className="trial-status">{t.unlinked}</p>{decision.execution_protocol?.status === "on_protocol" && <ContentPicker language={language} scope={scope} decision={decision} trialNumber={trial.trial_number} pending={pending} onLinked={onLinked} onPending={onPending} />}</>}
      </li>)}</ol>
      {outcome && <div className="outcome-section"><h4>{forming ? t.resultForming : t.outcome}</h4>{forming && allLinked && <p>{t.linkedPending}</p>}<p className="status">{lifecycle(language, { ...decision, execution_protocol: null }).title}</p>
      {outcome.lifecycle_status === "evaluated" && <><p>{({ treatment_higher: t.higherB, control_higher: t.higherA, equal: t.equal } as Record<string, string>)[outcome.direction] ?? t.unavailable}</p><p>{t.descriptive}</p><dl>
        <div><dt>{t.measure}</dt><dd>{metricLabel(language, outcome.metric)} · {horizonLabel(language, outcome.horizon)}</dd></div>
        <div><dt>{t.medianA}</dt><dd>{outcome.control_median}</dd></div><div><dt>{t.medianB}</dt><dd>{outcome.treatment_median}</dd></div>
        <div><dt>{t.difference}</dt><dd>{outcome.difference}</dd></div>{outcome.ratio !== null && <div><dt>{t.ratio}</dt><dd>{outcome.ratio}</dd></div>}
      </dl></>}
      <p className="measured-count">{t.measured}: {outcome.measured_trials}</p>
      </div>}
      {decision.execution_protocol?.status === "on_protocol" && <div className="stop">
        {!confirmStop ? <button className="quiet" disabled={pending} onClick={() => setConfirmStop(true)}>{t.stop}</button> : <div role="group" aria-label={t.stop}><p id="stop-warning">{t.stopWarning}</p><div className="actions"><button autoFocus className="secondary" disabled={pending} onClick={() => setConfirmStop(false)}>{t.cancel}</button><button aria-describedby="stop-warning" disabled={pending} onClick={() => onAction("abandon")}>{t.stop}</button></div></div>}
      </div>}
    </section>}
    <div className="decision-footer"><details><summary>{t.technical}</summary><pre className="technical">{JSON.stringify(decision, null, 2)}</pre></details>
    </div>
  </article>;
}
