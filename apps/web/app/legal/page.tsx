"use client";

import { useEffect, useState } from "react";
import Link from "next/link";
import { authApi } from "@/lib/auth";
import { legalCatalog, type LegalDocument } from "@/lib/legal";
import { useLanguage } from "@/lib/use-language";

export default function LegalPage() {
  const [language, changeLanguage] = useLanguage();
  const [document, setDocument] = useState<LegalDocument | null>(null);
  const [failed, setFailed] = useState(false);
  const [retry, setRetry] = useState(0);
  useEffect(() => {
    let active = true;
    const query = new URLSearchParams(window.location.search);
    const id = window.location.pathname === "/legal/privacy" ? "privacy-policy" : window.location.pathname === "/legal/terms" ? "user-agreement" : query.get("document") ?? "user-agreement", version = query.get("version"), lang = query.get("language") ?? "ru";
    const promise = version
      ? authApi<LegalDocument>(`legal/documents/${encodeURIComponent(id)}/${encodeURIComponent(version)}/${encodeURIComponent(lang)}`)
      : legalCatalog().then(catalog => catalog.documents.find(d => d.document_id === id && d.language === "ru") ?? null);
    void promise.then(value => { if (active) { setDocument(value); setFailed(!value); } }).catch(() => { if (active) setFailed(true); });
    return () => { active = false; };
  }, [retry]);
  const ru = language === "ru";
  return <main className="legal-page"><nav><Link href="/" prefetch={false}>Silver Bullet</Link><label>{ru ? "Язык интерфейса" : "Interface language"}<select value={language} onChange={e => changeLanguage(e.target.value as "ru" | "en")}><option value="ru">RU</option><option value="en">EN</option></select></label></nav>
    {failed ? <div role="alert"><p>{ru ? "Документ недоступен." : "Document unavailable."}</p><button onClick={() => { setFailed(false); setRetry(v => v + 1); }}>{ru ? "Повторить" : "Retry"}</button></div> : document ? <>
      <h1>{document.kind === "privacy" ? (ru ? "Политика обработки персональных данных" : "Privacy policy") : (ru ? "Пользовательское соглашение" : "User agreement")}</h1><p>{document.status === "draft" ? (ru ? "Черновик для согласования — не действует" : "Draft for review — not effective") : document.status === "retired" ? (ru ? "Архивная редакция" : "Archived version") : (ru ? "Действующая редакция" : "Effective version")}</p>
      <p className="legal-version">{document.version} · {document.language.toUpperCase()} · {document.effective_at ?? (ru ? "Дата вступления в силу не назначена" : "Effective date not assigned")}</p>
      {!ru && document.language === "ru" && <p>The legal text below is in Russian.</p>}
      <nav className="legal-document-nav"><Link href="/legal/terms">{ru ? "Соглашение" : "User agreement"}</Link><Link href="/legal/privacy">{ru ? "Политика" : "Privacy policy"}</Link><Link href="/">{ru ? "Вернуться к входу" : "Back to sign in"}</Link></nav><article lang={document.language} className="legal-content">{document.content.split(/\n\n+/).map((block, index) => /^# /.test(block) ? null : block.startsWith("[DRAFT]") ? <aside className="legal-draft-note" key={index}>{block.split("\n").filter(line => !line.startsWith("document_id:") && !line.startsWith("Дата вступления в силу:")).join("\n").replace("[DRAFT] ", "")}</aside> : /^#{2,3} /.test(block) ? <h2 key={index}>{block.replace(/^#{2,3} /, "")}</h2> : <p key={index}>{block}</p>)}</article>
      <details><summary>{ru ? "Проверка содержимого" : "Content verification"}</summary><p>SHA-256 (UTF-8): <code>{document.sha256}</code></p></details>
    </> : <p role="status">{ru ? "Загрузка…" : "Loading…"}</p>}
  </main>;
}
