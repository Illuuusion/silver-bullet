"use client";
import { useReadOnly, useSocialAccount } from "./account-context";
import Image from "next/image";
import { useEffect, useState, type ReactNode } from "react";
import type { Language } from "@/lib/i18n";

export function reelTitle(caption: string | null | undefined, published: string | null, language: Language) {
  if (caption?.trim()) return caption.trim();
  const date = published && !Number.isNaN(Date.parse(published)) ? new Date(published).toLocaleDateString(language, { day: "numeric", month: "long", year: "numeric" }) : null;
  return date ? `${language === "ru" ? "Reel от" : "Reel from"} ${date}` : (language === "ru" ? "Reel без даты" : "Undated Reel");
}
export function safeReelPermalink(value?: string | null): string | null {
  try {
    const url = new URL(value ?? "");
    return url.protocol === "https:" && ["www.instagram.com", "instagram.com"].includes(url.host) && !url.username && !url.password && !url.search && !url.hash && /^\/(reel|p)\/[A-Za-z0-9_-]+\/?$/.test(url.pathname) ? url.href : null;
  } catch { return null; }
}
export function ReelCard({ id, caption, published, language, permalink, children }: { id?: string; caption?: string | null; published: string | null; language: Language; permalink?: string | null; children?: ReactNode }) {
  const account = useSocialAccount();
  const readOnly = useReadOnly();
  const [failed, setFailed] = useState(false), [attempt, setAttempt] = useState(0);
  // A bounded read retry lets previews arrive before the full analysis finishes.
  useEffect(() => {
    if (readOnly || !failed || attempt >= 12) return;
    const timer = setTimeout(() => { setAttempt(value => value + 1); setFailed(false); }, 10000);
    return () => clearTimeout(timer);
  }, [failed, attempt, readOnly]);
  const title = reelTitle(caption, published, language), link = safeReelPermalink(permalink);
  const validId = id && /^[0-9a-f-]{36}$/.test(id);
  return <div className="reel-card">
    <div className="reel-cover">
      {validId && !failed ? <Image unoptimized key={attempt} src={`/api/workspace/content/${id}/thumbnail${account ? `?account=${account}` : ""}`} width={90} height={160} loading="lazy" alt="" onError={() => setFailed(true)} /> : <span aria-label={language === "ru" ? "Обложка недоступна" : "Cover unavailable"}>▶</span>}
    </div>
    <div className="reel-details"><p className="reel-title">{title}</p>{published && <time dateTime={published}>{new Date(published).toLocaleDateString(language)}</time>}{children}{!readOnly && link && <a href={link} target="_blank" rel="noopener noreferrer">{language === "ru" ? "Открыть в Instagram" : "Open in Instagram"}</a>}</div>
  </div>;
}
