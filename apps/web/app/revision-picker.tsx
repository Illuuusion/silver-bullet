"use client";
import { useEffect, useId, useRef, useState, type KeyboardEvent } from "react";
import type { Language } from "@/lib/i18n";
import type { Revision } from "@/lib/studio";
import { studioCopy } from "@/lib/studio-i18n";

export function RevisionPicker({ revisions, selected, language, onChange }: { revisions: Revision[]; selected: Revision; language: Language; onChange: (id: string) => void }) {
  const id = useId(), root = useRef<HTMLDivElement>(null);
  const [open, setOpen] = useState(false), [activeId, setActiveId] = useState(selected.id);
  const search = useRef({ text: "", time: 0 });
  const active = Math.max(0, revisions.findIndex(item => item.id === activeId));
  const t = studioCopy[language];
  useEffect(() => {
    if (!open) return;
    function outside(event: PointerEvent) {
      if (!root.current?.contains(event.target as Node)) setOpen(false);
    }
    document.addEventListener("pointerdown", outside);
    return () => document.removeEventListener("pointerdown", outside);
  }, [open]);
  useEffect(() => {
    if (open) document.getElementById(`${id}-${activeId}`)?.scrollIntoView?.({ block: "nearest" });
  }, [open, activeId, id]);
  function expand() { setActiveId(selected.id); search.current.text = ""; setOpen(true); }
  function choose(item: Revision) { onChange(item.id); setOpen(false); }
  function keyboard(event: KeyboardEvent<HTMLButtonElement>) {
    if (event.key === "Escape") { if (open) { event.preventDefault(); event.stopPropagation(); setOpen(false); } return; }
    if (event.key === "Tab") { setOpen(false); return; }
    if (["ArrowDown", "ArrowUp", "Home", "End"].includes(event.key)) {
      event.preventDefault();
      const current = open ? active : Math.max(0, revisions.findIndex(item => item.id === selected.id));
      const index = event.key === "Home" ? 0 : event.key === "End" ? revisions.length - 1 : open ? Math.max(0, Math.min(revisions.length - 1, current + (event.key === "ArrowDown" ? 1 : -1))) : current;
      setActiveId(revisions[index].id); setOpen(true); return;
    }
    if (event.key === "Enter" || event.key === " ") {
      event.preventDefault(); if (open) choose(revisions[active]); else expand(); return;
    }
    if (event.key.length === 1 && !event.ctrlKey && !event.metaKey && !event.altKey) {
      event.preventDefault();
      const now = Date.now();
      search.current = { text: (now - search.current.time < 700 ? search.current.text : "") + event.key.toLocaleLowerCase(language), time: now };
      const match = revisions.find(item => item.script.title.toLocaleLowerCase(language).startsWith(search.current.text) || `v${item.version}`.startsWith(search.current.text));
      if (match) setActiveId(match.id);
      setOpen(true);
    }
  }
  function date(item: Revision) {
    if (!item.created_at || !Number.isFinite(Date.parse(item.created_at))) return null;
    return <time dateTime={item.created_at}>{new Intl.DateTimeFormat(language === "ru" ? "ru-RU" : "en-GB", { day: "numeric", month: "short", hour: "2-digit", minute: "2-digit" }).format(new Date(item.created_at))}</time>;
  }
  return <div className="revision-picker" ref={root} onBlur={event => { if (!event.currentTarget.contains(event.relatedTarget as Node | null)) setOpen(false); }}>
    <span className="revision-label" id={`${id}-label`}>{t.version}</span>
    <button type="button" className="revision-trigger" role="combobox" aria-labelledby={`${id}-label`} aria-describedby={`${id}-value`} aria-haspopup="listbox" aria-expanded={open} aria-controls={`${id}-list`} aria-activedescendant={open ? `${id}-${revisions[active].id}` : undefined} onKeyDown={keyboard} onClick={() => { if (open) setOpen(false); else expand(); }}>
      <span className="revision-number">v{selected.version}</span><span className="revision-summary" id={`${id}-value`}><span className="revision-title" title={selected.script.title}>{selected.script.title}</span>{date(selected)}</span>
      <svg className="revision-chevron" data-open={open} viewBox="0 0 20 20" fill="none" aria-hidden="true"><path d="m6 8 4 4 4-4" stroke="currentColor" strokeWidth="1.5" strokeLinecap="round" strokeLinejoin="round" /></svg>
    </button>
    <div className="revision-popover" data-open={open} inert={!open} aria-hidden={!open}>
      <div role="listbox" id={`${id}-list`} aria-labelledby={`${id}-label`} className="revision-list">
        {revisions.map(item => <div key={item.id} id={`${id}-${item.id}`} role="option" aria-selected={item.id === selected.id} className="revision-option" data-active={activeId === item.id} onPointerMove={() => setActiveId(item.id)} onPointerDown={event => event.preventDefault()} onClick={() => choose(item)}>
          <span className="revision-number">v{item.version}</span><span className="revision-summary"><span className="revision-title" title={item.script.title}>{item.script.title}</span>{date(item)}</span>
          <svg className="revision-check" viewBox="0 0 20 20" fill="none" aria-hidden="true"><path d="m5 10 3 3 7-7" stroke="currentColor" strokeWidth="1.5" strokeLinecap="round" strokeLinejoin="round" /></svg>
        </div>)}
      </div>
    </div>
  </div>;
}
