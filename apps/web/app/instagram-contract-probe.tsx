"use client";
import { useEffect, useState } from "react";
import { authApi } from "@/lib/auth";
import { loginStateFingerprint } from "@/lib/instagram-auth";
import { providerDestination } from "@/lib/instagram";
import { probeDictionary } from "@/lib/probe-i18n";
import { useLanguage } from "@/lib/use-language";
import { InstagramIdentityStabilityPanel } from "./instagram-identity-stability";

export function InstagramContractProbeControl() {
  const [language] = useLanguage(), t = probeDictionary(language);
  const [enabled, setEnabled] = useState(false), [pending, setPending] = useState(false);
  const [error, setError] = useState(false);
  useEffect(() => {
    if (process.env.NODE_ENV !== "development") return;
    let active = true;
    authApi<{ enabled: boolean }>("instagram-contract-probe/availability")
      .then(value => { if (active) setEnabled(value.enabled === true); }).catch(() => {});
    return () => { active = false; };
  }, []);
  async function start() {
    if (process.env.NODE_ENV !== "development" || !enabled) return;
    setPending(true); setError(false);
    try {
      const result = await authApi<{ authorization_url: string }>("instagram-contract-probe/start", "POST");
      if (!providerDestination(result.authorization_url)) throw new Error("Unavailable");
      const state = new URL(result.authorization_url).searchParams.get("state");
      if (!state || !/^[A-Za-z0-9_-]{43}$/.test(state)) throw new Error("Unavailable");
      sessionStorage.setItem("instagram-contract-probe", await loginStateFingerprint(state));
      window.location.assign(result.authorization_url);
    } catch { setPending(false); setError(true); }
  }
  if (process.env.NODE_ENV !== "development" || !enabled) return null;
  return <div className="scope"><p>{t.notice}</p>
    <button type="button" disabled={pending} onClick={start}>{t.runContract}</button>
    {error && <p role="alert">{t.unavailable}</p>}
    <InstagramIdentityStabilityPanel />
  </div>;
}
