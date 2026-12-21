"use client";
import { LegalLinks } from "./legal-confirmation";
import { useCallback, useContext, useEffect, useMemo, useRef, useState, type ReactNode } from "react";
import { SidebarContext } from "./sidebar-context";
import { SidebarIcon, SidebarTooltip } from "./sidebar-controls";
import Link from "next/link";
import Image from "next/image";
import { dictionary, type Language } from "@/lib/i18n";
import { studioCopy } from "@/lib/studio-i18n";
import { TrendsPreviewContext } from "./trends-preview-context";

export function AppShell({ language, authenticated, languageControl, controls, children, creatorNavigation = false }: { language: Language; authenticated: boolean; languageControl: ReactNode; controls: ReactNode; children: ReactNode; creatorNavigation?: boolean }) {
  const t = dictionary(language);
  const trendsPreview = useContext(TrendsPreviewContext);
  const studio = authenticated && creatorNavigation;
  const [collapsed, setCollapsed] = useState(false), [mobileOpen, setMobileOpen] = useState(false);
  const [section, setSection] = useState("studio");
  const [mobile, setMobile] = useState(false);
  const [historyHost, setHistoryHost] = useState<HTMLDivElement | null>(null);
  const [newHost, setNewHost] = useState<HTMLDivElement | null>(null);
  const [trashHost, setTrashHost] = useState<HTMLDivElement | null>(null);
  const [accountHost, setAccountHost] = useState<HTMLDivElement | null>(null);
  const [historyOpen, setHistoryOpen] = useState(false);
  const historyButton = useRef<HTMLButtonElement>(null);
  const compact = collapsed && !mobile;
  const panel = useRef<HTMLElement>(null), menuButton = useRef<HTMLButtonElement>(null);
  const close = useCallback(() => { setMobileOpen(false); }, []);
  const openStudio = useCallback((view: "studio" | "trash" = "studio") => {
    window.history.replaceState(null, "", `#${view}`);
    window.dispatchEvent(new HashChangeEvent("hashchange"));
    setHistoryOpen(false); close();
  }, [close]);
  const sidebar = useMemo(() => ({ compact, accountHost, historyHost, newHost, trashHost, openStudio }), [compact, accountHost, historyHost, newHost, trashHost, openStudio]);
  useEffect(() => {
    if (!historyOpen || !compact) return;
    historyHost?.querySelector<HTMLElement>("h2")?.focus();
    const dismiss = (event: Event) => {
      if ((event.target as Element).closest('[aria-modal="true"]')) return;
      if (!historyHost?.contains(event.target as Node) && !historyButton.current?.contains(event.target as Node)) setHistoryOpen(false);
    };
    const escape = (event: KeyboardEvent) => {
      if ((event.target as Element).closest('[aria-modal="true"]')) return;
      if (event.key === "Escape") { setHistoryOpen(false); historyButton.current?.focus(); }
    };
    document.addEventListener("pointerdown", dismiss);
    document.addEventListener("focusin", dismiss);
    document.addEventListener("keydown", escape);
    return () => { document.removeEventListener("pointerdown", dismiss); document.removeEventListener("focusin", dismiss); document.removeEventListener("keydown", escape); };
  }, [historyOpen, compact, historyHost]);
  useEffect(() => {
    if (!window.matchMedia) return;
    const query = window.matchMedia("(max-width: 1023px)");
    const update = () => { setMobile(query.matches); if (!query.matches) setMobileOpen(false); };
    update(); query.addEventListener("change", update);
    return () => query.removeEventListener("change", update);
  }, []);
  useEffect(() => {
    const update = () => { setSection(window.location.hash === "#statistics" || window.location.hash.startsWith("#reel-") ? "statistics" : trendsPreview && window.location.hash === "#trends" ? "trends" : window.location.hash === "#trash" ? "trash" : "studio"); setHistoryOpen(false); };
    update(); window.addEventListener("hashchange", update);
    return () => window.removeEventListener("hashchange", update);
  }, [trendsPreview]);
  useEffect(() => {
    if (!mobileOpen || !mobile) return;
    const previous = document.body.style.overflow, trigger = menuButton.current;
    document.body.style.overflow = "hidden";
    panel.current?.querySelector<HTMLButtonElement>("button")?.focus();
    return () => {
      document.body.style.overflow = previous;
      // The workspace must lose inert before focus can return to its menu button.
      if (window.matchMedia("(max-width: 1023px)").matches) trigger?.focus();
    };
  }, [mobileOpen, mobile]);
  return <SidebarContext.Provider value={studio ? sidebar : null}><div className={`app-shell${authenticated ? "" : " signed-out"}${studio ? " creator-shell" : ""}${collapsed ? " sidebar-collapsed" : ""}${mobileOpen ? " sidebar-open" : ""}`}>
    <a className="skip-link" href="#workspace">{t.skipToContent}</a>
    {studio && mobileOpen && <button className="sidebar-scrim" aria-label={studioCopy[language].closeMenu} onClick={close} tabIndex={-1} />}
    <aside className="sidebar" ref={panel} inert={studio && mobile && !mobileOpen} role={studio && mobileOpen ? "dialog" : undefined} aria-modal={studio && mobileOpen ? true : undefined} aria-label={t.navigation} onKeyDown={event => {
      if (!mobileOpen) return;
      if (event.key === "Escape") { event.preventDefault(); close(); }
      if (event.key === "Tab") {
        const targets = Array.from(event.currentTarget.querySelectorAll<HTMLElement>('a[href], button:not(:disabled), select, [tabindex="0"]')).filter(item => item.getClientRects().length);
        const first = targets[0], last = targets.at(-1);
        if (event.shiftKey && document.activeElement === first) { event.preventDefault(); last?.focus(); }
        else if (!event.shiftKey && document.activeElement === last) { event.preventDefault(); first?.focus(); }
      }
    }}>
      {studio && <SidebarTooltip label={collapsed ? studioCopy[language].expandSidebar : studioCopy[language].collapseSidebar}><button className="secondary sidebar-toggle" aria-expanded={mobile ? mobileOpen : !collapsed} aria-label={mobile ? studioCopy[language].closeMenu : collapsed ? studioCopy[language].expandSidebar : studioCopy[language].collapseSidebar} onClick={() => { setHistoryOpen(false); if (mobile) close(); else setCollapsed(value => !value); }}>{mobile ? "×" : <SidebarIcon name="panel" />}</button></SidebarTooltip>}
      <Link className="brand" href="/" aria-label={t.product} title={t.product}><span className="brand-mark"><Image src="/silver-bullet-sb-sidebar-transparent.png" width={1203} height={498} sizes="44px" alt="" unoptimized /></span><Image className="brand-wordmark" src="/brand/silver-bullet-wordmark.png" width={2112} height={553} sizes="190px" alt={t.product} /></Link>
      {studio && <div className="sidebar-accounts" ref={setAccountHost} />}
      {studio && <div className="sidebar-new" ref={setNewHost} />}
      <nav aria-label={t.navigation}>{authenticated && creatorNavigation ? <><SidebarTooltip label={studioCopy[language].studio}><a className="nav-link" href="#studio" aria-label={studioCopy[language].studio} aria-current={section === "studio" ? "page" : undefined} onClick={close}><SidebarIcon name="generation" /><span className="sidebar-label">{studioCopy[language].studio}</span></a></SidebarTooltip><SidebarTooltip label={studioCopy[language].statistics}><a className="nav-link" href="#statistics" aria-label={studioCopy[language].statistics} aria-current={section === "statistics" ? "page" : undefined} onClick={close}><SidebarIcon name="statistics" /><span className="sidebar-label">{studioCopy[language].statistics}</span></a></SidebarTooltip>{trendsPreview && <SidebarTooltip label={language === "ru" ? "Тренды" : "Trends"}><a className="nav-link" href="#trends" aria-label={language === "ru" ? "Тренды" : "Trends"} aria-current={section === "trends" ? "page" : undefined} onClick={close}><SidebarIcon name="trends" /><span className="sidebar-label">{language === "ru" ? "Тренды" : "Trends"}</span></a></SidebarTooltip>}{compact && <SidebarTooltip label={studioCopy[language].history}><button ref={historyButton} className="secondary sidebar-history-toggle" aria-label={studioCopy[language].history} aria-expanded={historyOpen} aria-controls="sidebar-history" onClick={() => setHistoryOpen(value => !value)}><SidebarIcon name="history" /></button></SidebarTooltip>}</> : <Link className="nav-link" href="/" aria-current="page"><span aria-hidden="true">⌂</span>{t.home}</Link>}</nav>
      {studio ? <><div id="sidebar-history" className={`sidebar-history-slot${historyOpen ? " history-open" : ""}`} ref={setHistoryHost} /> <div className="sidebar-bottom"><div ref={setTrashHost} /><div className="sidebar-preferences">{languageControl}{controls}</div></div></> : <p className="sidebar-note">{t.productDescription}</p>}
    </aside>
    {!studio && <div className="shell-preferences">{languageControl}</div>}
    <div className="workspace-shell" inert={studio && mobile && mobileOpen}>
      <header className="app-header">
        {studio && <button ref={menuButton} className="secondary mobile-menu-toggle" aria-label={studioCopy[language].openMenu} aria-expanded={mobileOpen} onClick={() => setMobileOpen(true)}>☰</button>}
        <Link className="brand mobile-brand" href="/" aria-label={t.product}><Image className="brand-wordmark" src="/brand/silver-bullet-wordmark.png" width={2112} height={553} sizes="180px" alt={t.product} /></Link>
        {!studio && <div className="account-controls">{controls}</div>}
      </header>
      <main id="workspace" tabIndex={-1}>
        <div className="page-heading">{authenticated ? <h1>Silver Bullet</h1> : <><Image className="sign-in-wordmark" src="/brand/silver-bullet-wordmark.png" width={2112} height={553} sizes="(max-width: 767px) 260px, 400px" alt={t.product} preload /><h1 className="visually-hidden">{t.product}</h1></>}</div>
        {children}
        <footer className="workspace-footer"><span>{t.productDescription}</span><LegalLinks language={language} /></footer>
      </main>
    </div>
  </div></SidebarContext.Provider>;
}
