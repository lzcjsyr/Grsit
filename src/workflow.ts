import type { Detail, Stage } from "./types";

export type StartMode = "source" | "paste" | "direct";

export function canKeepOutputs(d: Detail, step: Stage, opening: boolean) {
  const stale = d.state.stale[step];
  if (step === "5") return d.ready["5"] && Boolean(stale ||
    (d.state.three_by_four_stale && d.exports.includes("final_video_3x4.mp4")));
  if (step !== "3" && step !== "4") return Boolean(stale && d.ready[step]);
  if (!stale && !(step === "4" && d.state.summary_stale)) return false;
  const affected = (n: number) => !stale?.segments.length || stale.segments.includes(n);
  const field = step === "3" ? "audio" : "visual";
  return Boolean((opening && affected(0) && d.opening[field]) ||
    d.segments.some(s => affected(s.index) && s[field]));
}

export function nextUnbound(d: Detail, current: number) {
  const candidates = d.segments.filter(s => s.index !== current && !s.binding);
  return candidates.find(s => s.index > current) || candidates[0];
}

export function coverText(d: Detail | null) {
  const first = (...lists: unknown[]) => {
    for (const list of lists)
      for (const item of Array.isArray(list) ? list : [list]) {
        const text = String(item ?? "").trim();
        if (text) return text;
      }
    return "";
  };
  return {
    title: first(d?.raw.cover_titles, d?.script.cover_titles, d?.raw.video_titles, d?.script.video_titles),
    subtitle: first(d?.raw.cover_subtitles, d?.script.cover_subtitles),
    quote: first(d?.script.golden_quotes, d?.raw.golden_quotes),
  };
}
