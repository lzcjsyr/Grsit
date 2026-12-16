import { Film } from "lucide-react";
import { useState } from "react";
import { useI18n } from "../i18n";
import { parseYouTubeLink } from "../youtube";
import type { AutoRunOptions } from "../types";
import "./auto-footage.css";

type Choice = NonNullable<AutoRunOptions["footage"]>;

export default function AutoFootage({value, disabled, onChange}: {
  value?: Choice; disabled: boolean; onChange: (value?: Choice) => void;
}) {
  const {t} = useI18n();
  const [text, setText] = useState("");
  const youtube = value?.source === "youtube" || value?.source === "links";
  function changeSource(source: Choice["source"]) {
    setText("");
    onChange({source, replace:value?.replace, approved:false});
  }
  function changeLinks(input:string) {
    setText(input);
    const parsed = input.split(/\r?\n/).filter(s=>s.trim()).map(parseYouTubeLink);
    const links = parsed.length <= 6 && parsed.every(item=>item && item.start<14400)
      ? parsed.filter(item=>item!==null) : [];
    onChange({source:"links", replace:value?.replace, links, approved:false});
  }
  return <fieldset className="auto-footage" disabled={disabled}>
    <label className="checkbox">
      <input type="checkbox" checked={!!value} onChange={e=>onChange(e.target.checked ? {source:"commons"} : undefined)}/>
      <Film size={16}/><strong>{t("Automatically find and edit footage")}</strong>
    </label>
    {value && <>
      <label className="field"><span>{t("Footage source for this run")}</span>
        <select value={value.source} onChange={e=>changeSource(e.target.value as Choice["source"])}>
          <option value="commons">{t("Wikimedia Commons + cleared library videos")}</option>
          <option value="youtube">{t("Search YouTube automatically + cleared library videos")}</option>
          <option value="links">{t("Use specific YouTube links")}</option>
          <option value="library">{t("Cleared library videos only")}</option>
        </select>
      </label>
      {value.source==="commons" && <small>{t("Search Commons with topic and narration keywords. Use CC0, public domain and attributed CC BY videos.")}</small>}
      {value.source==="youtube" && <small>{t("Send up to four keyword searches to YouTube. Use saved filters and only Creative Commons results. Enable YouTube and save a search key first.")}</small>}
      {value.source==="links" && <label className="field">
        <span>{t("One YouTube link per line, up to six. Start times are supported.")}</span>
        <textarea rows={3} spellCheck={false} value={text} onChange={e=>changeLinks(e.target.value)} placeholder="https://youtu.be/…"/>
      </label>}
      {youtube && <label className="checkbox">
        <input type="checkbox" checked={!!value.approved} onChange={e=>onChange({...value,approved:e.target.checked})}/>
        <span>{t("I have YouTube’s written download approval and the rights to edit and reuse the selected videos. Save originals to the local library for this production.")}</span>
      </label>}
      <label className="checkbox">
        <input type="checkbox" checked={!!value.replace} onChange={e=>onChange({...value,replace:e.target.checked})}/>
        <span>{t("Also replace finished, unlocked visuals")}</span>
      </label>
      <small>{t("Cuts follow the voice track. Locked visuals stay in place. Unmatched segments use narration cards. If no footage matches, the run stops. Standard assembly is used for this run.")}</small>
    </>}
  </fieldset>;
}
