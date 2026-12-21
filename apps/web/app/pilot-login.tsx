"use client";
import { FormEvent, useState } from "react";
import { authApi } from "@/lib/auth";
import { Language } from "@/lib/i18n";

export function PilotLogin({ language, onAuthenticated }: { language: Language; onAuthenticated: () => void }) {
  const ru = language === "ru";
  const [handle, setHandle] = useState("");
  const [secret, setSecret] = useState("");
  const [redeem, setRedeem] = useState(false);
  const [credential, setCredential] = useState<string | null>(null);
  const [pending, setPending] = useState(false);
  const [error, setError] = useState(false);
  async function submit(event: FormEvent) {
    event.preventDefault(); setPending(true); setError(false);
    try {
      const result = await authApi<{ login_code: string | null }>(redeem ? "pilot/redeem" : "pilot/login", "POST", { handle, secret });
      setSecret("");
      if (result.login_code) setCredential(result.login_code); else onAuthenticated();
    } catch { setSecret(""); setError(true); } finally { setPending(false); }
  }
  if (credential) return <section className="scope"><h2>{ru ? "Сохраните код входа" : "Save your login code"}</h2><p>{ru ? "Этот код показывается один раз. Храните его в менеджере паролей вместе с именем тестера." : "Shown once. Save it in your password manager with your tester name."}</p><code data-testid="pilot-login-code">{credential}</code><button onClick={() => { setCredential(null); onAuthenticated(); }}>{ru ? "Код сохранён — продолжить" : "Code saved — continue"}</button></section>;
  return <form className="scope" method="post" onSubmit={submit}><h2>{ru ? "Закрытый пилот" : "Invitation-only pilot"}</h2><label>{ru ? "Имя тестера" : "Tester name"}<input name="username" autoComplete="username" required minLength={3} maxLength={64} pattern="[a-z0-9_-]+" value={handle} onChange={event => setHandle(event.target.value)} /></label><label>{redeem ? (ru ? "Приглашение" : "Invitation code") : (ru ? "Код входа" : "Login code")}<input name="password" type="password" autoComplete={redeem ? "off" : "current-password"} required minLength={43} maxLength={43} value={secret} onChange={event => setSecret(event.target.value)} /></label><button disabled={pending}>{redeem ? (ru ? "Принять приглашение" : "Redeem invitation") : (ru ? "Войти" : "Sign in")}</button><button type="button" className="secondary" disabled={pending} onClick={() => { setRedeem(!redeem); setSecret(""); setError(false); }}>{redeem ? (ru ? "У меня есть код входа" : "I have a login code") : (ru ? "У меня есть приглашение" : "I have an invitation")}</button>{error && <p role="alert">{ru ? "Вход недоступен. Проверьте код или повторите позже." : "Sign-in unavailable. Check the code or try later."}</p>}</form>;
}
