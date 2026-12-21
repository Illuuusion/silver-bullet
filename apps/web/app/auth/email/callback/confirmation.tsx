"use client";
import { useCallback, useEffect, useRef, useState } from "react";
import { LegalConfirmation } from "@/app/legal-confirmation";
import type { LegalProof } from "@/lib/legal";
import Link from "next/link";
import { callbackToken } from "@/lib/auth";
import { authDictionary } from "@/lib/auth-i18n";
import { dictionary, Language } from "@/lib/i18n";
import { instagramAuthDictionary } from "@/lib/instagram-auth-i18n";
import { useLanguage } from "@/lib/use-language";

export function EmailConfirmation() {
  const [language, changeLanguage] = useLanguage();
  const a = authDictionary(language), t = dictionary(language);
  const [token, setToken] = useState<string | null>(null);
  const [state, setState] = useState<"loading" | "confirm" | "invalid" | "unavailable">("loading");
  const [pending, setPending] = useState(false);
  const [legal, setLegal] = useState<LegalProof | null>(null);
  const [legalRequired, setLegalRequired] = useState(true);
  const [legalError, setLegalError] = useState(false);
  const [legalRefresh, setLegalRefresh] = useState(0);
  const legalChanged = useCallback((proof: LegalProof | null, required: boolean) => { setLegal(proof); setLegalRequired(required); }, []);
  const captured = useRef(false);
  useEffect(() => {
    if (captured.current) return;
    captured.current = true;
    const value = callbackToken(window.location.search);
    // Remove the secret from browser history immediately; keep it only in memory.
    window.history.replaceState(null, "", "/auth/email/callback");
    setToken(value); setState(value ? "confirm" : "invalid");
  }, []);
  async function complete() {
    if (legalRequired && !legal) { setLegalError(true); return; }
    if (!token) return; setPending(true);
    try {
      const response = await fetch("/api/auth/email/complete", {
        method: "POST", credentials: "same-origin", cache: "no-store",
        headers: { "Content-Type": "application/json" }, body: JSON.stringify({ token, ...(legal ? { legal } : {}) }),
      });
      if (response.ok) { setToken(null); window.location.replace("/"); }
      else if (response.status === 428) { setLegal(null); setLegalError(true); setLegalRefresh(v => v + 1); }
      else setState(response.status === 400 ? "invalid" : "unavailable");
    } catch { setState("unavailable"); } finally { setPending(false); }
  }
  if (process.env.NEXT_PUBLIC_EMAIL_AUTH_RECOVERY_ENABLED !== "true") return <main className="scope"><h1>{t.product}</h1><p>{instagramAuthDictionary(language).help}</p><Link href="/" prefetch={false}>{instagramAuthDictionary(language).continue}</Link></main>;
  return <main className="scope"><h1>Silver Bullet</h1><label>{t.language}<select value={language} onChange={event => changeLanguage(event.target.value as Language)}><option value="en">EN</option><option value="ru">RU</option></select></label>
    {state === "loading" && <p role="status">{t.loading}</p>}
    {state === "confirm" && <><h2>{a.confirm}</h2><p>{a.confirmHelp}</p><LegalConfirmation key={legalRefresh} language={language} onChange={legalChanged} />{legalError && <p role="alert">{language === "ru" ? "Примите актуальное соглашение и подтвердите ознакомление с политикой. Если редакция изменилась, прочитайте её и отметьте подтверждения заново." : "Accept the current agreement and confirm reading the policy. If the version changed, review it and select the confirmations again."}</p>}<button disabled={pending} onClick={complete}>{a.confirm}</button></>}
    {state === "invalid" && <div role="alert"><h2>{a.invalid}</h2><p>{a.invalidHelp}</p><Link href="/" prefetch={false}>{a.again}</Link></div>}
    {state === "unavailable" && <div role="alert"><p>{a.error}</p><button disabled={pending} onClick={complete}>{a.retry}</button></div>}
  </main>;
}
