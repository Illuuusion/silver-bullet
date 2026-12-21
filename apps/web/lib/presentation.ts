import type { CreatorDecision, Evidence } from "./decisions";
import { dictionary, format, type Language } from "./i18n";
export function metricLabel(language: Language, metric: string) {
  const t = dictionary(language);
  return ({ watch_time_average_ms: t.watchTime, like_rate: t.likeRate, comment_rate: t.commentRate, share_rate: t.shareRate, save_rate: t.saveRate, views_per_reach: t.viewsPerReach, watch_fraction: t.watchFraction, views: t.views, reach: t.reach, likes: t.likes, comments: t.comments, shares: t.shares, saves: t.saves } as Record<string, string>)[metric] ?? t.unknownMeasure;
}
export function horizonLabel(language: Language, horizon: string) {
  const t = dictionary(language);
  return ({ "24h": t.hours24, "72h": t.hours72, "7d": t.days7 } as Record<string, string>)[horizon] ?? t.unknownHorizon;
}
export function conditionLabel(language: Language, variable: string, presence: string) {
  const t = dictionary(language);
  if (presence !== "present" && presence !== "absent") return t.unknownCondition;
  return variable === "hook_presence" ? (presence === "present" ? t.withHook : t.withoutHook) : (presence === "present" ? t.withCta : t.withoutCta);
}
export function evidenceCopy(language: Language, evidence: Evidence) {
  const t = dictionary(language);
  if (evidence.kind === "association_evidence") {
    let directionCopy: string;
    switch (evidence.direction) {
      case "positive": directionCopy = t.associationPositive; break;
      case "negative": directionCopy = t.associationNegative; break;
      case "neutral": directionCopy = t.associationNeutral; break;
      case "unavailable": directionCopy = t.associationUnavailable; break;
      case null: directionCopy = t.associationCitation; break;
      default: directionCopy = t.associationUnknown;
    }
    return [
      directionCopy,
      evidence.metric ? format(t.associationMetric, { metric: metricLabel(language, evidence.metric) }) : null,
      evidence.horizon ? format(t.associationHorizon, { horizon: horizonLabel(language, evidence.horizon) }) : null,
      t.associationNonCausal,
    ].filter(Boolean).join(" ");
  }
  if (evidence.metric && evidence.horizon && ["above", "below", "equal"].includes(evidence.direction ?? "")) {
    const template = ({ above: t.performanceAbove, below: t.performanceBelow, equal: t.performanceEqual } as Record<string, string>)[evidence.direction!];
    return format(template, { metric: metricLabel(language, evidence.metric), horizon: horizonLabel(language, evidence.horizon) });
  }
  if (evidence.kind === "semantic_annotation") return t.contentEvidence;
  return t.evidenceGeneric;
}
export function lifecycle(language: Language, decision: CreatorDecision) {
  const t = dictionary(language);
  const protocol = decision.execution_protocol?.status;
  if (protocol === "abandoned") return { title: t.abandoned, next: t.stoppedNext };
  if (protocol === "deviated") return { title: t.notEvaluable, next: t.stoppedNext };
  if (decision.disposition === "rejected") return { title: t.rejected, next: t.rejectedNext };
  const states: Record<string, { title: string; next: string }> = {
    pending_execution: { title: t.pendingExecution, next: t.pendingExecution },
    pending_publication: { title: t.pendingPublication, next: t.publicationNext },
    pending_maturity: { title: t.pendingMaturity, next: format(t.maturityNext, { horizon: horizonLabel(language, decision.outcome?.horizon ?? "") }) },
    evaluation_pending: { title: t.evaluationPending, next: t.evaluationNext },
    missing_observation: { title: t.missingObservation, next: t.missingNext },
    partially_evaluated: { title: t.partial, next: t.missingNext },
    evaluated: { title: t.evaluated, next: t.resultsNext },
    not_evaluable: { title: t.notEvaluable, next: t.stoppedNext },
  };
  if (decision.outcome) return states[decision.outcome.lifecycle_status] ?? { title: t.unavailable, next: t.unavailable };
  if (decision.canonical_status === "generic_ideation") return { title: t.generic, next: t.genericNext };
  if (decision.canonical_status === "abstain") return { title: t.abstain, next: t.abstainNext };
  return { title: t.ready, next: t.readyNext };
}
export function publicationDate(language: Language, date: string) {
  return new Intl.DateTimeFormat(language === "ru" ? "ru-RU" : "en-US", { dateStyle: "medium", timeStyle: "short" }).format(new Date(date));
}
export function platformLabel(platform: string | null | undefined) {
  return ({ instagram: "Instagram", youtube: "YouTube", tiktok: "TikTok" } as Record<string, string>)[platform ?? ""] ?? platform ?? "";
}
