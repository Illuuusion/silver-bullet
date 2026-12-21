"use client";

import { useEffect, useRef, useState } from "react";
import type { Language } from "@/lib/i18n";
import { trendsApi } from "@/lib/trends";
import { instagramPostPermalink } from "@/lib/instagram-embed";
import { InstagramPostPreview } from "./instagram-post-preview";

type Video = {
  id: string; type: string; permalink: string | null; published_at: string | null;
  caption?: string | null; cover?: string | null; like_count: number | null;
  comments_count: number | null; fetched_at: string;
};
export type VideoSearchResult = {
  status: string; synthetic: boolean; can_search: boolean; items: Video[];
  fetched_at?: string; cache_hit?: boolean;
};
const copy = {
  ru: {
    title: "Поиск свежих Instagram-видео", tag: "Хештег", find: "Найти", pending: "Поиск…",
    help: "Только по нажатию кнопки: до 20 видео из recent_media, примерно за последние 24 часа. Это не рейтинг популярности; VIDEO не подтверждает Reel.",
    quota: "Не более 30 уникальных хештегов за скользящие 7 дней. Повторная выдача берётся из кэша 15 минут. Meta учитывает и запросы этого аккаунта вне Silver Bullet.",
    blocked: "Поиск пока выключен: не подтверждён допуск Instagram Public Content Access или применимое разрешение Development-теста для этого сценария показа команде. Ручная библиотека доступна.",
    operator: "Поиск доступен только подтверждённому оператору служебного приложения. Вашему аккаунту допуск не выдан. Ручная библиотека доступна.",
    team: "Поиск доступен только допущенным участникам команды.", disabled: "Ручной поиск пока не включён оператором.",
    reconnect: "Служебный Instagram требует подключения или новой проверки доступа оператором.",
    permission: "Meta отказала в разрешении. Оператору нужно проверить Public Content Access и permissions приложения. Автоматических повторов нет.",
    rate: "Достигнут лимит запросов. Поиск остановлен; автоматических повторов нет.",
    quotaLimit: "Достигнут лимит 30 уникальных хештегов за 7 дней. Дождитесь освобождения квоты.",
    busy: "Другой служебный запрос ещё выполняется. Повторите вручную позже.",
    failed: "Поиск не завершён. Автоматических повторов нет.", empty: "Свежих VIDEO для этого хештега в ответе нет.",
    synthetic: "OFFLINE · SYNTHETIC: вымышленные ответы, без запросов Meta.",
    ready: "Введите один хештег и нажмите «Найти».", cached: "Из кэша", fetched: "Получено",
    video: "Видео", cover: "Обложка недоступна", caption: "Подпись недоступна", missing: "Нет данных",
    likes: "Лайки", comments: "Комментарии", published: "Опубликовано", original: "Открыть оригинал",
    save: "Сохранить в библиотеку", note: "Добавьте свою заметку при сохранении. Её можно использовать для Generation; подпись публикации туда автоматически не переносится.",
    metrics: "Показываем только полученные публичные показатели. Отсутствующие данные не равны нулю; просмотры и охват не предполагаются.",
    readOnly: "Поиск недоступен в режиме чтения.",
    preview: "Просмотреть публикацию", previewHelp: "Просмотр загрузит публикацию напрямую из Instagram. Доступность зависит от настроек автора и Instagram.",
    more: "Полная подпись", placeholder: "Кадр видео недоступен",
  },
  en: {
    title: "Find recent Instagram videos", tag: "Hashtag", find: "Find", pending: "Searching…",
    help: "Only on button press: up to 20 videos from recent_media, covering approximately the last 24 hours. This is not a popularity ranking; VIDEO does not confirm a Reel.",
    quota: "At most 30 unique hashtags in a rolling seven days. Results are cached for 15 minutes. Meta also counts this account's requests outside Silver Bullet.",
    blocked: "Search is disabled: Instagram Public Content Access or applicable Development testing access for this team display use case has not been confirmed. The manual library is available.",
    operator: "Search is restricted to the confirmed service app operator. Your account has no search access. The manual library is available.",
    team: "Search is restricted to approved team participants.", disabled: "The operator has not enabled manual search yet.",
    reconnect: "Service Instagram needs connection or a new operator access check.",
    permission: "Meta denied permission. The operator must check Public Content Access and app permissions. No automatic retries.",
    rate: "Request limit reached. Search stopped; no automatic retries.",
    quotaLimit: "30 unique hashtags per seven days reached. Wait for quota to become available.",
    busy: "Another service request is running. Try again manually later.",
    failed: "Search did not finish. No automatic retries.", empty: "No recent VIDEO posts in the response for this hashtag.",
    synthetic: "OFFLINE · SYNTHETIC: fictional responses, no Meta requests.",
    ready: "Enter one hashtag and select Find.", cached: "Cached", fetched: "Fetched",
    video: "Video", cover: "Cover unavailable", caption: "Caption unavailable", missing: "Unavailable",
    likes: "Likes", comments: "Comments", published: "Published", original: "Open original",
    save: "Save to library", note: "Add your own note when saving. You can use it for Generation; the publication caption is not copied automatically.",
    metrics: "Only returned public metrics are shown. Missing data does not mean zero; views and reach are not assumed.",
    readOnly: "Search is unavailable in read-only mode.",
    preview: "Preview publication", previewHelp: "Preview loads the post directly from Instagram. Availability depends on the author’s settings and Instagram.",
    more: "Full caption", placeholder: "Video frame unavailable",
  },
};

export function InstagramVideoSearch({ language, csrf, writable, onSave }: {
  language: Language; csrf: string; writable: boolean; onSave: (url: string) => void;
}) {
  const t = copy[language];
  const [tag, setTag] = useState("study"), [result, setResult] = useState<VideoSearchResult | null>(null);
  const [pending, setPending] = useState(false), [error, setError] = useState(false);
  const [preview, setPreview] = useState<string | null>(null);
  const locked = useRef(false), mounted = useRef(true);
  useEffect(() => {
    mounted.current = true;
    const controller = new AbortController();
    void trendsApi<VideoSearchResult>("/instagram-search", { signal: controller.signal }).then(value => {
      if (!controller.signal.aborted) setResult(value);
    }).catch(() => { if (!controller.signal.aborted) setError(true); });
    return () => { mounted.current = false; controller.abort(); };
  }, []);
  async function search() {
    if (locked.current || !writable || !result?.can_search) return;
    locked.current = true; setPending(true); setError(false); setPreview(null);
    try {
      const value = await trendsApi<VideoSearchResult>("/instagram-search", { csrf, body: { hashtag: tag, confirm: true } });
      if (mounted.current) setResult(value);
    } catch { if (mounted.current) { setResult(value => value ? { ...value, items: [] } : null); setError(true); } }
    finally { locked.current = false; if (mounted.current) setPending(false); }
  }
  const statuses: Record<string, string> = {
    public_content_disabled: t.blocked, operator_only: t.operator, team_only: t.team, manual_search_disabled: t.disabled,
    not_connected: t.reconnect, reconnect_required: t.reconnect, token_expired: t.reconnect,
    access_revoked: t.reconnect, vault_unavailable: t.reconnect, permissions_denied: t.permission,
    rate_limit: t.rate, meta_rate_limit: t.rate, hashtag_limit: t.quotaLimit,
    operation_in_progress: t.busy, refresh_in_progress: t.busy, read_only: t.readOnly,
    ready: t.ready, empty: t.empty, hashtag_not_found: t.empty,
  };
  const visible = [...new Map((result?.items ?? []).filter(item => item.type === "video").map(item => [item.id, item])).values()].slice(0, 20);
  const date = (value: string | null) => value && Number.isFinite(Date.parse(value)) ? new Date(value).toLocaleString(language === "ru" ? "ru-RU" : "en-GB") : t.missing;
  const metric = (value: number | null) => typeof value === "number" && Number.isSafeInteger(value) && value >= 0 ? value.toLocaleString(language === "ru" ? "ru-RU" : "en-GB") : t.missing;
  return <section className="hashtag-search" aria-labelledby="video-search-title">
    <h3 id="video-search-title">{t.title}</h3><p className="help-copy">{t.help}</p>
    <form onSubmit={event => { event.preventDefault(); void search(); }} className="library-filters">
      <label>{t.tag}<input required maxLength={31} pattern="#?[\p{L}\p{N}_]{1,30}" value={tag} onChange={event => setTag(event.target.value)} /></label>
      <button type="submit" disabled={pending || !writable || !result?.can_search}>{pending ? t.pending : t.find}</button>
    </form>
    {result?.synthetic && <p className="trends-notice" role="status">{t.synthetic}</p>}
    {error ? <p role="alert">{t.failed}</p> : result && result.status !== "ok" && <p role="status">{statuses[result.status] ?? t.failed}</p>}
    <p className="help-copy">{t.quota}</p><p className="help-copy">{t.metrics}</p><p className="help-copy">{t.note}</p>
    {result?.fetched_at && <p className="help-copy">{t.fetched}: {date(result.fetched_at)}{result.cache_hit ? ` · ${t.cached}` : ""}</p>}
    <div className="library-grid">{visible.map(item => <article className="library-card" key={item.id} data-publication-id={item.id}>
      <div className="fresh-placeholder hashtag-video-placeholder"><span aria-hidden="true">▷</span><small>{t.cover}</small><small>{t.placeholder}</small></div>
      <div className="library-card-body"><p className="eyebrow">Instagram{result?.synthetic ? " · SYNTHETIC" : ""}</p><h4>{t.video}</h4>
        <p>{t.published}: <time dateTime={item.published_at ?? undefined}>{date(item.published_at)}</time></p>
        <p className="library-description hashtag-caption">{item.caption ? item.caption.slice(0, 280) + (item.caption.length > 280 ? "…" : "") : t.caption}</p>
        {item.caption && item.caption.length > 280 && <details className="hashtag-full-caption"><summary>{t.more}</summary><p className="library-description">{item.caption}</p></details>}
        <p>{t.likes}: {metric(item.like_count)} · {t.comments}: {metric(item.comments_count)}</p>
        {!result?.synthetic && result?.can_search && instagramPostPermalink(item.permalink) && <><button type="button" className="secondary" onClick={() => setPreview(instagramPostPermalink(item.permalink))}>{t.preview}</button><p className="help-copy">{t.previewHelp}</p></>}
        {item.permalink && <><a className="library-original" href={item.permalink} target="_blank" rel="noopener noreferrer" referrerPolicy="no-referrer">{t.original} ↗</a><button disabled={!writable} onClick={() => onSave(item.permalink!)}>{t.save}</button></>}
      </div></article>)}</div>
    {preview && result?.can_search && <InstagramPostPreview key={`${preview}:${language}`} permalink={preview} language={language} onClose={() => setPreview(null)} />}
  </section>;
}
