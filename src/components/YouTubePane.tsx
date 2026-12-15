import { useEffect, useRef, useState } from "react";
import { Bookmark, Check, ExternalLink, Import, Play, Search, Youtube } from "lucide-react";
import { api } from "../api";
import ApiKeysPanel from "./ApiKeysPanel";
import { useI18n } from "../i18n";
import type { Brief, Segment } from "../types";
import { matchLabels, parseYouTubeLink, searchIdeas } from "../youtube";

interface Status {enabled:boolean; configured:boolean; remaining:number; filters:Partial<Omit<Filters,"query">>}
interface Result {
  id:string; title:string; description:string; channel:string; channelId:string; thumb:string;
  published:string; duration:number; definition:string; license:string; playable:boolean;
}
type Filters = {
  query:string; language:string; days:number; order:string; duration:string; channel:string; hd:boolean; cc:boolean;
};
type Response = {running?:boolean; error?:string; items?:Result[]; filters?:Filters};
const defaults:Filters = {query:"", language:"", days:0, order:"relevance", duration:"any", channel:"", hd:false, cc:false};
interface Props {
  prefix?: string; segment?: Segment; brief?: Brief;
  importVideo: (file:File, id:string, start:number)=>void;
}

function duration(value:number) {
  if (!value) return "";
  const mins = Math.floor(value/60);
  return [ ...(mins>=60 ? [Math.floor(mins/60)] : []),mins%60,value%60 ]
    .map((part,i)=>String(part).padStart(i ? 2 : 1,"0")).join(":");
}

function Clip({video, id, at, index, seconds, storageKey, importVideo, lengthHint, onSave}: {
  video?:Result; id:string; at:number; index?:number; seconds:number; storageKey:string;
  lengthHint?:number; onSave:(value:string)=>void;
  importVideo:Props["importVideo"];
}) {
  const {t}=useI18n();
  const [start, setStart] = useState(at);
  const [length, setLength] = useState(lengthHint || Math.min(10,video?.duration || 10));
  const [src, play] = useState("");
  const [notice, setNotice] = useState("");
  const input = useRef<HTMLInputElement>(null);
  const end = start + (seconds || length);
  const invalid = start<0 || !Number.isFinite(end) || end<=start || (video?.duration ? end>video.duration : false);
  const link = "https://www.youtube.com/watch?v="+id+"&t="+Math.floor(Math.max(0,start))+"s";
  function save() {
    try {
      const value = JSON.stringify({id,start,length:end-start});
      localStorage.setItem(storageKey,value);
      onSave(value);
      setNotice(t("Time range saved on this computer."));
    } catch { setNotice(t("Could not save this mark.")); }
  }
  return <div className="desk-list yt-clip">
    <h3>{video?.title || id}</h3>
    {video && <small>{video.channel} · {new Date(video.published).toLocaleDateString(document.documentElement.lang || undefined)} · {duration(video.duration)}</small>}
    {src && <iframe className="yt-player" title={t("YouTube")} src={src}
      referrerPolicy="strict-origin-when-cross-origin"
      allow="encrypted-media; picture-in-picture; fullscreen" allowFullScreen/>}
    {video && !video.playable && <small>{t("This video cannot be embedded. Open it on YouTube.")}</small>}
    <div className="desk-row">
      <label>{t("Start in seconds")}<input type="number" min="0" max="86400" step=".1" value={start}
        onChange={e=>{setStart(+e.target.value);play("");setNotice("");}}/></label>
      <label>{seconds ? t("Narration length (seconds)") : t("Preview length (seconds)")}
        <input type="number" min=".1" step=".1" value={seconds ? +seconds.toFixed(3) : length}
          readOnly={seconds>0} onChange={e=>{setLength(+e.target.value);play("");setNotice("");}}/></label>
      <small>{t("End")} · {end.toFixed(2)}</small>
    </div>
    {invalid && <small className="desk-error">{t("Choose an earlier start or a longer clip.")}</small>}
    <div className="desk-row">
      <button className="button primary" disabled={invalid || video?.playable===false}
        onClick={()=>play("https://www.youtube-nocookie.com/embed/"+id+"?playsinline=1&start="+Math.floor(start)+"&end="+Math.ceil(end))}>
        <Play size={14}/>{t("Load preview")}</button>
      <a href={link} target="_blank" rel="noopener noreferrer"><ExternalLink size={14}/>{t("Open on YouTube")}</a>
      <button className="button small" onClick={async()=>{
        try {await navigator.clipboard.writeText(link);setNotice(t("Copied"));}
        catch {window.prompt("YouTube",link);}
      }}>{t("Copy link")}</button>
    </div>
    <small>{t("Click play in the player. Preview times are approximate. Confirm the cut against the authorized original.")}</small>
    {video && <><p>{video.description}</p><small>{t("Channel ID")} · {video.channelId}</small></>}
    <div className="desk-row">
      <button className="button" disabled={invalid} onClick={save}><Bookmark size={14}/>
        {index ? t("Save mark for this segment") : t("Save time mark")}</button>
      <input ref={input} type="file" hidden accept=".mp4,.mov,.webm" onChange={e=>{
        const file=e.target.files?.[0];e.target.value="";
        if(file) importVideo(file,id,Math.round(start*1000));
      }}/>
      <button className="button" disabled={invalid} onClick={()=>input.current?.click()}>
        <Import size={15}/>{t("Import authorized original")}</button>
    </div>
    {notice && <small role="status">{notice}</small>}
    <small>{t("The local file must match this video's timeline. Check the recording date, rights and attribution before approval.")}</small>
  </div>;
}

const marksPrefix = "grist.youtube.mark.";
export default function YouTubePane({prefix, segment, brief, importVideo}:Props) {
  const {t}=useI18n();
  const [status, setStatus] = useState<Status>();
  const [pending,setPending] = useState(false);
  const [error,setError] = useState("");
  const [items, setItems] = useState<Result[]>([]);
  const [searched,setSearched] = useState(false);
  const [link, setLink] = useState("");
  const [picked, pick] = useState<{id:string;start:number;length?:number}>();
  const [filters,setFilters] = useState<Filters>({...defaults,query:brief?.query || ""});
  const [saved,setSaved] = useState(false);
  const [ack, confirm] = useState(false);
  const key = marksPrefix+(prefix || "global")+"."+(segment?.index || 0);
  const [mark,setMark] = useState("");
  const ideas = searchIdeas(brief?.query || "",segment?.content || "",brief?.english);
  const message = (e:unknown) => t(e instanceof Error ? e.message : String(e));
  useEffect(()=>{
    let mounted=true, timer:ReturnType<typeof setTimeout>;
    async function load() {
      const info = await api<Status>("/discovery/youtube");
      if (!mounted) return;
      setStatus(info);
      setFilters(prev=>({...prev,...info.filters}));
      if (prefix && info.enabled) {
        const result = await api<Response>(prefix+"/youtube");
        if (!mounted) return;
        if (result.running) {
          setPending(true);timer=setTimeout(()=>load().catch(failed),1500);return;
        }
        if (result.error) setError(t(result.error));
        if (result.filters) setFilters(result.filters);
        if (result.items) {setItems(result.items);setSearched(true);}
      }
      setPending(false);
    }
    function failed(e:unknown) {if(mounted){setPending(false);setError(message(e));}}
    void load().catch(failed);
    return ()=>{mounted=false;clearTimeout(timer);};
  },[prefix,t]);
  useEffect(()=>{
    pick(undefined);
    try {setMark(localStorage.getItem(key)||"");} catch {setMark("");}
  },[key,status?.enabled]);
  async function consent(enabled:boolean) {
    setPending(true);setError("");
    try {
      setStatus(await api<Status>("/discovery/youtube-consent",{enabled}));
      if (!enabled) {
        setItems([]);setSearched(false);pick(undefined);setLink("");confirm(false);setSaved(false);
        setFilters({...defaults,query:brief?.query || ""});
        for (const k of Object.keys(localStorage)) if(k.startsWith(marksPrefix)) localStorage.removeItem(k);
      }
    } catch(e){setError(message(e));} finally {setPending(false);}
  }
  async function saveFilters() {
    setPending(true);setError("");
    try {
      setStatus(await api<Status>("/discovery/youtube-filters",{...filters,query:undefined,channel:filters.channel.trim()}));
      setSaved(true);
    } catch(e){setError(message(e));} finally {setPending(false);}
  }
  async function search() {
    setError("");setPending(true);pick(undefined);setItems([]);setSearched(false);
    try {
      const response = await api<Response>("/discovery/youtube",{...filters,channel:filters.channel.trim()});
      setItems(response.items||[]);setSearched(true);
    } catch(e){setError(message(e));} finally {
      setPending(false);
      api<Status>("/discovery/youtube").then(setStatus).catch(()=>{});
    }
  }
  const video = items.find(item=>item.id===picked?.id);
  const privacy = <div className="desk-list">
    <p>{t("Search sends the displayed terms and filters to YouTube Data API. Loading thumbnails or the player connects to Google and may use cookies. No video is downloaded.")}</p>
    <p>{t("Search results stay in service memory for up to 15 minutes. Marks stay on this computer. Disabling clears results and marks. Imported local files and source records remain.")}</p>
    <div className="desk-row">
      <a href="https://www.youtube.com/t/terms" target="_blank" rel="noreferrer">{t("YouTube Terms of Service")}</a>
      <a href="https://policies.google.com/privacy" target="_blank" rel="noreferrer">{t("Google Privacy Policy")}</a>
    </div>
  </div>;
  if (!status?.enabled) return <div className="desk-wide desk-list">
    <h2><Youtube size={24}/> {t("YouTube")}</h2>
    {error && <p role="alert" className="desk-error">{error}</p>}
    {privacy}
    <label className="desk-check"><input type="checkbox" checked={ack} onChange={e=>confirm(e.target.checked)}/>
      {t("I agree to the privacy notice and YouTube Terms of Service.")}</label>
    <button className="button primary" disabled={!status || !ack || pending} onClick={()=>consent(true)}>
      <Check size={14}/>{t("Enable YouTube")}</button>
  </div>;
  return <>
    <div className="desk-results yt-results">
      {!status.configured && <details className="desk-review">
        <summary>{t("Set up a search key")}</summary>
        <ApiKeysPanel onlyGroup="media" onStatus={keys=>{
          if (keys.saved?.YOUTUBE_API_KEY) api<Status>("/discovery/youtube").then(setStatus).catch(e=>setError(message(e)));
        }}/>
      </details>}
      <form className="desk-list yt-search" onSubmit={e=>{e.preventDefault();void search();}}>
        <div className="desk-row"><Youtube size={22}/><h3>{t("YouTube")}</h3>
          <small>{t("Searches left today on this computer")} · {status.remaining}</small></div>
        {!status.configured && <small className="desk-note">{t("Save a YouTube Data API key in Settings → API keys.")}
          {" "}{t("You can still paste a link to preview.")}</small>}
        <div className="desk-row">
          <input aria-label={t("Media search terms")} required maxLength={140} value={filters.query}
            placeholder={t("Search for a subject, event or location")}
            onChange={e=>setFilters({...filters,query:e.target.value})}/>
          <button className="button primary" disabled={!status.configured || pending || !filters.query.trim()}>
            <Search size={14}/>{t("Find media")}</button>
        </div>
        <div className="desk-row">
          {brief?.query && <button type="button" className="button small" onClick={()=>setFilters({...filters,query:brief.query,language:""})}>{t("Original terms")}</button>}
          {ideas.segment && <button type="button" className="button small" title={ideas.segment} onClick={()=>setFilters({...filters,query:ideas.segment,language:"zh-Hans"})}>{t("Use segment terms")}</button>}
          {ideas.english && <button type="button" className="button small" title={ideas.english} onClick={()=>setFilters({...filters,query:ideas.english,language:"en"})}>{t("English terms")}</button>}
        </div>
        <details onChange={()=>setSaved(false)}>
          <summary>{t("Channel, date and license filters")}</summary>
          <div className="desk-list">
            <input value={filters.channel} placeholder={t("Channel ID · UC… (optional)")}
              onChange={e=>setFilters({...filters,channel:e.target.value})}/>
            <div className="desk-row">
              <select aria-label={t("Look back")} value={filters.days} onChange={e=>setFilters({...filters,days:+e.target.value})}>
                <option value={0}>{t("Any date")}</option>
                {[1,7,30,365].map(n=><option key={n} value={n}>{n} {t("days")}</option>)}
              </select>
              <select aria-label={t("Search language")} value={filters.language} onChange={e=>setFilters({...filters,language:e.target.value})}>
                <option value="">{t("All languages")}</option><option value="zh-Hans">{t("Chinese")}</option><option value="en">English</option>
              </select>
              <select aria-label={t("Sort order")} value={filters.order} onChange={e=>setFilters({...filters,order:e.target.value})}>
                <option value="relevance">{t("Relevance")}</option><option value="date">{t("Latest first")}</option>
              </select>
              <select aria-label={t("Video length")} value={filters.duration} onChange={e=>setFilters({...filters,duration:e.target.value})}>
                <option value="any">{t("Any length")}</option><option value="short">{t("Under 4 min")}</option>
                <option value="medium">{t("4–20 min")}</option><option value="long">{t("Over 20 min")}</option>
              </select>
            </div>
            <div className="desk-row">
              <label className="desk-check"><input type="checkbox" checked={filters.hd} onChange={e=>setFilters({...filters,hd:e.target.checked})}/>{t("HD only")}</label>
              <label className="desk-check"><input type="checkbox" checked={filters.cc} onChange={e=>setFilters({...filters,cc:e.target.checked})}/>{t("Creative Commons only")}</label>
            </div>
            <div className="desk-row">
              <button type="button" className="button small" disabled={pending} onClick={saveFilters}>
                {saved ? t("Search filters saved") : t("Use these filters for new projects")}</button>
              <button type="button" className="button small" onClick={()=>{setFilters({...defaults,query:filters.query});setSaved(false);}}>
                {t("Reset filters")}</button>
            </div>
          </div>
        </details>
      </form>
      {error && <p className="desk-error" role="alert">{error}</p>}
      {pending && <p role="status">{t("Processing…")}</p>}
      {!items.length && searched && <p>{t("No candidates yet. Try a short search.")}</p>}
      {items.map(item=>{
        const matches = matchLabels(item.title+" "+item.description,segment?.content || "");
        return <button className="desk-tile" key={item.id} aria-pressed={picked?.id===item.id}
          onClick={()=>pick({id:item.id,start:0})}>
          {item.thumb && <img alt="" referrerPolicy="no-referrer" loading="lazy" src={item.thumb}/>}
          <strong>{item.title}</strong>
          <small>{item.channel} · {new Date(item.published).toLocaleDateString(document.documentElement.lang || undefined)}</small>
          <small>{[duration(item.duration),item.definition.toUpperCase(),item.license==="creativeCommon" ? "CC BY" : item.license].filter(Boolean).join(" · ")}</small>
          {!!matches.length && <small className="yt-match">{t("Matches narration")} · {matches.join(" · ")}</small>}
        </button>;
      })}
    </div>
    <div className="desk-inspector desk-list">
      <form className="desk-row yt-link" onSubmit={e=>{
        e.preventDefault();
        const parsed = parseYouTubeLink(link);
        if(parsed){pick(parsed);setError("");} else setError(t("Invalid YouTube video ID."));
      }}>
        <input value={link} onChange={e=>setLink(e.target.value)} placeholder={t("Paste a YouTube video link or ID")}/>
        <button className="button" disabled={!link.trim()}>{t("Open link")}</button>
      </form>
      {mark && <button className="button small" onClick={()=>{
        try {
          const saved=JSON.parse(mark);
          if (!/^[\w-]{11}$/.test(saved.id) || !Number.isFinite(saved.start)) throw new Error();
          pick(saved);
        } catch {localStorage.removeItem(key);setMark("");}
      }}><Bookmark size={14}/>{t("Recall saved time mark")}</button>}
      {picked ? <Clip key={key+picked.id+"-"+picked.start+"-"+picked.length} video={video} id={picked.id} at={picked.start}
        index={segment?.index} seconds={segment?.playback_seconds || 0} storageKey={key} importVideo={importVideo}
        lengthHint={picked.length} onSave={setMark}/> :
        <div className="desk-empty"><Youtube size={36}/><h2>{t("Select a video to preview")}</h2>
          <p>{t("Matches use the title and description. Verify the event, date and location in the original.")}</p></div>}
      <details className="desk-review"><summary>{t("YouTube privacy and settings")}</summary>
        {privacy}
        <button className="button" disabled={pending} onClick={()=>consent(false)}>{t("Disable and clear YouTube marks")}</button>
      </details>
    </div>
  </>;
}
