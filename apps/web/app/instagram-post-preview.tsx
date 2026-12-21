"use client";

import { useEffect, useRef, useState } from "react";
import type { Language } from "@/lib/i18n";
import { processInstagramEmbeds } from "@/lib/instagram-embed";

const copy = {
  ru: {
    title: "Публикация в Instagram", close: "Закрыть просмотр", original: "Открыть оригинал",
    loading: "Загружаем публикацию из Instagram…",
    unavailable: "Встроенный просмотр недоступен. Откройте оригинал в Instagram.",
    help: "Официальный Instagram Embed. Если автор запретил встраивание, публикация удалена или Instagram ограничил просмотр, используйте оригинал.",
  },
  en: {
    title: "Instagram publication", close: "Close preview", original: "Open original",
    loading: "Loading the publication from Instagram…",
    unavailable: "Embedded preview is unavailable. Open the original on Instagram.",
    help: "Official Instagram Embed. If the author disabled embedding, the post was removed or Instagram restricts viewing, use the original link.",
  },
};

export function InstagramPostPreview({ permalink, language, onClose }: {
  permalink: string; language: Language; onClose: () => void;
}) {
  const t = copy[language], dialog = useRef<HTMLDialogElement>(null), container = useRef<HTMLDivElement>(null);
  const [status, setStatus] = useState<"loading" | "frame" | "unavailable">("loading");
  useEffect(() => {
    const modal = dialog.current!, host = container.current!;
    const previousFocus = document.activeElement;
    modal.showModal();
    // Instagram owns this subtree; React never reconciles SDK-replaced nodes.
    const quote = document.createElement("blockquote");
    quote.className = "instagram-media";
    quote.dataset.instgrmPermalink = permalink;
    quote.dataset.instgrmVersion = "14";
    host.appendChild(quote);
    let active = true;
    const fail = () => {
      if (active) { window.clearTimeout(timeout); setStatus("unavailable"); host.replaceChildren(); observer.disconnect(); }
    };
    const timeout = window.setTimeout(fail, 15000);
    const observer = new MutationObserver(() => {
      const frame = host.querySelector("iframe");
      if (!frame) return;
      frame.title = copy[language].title;
      frame.referrerPolicy = "no-referrer";
      frame.addEventListener("load", () => {
        if (active) { window.clearTimeout(timeout); setStatus("frame"); }
      }, { once: true });
      frame.addEventListener("error", fail, { once: true });
      observer.disconnect();
    });
    observer.observe(host, { childList: true, subtree: true });
    void processInstagramEmbeds().catch(fail);
    return () => {
      active = false; window.clearTimeout(timeout); observer.disconnect(); host.replaceChildren();
      modal.close();
      if (previousFocus instanceof HTMLElement && previousFocus.isConnected) previousFocus.focus();
    };
  }, [permalink, language]);
  return <dialog ref={dialog} className="instagram-preview" aria-labelledby="instagram-preview-title" onCancel={event => { event.preventDefault(); onClose(); }}>
    <div className="instagram-preview-heading"><h3 id="instagram-preview-title">{t.title}</h3><button type="button" className="secondary" onClick={onClose}>{t.close}</button></div>
    <p className="help-copy">{t.help}</p>
    {status !== "frame" && <p role="status">{status === "loading" ? t.loading : t.unavailable}</p>}
    <div ref={container} className="instagram-preview-content" />
    <a className="library-original" href={permalink} target="_blank" rel="noopener noreferrer" referrerPolicy="no-referrer">{t.original} ↗</a>
  </dialog>;
}
