import { FolderOpen, ListChecks } from "lucide-react";
import { useI18n } from "../i18n";
import type { Detail } from "../types";

export default function Delivery({ detail, chosen, disabled, show, credits, covers }: {
  detail: Detail;
  chosen?: string;
  disabled: boolean;
  show: (path: string) => void;
  credits: () => void;
  covers?: () => void;
}) {
  const { t } = useI18n();
  const stale = detail.state.stale;
  const row = (name: string, path: string, changed: boolean) =>
    <div className="delivery-file" key={path}>
      <span>{name}</span><small className={changed ? "delivery-warning" : ""}>{changed ? t("Out of date") : path}</small>
      <button className="button small" title={path} onClick={()=>show(path)}><FolderOpen size={13}/>{t("Show file")}</button>
    </div>;
  if (!detail.exports.length && !chosen) return null;
  return <details className="delivery">
    <summary><ListChecks size={16}/>{t("Delivery checklist")}<small>{detail.exports.length ? t("Video and credits") : t("No video yet")}</small></summary>
    {detail.raw.video_titles?.[0] && <strong>{detail.raw.video_titles[0]}</strong>}
    {detail.exports.map(path => row(path === "final_video.mp4" ? t("Main video") : t("3:4 version"), path,
      !!stale["5"] || (path !== "final_video.mp4" && !!detail.state.three_by_four_stale)))}
    {chosen ? row(t("Cover"), chosen, !!stale["6"]) : <div className="delivery-file"><span>{t("Cover · optional")}</span>
      {covers && <button className="button small" onClick={covers}>{t("Covers")}</button>}</div>}
    <div className="delivery-actions">
      <button className="button small" onClick={()=>show("")}><FolderOpen size={13}/>{t("Show project folder")}</button>
      <button className="button small" disabled={disabled} onClick={credits}>{t("Export credits")}</button>
    </div>
  </details>;
}
