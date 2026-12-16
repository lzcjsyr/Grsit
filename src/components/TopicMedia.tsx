import { useEffect, useState } from "react";
import { Film, Image } from "lucide-react";
import { api, projectRoute } from "../api";
import { useI18n } from "../i18n";

type SearchState = number | "searching" | "failed" | null;
type Progress = {online: SearchState; youtube: SearchState};

export function useSearchProgress(id?: string) {
  const [progress, setProgress] = useState<Progress>();
  useEffect(() => {
    setProgress(undefined);
    if (!id) return;
    let closed = false, timer: ReturnType<typeof setTimeout>;
    const read = async () => {
      try {
        const next = await api<Progress>(projectRoute(id) + "/search-progress");
        if (closed) return;
        setProgress(next);
        // YouTube references expire in memory. Recheck only the local snapshot.
        const wait = Object.values(next).includes("searching") ? 2000 : next.youtube !== null ? 30000 : 0;
        if (wait) timer = setTimeout(read, wait);
      } catch {
        // The library remains available even when its optional summary is unavailable.
        if (!closed) setProgress(undefined);
      }
    };
    void read();
    return () => { closed = true; clearTimeout(timer); };
  }, [id]);
  return progress;
}

export default function TopicMedia({ id, disabled, open }: {
  id?: string;
  disabled: boolean;
  open: (tab: keyof Progress) => void;
}) {
  const { t } = useI18n();
  const progress = useSearchProgress(id);
  if (!progress || (progress.online === null && progress.youtube === null)) return null;
  return <div className="topic-progress" role="status">
    {(["online", "youtube"] as const).map(key=>{
      const value = progress[key];
      if (value === null) return null;
      const Icon = key === "youtube" ? Film : Image;
      return <button key={key} disabled={disabled} onClick={()=>open(key)}>
        <Icon size={13}/>{key === "youtube" ? t("YouTube references") : t("Online media")}
        <strong>{value === "searching" ? t("Searching…") : value === "failed" ? t("Search failed") : value}</strong>
      </button>;
    })}
  </div>;
}
