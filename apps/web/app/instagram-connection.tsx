"use client";
import { useEffect, useState } from "react";
import { Session } from "@/lib/auth";
import { Language } from "@/lib/i18n";
import { instagramApi, InstagramStatus, providerDestination } from "@/lib/instagram";
import { instagramDictionary } from "@/lib/instagram-i18n";
import { InstagramImport } from "./instagram-import";
import { useSocialAccount } from "./account-context";

export function InstagramConnection({ session, language }: { session: Session; language: Language }) {
  const account = useSocialAccount();
  return <AccountConnection key={account ?? "unselected"} session={session} language={language} account={account} />;
}

function AccountConnection({ session, language, account }: { session: Session; language: Language; account?: string }) {
  const t = instagramDictionary(language);
  const [status, setStatus] = useState<InstagramStatus | null>(null);
  const [pending, setPending] = useState(false), [error, setError] = useState(false);
  const [refresh, setRefresh] = useState(0);
  useEffect(() => {
    let active = true;
    instagramApi<InstagramStatus>("status", undefined, undefined, undefined, account).then(value => { if (active) setStatus(value); }).catch(() => { if (active) setError(true); });
    return () => { active = false; };
  }, [refresh, account]);
  async function connect() {
    setPending(true); setError(false);
    try {
      const result = await instagramApi<{ authorization_url: string }>("start", session.csrf_token, undefined, undefined, account);
      if (!providerDestination(result.authorization_url)) throw new Error("Invalid destination");
      window.location.assign(result.authorization_url);
    } catch { setError(true); setPending(false); }
  }
  async function disconnect() {
    if (!status?.connection_id) return;
    setPending(true); setError(false);
    try { setStatus(await instagramApi<InstagramStatus>(`${status.connection_id}/disconnect`, session.csrf_token, undefined, undefined, account)); }
    catch { setError(true); } finally { setPending(false); }
  }
  const connected = status?.state === "connected" || status?.state === "permission_incomplete";
  return <section aria-label="Instagram">
    {connected && <><h3>{t.connected}</h3><p>{status.username ? `@${status.username}` : status.display_name}</p>
      {status.social_account_id ? <InstagramImport accountId={status.social_account_id} session={session} language={language} /> : <p>{t.next}</p>}
    </>}
    {status && status.state !== "connected" && <p role="status">{t[status.state]}</p>}
    {pending && <p role="status">{t.connecting}</p>}
    <button disabled={pending} onClick={connect}>{status?.connection_id ? t.reconnect : t.connect}</button>
    {connected && <button className="secondary" disabled={pending} onClick={disconnect}>{t.disconnect}</button>}
    {error && <div role="alert"><p>{t.error}</p><button className="secondary" onClick={() => { setError(false); setRefresh(value => value + 1); }}>{t.retry}</button></div>}
  </section>;
}
