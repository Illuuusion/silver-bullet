"use client";
import { FormEvent, useCallback, useEffect, useState } from "react";
import { LegalConfirmation, LegalLinks } from "./legal-confirmation";
import type { LegalProof } from "@/lib/legal";
import { authApi, Onboarding, Session } from "@/lib/auth";
import { authDictionary } from "@/lib/auth-i18n";
import { dictionary, Language } from "@/lib/i18n";
import { useLanguage, useLocaleSession } from "@/lib/use-language";
import { probeDictionary } from "@/lib/probe-i18n";
import { AppShell } from "./app-shell";
import { InstagramLogin } from "./instagram-login";
import { CreatorWorkspace } from "./creator-workspace";
import { AccountWorkspace } from "./account-center";
import { SidebarIcon, SidebarTooltip } from "./sidebar-controls";

export default function Home() {
  const [language, changeLanguage] = useLanguage();
  const authenticateLocale = useLocaleSession();
  const t = dictionary(language), a = authDictionary(language);
  const p = probeDictionary(language);
  const [readOnly, setReadOnly] = useState(false);
  const [pilot, setPilot] = useState(false);
  const [realPilot, setRealPilot] = useState(false);
  const [session, setSession] = useState<Session | null>(null);
  const [, setOnboarding] = useState<Onboarding | null>(null);
  const [name, setName] = useState("");
  const [state, setState] = useState<"loading" | "signed-out" | "onboarding" | "ready" | "bootstrap-error" | "legal">("loading");
  const [legal, setLegal] = useState<LegalProof | null>(null);
  const legalChanged = useCallback((proof: LegalProof | null) => setLegal(proof), []);
  const [pending, setPending] = useState(false), [error, setError] = useState(false);
  const [refresh, setRefresh] = useState(0);
  const [pendingLegal, setPendingLegal] = useState<string | null>(null);
  useEffect(() => {
    let active = true;
    async function bootstrap() {
      try {
        // Distinguish absence of a session from a service failure. Never discard
        // an authenticated browser merely because onboarding is unavailable.
        const mode = await authApi<{ mode: string | null; read_only?: boolean; canary_auth?: boolean; legal_onboarding?: boolean }>("pilot-availability");
        if (active) { setReadOnly(mode.read_only === true); setPilot(mode.mode === "temporary-synthetic-pilot-v1"); setRealPilot(mode.mode === "real-user-pilot-v1"); }
        const response = await fetch("/api/auth/session", { credentials: "same-origin", cache: "no-store" });
        if (response.status === 401) {
          if (mode.legal_onboarding) {
            const pending = await fetch("/api/auth/legal/pending", { credentials: "same-origin", cache: "no-store" });
            if (pending.ok) {
              const capability = await pending.json();
              if (active) { setPendingLegal(capability.csrf_token); setState("legal"); }
              return;
            }
            if (pending.status !== 401) throw new Error("Unavailable");
          }
          if (active) { authenticateLocale?.(null); setState("signed-out"); } return; }
        if (!response.ok) throw new Error("Unavailable");
        const principal: Session = await response.json();
        if (mode.legal_onboarding) {
          const status = await authApi<{ required: boolean }>("legal/status");
          if (status.required) { if (active) { setSession(principal); setState("legal"); } return; }
        }
        const profile = await authApi<Onboarding>("onboarding");
        if (!active) return;
        setSession(principal); setOnboarding(profile); setName(profile.onboarding_completed_at ? profile.display_name : "");
        authenticateLocale?.(principal, profile, mode.read_only === true);
        setState(profile.onboarding_completed_at || mode.read_only === true ? "ready" : "onboarding");
      } catch { if (active) setState("bootstrap-error"); }
    }
    void bootstrap();
    return () => { active = false; };
    // Bootstrap only on initial load or explicit retry.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [refresh]);
  async function save(event: FormEvent) {
    event.preventDefault(); if (!session) return; setPending(true); setError(false);
    try {
      const profile = await authApi<Onboarding>("onboarding", "POST", { display_name: name, preferred_language: language }, session.csrf_token);
      authenticateLocale?.(session, profile); setOnboarding(profile); setState("ready");
    } catch { setError(true); } finally { setPending(false); }
  }
  async function confirmLegal(event: FormEvent) {
    event.preventDefault();
    if ((!session && !pendingLegal) || !legal) { setError(true); return; }
    setPending(true); setError(false);
    try {
      await authApi(pendingLegal ? "legal/pending/accept" : "legal/accept", "POST", legal, pendingLegal ?? session?.csrf_token);
      setPendingLegal(null);
      setState("loading"); setRefresh(value => value + 1);
    } catch { setError(true); } finally { setPending(false); }
  }
  async function cancelLegal() {
    setPending(true); setError(false);
    try {
      if (pendingLegal) await authApi("legal/pending/cancel", "POST", undefined, pendingLegal);
      else if (session) await authApi("logout", "POST", undefined, session.csrf_token);
      setPendingLegal(null); setSession(null); setLegal(null); setState("signed-out");
    } catch { setError(true); } finally { setPending(false); }
  }
  async function logout() {
    if (!session) return; setPending(true); setError(false);
    try {
      await authApi("logout", "POST", undefined, session.csrf_token);
      authenticateLocale?.(null);
      setSession(null); setOnboarding(null); setName(""); setState("signed-out");
    } catch { setError(true); } finally { setPending(false); }
  }
  return <AppShell language={language} authenticated={Boolean(session) && state === "ready"} creatorNavigation={!pilot} languageControl={
    <SidebarTooltip label={t.language}><label className="language-control"><SidebarIcon name="language" /><span>{t.language}</span><select aria-label={t.language} value={language} onChange={event => changeLanguage(event.target.value as Language)}><option value="ru">{p.russian}</option><option value="en">{p.english}</option></select></label></SidebarTooltip>
  } controls={session && <SidebarTooltip label={t.signOut}><button className="secondary sign-out" aria-label={t.signOut} disabled={pending} onClick={logout}><svg aria-hidden="true" width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.5"><path d="M9 5H5v14h4M14 8l4 4-4 4M9 12h9" /></svg><span>{t.signOut}</span></button></SidebarTooltip>}>
    {state === "loading" && <p role="status">{t.loading}</p>}
    {state === "legal" && <form className="scope legal-step" onSubmit={confirmLegal} aria-busy={pending}>
      <p className="eyebrow">{language === "ru" ? "Ваш аккаунт · последний шаг" : "Your account · one last step"}</p>
      <h2>{language === "ru" ? "Добро пожаловать в Silver Bullet" : "Welcome to Silver Bullet"}</h2>
      <p className="legal-intro">{language === "ru" ? "Ознакомьтесь с документами сервиса перед началом работы." : "Review the service documents before getting started."}</p>
      <LegalConfirmation language={language} onChange={legalChanged} />
      {error && <p role="alert">{language === "ru" ? "Не удалось подтвердить условия. Обновите страницу: документы могли измениться или время подтверждения истекло." : "Could not confirm the terms. Reload: documents may have changed or your verification expired."}</p>}
      <button disabled={pending || !legal}>{pending ? (language === "ru" ? "Сохраняем…" : "Saving…") : (language === "ru" ? "Продолжить" : "Continue")}</button>
      <button className="secondary" type="button" disabled={pending} onClick={cancelLegal}>{language === "ru" ? "Вернуться к входу" : "Back to sign in"}</button>
    </form>}
    {state === "bootstrap-error" && <div role="alert"><p>{a.error}</p><button onClick={() => { setState("loading"); setRefresh(value => value + 1); }}>{a.retry}</button></div>}
    {state === "signed-out" && <section className="entry-card">
      <p className="eyebrow">{language === "ru" ? "Ваша идея. Ваш следующий Reel." : "Your idea. Your next Reel."}</p>
      <h2>{language === "ru" ? "От вдохновения к сценарию" : "Turn inspiration into a script"}</h2>
      <p className="entry-description">{language === "ru" ? "Создавайте Reels в своём стиле. Развивайте идеи, находите сильные заходы и сохраняйте готовые сценарии в одном месте." : "Create Reels in your own style. Develop ideas, find compelling hooks and keep your scripts in one place."}</p>
      <InstagramLogin />
      <LegalLinks language={language} />
    </section>}
    {state === "onboarding" && <form className="scope" onSubmit={save}><h2>{a.onboarding}</h2><label>{a.name}<input autoComplete="nickname" required maxLength={100} value={name} onChange={event => setName(event.target.value)} /></label><p>{t.language}: {language.toUpperCase()}</p><button disabled={pending}>{a.save}</button></form>}
    {state === "ready" && session && (pilot ? <CreatorWorkspace session={session} language={language} pilot /> : <AccountWorkspace session={session} language={language} realPilot={realPilot} readOnly={readOnly} />)}
    {state === "ready" && realPilot && <details className="privacy-settings"><summary>{language === "ru" ? "Конфиденциальность и данные" : "Privacy and data"}</summary><p className="help-copy">{language === "ru" ? "Подключайте только свой Instagram. Silver Bullet сохраняет профиль, импортированные Reels и видео, метрики, ответы Instagram и ваши сценарии в приватном хранилище. Анализ видео и AI запускаются по вашему действию локально. Сценарии и интерпретации AI требуют проверки автором. Для выгрузки или удаления данных обратитесь к владельцу Silver Bullet. Отключение Instagram не удаляет историю и не отзывает разрешение в Meta — его можно отозвать в настройках Instagram." : "Connect only your own Instagram. Silver Bullet privately stores your profile, imported Reels and videos, metrics, Instagram responses and scripts. Video analysis and AI run locally on your request. Review AI scripts and interpretations before use. Contact the Silver Bullet owner to export or delete data. Disconnecting Instagram preserves history and does not revoke Meta permission; revoke it in Instagram settings."}</p></details>}
    {error && state !== "legal" && <p role="alert">{a.error}</p>}
  </AppShell>;
}
