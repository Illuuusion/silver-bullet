"use client";

import { useEffect, useRef, useState } from "react";
import type { Language } from "@/lib/i18n";
import { categoryIds, libraryCopy, type Category, type LibraryPage, type SavedTrend } from "@/lib/trend-library";
import { trendsApi } from "@/lib/trends";

import { FreshVideos } from "./fresh-videos";
import { InstagramHashtagSearch } from "./instagram-hashtag-search";
import { InstagramVideoSearch } from "./instagram-video-search";

type Props = { language: Language; csrf: string; account?: string; writable: boolean; canCreate?: boolean; onOpen: (id: string) => Promise<void> };
type Draft = { url: string; category: Category; topic: string; hashtags: string; description: string; technique: string };
const blank: Draft = { url: "", category: "other", topic: "", hashtags: "", description: "", technique: "" };

export function Trends(props: Props) {
  return <Library key={props.account ?? "workspace"} {...props} />;
}

function Library({ language, csrf, account, writable, canCreate = writable, onOpen }: Props) {
  const t = libraryCopy[language];
  const [page, setPage] = useState<LibraryPage | null>(null);
  const [search, setSearch] = useState(""), [category, setCategory] = useState("all");
  const [platform, setPlatform] = useState("all"), [order, setOrder] = useState("newest");
  const [offset, setOffset] = useState(0), [refresh, setRefresh] = useState(0);
  const [loading, setLoading] = useState(true), [error, setError] = useState(false);
  const [editor, setEditor] = useState<"new" | SavedTrend | null>(null), [draft, setDraft] = useState<Draft>(blank);
  const [creating, setCreating] = useState(false), [pending, setPending] = useState(false);
  const [notice, setNotice] = useState(""), [actionError, setActionError] = useState("");
  const [deleting, setDeleting] = useState<string | null>(null);
  const heading = useRef<HTMLHeadingElement>(null), locked = useRef(false), mounted = useRef(true);
  useEffect(() => { mounted.current = true; return () => { mounted.current = false; }; }, []);
  useEffect(() => { if (editor) heading.current?.focus(); }, [editor, creating]);
  useEffect(() => {
    const controller = new AbortController();
    const timer = setTimeout(() => {
      setLoading(true); setError(false);
      const query = new URLSearchParams({ search, order, offset: String(offset), limit: "24" });
      if (category !== "all") query.set("category", category);
      if (platform !== "all") query.set("platform", platform);
      void trendsApi<LibraryPage>(`/library?${query}`, { signal: controller.signal }).then(value => {
        if (!controller.signal.aborted) setPage(value);
      }).catch(() => { if (!controller.signal.aborted) setError(true); }).finally(() => {
        if (!controller.signal.aborted) setLoading(false);
      });
    }, 180);
    return () => { clearTimeout(timer); controller.abort(); };
  }, [search, category, platform, order, offset, refresh]);

  function open(item: "new" | SavedTrend, create = false) {
    setEditor(item); setCreating(create); setActionError(""); setNotice(""); setDeleting(null);
    setDraft(item === "new" ? blank : { ...item, url: item.original_url, hashtags: item.hashtags.map(tag => `#${tag}`).join(" ") });
  }
  function reset() { setSearch(""); setCategory("all"); setPlatform("all"); setOrder("newest"); setOffset(0); }
  async function save(create: boolean) {
    if (locked.current || !writable || !editor || create && !canCreate) return;
    locked.current = true; setPending(true); setActionError("");
    let saved = false;
    try {
      const body = { category: draft.category, topic: draft.topic, description: draft.description, technique: draft.technique,
        hashtags: draft.hashtags.split(/[\s,]+/).filter(Boolean) };
      const item = await trendsApi<SavedTrend>(editor === "new" ? "/library" : `/library/${editor.id}/save`, {
        csrf, body: editor === "new" ? { ...body, url: draft.url } : { ...body, version: editor.version },
      });
      saved = true;
      if (!mounted.current) return;
      setEditor(item); setRefresh(value => value + 1); setNotice(editor === "new" ? t.saved : t.edited);
      if (create) {
        const note = await trendsApi<{ id: string }>(`/library/${item.id}/ideas`, { csrf, account, body: { language, version: item.version } });
        if (mounted.current) await onOpen(note.id);
      } else setEditor(null);
    } catch (error) {
      if (mounted.current) setActionError(error instanceof Error && error.message === "trends_409" ? t.conflict : error instanceof Error && error.message === "trends_invalid_publication_url" ? t.urlError : saved ? t.actionError : t.saveError);
    } finally { locked.current = false; if (mounted.current) setPending(false); }
  }
  async function remove(id: string) {
    if (locked.current || !writable) return;
    locked.current = true; setPending(true); setActionError("");
    try {
      await trendsApi<void>(`/library/${id}/delete`, { csrf });
      if (!mounted.current) return;
      setDeleting(null); setNotice(t.deleted); setOffset(0); setRefresh(value => value + 1);
    } catch { if (mounted.current) setActionError(t.error); }
    finally { locked.current = false; if (mounted.current) setPending(false); }
  }
  const filtered = search || category !== "all" || platform !== "all";
  const date = (value: string) => new Date(value).toLocaleDateString(language === "ru" ? "ru-RU" : "en-GB", { day: "numeric", month: "short", year: "numeric" });
  return <section className="trends-page trend-library" aria-labelledby="trends-title">
    <header className="trends-heading"><div><p className="eyebrow">{t.eyebrow}</p><h2 id="trends-title">{t.title}</h2><p className="trends-intro">{t.intro}</p><p className="help-copy">{t.subtitle}</p></div><button onClick={() => open("new")} disabled={!writable || pending || !!editor}>+ {t.add}</button></header>
    <div className="library-policy"><span aria-hidden="true">↗</span><p>{t.privacy}</p></div>
    {!writable && <p className="help-copy" role="status">{t.readOnly}</p>}
    {notice && <p className="trends-notice" role="status">{notice}</p>}
    {actionError && <p className="trends-notice" role="alert">{actionError}</p>}
    {editor && <form className="library-editor" onSubmit={event => { event.preventDefault(); void save(creating); }}>
      <div className="library-editor-heading"><h3 tabIndex={-1} ref={heading}>{creating ? t.create : editor === "new" ? t.add : t.edit}</h3><button type="button" className="secondary" disabled={pending} onClick={() => { setEditor(null); setActionError(""); }}>{t.cancel}</button></div>
      {creating && <p className="help-copy">{t.createHelp}</p>}
      <fieldset disabled={pending || !writable}>
        {editor === "new" ? <div><label htmlFor="trend-url">{t.url}</label><input id="trend-url" type="url" required maxLength={2048} value={draft.url} placeholder="https://www.instagram.com/reel/…/" aria-describedby="trend-url-help" onChange={event => setDraft(value => ({ ...value, url: event.target.value }))} /><small id="trend-url-help">{t.urlHelp}</small></div> : <p className="library-url">{editor.canonical_url}</p>}
        <div className="library-form-grid"><label>{t.category}<select aria-label={t.category} value={draft.category} onChange={event => setDraft(value => ({ ...value, category: event.target.value as Category }))}>{categoryIds.map(id => <option key={id} value={id}>{t.categories[id]}</option>)}</select></label><label>{t.topic}<input maxLength={120} value={draft.topic} placeholder={t.topicPlaceholder} onChange={event => setDraft(value => ({ ...value, topic: event.target.value }))} /></label></div>
        <label>{t.hashtags}<input maxLength={1400} value={draft.hashtags} placeholder={t.hashtagsPlaceholder} onChange={event => setDraft(value => ({ ...value, hashtags: event.target.value }))} /></label>
        <label>{t.description}<textarea aria-label={t.description} rows={3} maxLength={1500} value={draft.description} placeholder={t.descriptionPlaceholder} onChange={event => setDraft(value => ({ ...value, description: event.target.value }))} /></label>
        <label>{t.technique}<textarea aria-label={t.technique} rows={2} maxLength={500} value={draft.technique} placeholder={t.techniquePlaceholder} onChange={event => setDraft(value => ({ ...value, technique: event.target.value }))} /></label>
        <div className="actions"><button type="submit" disabled={creating && !canCreate}>{pending ? t.saving : creating ? t.create : t.save}</button>{creating && <button type="button" className="secondary" onClick={() => { void save(false); }}>{t.save}</button>}</div>
      </fieldset>
    </form>}
    <InstagramVideoSearch language={language} csrf={csrf} writable={writable && !editor} onSave={url => { open("new"); setDraft({ ...blank, url }); }} />
    <details className="trends-source"><summary>{language === "ru" ? "Сохранённый каталог видео" : "Cached video catalog"}</summary><FreshVideos language={language} writable={writable && !editor} onSave={(url, category) => { open("new"); setDraft({ ...blank, url, category }); }} /></details>
    <details className="trends-source"><summary>{language === "ru" ? "Диагностика хештегов" : "Hashtag diagnostics"}</summary><InstagramHashtagSearch language={language} csrf={csrf} writable={writable && !editor} onSave={url => { open("new"); setDraft({ ...blank, url }); }} /></details>
    <div className="library-section-heading"><h3>{t.library}</h3><span className="help-copy" role="status">{loading ? t.loading : `${t.count}: ${error ? "—" : page?.total ?? 0}`}</span></div>
    <div className="trends-tools">
      <div className="trends-categories" role="group" aria-label={t.category}><button className="secondary" aria-pressed={category === "all"} onClick={() => { setCategory("all"); setOffset(0); }}>{t.all}</button>{categoryIds.map(id => <button key={id} className="secondary" aria-pressed={category === id} onClick={() => { setCategory(id); setOffset(0); }}>{t.categories[id]}</button>)}</div>
      <div className="library-filters"><label>{t.search}<input type="search" maxLength={200} placeholder={t.searchPlaceholder} value={search} onChange={event => { setSearch(event.target.value); setOffset(0); }} /></label><label>{t.platform}<select aria-label={t.platform} value={platform} onChange={event => { setPlatform(event.target.value); setOffset(0); }}><option value="all">{t.all}</option><option value="instagram">Instagram</option><option value="tiktok">TikTok</option></select></label><label>{t.sort}<select aria-label={t.sort} value={order} onChange={event => { setOrder(event.target.value); setOffset(0); }}><option value="newest">{t.newest}</option><option value="oldest">{t.oldest}</option></select></label></div>
    </div>
    {error ? <div className="state-panel" role="alert"><p>{t.error}</p><button className="secondary" onClick={() => setRefresh(value => value + 1)}>{t.retry}</button></div> : loading ? <div className="trends-skeleton" aria-label={t.loading} aria-busy="true">{[1, 2, 3].map(id => <div key={id} />)}</div> : !page?.items.length ? <div className="trends-empty"><span aria-hidden="true">↗</span><h3>{filtered ? t.noResults : t.empty}</h3><p>{filtered ? t.noResultsHelp : t.emptyHelp}</p>{filtered ? <button className="secondary" onClick={reset}>{t.reset}</button> : <button disabled={!writable || !!editor} onClick={() => open("new")}>{t.add}</button>}</div> : <div className="library-grid">{page.items.map(item => <article className="library-card" key={item.id}>
      <div className={`library-card-top ${item.platform}`}><span className="library-platform">{item.platform === "instagram" ? item.canonical_url.includes("/p/") ? "Instagram" : "Instagram · Reel" : "TikTok"}</span><span className="library-category">{t.categories[item.category]}</span></div>
      <div className="library-card-body"><p className="eyebrow">{t.personal}</p><h3>{item.topic || t.categories[item.category]}</h3>{item.description ? <p className="library-description">{item.description}</p> : <p className="help-copy">{t.untitled}</p>}{!!item.hashtags.length && <div className="trend-tags">{item.hashtags.map(tag => <button className="secondary" key={tag} onClick={() => { setSearch(tag); setOffset(0); }}>#{tag}</button>)}</div>}{item.technique && <div className="library-technique"><span>{t.technique}</span><p>{item.technique}</p></div>}<p className="help-copy">{t.added} <time dateTime={item.created_at}>{date(item.created_at)}</time></p>
        <a className="library-original" href={item.canonical_url} target="_blank" rel="noopener noreferrer" referrerPolicy="no-referrer">{t.original} ↗</a>
        <div className="library-card-actions"><button disabled={!writable || !canCreate || pending || !!editor} title={!canCreate ? t.createUnavailable : undefined} onClick={() => open(item, true)}>{t.create} ↗</button><button className="secondary" disabled={!writable || pending || !!editor} onClick={() => open(item)}>{t.edit}</button><button className="secondary library-delete" disabled={!writable || pending || !!editor} onClick={() => setDeleting(item.id)}>{t.remove}</button></div>
        {deleting === item.id && <div className="library-delete-confirm" role="group" aria-label={t.removeTitle}><p>{t.removeTitle}</p><p className="help-copy">{t.removeHelp}</p><div className="actions"><button disabled={pending} onClick={() => { void remove(item.id); }}>{t.remove}</button><button className="secondary" disabled={pending} onClick={() => setDeleting(null)}>{t.cancel}</button></div></div>}
      </div></article>)}</div>}
    {!loading && !error && !!page?.total && page.total > 24 && <div className="actions library-pagination"><button className="secondary" disabled={!offset} onClick={() => setOffset(value => Math.max(0, value - 24))}>{t.previous}</button><span>{offset + 1}–{Math.min(offset + 24, page.total)} / {page.total}</span><button className="secondary" disabled={offset + 24 >= page.total} onClick={() => setOffset(value => value + 24)}>{t.next}</button></div>}
    <details className="trends-source"><summary>{t.future}</summary><p>{t.futureHelp}</p></details>
  </section>;
}
