"use client";
import { useEffect, useRef, useState } from "react";
import Link from "next/link";
import { loginStateFingerprint, openWorkspace } from "@/lib/instagram-auth";
import { authApi, Onboarding, Session } from "@/lib/auth";
import { instagramApi, instagramCallback, InstagramRequestError } from "@/lib/instagram";
import { instagramDictionary } from "@/lib/instagram-i18n";
import { dictionary, Language } from "@/lib/i18n";
import { probeDictionary } from "@/lib/probe-i18n";
import { InstagramIdentityStabilityPanel } from "@/app/instagram-identity-stability";
import { authErrorCode, InstagramAuthError, instagramAuthDictionary } from "@/lib/instagram-auth-i18n";
import { useLanguage, useLocaleSession } from "@/lib/use-language";

export function InstagramConfirmation() {
  const [language, changeLanguage] = useLanguage(), captured = useRef(false);
  const authenticateLocale = useLocaleSession();
  const t = instagramDictionary(language), a = instagramAuthDictionary(language);
  const p = probeDictionary(language), common = dictionary(language);
  const [identityStability, setIdentityStability] = useState(false), [identityRecorded, setIdentityRecorded] = useState(false);
  const [callback, setCallback] = useState<{ code: string; state: string } | null>(null);
  const [contractProbe, setContractProbe] = useState(false), [contractRecorded, setContractRecorded] = useState(false);
  const [login, setLogin] = useState(false);
  const [session, setSession] = useState<Session | null>(null);
  const [connectionIssue, setConnectionIssue] = useState<string | null>(null);
  const [operation, setOperation] = useState<string | null>(null);
  const completeInFlight = useRef(false);
  async function reconcile(fingerprint: string) {
    setConnectionIssue("confirming");
    try {
      const status = await instagramApi<{ operation_confirmed: boolean; state: string }>("status", undefined, undefined, fingerprint);
      if (status.operation_confirmed && ["connected", "permission_incomplete"].includes(status.state)) { openWorkspace(); return true; }
    } catch { /* The outcome remains unknown; never replay the code. */ }
    setConnectionIssue("unknown"); return false;
  }
  const [pending, setPending] = useState(false), [error, setError] = useState<InstagramAuthError | null>(null);
  useEffect(() => {
    if (captured.current) return; captured.current = true;
    const query = new URLSearchParams(window.location.search);
    const denial = query.get("error");
    const value = instagramCallback(window.location.search);
    window.history.replaceState(null, "", "/connect/instagram/callback");
    const contractFingerprint = sessionStorage.getItem("instagram-contract-probe");
    sessionStorage.removeItem("instagram-contract-probe");
    const identityFingerprint = sessionStorage.getItem("instagram-identity-stability");
    sessionStorage.removeItem("instagram-identity-stability");
    const loginFingerprint = sessionStorage.getItem("instagram-login");
    sessionStorage.removeItem("instagram-login");
    if (!value) { queueMicrotask(() => setError(denial === "access_denied" ? "oauth_denied" : denial === "user_cancelled" ? "oauth_cancelled" : "invalid_state")); return; }
    void (async () => {
      if (process.env.NODE_ENV === "development" && identityFingerprint && identityFingerprint === await loginStateFingerprint(value.state)) {
        setIdentityStability(true); setCallback(value); return;
      }
      if (process.env.NODE_ENV === "development" && contractFingerprint && contractFingerprint === await loginStateFingerprint(value.state)) {
        setContractProbe(true); setCallback(value); return;
      }
      if (loginFingerprint && loginFingerprint === await loginStateFingerprint(value.state)) {
        setLogin(true); setCallback(value); return;
      }
      const principal = await authApi<Session>("session");
      if (authenticateLocale) {
        const profile = await authApi<Onboarding>("onboarding");
        authenticateLocale(principal, profile);
      }
      setCallback(value); setSession(principal);
    })().catch(() => { setCallback(null); setError("session_failed"); });
  }, [authenticateLocale]);
  async function complete() {
    if (completeInFlight.current || !callback || (!identityStability && !contractProbe && !login && !session)) return; completeInFlight.current = true; setPending(true);
    try {
      if (process.env.NODE_ENV === "development" && identityStability) {
        await authApi("instagram-contract-probe/identity/complete", "POST", callback);
        setCallback(null); setIdentityRecorded(true); return;
      }
      if (process.env.NODE_ENV === "development" && contractProbe) {
        await authApi("instagram-contract-probe/complete", "POST", callback);
        setCallback(null); setContractRecorded(true); return;
      }
      if (login) {
        const response = await fetch("/api/auth/instagram/complete", {
          method: "POST", credentials: "same-origin", cache: "no-store",
          headers: { "Content-Type": "application/json" }, body: JSON.stringify(callback),
        });
        if (!response.ok) {
          const body = await response.json().catch(() => ({}));
          setCallback(null); setError(body.status === "INSTAGRAM_SIGNUP_NOT_YET_ENABLED" ? "signup_disabled" : authErrorCode(body.detail)); return;
        }
      } else if (session) {
        const fingerprint = await loginStateFingerprint(callback.state);
        setOperation(fingerprint);
        try { await instagramApi("complete", session.csrf_token, callback); }
        catch (failure) {
          setCallback(null);
          if (await reconcile(fingerprint)) return;
          if (failure instanceof InstagramRequestError && !failure.uncertain) setConnectionIssue(failure.kind);
          return;
        }
      }
      setCallback(null); openWorkspace();
    } catch { setCallback(null); setError("session_failed"); } finally { setPending(false); }
  }
  const confirm = identityStability ? p.identityConfirm : contractProbe ? p.completeContract : login ? a.complete : t.confirm;
  return <main className="scope"><h1>{common.product}</h1><label>{common.language}<select aria-label={common.language} value={language} onChange={event => changeLanguage(event.target.value as Language)}><option value="en">{p.english}</option><option value="ru">{p.russian}</option></select></label>
    {identityRecorded ? <><p role="status">{p.identityRecorded}</p><InstagramIdentityStabilityPanel /></> : contractRecorded ? <p role="status">{p.recorded}</p>  : connectionIssue ? <><p role={connectionIssue === "confirming" ? "status" : "alert"}>{connectionMessage(connectionIssue, language)}</p>{operation && <button disabled={pending} onClick={() => { void reconcile(operation); }}>{language === "ru" ? "Проверить подключение" : "Check connection"}</button>}</> : error ? <p role="alert">{a.errors[error]}</p> : <><h2>{confirm}</h2><p>{identityStability ? p.identityHelp : contractProbe ? p.confirmContract : login ? a.confirm : t.confirmHelp}</p><button disabled={(!identityStability && !contractProbe && !login && !session) || !callback || pending} onClick={complete}>{confirm}</button></>}
    <Link href="/" prefetch={false}>{t.back}</Link>
  </main>;
}

function connectionMessage(kind: string, language: Language): string {
  const messages: Record<string, [string, string]> = {
    session_expired: ["Сессия приложения истекла. Войдите заново и проверьте статус подключения.", "Your app session expired. Sign in again and check the connection status."],
    session_conflict: ["Сессия изменилась. Вернитесь в приложение и проверьте подключение.", "Your session changed. Return to the workspace and check the connection."],
    confirming: ["Проверяем результат подключения…", "Confirming connection…"],
    unknown: ["Результат запроса пока не подтверждён. Проверьте подключение или вернитесь в приложение. Код повторно не отправляется.", "The request outcome is not confirmed yet. Check the connection or return to the workspace. The code will not be resent."],
    invalid_state: ["Ссылка истекла или уже использована. Начните новое подключение.", "This link expired or was already used. Start a new connection."],
    connection_conflict: ["Сессия или подключение изменились в другой вкладке. Вернитесь в приложение.", "The session or connection changed in another tab. Return to the workspace."],
    permission_denied: ["Instagram не предоставил нужные разрешения. Подключите аккаунт заново.", "Instagram did not grant the required permissions. Reconnect the account."],
    missing_profile_permission: ["Нет разрешения на чтение профиля. Подключите аккаунт заново.", "Profile permission is missing. Reconnect the account."],
    invalid_token: ["Авторизация истекла или отозвана. Подключите аккаунт заново.", "Authorization expired or was revoked. Reconnect the account."],
    invalid_authorization_code: ["Код авторизации недействителен. Начните новое подключение.", "The authorization code is invalid. Start a new connection."],
    account_restricted: ["Instagram ограничил доступ к аккаунту. Проверьте его статус в Instagram.", "Instagram restricted this account. Review its status in Instagram."],
  };
  return (messages[kind] ?? ["Instagram временно недоступен. Проверьте результат подключения позже.", "Instagram is temporarily unavailable. Check the connection outcome later."])[language === "ru" ? 0 : 1];
}
