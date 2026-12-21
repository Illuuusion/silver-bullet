"use client";
import { useEffect, useRef, useState } from "react";
import Link from "next/link";
import { authApi, Session } from "@/lib/auth";
import { instagramApi } from "@/lib/instagram";
import { instagramDictionary } from "@/lib/instagram-i18n";
import { useLanguage } from "@/lib/use-language";

export default function MockConsent() {
  const [language] = useLanguage(), captured = useRef(false), t = instagramDictionary(language);
  const [state, setState] = useState<string | null>(null), [session, setSession] = useState<Session | null>(null);
  const [error, setError] = useState(false), [pending, setPending] = useState(false);
  useEffect(() => {
    if (captured.current) return; captured.current = true;
    const params = new URLSearchParams(window.location.search), values = params.getAll("state");
    window.history.replaceState(null, "", "/connect/instagram/mock");
    if (values.length !== 1 || [...params.keys()].some(key => key !== "state") || !/^[A-Za-z0-9_-]{43}$/.test(values[0])) { queueMicrotask(() => setError(true)); return; }
    authApi<Session>("session").then(principal => { setState(values[0]); setSession(principal); }).catch(() => setError(true));
  }, []);
  async function consent() {
    if (!session || !state) return; setPending(true);
    try {
      const result = await instagramApi<{ callback_url: string }>("mock/consent", session.csrf_token, { state });
      const target = new URL(result.callback_url);
      if (target.origin !== window.location.origin || target.pathname !== "/connect/instagram/callback") throw new Error("Invalid callback");
      window.location.replace(result.callback_url);
    } catch { setError(true); setPending(false); }
  }
  return <main className="scope"><h1>{t.mock}</h1><p>{t.mockHelp}</p><button disabled={!session || pending || error} onClick={consent}>{t.consent}</button>{error && <p role="alert">{t.error}</p>}<Link href="/" prefetch={false}>{t.back}</Link></main>;
}
