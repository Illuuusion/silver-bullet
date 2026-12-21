"use client";
import { useEffect, useState } from "react";
import { providerDestination } from "@/lib/instagram";
import { loginStateFingerprint } from "@/lib/instagram-auth";
import { authApi } from "@/lib/auth";
import { authErrorCode, InstagramAuthError, instagramAuthDictionary } from "@/lib/instagram-auth-i18n";
import { useLanguage } from "@/lib/use-language";

export function InstagramLogin() {
  const [language] = useLanguage(), t = instagramAuthDictionary(language);
  const [enabled, setEnabled] = useState(false);
  const [teamTest, setTeamTest] = useState(false);
  const [pending, setPending] = useState(false), [error, setError] = useState<InstagramAuthError | null>(null);
  useEffect(() => {
    let active = true;
    authApi<{ enabled: boolean; development_probe: boolean; team_test?: boolean }>("instagram/availability")
      .then(value => { if (active) { setEnabled(value.enabled); setTeamTest(value.team_test === true); setError(value.enabled ? null : "login_disabled"); } })
      .catch(() => { if (active) setError("provider_unavailable"); });
    return () => { active = false; };
  }, []);
  async function start() {
    setPending(true); setError(null);
    try {
      const response = await fetch("/api/auth/instagram/start", { method: "POST", credentials: "same-origin", cache: "no-store" });
      const result = await response.json();
      if (!response.ok) { setError(authErrorCode(result.detail)); setPending(false); return; }
      if (!providerDestination(result.authorization_url)) throw new Error("Unavailable");
      const state = new URL(result.authorization_url).searchParams.get("state");
      if (!state || !/^[A-Za-z0-9_-]{43}$/.test(state)) throw new Error("Unavailable");
      sessionStorage.setItem("instagram-login", await loginStateFingerprint(state));
      window.location.assign(result.authorization_url);
    } catch { setPending(false); setError("provider_unavailable"); }
  }
  return <div className="instagram-entry">
    {teamTest && <p>{language === "ru" ? "Внутренний тест команды разработки Silver Bullet. Профиль Instagram, загруженные вами метаданные и метрики Reels, ваши заметки, сценарии и версии сохраняются на компьютере организатора теста. Генерация работает локально; вход проходит через Meta, доступ к приложению — через Cloudflare. Для удаления данных обратитесь к организатору напрямую. Срок хранения пока не установлен. Импорт своих Reels запускается вашей кнопкой; доступен анализ сохранённых метрик. Видео, речь и титры не обрабатываются. Юридические документы — черновики, их принятие здесь не запрашивается." : "Internal Silver Bullet development team test. Your Instagram profile, imported Reel metadata and metrics, notes, scripts and versions are stored on the test organizer’s computer. Generation runs locally; sign-in uses Meta and application access uses Cloudflare. Contact the organizer directly to request deletion. Retention has not yet been set. Your own Reels are imported only by your button; stored metrics analysis is available. Video, speech and titles are not processed. Legal documents are drafts; no acceptance is requested here."}</p>}
    <button className="instagram-continue" type="button" disabled={!enabled || pending} onClick={start}><svg aria-hidden="true" width="21" height="21" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.6"><rect x="3" y="3" width="18" height="18" rx="5" /><circle cx="12" cy="12" r="4" /><circle cx="17.5" cy="6.5" r=".7" fill="currentColor" /></svg>{pending ? (language === "ru" ? "Подключаем…" : "Connecting…") : t.continue}</button>
    <p>{t.help}</p>
    {error && <p role="alert">{t.errors[error]}</p>}
  </div>;
}
