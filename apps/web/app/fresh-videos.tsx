"use client";

import { useEffect, useState } from "react";
import type { Language } from "@/lib/i18n";
import { categoryIds, libraryCopy, type Category } from "@/lib/trend-library";
import { trendsApi } from "@/lib/trends";

type Video = { id: string; type: string; permalink: string | null; published_at: string | null; fetched_at: string; like_count: number | null; comments_count: number | null };
export type FreshPage = { status: string; synthetic: boolean; items: Video[]; topics: Record<string, string[]>; hashtags: { hashtag: string; status: string }[]; last_updated_at: string | null; connection: string; warning?: boolean };
const copy = {
  ru: { title: "Свежие видео", intro: "Свежая подборка Instagram по хештегам. VIDEO не подтверждает Reel или популярность публикации.", category: "Тема видео", tag: "Найти хештег в каталоге", search: "Найти", allTags: "Весь набор", cached: "Фильтры работают с сохранённым каталогом. Обновление выполняется отдельно на сервере.", updated: "Последнее обновление", missing: "Нет данных", empty: "В каталоге пока нет видео для этого хештега или темы. Попробуйте другой набор.", error: "Не удалось загрузить каталог.", loading: "Загрузка каталога…", synthetic: "SYNTHETIC · Вымышленные данные для offline-preview", reconnect: "Служебный Instagram: требуется повторное подключение.", disconnected: "Служебное подключение пока не настроено.", warning: "Срок служебного доступа скоро истечёт. Владелец получит предупреждение при проверке подключения.", original: "Открыть оригинал", save: "Сохранить в библиотеку", video: "Видео", placeholder: "Обложка недоступна", published: "Опубликовано", likes: "Лайки", comments: "Комментарии", fetched: "Получено", metrics: "Недоступные показатели не означают ноль. Просмотры, охват и сохранения API этой выборки не предоставляет.", note: "При сохранении добавьте собственную заметку — её можно передать в Generation.", tags: "Набор хештегов" },
  en: { title: "Fresh videos", intro: "Recent Instagram posts by hashtag. VIDEO does not confirm a Reel or a post's popularity.", category: "Video topic", tag: "Find a hashtag in the catalog", search: "Find", allTags: "Whole set", cached: "Filters use the saved catalog. A separate server process refreshes it.", updated: "Last updated", missing: "Unavailable", empty: "No videos cached for this hashtag or topic yet. Try another set.", error: "Could not load the catalog.", loading: "Loading catalog…", synthetic: "SYNTHETIC · Fictional data for offline preview", reconnect: "Service Instagram: reconnection required.", disconnected: "Service connection has not been configured yet.", warning: "Service access expires soon. The owner receives a warning when checking the connection.", original: "Open original", save: "Save to library", video: "Video", placeholder: "Cover unavailable", published: "Published", likes: "Likes", comments: "Comments", fetched: "Fetched", metrics: "Unavailable metrics do not mean zero. This API selection does not provide views, reach or saves.", note: "Add your own note when saving; you can send it to Generation.", tags: "Hashtag set" },
};

export function FreshVideos({ language, writable, onSave }: { language: Language; writable: boolean; onSave: (url: string, category: Category) => void }) {
  const t = copy[language];
  const [category, setCategory] = useState<Category>("study"), [input, setInput] = useState(""), [tag, setTag] = useState("");
  const [page, setPage] = useState<FreshPage | null>(null), [loading, setLoading] = useState(true), [error, setError] = useState(false);
  useEffect(() => {
    const controller = new AbortController();
    const timer = setTimeout(() => {
    setLoading(true); setError(false);
    void trendsApi<FreshPage>(`/fresh-videos?${new URLSearchParams({ category, tag })}`, { signal: controller.signal }).then(value => {
      if (!controller.signal.aborted) setPage(value);
    }).catch(() => { if (!controller.signal.aborted) setError(true); }).finally(() => { if (!controller.signal.aborted) setLoading(false); });
    }, 0);
    return () => { clearTimeout(timer); controller.abort(); };
  }, [category, tag]);
  const date = (value: string | null) => value && Number.isFinite(Date.parse(value)) ? new Date(value).toLocaleString(language === "ru" ? "ru-RU" : "en-GB") : t.missing;
  const metric = (value: number | null) => typeof value === "number" && Number.isSafeInteger(value) && value >= 0 ? value.toLocaleString(language === "ru" ? "ru-RU" : "en-GB") : t.missing;
  return <section className="fresh-videos hashtag-search" aria-labelledby="fresh-title">
    <div className="library-section-heading"><h3 id="fresh-title">{t.title}</h3><span className="fresh-source">Instagram</span></div>
    <p className="help-copy">{t.intro}</p>
    {page?.synthetic && <p className="trends-notice" role="status">{t.synthetic}</p>}
    {page?.connection === "reconnect_required" && <p className="trends-notice" role="status">{t.reconnect}</p>}
    {page?.connection === "not_connected" && <p className="help-copy">{t.disconnected}</p>}
    {page?.warning && <p role="status">{t.warning}</p>}
    <div className="trends-categories" role="group" aria-label={t.category}>{categoryIds.map(id => <button type="button" className="secondary" key={id} aria-pressed={category === id} onClick={() => { setCategory(id); setTag(""); setInput(""); }}>{libraryCopy[language].categories[id]}</button>)}</div>
    <form className="fresh-search library-filters" onSubmit={event => { event.preventDefault(); setTag(input.trim().replace(/^#/, "")); }}><label>{t.tag}<input maxLength={31} pattern="#?[\p{L}\p{N}_]{1,30}" value={input} onChange={event => setInput(event.target.value)} placeholder="#studywithme" /></label><button type="submit">{t.search}</button></form>
    <div className="trends-categories" role="group" aria-label={t.tags}><button type="button" className="secondary" aria-pressed={!tag} onClick={() => { setTag(""); setInput(""); }}>{t.allTags}</button>{(page?.topics?.[category] ?? []).map(name => <button type="button" className="secondary" key={name} aria-pressed={tag === name} onClick={() => { setTag(name); setInput(name); }}>#{name}</button>)}</div>
    <p className="help-copy">{t.cached}</p><p className="help-copy">{t.updated}: {page?.last_updated_at ? <time dateTime={page.last_updated_at}>{date(page.last_updated_at)}</time> : t.missing}</p>
    <p className="help-copy">{t.metrics} {t.note}</p>
    {error ? <p role="alert">{t.error}</p> : loading ? <p role="status">{t.loading}</p> : !page?.items.filter(item => item.type === "video").length ? <div className="state-panel" role="status">{t.empty}</div> : <div className="library-grid">{page.items.filter(item => item.type === "video").map(item => <article className="library-card" key={item.id} data-publication-id={item.id}>
      <div className="fresh-placeholder"><span aria-hidden="true">▷</span><small>{t.placeholder}</small></div>
      <div className="library-card-body"><p className="eyebrow">Instagram{page.synthetic ? " · SYNTHETIC" : ""}</p><h4>{t.video}</h4>
        <p>{t.published}: <time dateTime={item.published_at ?? undefined}>{date(item.published_at)}</time></p>
        <p>{t.likes}: {metric(item.like_count)} · {t.comments}: {metric(item.comments_count)}</p><p className="help-copy">{t.fetched}: {date(item.fetched_at)}</p>
        {item.permalink && <><a className="library-original" href={item.permalink} target="_blank" rel="noopener noreferrer" referrerPolicy="no-referrer">{t.original} ↗</a><button disabled={!writable} onClick={() => onSave(item.permalink!, category)}>{t.save}</button></>}
      </div></article>)}</div>}
  </section>;
}
