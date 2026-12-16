import { ArrowRight, BookOpen, ClipboardPaste, FolderOpen, Newspaper, PenLine } from "lucide-react";
import { isTauri } from "@tauri-apps/api/core";
import { useI18n } from "../i18n";
import type { Project } from "../types";
import type { StartMode } from "../workflow";

export default function CreationStart({ projects, disabled, onCreate, onTopics, onProject, openFolder }: {
  projects: Project[];
  disabled: boolean;
  onCreate: (mode: StartMode) => void;
  onTopics: () => void;
  onProject: (id: string) => void;
  openFolder: () => void;
}) {
  const { t } = useI18n();
  const choices = [
    { icon: Newspaper, title: t("Start with news"), hint: t("Pick a story and gather sources"), choose: onTopics },
    { icon: BookOpen, title: t("Import sources"), hint: t("Write from a book, file or folder"), choose: () => onCreate("source") },
    { icon: ClipboardPaste, title: t("Paste a manuscript"), hint: t("Go straight to the text editor"), choose: () => onCreate("paste") },
    { icon: PenLine, title: t("Free writing"), hint: t("Start with an idea or a blank page"), choose: () => onCreate("direct") },
  ];
  const recent = projects.filter(p=>!p.problem).sort((a,b)=>b.modified-a.modified).slice(0,4);
  return <div className="creation-home"><section>
    <h1>{t("What would you like to make?")}</h1>
    <div className="creation-choices">
      {choices.map(({icon: Icon, title, hint, choose}) => <button key={title} disabled={disabled} onClick={choose}>
        <Icon size={22}/><strong>{title}</strong><small>{hint}</small><ArrowRight size={16}/>
      </button>)}
    </div>
    <div className="creation-recent">
      <h2>{t("Recent projects")}</h2>
      <button className="button small" disabled={disabled || !isTauri()} onClick={openFolder}>
        <FolderOpen size={14}/>{t("Open project folder")}
      </button>
    </div>
    {!recent.length && <p className="small-muted">{t("Projects you create will appear here.")}</p>}
    {recent.map(p=><button key={p.id} className="recent-choice" onClick={()=>onProject(p.id)} title={p.path}>
      <FolderOpen size={15}/><span>{p.source_name || p.name}</span>
      <small>{p.segments ? t("{count} segments", {count:p.segments}) : t("Writing")}</small><ArrowRight size={14}/>
    </button>)}
  </section></div>;
}
