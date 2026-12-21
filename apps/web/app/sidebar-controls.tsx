"use client";
import { cloneElement, useEffect, useId, useRef, useState, type ReactElement } from "react";
import { createPortal } from "react-dom";
import { useSidebar } from "./sidebar-context";

export function SidebarIcon({ name }: { name: "generation" | "statistics" | "trends" | "history" | "trash" | "new" | "language" | "panel" | "brand" }) {
  return <svg className={`sidebar-icon sidebar-icon-${name}`} width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.6" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
    {name === "generation" && <path d="m12 3 2.6 6.4L21 12l-6.4 2.6L12 21l-2.6-6.4L3 12l6.4-2.6ZM20 2v4m-2-2h4" />}
    {name === "statistics" && <path d="M4 20h16M6 16v-5m6 5V4m6 12V8" />}
    {name === "trends" && <path d="m3 17 6-6 4 4 8-10M15 5h6v6" />}
    {name === "history" && <><path d="M3 11a9 9 0 1 1 2.6 7.4M3 5v6h6M12 7v5l3 2" /></>}
    {name === "trash" && <path d="M3 6h18M9 6V3h6v3M5 6l1 15h12l1-15M10 10v7m4-7v7" />}
    {name === "new" && <path d="M12 5v14M5 12h14" />}
    {name === "language" && <><circle cx="12" cy="12" r="9" /><path d="M3 12h18M12 3c5 5 5 13 0 18-5-5-5-13 0-18Z" /></>}
    {name === "panel" && <><rect x="3" y="4" width="18" height="16" rx="3" /><path d="M9 4v16" /></>}
    {name === "brand" && <><path d="m6 19-1-1a4 4 0 0 1 0-5l7-8c2-2 5-2 7-1 1 2 1 5-1 7l-8 8a3 3 0 0 1-4 0Z" fill="currentColor" stroke="none" /><path d="m9 13 5-6" stroke="var(--canvas)" strokeWidth="1.4" /><path d="m4 21 2-2m-3-3 2 2" /></>}
  </svg>;
}

// Render outside the scroll containers so rail tooltips are never clipped.
export function SidebarTooltip({ label, children }: { label: string; children: ReactElement<{ "aria-describedby"?: string }> }) {
  const sidebar = useSidebar(), id = useId(), host = useRef<HTMLSpanElement>(null);
  const [position, setPosition] = useState<{ left: number; top: number } | null>(null);
  const visible = sidebar?.compact && position;
  function show() {
    const rect = host.current?.firstElementChild?.getBoundingClientRect();
    if (rect) setPosition({ left: rect.right + 12, top: Math.max(24, Math.min(window.innerHeight - 24, rect.top + rect.height / 2)) });
  }
  useEffect(() => {
    if (!visible) return;
    const dismiss = () => setPosition(null);
    window.addEventListener("resize", dismiss);
    window.addEventListener("scroll", dismiss, true);
    return () => { window.removeEventListener("resize", dismiss); window.removeEventListener("scroll", dismiss, true); };
  }, [visible]);
  return <span className="sidebar-tooltip-host" ref={host} onMouseEnter={show} onMouseLeave={() => setPosition(null)} onFocus={show} onBlur={() => setPosition(null)} onClick={() => setPosition(null)} onKeyDown={event => { if (event.key === "Escape") setPosition(null); }}>
    {cloneElement(children, { "aria-describedby": [children.props["aria-describedby"], visible ? id : undefined].filter(Boolean).join(" ") || undefined })}
    {visible && createPortal(<span role="tooltip" id={id} className="sidebar-tooltip" style={position}>{label}</span>, document.body)}
  </span>;
}
