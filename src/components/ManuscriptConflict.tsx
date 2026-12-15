import { useEffect, useRef, useState } from "react";
import { CircleAlert } from "lucide-react";
import { useI18n } from "../i18n";
import type { MetadataField, MetadataSelections, TextData } from "../types";

const fields: [MetadataField, string][] = [
  ["video_titles", "video titles"], ["golden_quotes", "golden quotes"],
  ["cover_titles", "cover titles"], ["cover_subtitles", "cover subtitles"],
];

function Version({ name, data, choices }: {name: string; data: TextData; choices?: MetadataSelections}) {
  const { t } = useI18n();
  return <div>
    <strong>{name}</strong>
    <pre>{data.content || t("No saved manuscript")}</pre>
    <small>{t("Source name")} · {data.source_name || "—"}</small>
    {fields.map(([field, label]) => data[field]?.length ? <small key={field}>
      {t(label)} · {data[field]!.map((value, i) =>
        ((choices?.[field] ?? 0) === i ? "✓ " : "") + value).join(" / ")}
    </small> : null)}
  </div>;
}

export default function ManuscriptConflict({ draft, disk, selections, disabled, onResolve }: {
  draft: TextData;
  disk: TextData;
  selections: MetadataSelections;
  disabled: boolean;
  onResolve: (choice: "draft" | "disk") => void;
}) {
  const { t } = useI18n();
  const [choice, choose] = useState<"draft" | "disk" | null>(null);
  const panel = useRef<HTMLElement>(null);
  useEffect(() => { panel.current?.scrollIntoView({block:"nearest"}); }, []);
  useEffect(() => { choose(null); }, [draft, selections]);
  return <section className="manuscript-conflict" ref={panel}>
    <h3 role="alert"><CircleAlert size={16}/>{t("The manuscript changed on disk. Both versions are available.")}</h3>
    <div className="version-pair">
      <Version name={t("Current draft")} data={draft} choices={selections}/>
      <Version name={t("Disk version")} data={disk}/>
    </div>
    <p>{t(choice === "draft" ? "Replace the manuscript on disk? Its current version will be kept in revision history."
      : choice === "disk" ? "Discard your unsaved text and title changes and load the disk version?"
      : "Compare the versions or edit your draft below before choosing.")}</p>
    {choice ? <>
      <button className="button small" disabled={disabled} onClick={()=>choose(null)}>{t("Cancel")}</button>
      <button className="button small confirm-version" disabled={disabled} onClick={()=>onResolve(choice)}>
        {t(choice==="draft" ? "Confirm replacement" : "Discard draft and reload")}
      </button>
    </> : <>
      <button className="button small use-draft" disabled={disabled} onClick={()=>choose("draft")}>{t("Save my version")}</button>
      <button className="button small use-disk" disabled={disabled} onClick={()=>choose("disk")}>{t("Use disk version")}</button>
    </>}
  </section>;
}
