"use client";
import { LegalLinks } from "./legal-confirmation";
import { useCallback, useEffect, useId, useRef, useState } from "react";
import Image from "next/image";
import { createPortal } from "react-dom";
import type { Session } from "@/lib/auth";
import type { Language } from "@/lib/i18n";
import { instagramApi, providerDestination } from "@/lib/instagram";
import { AccountContext, ReadOnlyContext, prepareAccountSwitch } from "./account-context";
import { CreatorHome } from "./creator-home";
import { useSidebar } from "./sidebar-context";
import { SidebarTooltip } from "./sidebar-controls";

export type ConnectedAccount = { social_account_id: string; connection_id: string | null; username: string | null; platform: string; state: string; avatar_url: string | null; last_sync_at: string | null; reconnect_required: boolean };
type Accounts = { active_account_id: string | null; accounts: ConnectedAccount[] };
const copy = {
  ru: { switch: "Переключить аккаунт", add: "Добавить аккаунт", center: "Центр аккаунтов", open: "Открыть аккаунт", reconnect: "Переподключить", disconnect: "Отключить аккаунт", cancel: "Отмена", back: "Назад", empty: "Подключите Instagram, чтобы начать", error: "Не удалось выполнить действие. Повторите запрос.", retry: "Повторить", confirm: "Локальные разрешения будут удалены. История публикаций, заметки и сценарии сохранятся. Уже начатый импорт может остановиться. Это не удаляет способ входа в Silver Bullet. Разрешение Meta можно отозвать в Instagram.", sync: "Последняя синхронизация", never: "Ещё не выполнялась", fallback: "Профиль Instagram", states: { connected: "Подключён", disconnected: "Отключён", reconnect_required: "Требуется переподключение", permission_incomplete: "Недостаточно разрешений", requires_credential_upgrade: "Подготовка доступа", upgrading: "Подготовка доступа", upgrade_retry: "Повтор подготовки", not_connected: "Нет подключения", connecting: "Подключение" } },
  en: { switch: "Switch account", add: "Add account", center: "Account center", open: "Open account", reconnect: "Reconnect", disconnect: "Disconnect account", cancel: "Cancel", back: "Back", empty: "Connect Instagram to begin", error: "The action failed. Please try again.", retry: "Retry", confirm: "Local credentials will be deleted. Publications, notes and scripts will be preserved. An active import may stop. This does not remove your Silver Bullet sign-in identity. Revoke Meta permission in Instagram settings.", sync: "Last sync", never: "Not yet synced", fallback: "Instagram profile", states: { connected: "Connected", disconnected: "Disconnected", reconnect_required: "Reconnect required", permission_incomplete: "Permissions incomplete", requires_credential_upgrade: "Preparing access", upgrading: "Preparing access", upgrade_retry: "Retrying access", not_connected: "Not connected", connecting: "Connecting" } },
};

async function accountsApi<T>(path = "", csrf?: string, signal?: AbortSignal): Promise<T> {
  const response = await fetch(`/api/workspace/accounts${path}`, { method: csrf ? "POST" : "GET", credentials: "same-origin", cache: "no-store", headers: csrf ? { "X-CSRF-Token": csrf } : {}, signal: signal ? AbortSignal.any([signal, AbortSignal.timeout(15000)]) : AbortSignal.timeout(15000) });
  if (!response.ok) throw Error("accounts_unavailable");
  return response.json();
}

export function AccountWorkspace({ session, language, realPilot, readOnly = false }: { session: Session; language: Language; realPilot: boolean; readOnly?: boolean }) {
  const sidebar = useSidebar(), t = copy[language];
  const [data, setData] = useState<Accounts | null>(null), [active, setActive] = useState<string | null>(null);
  const [menu, setMenu] = useState(false), [center, setCenter] = useState(false);
  const [pending, setPending] = useState(false), [error, setError] = useState(false);
  const [disconnecting, setDisconnecting] = useState<ConnectedAccount | null>(null);
  const switchButton = useRef<HTMLButtonElement>(null);
  const switcherRef = useRef<HTMLDivElement>(null), menuId = useId(), accountDescriptionId = useId();
  useEffect(() => {
    if (!menu) return;
    const dismiss = (event: PointerEvent) => {
      if (!switcherRef.current?.contains(event.target as Node)) setMenu(false);
    };
    document.addEventListener("pointerdown", dismiss);
    return () => document.removeEventListener("pointerdown", dismiss);
  }, [menu]);
  const load = useCallback(async (signal?: AbortSignal) => {
    const value = await accountsApi<Accounts>("", undefined, signal);
    if (signal?.aborted) return;
    if (!Array.isArray(value.accounts)) throw Error("invalid_accounts_response");
    setData(value);
    setActive(current => current && value.accounts.some(account => account.social_account_id === current) ? current : value.active_account_id);
  }, []);
  useEffect(() => {
    const controller = new AbortController();
    void accountsApi<Accounts>("", undefined, controller.signal).then(value => {
      if (controller.signal.aborted) return;
      if (!Array.isArray(value.accounts)) throw Error("invalid_accounts_response");
      setData(value);
      let remembered: string | null = null;
      try { if (readOnly) remembered = sessionStorage.getItem("silver-bullet:view-account"); } catch { /* Selection works in memory when storage is unavailable. */ }
      setActive(value.accounts.some(account => account.social_account_id === remembered) ? remembered : value.active_account_id);
    }).catch(() => { if (!controller.signal.aborted) setError(true); });
    return () => controller.abort();
  }, [readOnly]);
  const current = data?.accounts.find(account => account.social_account_id === active);
  async function select(account: ConnectedAccount) {
    if (pending) return;
    setPending(true); setError(false);
    try {
      await prepareAccountSwitch();
      if (!readOnly) await accountsApi(`/${account.social_account_id}/select`, session.csrf_token);
      else { try { sessionStorage.setItem("silver-bullet:view-account", account.social_account_id); } catch { /* Keep the selection in memory. */ } }
      // Remount clears every account-owned view, pagination state and polling
      // subscription. Old closures retain the original explicit request scope.
      setActive(account.social_account_id); setMenu(false); setCenter(false);
      window.history.replaceState(null, "", "#studio");
      window.dispatchEvent(new HashChangeEvent("hashchange"));
      sidebar?.openStudio();
      switchButton.current?.focus();
    } catch { setError(true); } finally { setPending(false); }
  }
  async function connect(account?: ConnectedAccount) {
    if (pending || readOnly) return;
    setPending(true); setError(false);
    try {
      await prepareAccountSwitch();
      const value = await instagramApi<{ authorization_url: string }>(account ? "start" : "add", session.csrf_token, undefined, undefined, account?.social_account_id);
      if (!providerDestination(value.authorization_url)) throw Error("invalid_destination");
      window.location.assign(value.authorization_url);
    } catch { setError(true); } finally { setPending(false); }
  }
  async function disconnect() {
    if (!disconnecting?.connection_id || pending) return;
    setPending(true); setError(false);
    try { await instagramApi(`${disconnecting.connection_id}/disconnect`, session.csrf_token, undefined, undefined, disconnecting.social_account_id); await load(); setDisconnecting(null); }
    catch { setError(true); } finally { setPending(false); }
  }
  function label(account: ConnectedAccount) { return account.username ? `@${account.username}` : t.fallback; }
  function status(account: ConnectedAccount) { return t.states[account.state as keyof typeof t.states] ?? t.states.reconnect_required; }
  function avatar(account?: ConnectedAccount) {
    return <AccountAvatar key={`${account?.social_account_id ?? "empty"}:${account?.avatar_url ?? ""}`} account={account} />;
  }
  const switcher = <div ref={switcherRef} className="account-switcher" onBlur={event => { if (!event.currentTarget.contains(event.relatedTarget)) setMenu(false); }} onKeyDown={event => { if (menu && event.key === "Escape") { event.stopPropagation(); setMenu(false); switchButton.current?.focus(); } }}>
    <SidebarTooltip label={`${t.switch}${current ? ` · ${label(current)}` : ""}`}><button ref={switchButton} className="secondary account-current" aria-label={t.switch} aria-describedby={accountDescriptionId} aria-expanded={menu} aria-controls={menu ? menuId : undefined} disabled={pending} onClick={() => setMenu(value => !value)}>{avatar(current)}<span className="account-identity"><span className="account-username">{current ? label(current) : "Instagram"}</span><small>{current ? status(current) : t.empty}</small></span><svg className="account-options" width="18" height="18" viewBox="0 0 24 24" fill="currentColor" aria-hidden="true"><circle cx="5" cy="12" r="1.6" /><circle cx="12" cy="12" r="1.6" /><circle cx="19" cy="12" r="1.6" /></svg></button></SidebarTooltip>
    <span id={accountDescriptionId} className="visually-hidden">{current ? label(current) : t.empty}</span>
    {menu && <div id={menuId} className="account-menu" role="group" aria-label={t.switch}>{data?.accounts.map(account => <button className="secondary account-option" key={account.social_account_id} disabled={pending} aria-pressed={account.social_account_id === active} onClick={() => { void select(account); }}>{avatar(account)}<span className="account-identity"><span className="account-username">{label(account)}</span><small>{status(account)}</small></span>{account.social_account_id === active && <svg className="account-selected" width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" aria-hidden="true"><path d="m5 12 4 4 10-10" /></svg>}</button>)}<div className="account-menu-actions"><button className="secondary" disabled={pending || readOnly} onClick={() => { void connect(); }}><span aria-hidden="true">＋</span> {t.add}</button><button className="secondary" onClick={() => { setCenter(true); setMenu(false); sidebar?.openStudio(); }}>{t.center}</button></div></div>}
  </div>;
  return <>
    {sidebar?.accountHost ? createPortal(switcher, sidebar.accountHost) : switcher}
    {error && <div role="alert"><p>{t.error}</p><button className="secondary" disabled={pending} onClick={() => { setError(false); void load().catch(() => setError(true)); }}>{t.retry}</button></div>}
    {center && <section className="workspace-card account-center" aria-label={t.center}>
      <div className="section-heading"><h2>{t.center}</h2><button className="secondary" onClick={() => setCenter(false)}>{t.back}</button></div>
      {!data?.accounts.length && <p>{t.empty}</p>}
      {data?.accounts.map(account => <article className="connected-account" key={account.social_account_id}>{avatar(account)}<h3>{label(account)}</h3><p>Instagram · {status(account)}</p><p>{t.sync}: {account.last_sync_at ? new Date(account.last_sync_at).toLocaleString(language) : t.never}</p><div className="actions"><button disabled={pending} onClick={() => { void select(account); }}>{t.open}</button>{(account.reconnect_required || ["disconnected", "permission_incomplete"].includes(account.state)) && <button className="secondary" disabled={pending} onClick={() => { void connect(account); }}>{t.reconnect}</button>}{account.connection_id && account.state !== "disconnected" && <button className="secondary" disabled={pending || readOnly} onClick={() => setDisconnecting(account)}>{t.disconnect}</button>}</div></article>)}
      <button disabled={pending || readOnly} onClick={() => { void connect(); }}>{t.add}</button>
      <LegalLinks language={language} />
    </section>}
    {disconnecting && <section className="workspace-card" role="dialog" aria-modal="true" aria-label={t.disconnect}><h2>{t.disconnect}: {label(disconnecting)}</h2><p>{t.confirm}</p><div className="actions"><button autoFocus className="secondary" disabled={pending} onClick={() => setDisconnecting(null)}>{t.cancel}</button><button disabled={pending} onClick={() => { void disconnect(); }}>{t.disconnect}</button></div></section>}
    {data && <ReadOnlyContext.Provider value={readOnly}><AccountContext.Provider value={active ?? undefined}><div hidden={center}><CreatorHome key={active ?? "no-account"} session={session} language={language} realPilot={realPilot} accountId={active ?? undefined} /></div></AccountContext.Provider></ReadOnlyContext.Provider>}
  </>;
}

function AccountAvatar({ account }: { account?: ConnectedAccount }) {
  const [failed, setFailed] = useState(false);
  const localAvatar = account?.avatar_url === `/api/workspace/accounts/${account?.social_account_id}/avatar` ? account.avatar_url : null;
  return localAvatar && !failed ? <Image unoptimized className="social-avatar" src={localAvatar} width={36} height={36} alt="" onError={() => setFailed(true)} /> : <span className="social-avatar social-avatar-fallback" aria-hidden="true">{(account?.username?.replace(/^@/, "") || "IG").slice(0, 2).toUpperCase()}</span>;
}
