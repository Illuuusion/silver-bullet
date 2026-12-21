"use client";

import { useEffect, useRef, useState } from "react";
import type { Language } from "@/lib/i18n";
import { trendsApi } from "@/lib/trends";

type Publication = {
  id: string; type: "image" | "video" | "carousel" | "unknown"; permalink: string | null;
  published_at: string | null; timestamp_status?: string; returned_fields?: string[]; caption: string | null; like_count: number | null;
  comments_count: number | null; cover: string | null; fetched_at: string; source: string;
};
type Result = {
  status: string; synthetic?: boolean; fetched_at?: string; cache_hit?: boolean;
  requests_sent?: number; error?: { http_status: number; code: number | null; subcode: number | null };
  items: { popular: Publication[]; recent: Publication[] };
};
const copy = {
  ru: {
    title: "Поиск Instagram по хештегу", tag: "Хештег", search: "Запустить поиск", loading: "Поиск…",
    format: "Тип публикации", all: "Все", videos: "Видео", images: "Изображения и карусели",
    videoFirst: "Видео в первую очередь", videoFirstHelp: "Видео показаны первыми. Внутри каждой группы сохранён порядок Instagram; это не рейтинг Reels.",
    summary: "Видео в выборке", shown: "Показано", noVideos: "В этой популярной выборке видео нет. Свежие публикации доступны в отдельном режиме.",
    filteredEmpty: "В этой выборке нет публикаций выбранного типа.", missingDate: "Дата недоступна: timestamp получен, но не нормализован.", futureDate: "Дата источника позже времени получения; требует проверки.",
    metricsHelp: "Нет данных означает недоступный показатель, а не ноль. Просмотры, охват, сохранения и подтверждение Reel в этой выдаче недоступны.",
    popular: "Популярные", recent: "Свежие", popularHelp: "top_media — публикации, отобранные Instagram. Порядок не доказывает рост.",
    recentHelp: "recent_media — свежая выборка Instagram. Дата указана, только если её вернул API.",
    help: "Отдельная проба владельца: только #study, до 10 публикаций в каждом режиме. Поиск запускается кнопкой; автоматического сбора нет.",
    synthetic: "SYNTHETIC · Вымышленные ответы для offline-preview. Внешние запросы не выполняются.",
    live: "Instagram API · Реальные данные. Изображения и видео не загружаются; используйте ссылку на оригинал.",
    save: "Сохранить идею", original: "Открыть оригинал", missing: "Нет данных", fetched: "Получено", cache: "Из кэша",
    empty: "В этом режиме публикаций нет.", failed: "Запрос не завершён. Автоматических повторов нет.",
    types: { image: "Изображение", video: "Видео · Reel не подтверждён", carousel: "Карусель", unknown: "Тип неизвестен" },
    likes: "Лайки", comments: "Комментарии", date: "Публикация", diagnostics: "Диагностика владельца", idle: "Поиск ещё не запускался.",
  },
  en: {
    title: "Instagram hashtag search", tag: "Hashtag", search: "Run search", loading: "Searching…",
    format: "Post type", all: "All", videos: "Videos", images: "Images and carousels",
    videoFirst: "Video first", videoFirstHelp: "Videos appear first. Instagram order is preserved within each group; this is not a Reels ranking.",
    summary: "Videos in selection", shown: "Shown", noVideos: "There are no videos in this popular selection. Recent posts are available in their separate mode.",
    filteredEmpty: "No posts of this type in this selection.", missingDate: "Date unavailable: timestamp was returned but could not be normalized.", futureDate: "Source date is later than fetch time; verification needed.",
    metricsHelp: "Unavailable means a missing metric, not zero. Views, reach, saves and Reel confirmation are unavailable in this selection.",
    popular: "Popular", recent: "Recent", popularHelp: "top_media — selected by Instagram. This order does not establish growth.",
    recentHelp: "recent_media — Instagram's recent selection. Dates appear only when returned by the API.",
    help: "Separate owner probe: #study only, up to 10 posts per mode. Use the button to search; no background collection.",
    synthetic: "SYNTHETIC · Fictional offline-preview responses. No external requests are made.",
    live: "Instagram API · Real data. Images and videos are not loaded; use the original link.",
    save: "Save idea", original: "Open original", missing: "Unavailable", fetched: "Fetched", cache: "Cached",
    empty: "No posts in this mode.", failed: "The request did not finish. No automatic retries.",
    types: { image: "Image", video: "Video · Reel unconfirmed", carousel: "Carousel", unknown: "Unknown type" },
    likes: "Likes", comments: "Comments", date: "Published", diagnostics: "Owner diagnostics", idle: "Search has not been run.",
  },
};
const statuses: Record<string, [string, string]> = {
  disabled: ["Live API выключен. Отдельный тестовый доступ не настроен.", "Live API is disabled. Separate test access is not configured."],
  missing_credentials: ["Не выполнен — отсутствуют credentials. Владелец должен вручную получить отдельный Facebook User Access Token и IG User ID по инструкции в отчёте.", "Not run — missing credentials. Obtain a separate Facebook User Access Token and IG User ID using the audit instructions."],
  invalid_credentials: ["Закрытый файл credentials отсутствует или некорректен. Токен в интерфейс не передаётся.", "The private credentials file is missing or invalid. Tokens never reach this interface."],
  ready_for_probe: ["Готова ограниченная проба. Разрешения и доступ Meta ещё не подтверждены.", "Ready for a bounded probe. Meta permissions and access are not yet verified."],
  owner_only: ["Поиск доступен только владельцу preview.", "Search is restricted to the preview owner."],
  permissions_denied: ["Meta отклонила запрос из-за разрешений. Проверьте Instagram Public Content Access и разрешения приложения. Обходов и повторов нет.", "Meta rejected permissions. Check Instagram Public Content Access and app permissions. No bypass or retry."],
  credentials_rejected: ["Meta отклонила тестовый токен.", "Meta rejected the test token."],
  meta_rejected: ["Meta отклонила запрос; числовая ошибка ниже.", "Meta rejected the request; numeric diagnostics below."],
  invalid_request: ["Meta отклонила параметры или поле. Дополнительных запросов полей нет.", "Meta rejected a parameter or field. No additional field requests."],
  meta_rate_limit: ["Достигнут лимит Meta. Поиск остановлен.", "Meta rate limit reached. Search stopped."],
  probe_exhausted: ["Проба уже израсходована. Для нового live-запуска требуется отдельное решение владельца.", "The probe has already been consumed. A new live run requires a separate owner decision."],
  rate_limit: ["Локальный лимит запросов достигнут. Проба не повторяется автоматически.", "Local request limit reached. The probe never repeats automatically."],
  hashtag_limit: ["Лимит 30 уникальных хештегов за 7 дней достигнут. Внешние запросы этого IG-аккаунта тоже учитываются Meta.", "30 unique hashtags per seven days reached. Meta also counts external use of this IG account."],
  probe_study_only: ["В этой live-пробе разрешён только #study.", "Only #study is authorized for this live probe."],
  hashtag_not_found: ["Meta не вернула ID хештега.", "Meta returned no hashtag ID."],
  invalid_response: ["Ответ Meta не соответствует ожидаемому формату.", "Unexpected Meta response format."],
  transport_error: ["Сбой связи с Meta. Повторов нет, резерв запросов сохранён.", "Meta transport failed. No retry; the request reservation remains spent."],
  ok: ["Выдача получена. Неизвестные показатели не подставляются.", "Results received. Missing metrics remain unavailable."],
  empty: ["Meta вернула пустую выдачу.", "Meta returned no results."],
  synthetic: ["Работает offline-preview на synthetic-ответах.", "Offline-preview uses synthetic responses."],
};

export function InstagramHashtagSearch({ language, csrf, writable, onSave }: {
  language: Language; csrf: string; writable: boolean; onSave: (url: string) => void;
}) {
  const t = copy[language], index = language === "ru" ? 0 : 1;
  const [tag, setTag] = useState("study"), [mode, setMode] = useState<"popular" | "recent">("popular");
  const [format, setFormat] = useState<"all" | "video" | "images">("all");
  const [videoFirst, setVideoFirst] = useState(true);
  const [result, setResult] = useState<Result | null>(null), [pending, setPending] = useState(false);
  const [error, setError] = useState(false), [searched, setSearched] = useState(false);
  const locked = useRef(false), mounted = useRef(true);
  useEffect(() => {
    mounted.current = true;
    const controller = new AbortController();
    void trendsApi<Result>("/instagram-hashtags", { signal: controller.signal }).then(value => {
      if (!controller.signal.aborted) {
        setResult(value);
        if (value.cache_hit) setSearched(true);
      }
    }).catch(() => { if (!controller.signal.aborted) setError(true); });
    return () => { mounted.current = false; controller.abort(); };
  }, []);
  async function search() {
    if (locked.current) return;
    locked.current = true; setPending(true); setError(false);
    try {
      const value = await trendsApi<Result>("/instagram-hashtags/search", { csrf, body: { hashtag: tag, confirm: true } });
      if (mounted.current) { setResult(value); setSearched(true); }
    } catch { if (mounted.current) setError(true); }
    finally { locked.current = false; if (mounted.current) setPending(false); }
  }
  const allowed = writable && ["synthetic", "ready_for_probe", "ok", "empty"].includes(result?.status ?? "");
  const selection = result?.items[mode] ?? [];
  const filtered = selection.filter(item => format === "all" || (format === "video" ? item.type === "video" : item.type === "image" || item.type === "carousel"));
  // A stable partition of the selected edge only; never substitute recent for popular.
  const visible = videoFirst ? [...filtered.filter(item => item.type === "video"), ...filtered.filter(item => item.type !== "video")] : filtered;
  const videoCount = (items: Publication[] = []) => items.filter(item => item.type === "video").length;
  const date = (value: string | null) => value && Number.isFinite(Date.parse(value)) ? new Date(value).toLocaleString(language === "ru" ? "ru-RU" : "en-GB") : null;
  const metric = (value: number | null) => typeof value === "number" && Number.isSafeInteger(value) && value >= 0 ? value.toLocaleString(language === "ru" ? "ru-RU" : "en-GB") : t.missing;
  return <section className="hashtag-search" aria-labelledby="hashtag-title">
    <h3 id="hashtag-title">{t.title}</h3><p className="help-copy">{t.help}</p>
    {result?.synthetic && <p className="trends-notice" role="status">{t.synthetic}</p>}
    {searched && result?.synthetic === false && <p className="trends-notice" role="status">{t.live}</p>}
    <form onSubmit={event => { event.preventDefault(); void search(); }}>
      <div className="library-filters"><label>{t.tag}<input required maxLength={31} value={tag} onChange={event => setTag(event.target.value)} placeholder="study" /></label><button disabled={!allowed || pending} type="submit">{pending ? t.loading : t.search}</button></div>
    </form>
    <div className="actions" role="group" aria-label={t.title}>
      <button className="secondary" aria-pressed={mode === "popular"} onClick={() => setMode("popular")}>{t.popular}</button>
      <button className="secondary" aria-pressed={mode === "recent"} onClick={() => setMode("recent")}>{t.recent}</button>
    </div><p className="help-copy">{mode === "popular" ? t.popularHelp : t.recentHelp}</p>
    <div className="hashtag-filters">
      <div className="trends-categories" role="group" aria-label={t.format}>
        {(["all", "video", "images"] as const).map(value => <button type="button" key={value} className="secondary" aria-pressed={format === value} onClick={() => setFormat(value)}>{value === "all" ? t.all : value === "video" ? t.videos : t.images}</button>)}
      </div>
      <label className="hashtag-video-first"><input type="checkbox" checked={videoFirst} onChange={event => setVideoFirst(event.target.checked)} />{t.videoFirst}</label>
    </div>
    {videoFirst && <p className="help-copy">{t.videoFirstHelp}</p>}
    {searched && <><p className="hashtag-summary" role="status">{t.summary}: {t.popular} {videoCount(result?.items.popular)}/{result?.items.popular.length ?? 0} · {t.recent} {videoCount(result?.items.recent)}/{result?.items.recent.length ?? 0} · {t.shown}: {visible.length}/{selection.length}</p><p className="help-copy">{t.metricsHelp}</p></>}
    {error && <p role="alert">{t.failed}</p>}
    {result && <details className="trends-source"><summary>{t.diagnostics}</summary><p role="status">{statuses[result.status]?.[index] ?? t.failed}</p>
      {result.error && <p>Meta HTTP {result.error.http_status} · code {result.error.code ?? "—"} · subcode {result.error.subcode ?? "—"}</p>}
      {result.fetched_at && <p>{t.fetched}: <time dateTime={result.fetched_at}>{date(result.fetched_at) ?? t.missing}</time>{result.cache_hit ? ` · ${t.cache}` : ""} · GET: {result.requests_sent ?? 0}</p>}
    </details>}
    {!searched && <p className="help-copy">{t.idle}</p>}
    {searched && !visible.length && <div className="state-panel" role="status"><p>{format === "video" && mode === "popular" && selection.length ? t.noVideos : selection.length ? t.filteredEmpty : t.empty}</p></div>}
    <div className="library-grid">{(searched ? visible : []).map(item => <article className="library-card" key={item.id} data-publication-id={item.id}>
      {/* Live proof uses original links without external image/video requests. */}
      {result?.synthetic && item.cover && <img className="hashtag-cover" src={item.cover} alt="" loading="lazy" referrerPolicy="no-referrer" />}
      <div className="library-card-body"><p className="eyebrow">Instagram{result?.synthetic ? " · SYNTHETIC" : ""}</p><h4>{t.types[item.type]}</h4>
        <p>{t.date}: {date(item.published_at) ? <time dateTime={item.published_at!}>{date(item.published_at)}</time> : t.missing}</p>
        {!date(item.published_at) && item.returned_fields?.includes("timestamp") && <p className="help-copy">{t.missingDate}</p>}
        {item.timestamp_status === "future" && <p className="help-copy">{t.futureDate}</p>}
        <p className="library-description">{item.caption?.slice(0, 280) || t.missing}</p>
        <p>{t.likes}: {metric(item.like_count)} · {t.comments}: {metric(item.comments_count)}</p>
        <p className="help-copy">{t.fetched}: {date(item.fetched_at) ?? t.missing} · {item.source}</p>
        {item.permalink && <><a className="library-original" href={item.permalink} target="_blank" rel="noopener noreferrer" referrerPolicy="no-referrer">{t.original} ↗</a><button disabled={!writable} onClick={() => onSave(item.permalink!)}>{t.save}</button></>}
      </div></article>)}</div>
  </section>;
}
