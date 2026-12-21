"use client";
import { FormEvent, useEffect, useRef, useState } from "react";
import { CreatorDecision, CreatorScope, CurrentDecision, OwnedAccount, decisionApi } from "@/lib/decisions";
import { dictionary, Language } from "@/lib/i18n";
import { useLanguage } from "@/lib/use-language";
import { platformLabel } from "@/lib/presentation";
import { DecisionCard } from "../../decision-card";
import { AppShell } from "../../app-shell";

export default function Home() {
  const [language, changeLanguage] = useLanguage();
  useEffect(() => { document.documentElement.lang = language; }, [language]);
  const t = dictionary(language);
  const [token, setToken] = useState("");
  const [credentialInput, setCredentialInput] = useState("");
  const [accounts, setAccounts] = useState<OwnedAccount[]>([]);
  const [accountId, setAccountId] = useState("");
  const [state, setState] = useState<"idle" | "loading" | "ready" | "error">("idle");
  const [decision, setDecision] = useState<CreatorDecision | null>(null);
  const [message, setMessage] = useState("");
  const [pending, setPending] = useState(false);
  const generation = useRef(0);
  const scope: CreatorScope = { token, accountId };

  async function login(event: FormEvent) {
    event.preventDefault();
    const requestGeneration = ++generation.current;
    setDecision(null); setAccounts([]); setAccountId(""); setToken(""); setMessage(""); setState("loading");
    try {
      const owned = await decisionApi<OwnedAccount[]>({ token: credentialInput, accountId: "" }, "accounts");
      if (generation.current !== requestGeneration) return;
      setToken(credentialInput); setCredentialInput(""); setAccounts(owned); setState("idle");
      if (!owned.length) setMessage("noAccounts");
    } catch {
      if (generation.current !== requestGeneration) return;
      setState("error"); setMessage("requestError");
    }
  }

  async function load(event?: FormEvent, selectedAccountId = accountId) {
    event?.preventDefault();
    const requestGeneration = ++generation.current;
    setDecision(null);
    setState("loading");
    setMessage("");
    try {
      const result = await decisionApi<CurrentDecision>({ token, accountId: selectedAccountId }, "current");
      if (generation.current !== requestGeneration) return;
      setDecision(result.decision);
      setMessage(result.decision ? "" : "noRecommendation");
      setState("ready");
    } catch {
      if (generation.current !== requestGeneration) return;
      setState("error");
      setMessage("requestError");
    }
  }

  async function act(action: "accept" | "reject" | "abandon") {
    if (!decision) return;
    setPending(true);
    setMessage("");
    try {
      const updated = await decisionApi<CreatorDecision>(scope, `${decision.decision_id}/${action}`, "POST");
      setDecision(updated);
    } catch {
      setMessage("requestError");
    } finally {
      setPending(false);
    }
  }

  return <AppShell language={language} authenticated={Boolean(token)} languageControl={
      <label className="language-control"><span>{t.language}</span><select aria-label={t.language} value={language} onChange={event => changeLanguage(event.target.value as Language)}><option value="ru" lang="ru">RU</option><option value="en" lang="en">EN</option></select></label>
    } controls={<>
      {token && <><label className="account-selector">{t.account}<select required value={accountId} disabled={pending} onChange={event => {
        generation.current++; setAccountId(event.target.value); setDecision(null); setMessage(""); setState("idle");
        if (event.target.value) void load(undefined, event.target.value);
      }}><option value="">{t.selectAccount}</option>{accounts.map(account => <option key={account.social_account_id} value={account.social_account_id}>{platformLabel(account.platform)} · {account.username ?? t.unnamedAccount}</option>)}</select></label>
      <button type="button" className="secondary" disabled={pending} onClick={() => {
        generation.current++; setToken(""); setCredentialInput(""); setAccounts([]); setAccountId(""); setDecision(null); setMessage(""); setState("idle");
      }}>{t.signOut}</button></>}
    </>}>
    {!token && <form onSubmit={login} className="scope"><h2>{t.signIn}</h2><label>{t.token}<input type="password" autoComplete="off" maxLength={1024} required value={credentialInput} onChange={event => setCredentialInput(event.target.value)} /></label><p className="help-copy">{t.signInHelp}</p><button disabled={state === "loading"}>{t.continue}</button></form>}
    {token && !accountId && state === "idle" && !message && <div className="empty"><h2>{t.selectAccount}</h2><p>{t.accountHelp}</p></div>}
    {state === "loading" && <div className="state-panel loading" role="status"><span className="loading-indicator" aria-hidden="true" /><p>{t.loading}</p></div>}
    {state === "idle" && message && <p className="state-panel" role="status">{t[message as keyof typeof t]}</p>}
    {state === "error" && <div className="state-panel error-state" role="alert"><p>{t.requestError}</p>{token && <button onClick={() => load()}>{t.retry}</button>}</div>}
    {state === "ready" && !decision && <div className="empty"><h2>{t.noRecommendation}</h2><button className="secondary" onClick={() => load()}>{t.refresh}</button></div>}
    {state === "ready" && decision && <DecisionCard key={accountId + ":" + decision.decision_id} language={language} decision={decision} pending={pending} scope={scope} onLinked={setDecision} onPending={setPending} onAction={act} onRefresh={() => load()} />}
    {state === "ready" && decision && message && <p className="state-panel error-state" role="alert">{t.requestError}</p>}
  </AppShell>;
}
