import { useCallback, useEffect, useState } from "react";
import { ArrowUpRight, Bookmark, Check, CircleX, FolderOpen, Newspaper, RefreshCw, SlidersHorizontal, X } from "lucide-react";
import { isTauri } from "@tauri-apps/api/core";
import { open } from "@tauri-apps/plugin-dialog";
import { api, projectRoute } from "../api";
import { useI18n } from "../i18n";
import type { Article, Brief, Detail } from "../types";
import MediaDesk from "./MediaDesk";
import "./newsroom.css";
import { searchIdeas } from "../youtube";

interface Settings {
  revision: number; feeds: string[]; keywords: string; exclude: string; audience: string; style: string;
  interval: number; hours: number; count: number; ai: boolean; auto_media: boolean; auto_youtube?: boolean;
}
interface Topic {
  english?: string;
  id: string; title: string; angle: string; mark: string; published: number | null;
  sources: Article[]; sites: number; matches: string[]; archived?: boolean;
}
interface Desk {
  youtube?: {enabled: boolean; configured: boolean};
  topics: Topic[]; last: number; running: boolean; settings: Settings; error: string;
  sources: {url: string; error?: string; last: number; count: number}[];
}

const stamp = (seconds?: number | null) => seconds ? new Date(seconds * 1000).toLocaleString(
  document.documentElement.lang || undefined, {month:"short",day:"numeric",year:"numeric",hour:"2-digit",minute:"2-digit",hour12:false}) : "—";

export function Sources({items}: {items: Article[]}) {
  const {t} = useI18n();
  const [copied, setCopied] = useState("");
  return <div className="desk-list">{items.map(s => <article className="desk-source" key={s.id}>
    <small>{s.host} · {stamp(s.published)}</small>
    <strong>{s.title}</strong>
    {s.summary && <p>{s.summary}</p>}
    <div className="desk-row">
      <a href={s.url} target="_blank" rel="noreferrer noopener"><ArrowUpRight size={13}/>{t("Read source")}</a>
      <button onClick={() => navigator.clipboard.writeText(s.url).then(() => setCopied(s.id)).catch(() => window.prompt(s.host,s.url))}>
        {copied === s.id ? <Check size={14}/> : t("Copy link")}</button>
    </div>
  </article>)}</div>;
}

export function BriefPanel({brief,id,review,disabled,updated}: {
  brief: Brief; id:string; review?:boolean; disabled:boolean; updated:(d:Detail)=>void;
}) {
  const {t} = useI18n();
  const [angle,setAngle]=useState(brief.angle);
  const [busy,setBusy]=useState(false);
  const [comparison,compare]=useState<{changes:Article[];last:number}>();
  const [issue,setIssue]=useState("");
  async function act(mode:string){
    setBusy(true);setIssue("");
    try {
      const path=projectRoute(id)+"/brief";
      if(mode==="check"){
        compare(await api<{changes:Article[];last:number}>(path,{compare:true}));
      }else{
        updated(await api<Detail>(path,{angle,created:brief.created,reviewed:mode==="reviewed",
          adopt:mode==="adopt"?comparison?.changes.map(x=>x.revision):undefined}));
      }
    }catch(e){setIssue(t(e instanceof Error ? e.message : String(e)));}finally{setBusy(false);}
  }
  return <details className="brief-panel" open={review}><summary>{t("Topic brief")} · {brief.angle}</summary>
    <p>{brief.audience} {brief.style}</p><small>{t("Snapshot")} · {stamp(brief.created)}</small>
    <div className="desk-row">
      <input aria-label={t("Edit angle")} value={angle} maxLength={250} onChange={e=>setAngle(e.target.value)}/>
      <button className="button small" disabled={disabled||busy||!angle.trim()||angle===brief.angle} onClick={()=>act("save")}>{t("Save angle")}</button>
      <button className="button small" disabled={busy} onClick={()=>act("check")}>{t("Compare cached reports")}</button>
    </div>
    {comparison && <><small>{t("Last successful refresh")} · {stamp(comparison.last)}</small>
      {comparison.changes.length ? <>
        <Sources items={comparison.changes}/>
        <button className="button small" disabled={disabled||busy} onClick={()=>act("adopt")}>{t("Update brief and keep manuscript")}</button>
      </> : <p>{t("No revisions found in the current feed cache.")}</p>}
    </>}
    {review && <button className="button" disabled={disabled||busy} onClick={()=>act("reviewed")}>{t("I checked the manuscript against the updated sources")}</button>}
    {issue && <p role="alert">{issue}</p>}
    <Sources items={brief.sources}/>
  </details>;
}

function Preferences({value, save, busy, youtube, setup}: {value: Settings; save: (s: Settings) => void; busy: boolean; youtube: boolean; setup:()=>void}) {
  const {t} = useI18n();
  const [draft, set] = useState(value);
  return <form className="desk-form" onSubmit={e => { e.preventDefault(); save(draft); }}>
    <h2>{t("Subscriptions")}</h2>
    <label>{t("RSS / Atom feeds · one HTTPS address per line")}
      <textarea required rows={5} value={draft.feeds.join("\n")} onChange={e => set({...draft, feeds:e.target.value.split("\n")})}/></label>
    {(["keywords","exclude","audience","style"] as const).map((key,i) => <label key={key}>
      {[ t("Include any keyword · comma separated"), t("Exclude keywords"), t("Target audience"), t("Format, platform and duration")][i]}
      <input value={draft[key]} maxLength={240} onChange={e => set({...draft,[key]:e.target.value})}/>
    </label>)}
    <div className="desk-row">
      <label>{t("Look back")}<select value={draft.hours} onChange={e => set({...draft,hours:+e.target.value})}>
        {[24,72,168].map(n => <option key={n} value={n}>{n} {t("hours")}</option>)}</select></label>
      <label>{t("Refresh while open")}<select value={draft.interval} onChange={e => set({...draft,interval:+e.target.value})}>
        <option value={0}>{t("On demand")}</option>
        {[1,6,24].map(n => <option key={n} value={n}>{n} {t("hours")}</option>)}</select></label>
      <label>{t("Recommendations")}<select value={draft.count} onChange={e => set({...draft,count:+e.target.value})}>
        {[5,10,20].map(n => <option key={n} value={n}>{n}</option>)}</select></label>
    </div>
    <label className="desk-check"><input type="checkbox" checked={draft.ai} onChange={e => set({...draft,ai:e.target.checked})}/>
      {t("Suggest angles with the summary model. Sends headlines, excerpts and audience preferences. Usage charges may apply.")}</label>
    <label className="desk-check"><input type="checkbox" checked={draft.auto_media} onChange={e => set({...draft,auto_media:e.target.checked})}/>
      {t("Search Wikimedia Commons with the chosen terms when creating a project")}</label>
    <label className="desk-check"><input type="checkbox" checked={youtube && !!draft.auto_youtube} disabled={!youtube}
      onChange={e=>set({...draft, auto_youtube:e.target.checked})}/>
      {t("Search YouTube by default when creating a project")}</label>
    {!youtube && <button className="link-button" onClick={setup}>{t("Set up YouTube")}</button>}
    <button className="button primary" disabled={busy}>{t("Save and refresh")}</button>
  </form>;
}

function TopicDetail({topic, busy, mark, create, auto, youtube, autoYoutube, setup}: {
  youtube: boolean; autoYoutube: boolean; setup:()=>void;
  topic: Topic; busy: boolean; auto: boolean; mark: (action: string) => void;
  create: (body: Record<string,string|boolean>) => void;
}) {
  const {t} = useI18n();
  const [angle, setAngle] = useState(topic.angle || topic.title);
  const [name,setName] = useState("");
  const [query, setQuery] = useState(topic.matches.join(" ") || topic.title.slice(0,36));
  const [collect, setCollect] = useState(auto);
  const [findVideo,setFindVideo] = useState(autoYoutube);
  const english = topic.english || searchIdeas(topic.title,"").english;
  const search = collect || (youtube && findVideo);
  const [location, setLocation] = useState(localStorage.getItem("studio-location") || "");
  const [request] = useState(() => Array.from(crypto.getRandomValues(new Uint32Array(4))).join("-"));
  return <div className="desk-list">
    <div className="desk-row">
      <small>{stamp(topic.published)} · {topic.sites} {t("reporting sites")}</small>
      <button className="button small" disabled={busy} onClick={() => mark(topic.mark === "saved" ? "" : "saved")}>
        <Bookmark size={14} fill={topic.mark === "saved" ? "currentColor" : "none"}/>{topic.mark === "saved" ? t("Unsave") : t("Save topic")}</button>
      <button className="button small" disabled={busy} onClick={() => mark(topic.mark === "hidden" ? "" : "hidden")}>
        <CircleX size={14}/>{topic.mark === "hidden" ? t("Restore topic") : t("Hide topic")}</button>
    </div>
    <h2>{topic.title}</h2>
    <label>{topic.angle ? t("Suggested angle · editable") : t("Story angle")}
      <textarea rows={2} value={angle} onChange={e => setAngle(e.target.value)} maxLength={230}/></label>
    <label>{t("Media search terms")}
      <input value={query} maxLength={100} onChange={e => setQuery(e.target.value)}/></label>
    {english && <div className="desk-row">
      <button className="button small" onClick={()=>setQuery(topic.matches.join(" ") || topic.title.slice(0,36))}>{t("Original terms")}</button>
      <button className="button small" onClick={()=>setQuery(english.slice(0,100))}>{t("English terms")} · {english}</button>
    </div>}
    <label className="desk-check"><input type="checkbox" checked={collect} onChange={e=>setCollect(e.target.checked)}/>
      {t("Search Wikimedia Commons with the chosen terms when creating a project")}</label>
    <label className="desk-check"><input type="checkbox" checked={youtube && findVideo} disabled={!youtube}
      onChange={e=>setFindVideo(e.target.checked)}/>
      {t("Search YouTube using these terms")}</label>
    {!youtube && <button className="link-button" onClick={setup}>{t("Set up YouTube")}</button>}
    <details className="desk-review">
      <summary>{t("Project name and folder")}</summary>
      <label>{t("Project name")}<input value={name} placeholder={angle} maxLength={80} onChange={e=>setName(e.target.value)}/></label>
      <div className="desk-row">
      <input value={location} placeholder={t("Default project folder")} onChange={e=>setLocation(e.target.value)}/>
      {isTauri() && <button className="button" aria-label={t("Choose folder")} onClick={async () => {
        const folder=await open({directory:true}); if(typeof folder==="string") setLocation(folder);
      }}><FolderOpen size={16}/></button>}
      </div>
    </details>
    <button className="button primary" disabled={busy || !angle.trim() || (search && !query.trim())} onClick={() => create({
      name:name.trim() || angle,angle,query,location,request_id:request,topic:topic.id,source_revision:topic.sources[0].revision,
      auto_media:collect,auto_youtube:youtube && findVideo,
    })}>{search ? t("Create project and find media") : t("Create project from topic")}</button>
    <h3>{t("Reports for research")} · {topic.sources.length}</h3>
    <Sources items={topic.sources}/>
  </div>;
}

export default function TopicCenter({close,canCreate,onProject}: {close:()=>void;canCreate:boolean;onProject:(id:string)=>void}) {
  const {t}=useI18n();
  const [desk,setDesk]=useState<Desk>();
  const [view,setView]=useState("suggested");
  const [settingUp,setSettingUp] = useState(false);
  const setup = () => setSettingUp(true);
  const [id,select]=useState("");
  const [busy,setBusy]=useState(false);
  const [error,setError]=useState("");
  const load = useCallback(async () => {
    try { setDesk(await api<Desk>("/discovery/topics")); }
    catch (e) { setError(t(e instanceof Error ? e.message : String(e))); }
  },[t]);
  useEffect(()=>{ void load(); },[load]);
  useEffect(()=>{
    const timer=setInterval(load,desk?.running ? 1600 : 30000);
    return ()=>clearInterval(timer);
  },[desk?.running,load]);
  async function action(fn:()=>Promise<void>){
    setError(""); setBusy(true);
    try { await fn(); await load(); } catch(e){ setError(t(e instanceof Error ? e.message : String(e))); } finally{ setBusy(false); }
  }
  const list=(desk?.topics || []).filter(x=>view==="saved" ? x.mark==="saved" : view==="hidden" ? x.mark==="hidden" : x.mark!=="hidden" && !x.archived);
  if(view==="latest") list.sort((a,b)=>(b.published||0)-(a.published||0));
  const rows=view==="suggested" ? list.slice(0,desk?.settings.count) : list;
  const current=rows.find(x=>x.id===id) || rows[0];
  const refresh=()=>api("/discovery/refresh", {});
  const youtube = !!desk?.youtube?.enabled && !!desk.youtube.configured;
  return <>
  <section className="desk-surface" inert={settingUp} aria-label={t("Topic center")}>
    <header className="desk-head"><Newspaper size={22}/><h2>{t("Topic center")}</h2>
      <small>{t("Last successful refresh")} · {stamp(desk?.last)}</small>
      <button className="button" disabled={busy || desk?.running} onClick={()=>action(async()=>{await refresh();})}>
        <RefreshCw size={15} className={desk?.running?"spin":""}/>{desk?.running ? t("Gathering reports…") : t("Refresh now")}</button>
      <button className="button" onClick={close} aria-label={t("Return to projects")}><X size={16}/></button>
    </header>
    {error && <p role="alert" className="desk-error">{error}</p>}
    {desk && <div className="desk-grid">
      <aside className="desk-sidebar">{["suggested","latest","saved","hidden","prefs"].map((s,i)=>
        <button key={s} aria-pressed={view===s} onClick={()=>{setView(s);select("");}}>
          {s==="prefs" && <SlidersHorizontal size={15}/>}{[ t("For you"),t("Recent news"),t("Saved topics"),t("Hidden topics"),t("Subscriptions")][i]}</button>)}
        <h4>{t("Feed status")}</h4>
        {desk.sources.map(f=><div key={f.url} title={f.url+" "+(f.error||"")} className={f.error?"desk-error":""}>
          {new URL(f.url).hostname}<small>{f.count} · {stamp(f.last)}</small>{f.error && <small>{f.error}</small>}
        </div>)}
      </aside>
      {view==="prefs" ? <div className="desk-wide"><Preferences setup={setup} value={desk.settings} youtube={youtube} busy={busy || desk.running} save={value=>action(async()=>{
        await api("/discovery/settings",value); await refresh(); setView("suggested");
      })}/></div> : <>
        <div className="desk-results">
          {desk.error && <p className="desk-error">{desk.error==="offline" ? t("Sources unavailable. Showing cached reports.") : t("AI suggestions unavailable. Using local ranking.")}</p>}
          {rows.map(item=><button key={item.id} aria-pressed={item.id===current?.id} onClick={()=>select(item.id)}>
            <small>{item.sources[0].host} · {stamp(item.published)}</small>
            <strong>{item.title}</strong><small>{item.mark==="saved" && <Bookmark size={12}/>} {item.matches.join(" · ")} {item.angle && t("AI suggestion")}</small>
          </button>)}
          {!rows.length && <p>{desk.running ? t("Gathering reports…") : t("No results in this view. Review your filters or refresh.")}</p>}
        </div>
        <div className="desk-inspector">{current ? <TopicDetail key={current.id+current.sources[0].revision+(current.angle||"")} topic={current} busy={busy} auto={desk.settings.auto_media}
          setup={setup} youtube={youtube} autoYoutube={!!desk.settings.auto_youtube}
          mark={choice=>action(async()=>{ await api("/discovery/mark",{id:current.id,action:choice}); })}
          create={body=>action(async()=>{
            if(!canCreate) throw new Error(t("Up to five projects can be open. Close a tab to open another."));
            const created=await api<{id:string}>("/projects",body);
            onProject(created.id);
          })}/> : <div className="desk-empty"><Newspaper size={34}/><h2>{t("Choose what to follow")}</h2>
            <p>{t("Add feeds, keywords and an audience, then refresh to find stories.")}</p>
            <button className="button primary" onClick={()=>setView("prefs")}>{t("Subscriptions")}</button>
          </div>}</div></>}
    </div>}
  </section>
  {settingUp && <MediaDesk initialTab="youtube" close={()=>{setSettingUp(false);void load();}}/>}
  </>;
}
