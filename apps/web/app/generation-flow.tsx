"use client";
import { useEffect, useState } from "react";
import type { Language } from "@/lib/i18n";
import type { StudioJob } from "@/lib/studio";
import { studioCopy } from "@/lib/studio-i18n";

export function GenerationFlow({ language, job, hasReelHistory, longWait, readOnly, canceling, onCancel }: { language: Language; job?: StudioJob; hasReelHistory: boolean; longWait: boolean; readOnly: boolean; canceling: boolean; onCancel: () => void }) {
  const t = studioCopy[language], copy = t.flow;
  const hints = hasReelHistory ? copy.hints : copy.hints.filter((_, index) => index !== 1);
  const [hint, setHint] = useState(0);
  useEffect(() => {
    const motion = window.matchMedia?.("(prefers-reduced-motion: reduce)");
    let timer: ReturnType<typeof setInterval> | undefined;
    function update() {
      clearInterval(timer);
      if (!motion?.matches && !canceling) timer = setInterval(() => setHint(value => value + 1), 4400);
    }
    update(); motion?.addEventListener("change", update);
    return () => { clearInterval(timer); motion?.removeEventListener("change", update); };
  }, [canceling]);
  const status = canceling ? copy.canceling : job ? t.generationStages[job.stage ?? ""] ?? (job.state === "queued" ? t.queued : t.generating) : copy.starting;
  return <section className="generation-flow" data-paused={canceling} aria-label="Silver Bullet AI Flow">
    <div className="flow-heading"><span className="flow-wordmark">SILVER BULLET <span>AI FLOW</span></span>{job && <button type="button" className="secondary flow-cancel" disabled={readOnly || canceling} onClick={onCancel}>{t.cancel}</button>}</div>
    <div className="flow-track" aria-hidden="true"><div className="flow-traveler"><span className="flow-trail" /><svg viewBox="0 0 72 28" fill="none"><defs><linearGradient id="flow-metal" x1="36" y1="2" x2="36" y2="26" gradientUnits="userSpaceOnUse"><stop stopColor="#8d9993" /><stop offset=".28" stopColor="#f7f9f7" /><stop offset=".48" stopColor="#d5dcd7" /><stop offset=".7" stopColor="#8c9b93" /><stop offset="1" stopColor="#d6ddd8" /></linearGradient></defs><path d="M7 4h36c12 0 20 6 24 10-4 4-12 10-24 10H7V4Z" fill="url(#flow-metal)" stroke="#a2b0a7" /><path d="M16 5v18M20 5v18" stroke="#637d6e" strokeOpacity=".55" /><path d="M25 8h22c5 0 9 2 12 4" stroke="white" strokeOpacity=".8" strokeLinecap="round" /></svg></div><span className="flow-track-end" /></div>
    <div className="flow-copy"><p className="flow-hint" key={hint % hints.length} aria-hidden="true">{hints[hint % hints.length]}</p><p className="flow-caption">{copy.caption}</p></div>
    <div className="flow-status" role="status" aria-live="polite" aria-atomic="true"><span className="flow-status-dot" aria-hidden="true" /><span>{status}{longWait && !canceling && <span className="flow-long-wait">{t.longWait}</span>}</span></div>
    <div className="flow-skeleton" aria-hidden="true">{[t.hook, copy.scenes, t.filmingPlan].map((label, index) => <div className="flow-skeleton-part" key={label}><span className="flow-skeleton-label"><span>0{index + 1}</span>{label}</span><i /><i /></div>)}</div>
  </section>;
}
