"use client";
import { useEffect, useState } from "react";
import { authApi } from "@/lib/auth";
import { loginStateFingerprint } from "@/lib/instagram-auth";
import { providerDestination } from "@/lib/instagram";
import { Diagnostic, phases, Phase } from "@/lib/identity-stability";
import { probeDictionary } from "@/lib/probe-i18n";
import { useLanguage } from "@/lib/use-language";

export function InstagramIdentityStabilityPanel() {
  const [language] = useLanguage(), t = probeDictionary(language);
  const [diagnostic, setDiagnostic] = useState<Diagnostic | null>(null);
  const [phase, setPhase] = useState<Phase>("INITIAL_AUTH");
  const [busy, setBusy] = useState(false), [error, setError] = useState(false);
  async function load() {
    const value = await authApi<Diagnostic>("instagram-contract-probe/identity/status");
    setDiagnostic(value);
    setPhase(phases[value.completed_phases.length] ?? "USERNAME_RENAME");
  }
  useEffect(() => {
    if (process.env.NODE_ENV !== "development") return;
    let active = true;
    authApi<Diagnostic>("instagram-contract-probe/identity/status").then(value => {
      if (active) { setDiagnostic(value); setPhase(phases[value.completed_phases.length] ?? "USERNAME_RENAME"); }
    }).catch(() => {});
    return () => { active = false; };
  }, []);
  async function act(action: "advance" | "start" | "reset" | "status") {
    setBusy(true); setError(false);
    try {
      if (action === "start") {
        const value = await authApi<{ authorization_url: string }>("instagram-contract-probe/identity/start", "POST");
        if (!providerDestination(value.authorization_url)) throw new Error("Unavailable");
        const state = new URL(value.authorization_url).searchParams.get("state");
        if (!state || !/^[A-Za-z0-9_-]{43}$/.test(state)) throw new Error("Unavailable");
        sessionStorage.setItem("instagram-identity-stability", await loginStateFingerprint(state));
        window.location.assign(value.authorization_url);
      } else {
        if (action !== "status") await authApi(`instagram-contract-probe/identity/${action}`, "POST", action === "advance" ? { phase } : undefined);
        await load();
      }
    } catch { setError(true); } finally { setBusy(false); }
  }
  if (process.env.NODE_ENV !== "development" || !diagnostic) return null;
  const nextPhase = phases[diagnostic.completed_phases.length];
  const selectedComplete = diagnostic.current_phase && diagnostic.completed_phases.includes(diagnostic.current_phase);
  const actionPhase = selectedComplete ? nextPhase : diagnostic.current_phase ?? "INITIAL_AUTH";
  const instructions = { INITIAL_AUTH: t.initial, REPEAT_AUTH: t.repeat, RECONNECT: t.reconnect, REVOKE_REAUTHORIZE: t.revoke, USERNAME_RENAME: t.rename };
  return <section className="scope" aria-label={t.identityTitle}>
    <h2>{t.identityTitle}</h2><p>{t.privacy}</p>
    <p>{t.phase}: {diagnostic.current_phase ? t.phases[diagnostic.current_phase] : t.none}</p>
    <p>{t.completed}: {diagnostic.completed_phases.length ? diagnostic.completed_phases.map(value => t.phases[value]).join(", ") : t.none}</p>
    <h3>{t.next}</h3><p>{diagnostic.pending ? t.pending : !diagnostic.current_phase ? t.ready : actionPhase ? instructions[actionPhase] : t.finished}</p>
    {selectedComplete && nextPhase && <p>{t.selectNext}</p>}
    {diagnostic.completed_phases.length >= 4 && <p>{t.finished}</p>}
    <label>{t.select}<select aria-label={t.select} value={phase} onChange={event => setPhase(event.target.value as Phase)} disabled={busy || diagnostic.pending || !nextPhase}>
      {phases.map(value => <option key={value} value={value} disabled={value !== nextPhase}>{t.phases[value]}</option>)}
    </select></label>
    <button disabled={busy || diagnostic.pending || !nextPhase || Boolean(diagnostic.current_phase && !selectedComplete)} onClick={() => act("advance")}>{t.advance}</button>
    <button disabled={busy || diagnostic.pending || !diagnostic.current_phase || Boolean(selectedComplete)} onClick={() => act("start")}>{t.runIdentity}</button>
    <button disabled={busy} onClick={() => act("status")}>{t.refresh}</button>
    <button disabled={busy} onClick={() => act("reset")}>{t.reset}</button>
    {diagnostic.evidence.map((item, index) => <div key={index}>
      <h3>{t.phases[item.phase]}</h3><p>{item.successful ? t.success : t.failed}</p>
      <table><thead><tr><th>{t.field}</th><th>{t.present}</th><th>{t.type}</th></tr></thead><tbody>
        {Object.entries(t.fields).map(([key, label]) => { const field = item.fields[key as keyof typeof item.fields]; return <tr key={key}><th>{label}</th><td>{field.present ? t.present : t.absent}</td><td>{t.types[field.json_type] ?? t.types.unknown}</td></tr>; })}
      </tbody></table>
      <table><thead><tr><th>{t.result}</th><th>{t.result}</th></tr></thead><tbody>
        {Object.entries(item.comparisons).map(([key, value]) => { const label = t.comparisons[key as keyof typeof t.comparisons]; return label && <tr key={key}><th>{label}</th><td>{value === null ? t.unknown : key === "username_changed" ? value ? t.changed : t.unchanged : value ? t.equal : t.different}</td></tr>; })}
      </tbody></table>
    </div>)}
    <p>{t.long}</p><p>{t.refreshStatus}</p>
    {error && <p role="alert">{t.unavailable}</p>}
  </section>;
}
