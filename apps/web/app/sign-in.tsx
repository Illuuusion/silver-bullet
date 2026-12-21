"use client";
import { FormEvent, useState } from "react";
import { authApi } from "@/lib/auth";
import type { Language } from "@/lib/i18n";

export function SignIn({ language, onAuthenticated, canary = false }: { language: Language; onAuthenticated: () => void; canary?: boolean }) {
  const ru = language === "ru";
  const [handle, setHandle] = useState("");
  const [code, setCode] = useState("");
  const [pending, setPending] = useState(false);
  const [error, setError] = useState(false);
  async function submit(event: FormEvent) {
    event.preventDefault();
    if (pending) return;
    setPending(true); setError(false);
    try {
      if (canary) await authApi("pilot/redeem", "POST", { handle, secret: code });
      await authApi("pilot/login", "POST", { handle, secret: code });
      setCode(""); onAuthenticated();
    } catch { setCode(""); setError(true); }
    finally { setPending(false); }
  }
  return <form className="scope sign-in-form" method="post" onSubmit={submit} aria-busy={pending}>
    <h2>{ru ? "Вход в Silver Bullet" : "Sign in to Silver Bullet"}</h2>
    <label>{ru ? "Имя пользователя" : "Username"}<input name="username" autoComplete="username" autoCapitalize="none" spellCheck={false} required minLength={3} maxLength={64} pattern={"[a-z0-9_\\-]+"} title={ru ? "От 3 до 64 символов: a–z, цифры, _ и -" : "3–64 characters: a–z, numbers, _ and -"} value={handle} onChange={event => setHandle(event.target.value)} /></label>
    <label>{ru ? "Код доступа" : "Access code"}<input name="access_code" type="password" autoComplete="off" autoCapitalize="none" spellCheck={false} required minLength={43} maxLength={43} aria-describedby="access-code-help" value={code} onChange={event => setCode(event.target.value)} /></label>
    <p id="access-code-help" className="help-copy">{canary ? (ru ? "Введите новый одноразовый код локального просмотра. Он действует 10 минут." : "Enter the new one-time local viewing code. It expires in 10 minutes.") : (ru ? "Используйте сохранённый код доступа к вашему аккаунту." : "Use the saved access code for your account.")}</p>
    <button disabled={pending}>{pending ? (ru ? "Входим…" : "Signing in…") : (ru ? "Войти" : "Sign in")}</button>
    {error && <p role="alert">{ru ? "Не удалось войти. Проверьте имя и код доступа или повторите позже." : "Could not sign in. Check your username and access code or try again later."}</p>}
  </form>;
}
