import { useEffect, useRef, useState } from "react";
import { Check, FileText, Film, Image, Import, Lock, Search, X } from "lucide-react";
import { api, catalogMedia, catalogPoster, projectRoute } from "../api";
import { useI18n } from "../i18n";
import type { Detail, MediaBinding, Segment } from "../types";
import YouTubePane from "./YouTubePane";
import { nextUnbound } from "../workflow";
import { useSearchProgress } from "./TopicMedia";

interface Found {
  id:string; name:string; url:string; kind:"image"|"video"; author:string; license:string; license_url:string;
  captured:string; size:number; thumb?:string;
}
interface Asset extends Found {
  start_ms?:number;
  status:string; revision:number; width:number; height:number; duration:number; basis?:string; credit?:string;
  expires?:string; card?:string; linked?:boolean; match?:string[]; topic_match?:string[]; usable?:boolean; tags?:string;
}
type Results={assets:Asset[];online:{items:Found[];errors:string[];query:string};running:boolean};
type Run=(task:()=>Promise<void>)=>void;
type ProjectTarget={detail:Detail; segment?:Segment; update:(detail:Detail,index:number,stay?:boolean)=>void};

function expired(asset:Asset) {
  return Boolean(asset.expires && Date.parse(asset.expires+"T23:59:59.999") < Date.now());
}

function Review({asset,save}:{asset:Asset;save:(a:Asset)=>void}){
  const {t}=useI18n();
  const [draft,set]=useState(asset);
  return <details className="desk-review" open={asset.status!=="approved"}>
    <summary>{t("Usage and attribution")}</summary>
    <div className="desk-list">
      <select aria-label={t("Use status")} value={draft.status} onChange={e=>set({...draft,status:e.target.value})}>
        <option value="unknown">{t("Pending review")}</option>
        <option value="approved">{t("Cleared for use")}</option>
        <option value="research_only">{t("Research only")}</option>
        <option value="blocked">{t("Do not use")}</option>
      </select>
      <label>{t("Permission, intended platforms and edits")}
        <textarea rows={2} maxLength={350} placeholder={t("For example, own footage for this channel")} value={draft.basis||""}
          onChange={e=>set({...draft,basis:e.target.value})}/></label>
      {!asset.url && <label>{t("Source URL")}<input value={draft.url} onChange={e=>set({...draft,url:e.target.value})}/></label>}
      <div className="desk-row">
        <label>{t("Recorded on / location")}<input maxLength={100} value={draft.captured} onChange={e=>set({...draft,captured:e.target.value})}/></label>
        <label>{t("Expiry · optional")}<input type="date" value={draft.expires||""} onChange={e=>set({...draft,expires:e.target.value})}/></label>
      </div>
      <label>{t("On-screen credit")}<input maxLength={90} value={draft.credit||""} onChange={e=>set({...draft,credit:e.target.value})}/></label>
      <label>{t("Keywords for matching narration")}<input maxLength={180} value={draft.tags||""} onChange={e=>set({...draft,tags:e.target.value})}/></label>
      <small>{t("Changing this record requires reapplying previously used versions.")}</small>
      <button className="button" disabled={draft.status==="approved" && !draft.basis?.trim()} onClick={()=>save(draft)}><Check size={15}/>{t("Save usage record")}</button>
    </div>
  </details>;
}

function ShotSuggestions({asset, detail, segment, run, seek}:{
  asset:Asset; detail:Detail; segment:Segment; run:Run; seek:(time:number)=>void;
}){
  const {t}=useI18n();
  const [from,setFrom]=useState(0);
  const [to,setTo]=useState(asset.duration);
  const [model,setModel]=useState("gemini-3.5-flash");
  const [allow,setAllow]=useState(false);
  const [shots,setShots]=useState<{start_ms:number;end_ms:number;reason:string}[]>([]);
  const valid=from>=0 && to<=asset.duration && to-from>=segment.playback_seconds;
  function find(){
    setShots([]);
    run(async()=>{
      try {
        setShots(await api<typeof shots>(projectRoute(detail.id)+"/suggest-clip",{
          asset:asset.id,grant:asset.revision,revision:detail.revision,index:segment.index,
          from_ms:Math.round(from*1000),to_ms:Math.round(to*1000),allow_frames:allow,model,
        }));
      } finally {setAllow(false);}
    });
  }
  return <details className="desk-review yt-shots">
    <summary>{t("Suggest shots from this original")}</summary>
    <div className="desk-list">
      <small>{t("Sample the full file or narrow the interval. Review each suggestion before using it.")}</small>
      <div className="desk-row">
        <label>{t("From (seconds)")}<input type="number" min={0} step=".1" value={from}
          onChange={e=>{setFrom(+e.target.value);setShots([]);}}/></label>
        <label>{t("To (seconds)")}<input type="number" max={asset.duration} step=".1" value={to}
          onChange={e=>{setTo(+e.target.value);setShots([]);}}/></label>
      </div>
      <label>{t("Google multimodal model")}<input maxLength={67} value={model}
        onChange={e=>setModel(e.target.value)}/></label>
      <label className="desk-check"><input type="checkbox" checked={allow} onChange={e=>setAllow(e.target.checked)}/>
        {t("I authorize sending up to 12 reduced frames and this segment's text to Google for this request. Charges may apply.")}</label>
      {!valid && <small className="desk-error">{t("Choose an earlier start or a longer clip.")}</small>}
      <button className="button" disabled={!valid || !allow || !model.trim()} onClick={find}>
        {t("Find matching shots")}</button>
      {shots.map(s=><article className="desk-source" key={s.start_ms}>
        <p>{s.reason}</p>
        <button className="button" onClick={()=>seek(s.start_ms/1000)}>
          {t("Use start time")} · {(s.start_ms/1000).toFixed(2)} – {(s.end_ms/1000).toFixed(2)}
        </button>
      </article>)}
    </div>
  </details>;
}

function Inspect({asset,project,run,replace,advance}:{asset:Asset;project?:ProjectTarget;run:Run;replace:(a:Asset)=>void;advance:(index:number)=>void}){
  const {t}=useI18n();
  const [start,setStart]=useState((asset.start_ms || 0)/1000);
  const [role,setRole]=useState("illustration");
  const [verified,verify]=useState(false);
  const video=useRef<HTMLVideoElement>(null);
  const clip=useRef(false);
  const segment=project?.segment;
  const seconds=segment?.playback_seconds || 0;
  const end=start+seconds;
  const isVideo=asset.kind==="video";
  const validRange=!isVideo || (seconds>0 && start>=0 && end<=asset.duration+.001);
  const usable=asset.status==="approved" && !expired(asset) && asset.usable!==false;
  const missingDate=(role==="event" || role==="archive") && !asset.captured.trim();
  const seek=(value:number)=>{
    clip.current=false;
    setStart(value);
    if(video.current && Number.isFinite(value)) video.current.currentTime=Math.max(0,value);
  };
  const next = project && segment && nextUnbound(project.detail,segment.index);
  const blocked = !usable || !validRange || (role==="event" && !verified) || missingDate;
  function apply(continueEditing: boolean) {
    if (!project || !segment || blocked) return;
    run(async()=>{
      const updated = await api<Detail>(projectRoute(project.detail.id)+"/apply-media",{
        index:segment.index,revision:project.detail.revision,asset:asset.id,grant:asset.revision,
        in_ms:Math.round(start*1000),role,verified,
      });
      const following = continueEditing && nextUnbound(updated, segment.index);
      project.update(updated,segment.index,!!following);
      if(following) advance(following.index);
    });
  }
  return <div className="desk-list">
    {isVideo ? <video controls ref={video} src={catalogMedia(asset.id)} preload="metadata" onTimeUpdate={e=>{
      if(clip.current && e.currentTarget.currentTime>=end){e.currentTarget.pause();clip.current=false;}
    }}/> : <img className="desk-poster" src={catalogMedia(asset.id)} alt={asset.name}/>}
    <strong>{asset.name}</strong>
    <small>{asset.width} × {asset.height} · {(asset.size/1048576).toFixed(2)} {t("MB")} {isVideo && " · "+asset.duration.toFixed(2)+"s"}</small>
    {asset.url && <a href={asset.url} target="_blank" rel="noreferrer noopener">{asset.author} {asset.license} · {t("Read source")}</a>}
    {asset.card && <p>{asset.card}</p>}
    {expired(asset) && <small className="desk-error">{t("Permission expired")}</small>}
    {project && segment && <>
      {isVideo && <div className="desk-range">
        <label>{t("Start in seconds")}<input type="number" step=".01" min={0} max={asset.duration} value={start} onChange={e=>seek(+e.target.value)}/></label>
        <button className="button small" onClick={()=>seek(+(video.current?.currentTime||0).toFixed(3))}>{t("Use playhead")}</button>
        <button className="button small" disabled={!validRange} onClick={()=>{
          if(video.current){video.current.currentTime=start;clip.current=true;video.current.play().catch(()=>{clip.current=false;});}
        }}>{t("Preview cut")}</button>
        <small>{t("End")} {t(end.toFixed(3)+"s")} · {t("Original speed · narration only")}</small>
        {!validRange && <small className="desk-error">{seconds ? t("Choose an earlier start or a longer clip.") : t("Generate the narration first.")}</small>}
      </div>}
      {isVideo && usable && seconds>0 && <ShotSuggestions key={project.detail.revision} asset={asset}
        detail={project.detail} segment={segment} run={run} seek={seek}/>}
      {!asset.card && <select aria-label={t("Presentation")} value={role} onChange={e=>{setRole(e.target.value); verify(false);}}>
        <option value="illustration">{t("Illustration · labeled")}</option>
        <option value="generated">{t("AI illustration · labeled")}</option>
        <option value="archive">{t("Archive · dated")}</option>
        <option value="event">{t("Footage of this event")}</option>
      </select>}
      {role==="event" && <label className="desk-check"><input type="checkbox" checked={verified} onChange={e=>verify(e.target.checked)}/>
        {t("I verified this event, location and date.")}</label>}
      {missingDate && <small className="desk-error">{t("Add the filming date and place below.")}</small>}
      <button className="button primary" disabled={blocked} onClick={()=>apply(false)}>
        <Lock size={14}/>{segment.binding ? t("Replace and lock") : t("Apply and lock")}</button>
      {next && <button className="button apply-next" disabled={blocked} onClick={()=>apply(true)}>
        {t(segment.binding ? "Replace and go to segment {index}" : "Lock and go to segment {index}",{index:next.index})}
      </button>}
    </>}
    <Review asset={asset} save={draft=>run(async()=>replace({...await api<Asset>("/discovery/review",draft),start_ms:Math.round(start*1000)}))}/>
  </div>;
}

export default function MediaDesk({close,project:target,initialTab="local"}:{close:()=>void;project?:ProjectTarget;initialTab?:"local"|"ledger"|"youtube"|"online"}){
  const {t}=useI18n();
  const [section,chooseSection]=useState(target?.segment?.index);
  const project=target && {...target,segment:target.detail.segments.find(s=>s.index===section)};
  const [assets,setAssets]=useState<Asset[]>([]);
  const [selected,setSelected]=useState("");
  const [busy,setBusy]=useState(false);
  const [error,setError]=useState("");
  const [filter,filterBy]=useState("");
  const [tab,switchTo]=useState<string>(initialTab);
  const [confirmation,setConfirmation]=useState("");
  const [onlineSearched,setOnlineSearched]=useState(false);
  const [remote,setRemote]=useState<Found[]>([]);
  const [loading,setLoading]=useState(false);
  const [kind,setKind]=useState("image");
  const [ledger,setLedger]=useState<Record<string,MediaBinding>>({});
  const [scope,setScope]=useState("all");
  const brief=project?.detail.state.brief;
  const [query,setQuery]=useState(brief?.query||"");
  const [summary,setSummary]=useState(brief?.angle||"");
  const [source,setSource]=useState("");
  const [url,setUrl]=useState("");
  const index=project?.segment?.index;
  const prefix=project && projectRoute(project.detail.id);
  const yt = useSearchProgress(brief && tab !== "youtube" ? project?.detail.id : undefined)?.youtube;
  const ytCount = yt==="searching" ? "…" : yt==="failed" ? "!" : String(yt ?? "");
  const upload=useRef<HTMLInputElement>(null);
  useEffect(()=>{
    let mounted=true, timer:ReturnType<typeof setTimeout>;
    const refresh=async()=>{
      if(prefix){
        const got=await api<Results>(prefix+"/materials?index="+(index||0));
        if(!mounted)return;
        setOnlineSearched(!!got.online.query);
        setAssets(got.assets); setRemote(got.online.items);setLoading(got.running);
        if(got.online.errors.length && !got.running)setError(t("Some media sources could not be reached."));
        if(got.running)timer=setTimeout(()=>refresh().catch(e=>setError(String(e))),2200);
      }else{
        const rows=await api<Asset[]>("/discovery/assets");if(mounted)setAssets(rows);
      }
    };
    refresh().catch(e=>setError(t(e instanceof Error ? e.message : String(e))));
    if(prefix)api<{segments?:Record<string,MediaBinding>}>(prefix+"/sources").then(x=>setLedger(x.segments||{})).catch(e=>setError(String(e)));
    return ()=>{mounted=false;clearTimeout(timer);};
  },[prefix,index,t]);
  const replace=(item:Asset)=>{
    setAssets(prev=>{
      const old=prev.find(a=>a.id===item.id);
      return [{...item,linked:old?.linked,match:old?.match},...prev.filter(a=>a.id!==item.id)];
    });setSelected(item.id);filterBy("");setScope("all");switchTo("local");
  };
  const run:Run=async fn=>{
    setError("");setBusy(true);
    try {await fn();} catch(e){setError(t(String(e).replace(/^Error: /,"")));} finally{setBusy(false);}
  };
  const list=assets.filter(a=>(scope==="all" || (scope==="project" ? a.linked : a.kind===scope)) &&
    [a.name,a.captured,a.author,a.tags].join(" ").toLowerCase().includes(filter.toLowerCase()));
  const active=list.find(a=>a.id===selected)||list[0];
  const segment=project?.segment;
  const tabs=["local","online","card","youtube",...(prefix?["ledger"]:[])];
  const stateLabel=(status:string)=>({approved:t("Cleared for use"),unknown:t("Pending review"),blocked:t("Do not use"),research_only:t("Research only")}[status]);
  const usableCount = assets.filter(a=>a.usable && !expired(a)).length;
  const title = project ? t("Project media") : t("All media");
  return <section className="desk-surface" role="dialog" aria-modal="true" aria-label={title}>
    <header className="desk-head"><Film size={22}/><h2>{title}</h2>
      <small>{segment ? t("Segment {index}",{index:segment.index})+" · "+segment.playback_seconds.toFixed(2)+"s" : project?.detail.id}</small>
      <input hidden type="file" ref={upload} accept=".png,.jpg,.jpeg,.webp,.mp4,.mov,.webm" onChange={e=>{
        const file=e.target.files?.[0];e.target.value="";
        if(file)run(async()=>replace(await api<Asset>("/discovery/import?name="+encodeURIComponent(file.name),file)));
      }}/>
      <button className="button" disabled={busy} onClick={()=>upload.current?.click()}><Import size={15}/>{t("Import local media")}</button>
      <button className="button" disabled={busy} onClick={close} aria-label={t("Return to projects")}><X size={16}/></button>
    </header>
    {busy && <small className="desk-note" role="status">{t("Processing…")}</small>}
    {confirmation && <small className="desk-note" role="status">{confirmation}</small>}
    {error && <p role="alert" className="desk-error">{error}</p>}
    <fieldset className="desk-grid" disabled={busy}>
      <aside className="desk-sidebar">
        {tabs.map((key,i)=><button key={key} aria-pressed={tab===key} onClick={()=>switchTo(key)}>
          {[ t("Local library"), t("Online media"), t("Source card"), t("YouTube"), t("Export credits") ][i]}
          {key==="online" && (loading ? " …" : onlineSearched || remote.length ? " "+remote.length : "")}
          {key==="youtube" && ytCount && " "+ytCount}
        </button>)}
        {project && <><h4>{t("Project coverage")}</h4>
          <small>{project.detail.segments.filter(s=>s.binding && !project.detail.state.media_issues?.some(x=>x.index===s.index)).length}
            {" / "}{project.detail.segments.length} {t("library visuals")}</small></>}
        {segment && <small>{t("{count} usable for this segment",{count:usableCount})}</small>}
        {project && !!project.detail.segments.length && <label>
          {t("Apply to segment")}
          <select value={section||""} onChange={e=>{chooseSection(+e.target.value || undefined);setSelected("");setConfirmation("");}}>
            <option value="">{t("Browse only")}</option>
            {project.detail.segments.map(s=><option key={s.index} value={s.index}>
              {s.index} · {s.content.slice(0,12)}
            </option>)}
          </select>
        </label>}
        {segment && <><h4>{t("Narration")}</h4><p>{segment.content}</p>
          {segment.binding && <><strong><Lock size={13}/> {segment.binding.name}</strong>
            <button className="button" onClick={()=>run(async()=>project!.update(await api<Detail>(prefix+"/release-media",
              {index,revision:project!.detail.revision}),segment.index))}>{t("Release and restore")}</button></>}</>}
      </aside>
      {tab==="local" && <>
        <div className="desk-results">
          <div className="desk-row"><input value={filter} placeholder={t("Filter media")} onChange={e=>filterBy(e.target.value)}/>
          <select aria-label={t("Media type")} value={scope} onChange={e=>setScope(e.target.value)}>
            <option value="all">{t("All media")}</option>
            {prefix && <option value="project">{t("This project")}</option>}
            <option value="video">{t("Video footage")}</option><option value="image">{t("Photos and cards")}</option>
          </select></div>
          {list.map(a=><button className="desk-tile" key={a.id} aria-pressed={active?.id===a.id} onClick={()=>setSelected(a.id)}>
            <img alt="" loading="lazy" src={catalogPoster(a.id)} onError={e=>e.currentTarget.hidden=true}/>
            <strong>{a.kind==="video"?<Film size={15}/>:<Image size={15}/>} {a.name}</strong>
            <small>{expired(a) ? t("Permission expired") : stateLabel(a.status)} {a.captured} {a.duration>0 && a.duration.toFixed(1)+"s"}</small>
            {!!a.match?.length && <small>{t("Matching tags")} · {a.match.join(" · ")}</small>}
            {!!a.topic_match?.length && <small>{t("Topic match")} · {a.topic_match.join(" · ")}</small>}
          </button>)}
          {!list.length && <p>{t("Import a photo or video, search online, or create a source card.")}</p>}
        </div>
        <div className="desk-inspector">{active ? <Inspect key={active.id+active.revision+"-"+section} asset={active} project={project} run={run} replace={replace}
          advance={next=>{
            setConfirmation(t("Media locked to segment {index}",{index:section || 0}));
            chooseSection(next);setSelected("");filterBy("");setScope("all");setAssets([]);
          }}/> :
          <div className="desk-empty"><Film size={34}/><h2>{t("Build your media collection")}</h2>
            <p>{t("Review the source and permissions before adding media to a segment.")}</p></div>}</div>
      </>}
      {tab==="youtube" && <YouTubePane prefix={prefix} brief={brief} segment={segment}
        importVideo={(file,id,start)=>run(async()=>{
          const params=new URLSearchParams({name:file.name,youtube:id,start_ms:String(start)});
          const item=await api<Asset>("/discovery/import?"+params,file);
          replace(item);
        })}/>}
      {tab==="online" && <div className="desk-wide desk-list">
        <h2>{t("Search Wikimedia Commons")}</h2>
        <form className="desk-row" onSubmit={e=>{e.preventDefault();run(async()=>{
          setRemote(await api<Found[]>("/discovery/search",{kind,query}));setOnlineSearched(true);
        });}}>
          <input required value={query} maxLength={140} placeholder={t("Subject or location · try English as well")} onChange={e=>setQuery(e.target.value)}/>
          <select aria-label={t("Media type")} value={kind} onChange={e=>setKind(e.target.value)}>
            <option value="image">{t("Photos")}</option><option value="video">{t("Video footage")}</option>
          </select>
          <button className="button primary" disabled={loading}><Search size={14}/>{t("Find media")}</button>
        </form>
        <small>{t("Check the original file, filming date and licence before importing. Search results are not verified footage.")}</small>
        {!remote.length && !error && <p>{loading ? t("Processing…") : t(onlineSearched ? "No online results. Try different terms." : "No candidates yet. Try a short search.")}</p>}
        {remote.map(r=><article key={r.id} className="desk-source desk-tile">
          {r.thumb && <img alt="" loading="lazy" src={catalogPoster(r.id,true)} onError={e=>e.currentTarget.hidden=true}/>}
          <strong>{r.kind==="video" ? <Film size={15}/> : <Image size={15}/>} {r.name}</strong>
          <small>{r.author} · {r.license} · {(r.size/1048576).toFixed(1)} {t("MB")}</small>
          <div className="desk-row"><a href={r.url} target="_blank" rel="noreferrer noopener">{t("View file page")}</a>
            <button className="button small" onClick={()=>run(async()=>replace(await api<Asset>("/discovery/fetch",{id:r.id})))}>
              {t("Import for review")}</button></div>
        </article>)}
      </div>}
      {tab==="card" && <div className="desk-wide desk-list">
        <h2><FileText size={19}/> {t("Source card")}</h2>
        {brief?.sources.map(s=><button className="button" key={s.id} onClick={()=>{setUrl(s.url);setSource(s.host+" · "+(s.published?new Date(s.published*1000).toLocaleDateString():""));}}>
          {s.host} · {t("Use these source details")}</button>)}
        <label>{t("Verified summary · up to 110 characters")}<textarea rows={4} maxLength={110} value={summary} onChange={e=>setSummary(e.target.value)}/></label>
        <label>{t("Publisher and date")}<input maxLength={80} value={source} onChange={e=>setSource(e.target.value)}/></label>
        <label>{t("Source URL")}<input value={url} onChange={e=>setUrl(e.target.value)}/></label>
        <button className="button primary" disabled={!source.trim()||!summary.trim()||summary.length>110}
          onClick={()=>run(async()=>replace(await api<Asset>("/discovery/card",{title:summary,source,url})))}>
          {t("Make a card for review")}</button>
      </div>}
      {tab==="ledger" && <div className="desk-wide desk-list">
        <h2>{t("Export credits")}</h2>
        {!Object.keys(ledger).length && <p>{t("No library media in a completed export yet.")}</p>}
        {Object.entries(ledger).map(([i,b])=><article className="desk-source" key={i}>
          <strong>{t("Segment {index}",{index:i})}</strong>
          {(b.shots || [b]).map((part,n)=><div key={n}>
            <p>{part.name} · {part.credit} {b.kind==="video" && part.in_ms/1000+" – "+part.out_ms/1000+"s"}</p>
            {!b.shots && <small>{[b.card_source,b.captured,b.author,b.license].filter(Boolean).join(" · ")}</small>}
            {part.url && <a href={part.url} target="_blank" rel="noreferrer noopener">{part.url}</a>}
            {"license_url" in part && part.license_url && <> · <a href={part.license_url} target="_blank" rel="noreferrer noopener">{part.license}</a></>}
          </div>)}
        </article>)}
      </div>}
    </fieldset>
  </section>;
}
