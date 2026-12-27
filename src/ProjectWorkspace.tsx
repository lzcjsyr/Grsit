import { useI18n } from "./i18n";
import { canKeepOutputs, coverText, type StartMode } from "./workflow";
import CreationStart from "./components/CreationStart";
import Delivery from "./components/Delivery";
import TopicMedia from "./components/TopicMedia";
import ManuscriptConflict from "./components/ManuscriptConflict";
import { useCallback, useEffect, useId, useRef, useState } from "react";
import type { ProjectTab, WorkspaceStatus } from "./workspace-tabs";
import {
  ArrowRight,
  Check,
  CheckCircle2,
  ChevronDown,
  ChevronRight,
  FileText,
  Film,
  FolderOpen,
  FolderSearch,
  History,
  Image,
  Layers,
  ListPlus,
  ListVideo,
  Loader2,
  Maximize2,
  Music2,
  PanelRightOpen,
  Play,
  Plus,
  RefreshCw,
  Save,
  KeyRound,
  Settings2,
  ShieldCheck,
  TerminalSquare,
  Trash2,
  Undo2,
  X,
  Zap,
} from "lucide-react";
import { invoke, isTauri } from "@tauri-apps/api/core";
import { open } from "@tauri-apps/plugin-dialog";
import {
  api,
  connect,
  media,
  musicUrl,
  ProjectConflict,
  projectRoute,
} from "./api";
import type {
  AutoPlan,
  AutoRun,
  AutoRunOptions,
  Bootstrap,
  Detail,
  Job,
  Launch,
  Project,
  Settings,
  Stage,
  Take,
  TextData,
} from "./types";
import AgentPane, { type AgentHandle } from "./components/AgentPane";
import TakePicker, { type PickerAnchor } from "./components/TakePicker";
import ClipPreview from "./components/ClipPreview";
import NumberedText, { textCounts } from "./components/NumberedText";
import DeleteControl from "./components/DeleteControl";
import { clipState, clipStateLabel, numbers } from "./takes";
import Timeline, { formatTime } from "./components/Timeline";
import SettingsPanel from "./components/SettingsPanel";
import MetadataCandidates, {
  primarySelections,
} from "./components/MetadataCandidates";
import LibraryPanel from "./components/LibraryPanel";
import BrandMark from "./components/BrandMark";
import WritingSetup from "./components/WritingSetup";
import { BriefPanel } from "./components/TopicCenter";
import MediaDesk from "./components/MediaDesk";
import VisualDirection, { type DirectionHandle } from "./components/VisualDirection";
import VisualImageControls from "./components/VisualImageControls";
import CoverSetup from "./components/CoverSetup";
import AssemblyEditing from "./components/AssemblyEditing";
import AssemblySetup from "./components/AssemblySetup";
import SegmentEditor from "./components/SegmentEditor";
import { SegmentationControls, VoiceControls } from "./components/StepControls";
import { agentNames, selectedAgent } from "./agents";
import { writingOptions, sameWriting, type WritingOptions } from "./writing";
import { useCollapsed } from "./collapse";
import { parseSegmentNumbers } from "./visual-generation";
import { librarySettings } from "./library";
import { distinctGaps, keyNeeds, providerName, unmet, type NeedId } from "./keys";
import AutoProduction from "./components/AutoProduction";
import { autoNeeds } from "./autorun";
import type { KeyStatus } from "./components/ApiKeysPanel";

// Stage ids are the step numbers people see; the service translates them for the CLI engine.
const stages: {
  id: Stage;
  number: string;
  name: string;
  description: string;
  icon: typeof FileText;
}[] = [
  {
    id: "1",
    number: "1",
    name: "Writing",
    description: "Manuscript & story",
    icon: FileText,
  },
  {
    id: "2",
    number: "2",
    name: "Segments",
    description: "Structure & narration",
    icon: ListVideo,
  },
  {
    id: "3",
    number: "3",
    name: "Voice",
    description: "Recordings & delivery",
    icon: Music2,
  },
  { id: "4", number: "4", name: "Visuals", description: "Images & motion", icon: Image },
  { id: "5", number: "5", name: "Assembly", description: "Video & sound mix", icon: Film },
  { id: "6", number: "6", name: "Covers", description: "The final impression", icon: Image },
];
// Recordings, visuals and assembly leave the text as it is, so covers are made beside them.
const besideCovers: Stage[] = ["3", "4", "5"];
const stageNumber = (id: Stage) => stages.find((s) => s.id === id)?.number || id;
const clone = <T,>(data: T): T => structuredClone(data);
// The cover in use: the saved choice, else the first candidate.
const chosenCover = (d: Detail) =>
  d.state.selected_cover && d.covers.includes(d.state.selected_cover) ? d.state.selected_cover : d.covers[0];
const pathParts = (path?: string) => (path || "").split(/[\\/]/).filter(Boolean);
const folderName = (path?: string) => pathParts(path).at(-1) || path || "";
// The folders above the last one, for a compact "…/a / b" hint under a name.
const folderTail = (path: string | undefined, above: number) =>
  pathParts(path).slice(-(above + 1), -1).join(" / ");
// Where a new project folder will be created; mirrors the service's name cleanup.
const projectDestination = (location: string, name: string) => {
  const base = location.trim().replace(/[\\/]+$/, "");
  const separator = base.includes("\\") && !base.includes("/") ? "\\" : "/";
  const title = name.trim().replace(/[\\/:*?"<>|]/g, "_").replace(/^\.+|\.+$/g, "").trim();
  return base + separator + (title || "Untitled");
};

export default function ProjectWorkspace({ tab, active, onStatus, onSaver, onOpenProject, onNewTab, onTopics, mayRemove, onRemoved }: {
  tab: ProjectTab;
  active: boolean;
  onStatus: (key: string, status: WorkspaceStatus) => void;
  onOpenProject: (from: string, id: string, stage?: "1") => void;
  onNewTab: (create?: boolean) => void;
  onTopics: () => void;
  mayRemove: (ids: string[]) => string;
  onRemoved: (ids: string[]) => void;
  /** Registers this tab's "save every edit" action for closing questions; null when the tab goes away. */
  onSaver: (key: string, save: (() => Promise<boolean>) | null) => void;
}) {
  const { t, locale } = useI18n();
  const uid = useId(), shell = useRef<HTMLDivElement>(null);
  const [bootstrap, setBootstrap] = useState<Bootstrap | null>(null),
    [projects, setProjects] = useState<Project[]>([]),
    [detail, setDetail] = useState<Detail | null>(null),
    [step, setStep] = useState<Stage>(tab.initialStage || "4"),
    // Auto production replaces the step pages in the main area while it is open.
    [autoView, setAutoView] = useState(false),
    [selected, setSelected] = useState(1);
  const [draft, setDraft] = useState<TextData>({}),
    [draftSelections, setDraftSelections] = useState(() => primarySelections({})),
    [draftKind, setDraftKind] = useState<"raw" | "script">("script"),
    [draftHash, setDraftHash] = useState(""),
    [dirty, setDirty] = useState(false),
    [directionDirty, setDirectionDirty] = useState(false);
  // Visuals can hold an unsaved direction beside the narration draft.
  const unsaved = dirty || directionDirty;
  const manuscriptConflict = dirty && draftKind === "raw" && !!detail && detail.hashes.raw !== draftHash;
  const [search, setSearch] = useState(""),
    [jobs, setJobs] = useState<Job[]>([]),
    [autoruns, setAutoruns] = useState<AutoRun[]>([]),
    [launch, setLaunch] = useState<Launch | null>(null),
    [agentChoice, setAgentVisible] = useState<boolean | null>(null),
    [compact, setCompact] = useState(() => window.matchMedia("(max-width: 1199px)").matches),
    [agentWidth, setAgentWidth] = useState(352),
    [version, setVersion] = useState(0);
  const [modal, setModal] = useState<
      | "new"
      | "settings"
      | "history"
      | "generate"
      | "system"
      | "manage"
      | "library"
      | null
    >(null),
    // Projects waiting for the remove/delete confirmation in "Manage projects".
    [removeTargets, setRemoveTargets] = useState<string[] | null>(null),
    [removeFiles, setRemoveFiles] = useState(false),
    [toast, setToast] = useState(""),
    [busy, setBusy] = useState(false),
    [error, setError] = useState(""),
    [startMode, setStartMode] = useState<StartMode>("direct"),
    [newSource, setNewSource] = useState(""),
    [initialText, setInitialText] = useState(""),
    [newName, setNewName] = useState(""),
    [newLocation, setNewLocation] = useState(""),
    [scope, setScope] = useState("selected"),
    [visualScope, setVisualScope] = useState("missing"),
    [visualNumbers, setVisualNumbers] = useState(""),
    [withOpening, setWithOpening] = useState(false),
    [coverIndex, setCoverIndex] = useState(0);
  // Assembly always makes the 16:9 video; the 3:4 copy is optional and has a layout preview of its panels.
  const [exportVariant, setExportVariant] = useState<"landscape" | "portrait">("landscape"),
    [portraitView, setPortraitView] = useState<"video" | "layout" | null>(null),
    [layoutPreview, setLayoutPreview] = useState<{ project: string; path: string; stamp: number; source?: string } | null>(null),
    [layoutBusy, setLayoutBusy] = useState(false);
  const [libraryTarget, setLibraryTarget] = useState({ group: "writing_skills", id: "" });
  const [modalDirty, setModalDirty] = useState(false);
  useEffect(() => {
    if (!modal) {
      setModalDirty(false);
      setInitialText("");
    }
  }, [modal]);
  const [writingDraft, setWritingDraft] = useState<{ project: string; options: WritingOptions } | null>(null);
  const initialized = useRef(false), initializing = useRef(false);
  const projectRef = useRef(""),
    dirtyRef = useRef(false),
    jobsSeen = useRef(new Set<string>()),
    // Jobs that ended before this window opened (a reload, a reconnect) are not news.
    openedAt = useRef(Date.now() / 1000),
    // Automatic runs whose end was already announced (or that ended before this window opened).
    runsSeen = useRef(new Set<string>()),
    video = useRef<HTMLVideoElement>(null),
    revisionRef = useRef(""),
    stepRef = useRef<Stage>("4");
  dirtyRef.current = dirty;
  projectRef.current = detail?.id || "";
  stepRef.current = step;
  const notice = useCallback((message: string) => setToast(message), []);
  const agentHandle = useRef<AgentHandle>(null);
  // Visuals: the list of a part's images and clips, and the motion clip open in its preview.
  const [picker, setPicker] = useState<PickerAnchor | null>(null);
  const [mediaOpen, setMediaOpen] = useState<"local" | "ledger" | "online" | "youtube" | null>(null);
  const [destination, setDestination] = useState<Stage | "auto" | null>(null);
  const metadata = useRef<HTMLDetailsElement>(null);
  const pastedDraft = useRef<{ project: string; text: string } | null>(null);
  const focusDraft = useRef<"body" | "cover" | null>(null);
  useEffect(() => {
    const query = window.matchMedia("(max-width: 1199px)");
    const update = () => setCompact(query.matches);
    query.addEventListener("change", update);
    return () => query.removeEventListener("change", update);
  }, []);
  useEffect(() => {
    if (!active || !detail || step !== "1" || autoView || !focusDraft.current) return;
    if (focusDraft.current === "cover" && metadata.current) {
      metadata.current.open = true;
      metadata.current.querySelector<HTMLElement>(".cover-fields")?.scrollIntoView({block:"center"});
    } else shell.current?.querySelector<HTMLTextAreaElement>(".manuscript-editor")?.focus({preventScroll:true});
    focusDraft.current = null;
  }, [active, detail?.id, step, autoView]);
  const [clipView, setClipView] = useState<{ index: number; take: string } | null>(null);
  useEffect(() => {
    setPicker(null);
    setClipView(null);
  }, [step, detail?.id, autoView]);
  // Saved API keys (names only) and the Settings tab to open, for key reminders.
  const [keyStatus, setKeyStatus] = useState<KeyStatus | null>(null);
  const [settingsTab, setSettingsTab] = useState<"production" | "keys" | undefined>();
  const [sharedPreferences, setSharedPreferences] = useState<Settings>({});
  async function openSettings(tab?: "production" | "keys") {
    if (!detail) {
      try { setSharedPreferences(await api<Settings>("/settings")); }
      catch (error) { notice(String(error)); return; }
    }
    setSettingsTab(tab);
    setModal("settings");
  }
  const runningJobs = jobs.filter(
    (j) =>
      j.project === detail?.id &&
      (j.status === "running" || j.status === "cancelling"),
  );
  // The job this page waits for. Covers are drawn from the text alone, so a recording,
  // visual or assembly job leaves the Covers page free (and the reverse, in the service).
  const activeJob = runningJobs.find((j) => step !== "6" ||
    (detail?.state.settings.step6?.cover_method ?? bootstrap?.defaults.step6?.cover_method) === "agent" || !besideCovers.includes(j.step));
  // New images picked while a job runs wait here, and start together when it ends.
  const queuedJob = jobs.find((j) => j.project === detail?.id && j.status === "queued");
  const queuedParts = queuedJob ? [...(queuedJob.opening ? [0] : []), ...(queuedJob.scope || [])] : [];
  // The project's latest automatic run. While it runs it holds the project, between its jobs too.
  const autoRun = autoruns.find((r) => r.project === detail?.id) || null;
  const autoRunning = Boolean(autoRun && ["running", "stopping"].includes(autoRun.status));
  const jobLock = Boolean(activeJob) || autoRunning;
  const activeAgent = Boolean(detail?.state.agent_active);
  const savedWriting = detail ? writingOptions(detail, bootstrap) : null;
  const writing = writingDraft && writingDraft.project === detail?.id ? writingDraft.options : savedWriting;
  const writingPending = Boolean(writing && savedWriting && !sameWriting(writing, savedWriting));
  const projectTitle = detail?.raw.source_name || projects.find(p => p.id === detail?.id)?.source_name || "";
  const pendingPaste = modal === "new" && !!initialText.trim();
  const hasDraft = unsaved || writingPending || modalDirty || pendingPaste || (modal === "new" && Boolean(newName.trim()));
  const closeReason = hasDraft ? "Save your edits before closing this project tab."
    : activeAgent ? "Finish the Agent session before closing this project tab."
    : busy ? "Wait for the current action before closing this project tab." : "";
  // What a closing question lists: edits Save can store, and an open editor it cannot (one per line).
  const unsavedItems = [
    dirty && (draftKind === "raw" ? "Manuscript" : step === "2" ? "Segments" : "Narration"),
    writingPending && "Writing setup",
    directionDirty && "Content summary",
  ].filter(Boolean).join("\n");
  const manualItem = pendingPaste ? "New production" : modalDirty ? (modal === "settings" ? "Settings" : "Skills & templates") : "";
  useEffect(() => {
    onStatus(tab.key, { projectId: detail?.id, title: projectTitle, dirty: hasDraft,
      running: Boolean(runningJobs.length || activeAgent || autoRunning), interactiveAgent: Boolean(activeAgent), closeReason, unsaved: unsavedItems, manual: manualItem });
  }, [tab.key, detail?.id, projectTitle, hasDraft, runningJobs.length, activeAgent, autoRunning, closeReason, unsavedItems, manualItem, onStatus]);
  useEffect(() => {
    if (!active) {
      shell.current?.querySelectorAll<HTMLMediaElement>("audio,video").forEach(media => media.pause());
      setPicker(null); setClipView(null);
      return;
    }
    if (!bootstrap) return;
    if (isTauri()) {
      invoke<KeyStatus>("credential_status").then(setKeyStatus).catch(() => {});
    }
    api<Project[]>("/projects").then(setProjects).catch(() => {});
  }, [active, bootstrap]);
  function editWriting(options: WritingOptions) {
    if (detail) setWritingDraft({ project: detail.id, options });
  }
  async function saveWriting(options = writing) {
    if (!detail || !options || !savedWriting) return;
    if (sameWriting(options, savedWriting)) return;
    const updated = await api<Detail>(projectRoute(detail.id) + "/writing", { options, expected: savedWriting });
    if (projectRef.current === detail.id) {
      setDetail(updated);
      setWritingDraft(null);
    }
  }
  const kindFor = (s: Stage) => (s === "1" ? "raw" : "script");
  function initializeDraft(d: Detail, s: Stage) {
    const kind = kindFor(s);
    const pasted = kind === "raw" && pastedDraft.current?.project === d.id ? pastedDraft.current.text : "";
    if (pasted) pastedDraft.current = null;
    setDraftKind(kind);
    setDraft(
      clone(
        kind === "raw"
          ? {
              source_name: d.raw.source_name || d.id,
              video_titles: [],
              cover_titles: [],
              cover_subtitles: [],
              golden_quotes: [],
              ...d.raw,
              ...(pasted ? {content:pasted} : {}),
            }
          : d[kind],
      ),
    );
    setDraftHash(d.hashes[kind]);
    setDraftSelections(primarySelections(d.raw));
    setDirty(!!pasted);
  }
  async function load(id: string, s?: Stage) {
    const d = await api<Detail>(projectRoute(id));
    if (!projectRef.current && !s && !d.segments.length) {
      s = "1";
      setStep(s);
    }
    setDetail(d);
    setCoverIndex(Math.max(0, d.covers.indexOf(chosenCover(d))));
    if (revisionRef.current !== d.revision) {
      revisionRef.current = d.revision;
      setVersion((v) => v + 1);
    }
    setSelected((n) =>
      Math.min(Math.max(n, 0), Math.max(1, d.segments.length)),
    );
    if (!dirtyRef.current) initializeDraft(d, s || stepRef.current);
    return d;
  }
  async function initialize() {
    try {
      await connect();
      const [b, p] = await Promise.all([
        api<Bootstrap>("/bootstrap"),
        api<Project[]>("/projects"),
      ]);
      setBootstrap(b);
      setProjects(p);
      setError("");
      if (isTauri()) {
        invoke<KeyStatus>("credential_status").then(setKeyStatus).catch(() => setKeyStatus(null));
      }
      const remembered = localStorage.getItem("studio-project");
      const choice = tab.projectId ? p.find(x => x.id === tab.projectId) : tab.blank ? undefined :
        p.find((x) => x.id === remembered) ||
        p.find((x) => x.segments > 0) ||
        p[0];
      if (choice) await load(choice.id);
      initialized.current = true;
      if (tab.create) {
        setNewLocation(localStorage.getItem("studio-location") || b.default_location);
        setModal("new");
      }
    } catch (e) {
      setError(String(e));
    }
  }
  useEffect(() => {
    if (!initializing.current) { initializing.current = true; initialize(); }
  }, []);
  useEffect(() => {
    if (initialized.current && bootstrap && tab.projectId && tab.projectId !== projectRef.current) {
      if (tab.initialStage) setStep(tab.initialStage);
      load(tab.projectId, tab.initialStage).catch(error => setError(String(error)));
    }
  }, [tab.projectId, bootstrap]);
  useEffect(() => {
    if (!toast) return;
    const t = setTimeout(() => setToast(""), 7000);
    return () => clearTimeout(t);
  }, [toast]);
  useEffect(() => {
    if (!bootstrap) return;
    const timer = setInterval(async () => {
      try {
        const [list, runs, projects] = await Promise.all([
          api<Job[]>("/jobs"),
          api<AutoRun[]>("/autoruns"),
          active ? api<Project[]>("/projects") : Promise.resolve(null),
        ]);
        if (projects) setProjects(projects);
        setJobs(list);
        setAutoruns(runs);
        const runJobs = new Set(runs.flatMap((r) => r.steps.flatMap((s) => s.jobs)));
        for (const j of list) {
          if (
            !["queued", "running", "cancelling"].includes(j.status) &&
            !jobsSeen.current.has(j.id)
          ) {
            jobsSeen.current.add(j.id);
            if (j.project === projectRef.current && j.started >= openedAt.current) {
              await load(j.project);
              if (!runJobs.has(j.id)) notice(j.result?.message || `Step ${stageNumber(j.step)} ${j.status}`);
            }
          }
        }
        for (const r of runs) {
          if (["running", "stopping"].includes(r.status) || runsSeen.current.has(r.id)) continue;
          runsSeen.current.add(r.id);
          if (r.project !== projectRef.current || (r.ended ?? 0) < openedAt.current) continue;
          await load(r.project);
          const at = r.steps.find((s) => ["failed", "stopped"].includes(s.status));
          const name = stages.find((s) => s.id === at?.step)?.name || "";
          notice(r.status === "succeeded" ? "Production finished. Check the outputs of the completed steps."
            : r.status === "stopped" ? "Auto production stopped. Finished steps keep their outputs."
            : at?.message ? `Auto production stopped at ${name}: ${at.message}` : `Auto production stopped at ${name}.`);
        }
        if (
          projectRef.current &&
          !dirtyRef.current &&
          !list.some(
            (j) => j.project === projectRef.current && j.status === "running",
          )
        )
          await load(projectRef.current);
      } catch {
        /* Preserve the loaded project during a transient connection loss. */
      }
    }, 4000);
    return () => clearInterval(timer);
  }, [bootstrap, active]);
  /** Run a change with the busy state; failures become a notice. True when it completed. */
  async function action(fn: () => Promise<void>) {
    setBusy(true);
    try {
      await fn();
      return true;
    } catch (e) {
      notice(String(e));
      return false;
    } finally {
      setBusy(false);
    }
  }
  function goTo(target: Stage | "auto", project = detail) {
    if (!project) return;
    setSearch("");
    setAutoView(target === "auto");
    if (target === "auto") return;
    setStep(target);
    if (!["2", "3", "4", "5"].includes(target) && selected === 0) setSelected(1);
    initializeDraft(project, target);
  }
  function navigate(target: Stage | "auto") {
    if (!detail || busy) return;
    if (target === "auto" ? autoView : !autoView && step === target) return;
    if (unsaved || writingPending) {
      setDestination(target);
      return;
    }
    goTo(target);
  }
  const changeStage = (s: Stage) => navigate(s);
  const openAuto = () => navigate("auto");

  async function saveAndContinue(target: Stage | "auto") {
    if (!detail || busy || activeAgent || jobLock) return;
    setDestination(null);
    if (!(await saveEverything())) return;
    // Save may change both text hashes and downstream status. Never initialise
    // the next editor from the snapshot that preceded the save.
    await action(async () => {
      const updated = await api<Detail>(projectRoute(detail.id));
      if (projectRef.current !== updated.id) return;
      setDetail(updated);
      goTo(target, updated);
    });
  }
  function changeSegment(n: number) {
    // Segments edits every row in place; other stages edit only the selected one.
    if (dirty && step !== "2") {
      notice("Save your narration edit before selecting another segment.");
      return;
    }
    setSelected(n);
    if (step === "5" && video.current && detail) {
      const speed = Number(
        detail.state.settings.step5?.narration_speed_factor ??
          bootstrap?.defaults.step5?.narration_speed_factor ??
          1,
      );
      video.current.currentTime =
        ((openingEnabled ? detail.opening.duration || 0 : 0) +
          detail.segments
            .filter((s) => s.index < n)
            .reduce(
              (sum, s) => sum + (s.duration ?? s.estimated_duration),
              0,
            )) /
        speed;
    }
  }
  function edit(value: TextData) {
    setDraft(value);
    setDirty(true);
  }
  // Saving only marks the segments whose narration or visual type changed.
  function changedSegments() {
    const before = new Map(detail?.script.segments?.map((s) => [s.index, s]));
    return (draft.segments || [])
      .filter((s) => {
        const b = before.get(s.index);
        return !b || b.content !== s.content || (b.visualizer || "image") !== (s.visualizer || "image");
      })
      .map((s) => s.index);
  }
  async function save(expected = draftHash) {
    if (!detail) return false;
    return action(async () => {
      const updated = await api<Detail>(projectRoute(detail.id) + "/save", {
        kind: draftKind,
        value: draft,
        expected_hash: expected,
        selections: draftKind === "raw" ? draftSelections : undefined,
        segments: draftKind === "script" ? changedSegments() : undefined,
      }).catch(async error => {
        if (draftKind === "raw" && error instanceof ProjectConflict) {
          const fresh = await api<Detail>(projectRoute(detail.id));
          if (fresh.hashes.raw === expected) throw error;
          if (projectRef.current === fresh.id) setDetail(fresh);
          throw new Error(t("Compare the two versions before saving."));
        }
        throw error;
      });
      setDetail(updated);
      initializeDraft(updated, step);
      notice(draftKind === "raw" && !String(updated.raw.content || "").trim()
        ? "Writing draft saved. Generate to write the manuscript."
        : "Saved. Affected outputs are marked for generation.");
    });
  }
  function resolveManuscript(choice: "draft" | "disk") {
    if (!detail || !manuscriptConflict) return;
    // Only accept the exact revision shown in the comparison, even after confirmation.
    if (choice === "draft") {
      void save(detail.hashes.raw);
      return;
    }
    void action(async () => {
      const fresh = await api<Detail>(projectRoute(detail.id));
      if (projectRef.current !== fresh.id) return;
      setDetail(fresh);
      if (fresh.hashes.raw !== detail.hashes.raw) {
        notice("Compare the two versions before saving.");
        return;
      }
      initializeDraft(fresh, "1");
      notice("Disk version loaded.");
    });
  }
  const directionHandle = useRef<DirectionHandle>(null);
  /** Save every edit in this tab, as a closing question's Save does. False when one could not be saved. */
  async function saveEverything() {
    if (manuscriptConflict) {
      shell.current?.querySelector(".manuscript-conflict")?.scrollIntoView({block:"nearest"});
      notice("Compare the two versions before saving.");
      return false;
    }
    if (pendingPaste) return false;
    if (modalDirty) {
      notice(modal === "settings" ? "Save or close Settings in this project, then close again." : "Save or close Skills & templates in this project, then close again.");
      return false;
    }
    if (writingPending && !(await action(() => saveWriting()))) return false;
    if (directionDirty && !(await directionHandle.current?.save())) return false;
    if (dirty && !(await save())) return false;
    return true;
  }
  const saver = useRef(saveEverything);
  saver.current = saveEverything;
  useEffect(() => {
    onSaver(tab.key, () => saver.current());
    return () => onSaver(tab.key, null);
  }, [tab.key, onSaver]);
  const segment = detail?.segments.find((s) => s.index === selected),
    scriptSegment = (
      draftKind === "script" ? draft.segments : detail?.script.segments
    )?.find((s) => s.index === selected);
  // What the narration box shows: the opening quote, or the segment's (possibly unsaved) text.
  const narration = String((selected === 0 ? detail?.raw.golden_quotes?.[0] : scriptSegment?.content) || "");
  // Keys the whole production needs with this project's providers (the Writing
  // setup draft decides the writing agent), and the ones not saved yet.
  const keySettings: Settings = { ...bootstrap?.defaults };
  Object.entries(detail?.state.settings || {}).forEach(([k, v]) => (keySettings[k] = { ...keySettings[k], ...v }));
  const coverAgent = keySettings.step6?.cover_method === "agent";
  // The pane stays mounted elsewhere so a running session survives navigation.
  const assemblyAgent = keySettings.step5?.assembly_method === "agent";
  const agentStep = !autoView && ((step === "5" && assemblyAgent) || step === "1" || step === "4" || (step === "6" && coverAgent));
  const agentVisible = agentChoice ?? (!compact || activeAgent);
  const agentShown = agentStep && agentVisible;
  const missingKeys = detail ? unmet(keyNeeds(keySettings), keyStatus?.saved) : [];
  /** Remind the user (and open the API keys tab) when a step's key is not saved. */
  function keysReady(ids: NeedId[]) {
    const gap = missingKeys.find((n) => ids.includes(n.id));
    if (!gap) return true;
    notice(gap.key
      ? t("{use} needs a {provider} API key. Save it in Settings → API keys.", { use: t(gap.use), provider: t(providerName(gap.key)) })
      : t("{use} uses an unsupported provider. Choose another one in Settings.", { use: t(gap.use) }));
    openSettings(gap.key ? "keys" : "production");
    return false;
  }
  // Static images also write their shared direction first when it is missing.
  const visualNeeds = (): NeedId[] =>
    detail && (!String(detail.summary.summary || "").trim() || detail.state.summary_stale)
      ? ["direction", "images"] : ["images"];
  const openingEnabled = Boolean(
    detail?.state.settings.global?.opening_quote ??
      bootstrap?.defaults.global?.opening_quote ?? true,
  );
  let visualSelectionError = "";
  if (step === "4" && visualScope === "selected" && detail) {
    try {
      parseSegmentNumbers(visualNumbers, [...(openingEnabled ? [0] : []), ...detail.segments.map((s) => s.index)]);
    } catch (error) {
      visualSelectionError = error instanceof Error ? error.message : String(error);
    }
  }
  const [openingCollapsed, toggleOpeningPanel] = useCollapsed("opening-quote");
  const openingQuote = String(
    draft.golden_quotes?.[draftSelections.golden_quotes ?? 0] || "",
  ).trim();
  const openingSummary = !openingEnabled
    ? t("Opening quote is off")
    : openingQuote || t("No opening quote yet");
  async function toggleOpening(enabled: boolean) {
    if (!detail) return;
    await action(async () => {
      const updated = await api<Detail>(projectRoute(detail.id) + "/opening", { enabled, expected: openingEnabled });
      setDetail(updated);
      if (!enabled) { setWithOpening(false); if (selected === 0) setSelected(1); }
      notice(enabled ? "Opening quote enabled. Generate the video to apply this change." : "Opening quote disabled. Generate the video to apply this change.");
    });
  }
  const totalDuration =
    detail?.segments.reduce(
      (n, s) => n + (s.duration ?? s.estimated_duration),
      openingEnabled ? detail.opening.duration || 0 : 0,
    ) || 0;
  const reviewAudio = selected === 0 ? detail?.opening : segment;
  const current = stages.find((s) => s.id === step)!;
  const effectiveSettings = (section: string) => ({ ...(bootstrap?.defaults[section] || {}), ...(detail?.state.settings[section] || {}) });
  const step5Settings = effectiveSettings("step5"),
    panelSettings = effectiveSettings("three_by_four");
  const portraitEnabled = panelSettings.enabled !== false;
  // Assembly renders the opening clip from the quote and the background chosen in Visuals.
  const openingStatus = { enabled: openingEnabled, rendered: Boolean(detail?.opening.clip) };
  const landscapeFile = detail?.exports.includes("final_video.mp4") ? "final_video.mp4" : null,
    portraitFile = detail?.exports.includes("final_video_3x4.mp4") ? "final_video_3x4.mp4" : null;
  const assemblyStale = Boolean(detail?.state.stale["5"]),
    portraitStale = Boolean(detail?.state.three_by_four_stale);
  // The 3:4 copy shows the layout of its panels until a copy matching them exists.
  const portraitShows = portraitView ?? (portraitFile && portraitEnabled && !portraitStale ? "video" : "layout");
  const showingLayout = !autoView && step === "5" && exportVariant === "portrait" && portraitShows === "layout";
  const currentLayout = layoutPreview && layoutPreview.project === detail?.id ? layoutPreview : null;
  const variantStatus = (variant: "landscape" | "portrait"): [string, string] => {
    const file = variant === "landscape" ? landscapeFile : portraitFile;
    if (variant === "portrait" && !portraitEnabled) return ["Off", "off"];
    if (!file) return [variant === "landscape" ? "Not assembled" : "Not made yet", "empty"];
    if (assemblyStale) return ["Out of date", "stale"];
    if (variant === "portrait" && portraitStale) return ["Panels changed", "stale"];
    return ["Ready", "ready"];
  };
  const coverCopy = coverText(detail);
  function editCoverTitle() {
    focusDraft.current = "cover";
    changeStage("1");
  }
  // Redraw the layout preview when the panels, the export size or the project's outputs change.
  const layoutKey = JSON.stringify([panelSettings, step5Settings.video_size, coverCopy]);
  useEffect(() => {
    if (!detail || !showingLayout) return;
    const project = detail.id;
    let cancelled = false;
    const timer = setTimeout(() => {
      setLayoutBusy(true);
      api<{ path: string; source?: string }>(projectRoute(project) + "/panel-preview", {})
        .then((r) => { if (!cancelled) setLayoutPreview({ ...r, project, stamp: Date.now() }); })
        .catch((e) => { if (!cancelled) notice(String(e)); })
        .finally(() => setLayoutBusy(false));
    }, 250);
    return () => {
      cancelled = true;
      clearTimeout(timer);
    };
  }, [detail?.id, showingLayout, layoutKey, version]);
  const partial = !!detail && (step === "3" || step === "4") &&
    detail.segments.some(s => step === "3" ? !!s.audio : !!s.visual);
  const statusKind = !detail?.ready[step] && !partial ? "empty"
    : detail?.state.stale[step] ? "needs-rebuild"
    : !detail?.ready[step] ? "incomplete"
    : detail?.state.reviewed[step] ? "reviewed" : "ready";
  const outdatedCount = detail?.state.stale[step]?.segments.length ?? 0;
  const status = statusKind === "needs-rebuild" && outdatedCount
    ? t(outdatedCount === 1 ? "1 segment needs rebuild" : "{count} segments need rebuild", { count: outdatedCount })
    : t(
        {
          "needs-rebuild": "Needs rebuild",
          incomplete: "Partially complete",
          reviewed: "Reviewed",
          ready: "Ready to review",
          empty: "Not generated",
        }[statusKind],
      );

  /** Activate Agent; Visuals can name the motion clip to revise, or "new" for a new clip. */
  async function activateFor(indices?: number[], take?: string, revise = false) {
    if (!detail || unsaved) {
      notice("Save changes before activating the agent.");
      return;
    }
    if (step === "4" && indices?.includes(0)) {
      notice(
        "Generate the opening through Visuals; the motion agent works on narration segments.",
      );
      return;
    }
    await action(async () => {
      if (!isTauri())
        throw new Error(
          t("Open the Tauri desktop app to activate Agent."),
        );
      if (step === "1") await saveWriting();
      const prepared = await api<Launch>(projectRoute(detail.id) + "/agent", {
        step,
        indices,
        take,
        revise,
      });
      setLaunch(prepared);
      setAgentVisible(true);
      await load(detail.id);
    });
  }
  async function activate() {
    await activateFor(step === "4" ? [selected] : undefined, undefined,
      step === "5" && Boolean(detail?.assembly_edit));
  }
  const finished = useCallback(() => {
    const id = projectRef.current;
    if (id)
      api<Detail>(projectRoute(id) + "/finish-agent", {})
        .then((d) => {
          setDetail(d);
          setVersion((v) => v + 1);
          setLaunch(null);
          if (!dirtyRef.current) initializeDraft(d, stepRef.current);
          notice(
            d.warning || "Agent session ended. Production outputs refreshed.",
          );
          // Motion and editing agents render and review before finishing; never launch a duplicate export.
          if (d.finished?.step === "6" && !d.warning && d.cover_design?.complete)
            api<Job>(projectRoute(d.id) + "/job", { step: "6", mode: "cover_render" })
              .then((job) => {
                setJobs((jobs) => [...jobs, job]);
                notice("Rendering covers from Agent's HTML designs…");
              })
              .catch((e) => notice(String(e)));
          // A first manuscript leads straight to setting up the rest of the production.
          if (d.finished?.step === "1" && !d.warning && d.ready["1"] && !d.segments.length) {
            setAutoView(true);
            notice("Manuscript saved. Set up the remaining steps, then start auto production.");
          }
        })
        .catch((e) => notice(String(e)));
  }, []);
  async function generate() {
    if (!detail) return;
    if (step === "4") {
      await generateVisuals();
      return;
    }
    await action(async () => {
      if (unsaved) throw new Error(t("Save changes before generating."));
      if (step === "1" || (step === "6" && coverAgent) || (step === "5" && assemblyAgent)) {
        setModal(null);
        await activateFor();
        return;
      }
      let indices =
        scope === "selected" && detail.segments.length
          ? [selected]
          : scope === "missing"
            ? detail.segments
                .filter((s) => (step === "3" ? !s.audio : !s.visual))
                .map((s) => s.index)
            : scope === "outdated"
              ? detail.state.stale[step]?.segments.filter((i) => i !== 0) ?? []
              : undefined;
      const opening = openingEnabled && (withOpening || (selected === 0 && scope === "selected") ||
        (scope === "outdated" && Boolean(detail.state.stale[step]?.segments.includes(0))));
      if (selected === 0 && scope === "selected") {
        indices = [];
      }
      const required: Partial<Record<Stage, NeedId[]>> = { "3": ["voice"], "6": ["covers"] };
      if (!keysReady(required[step] || [])) return;
      const job = await api<Job>(projectRoute(detail.id) + "/job", {
        step,
        indices,
        opening,
      });
      setJobs((j) => [...j, job]);
      setModal(null);
      notice(
        `Generating ${current.name.toLowerCase()}. You can keep reviewing.`,
      );
    });
  }
  /** Start auto production with the project's saved settings, once the keys its plan needs are saved. */
  async function startAuto(options: AutoRunOptions, plan: AutoPlan) {
    if (!detail) return;
    if (!keysReady(autoNeeds(plan, { summary: Boolean(String(detail.summary.summary || "").trim()) }))) return;
    await action(async () => {
      if (unsaved || writingPending) throw new Error(t("Save changes before generating."));
      const run = await api<AutoRun>(projectRoute(detail.id) + "/autorun", options);
      setAutoruns((runs) => [...runs.filter((r) => r.project !== run.project), run]);
      notice("Auto production started. Follow it here, or keep working in another project.");
    });
  }
  async function stopAuto() {
    if (!autoRun) return;
    const id = autoRun.id;
    await action(async () => {
      const run = await api<AutoRun>(`/autoruns/${encodeURIComponent(id)}/stop`, {});
      setAutoruns((runs) => runs.map((r) => (r.id === run.id ? run : r)));
    });
  }
  function openLibrary(group = step === "4" ? "image_styles" : step === "6" ? "cover_styles" : "writing_skills") {
    const setting = librarySettings[group];
    const id = group === "writing_skills" ? writing?.agent_skill || "" : setting ? String(detail?.state.settings[setting[0]]?.[setting[1]] ?? bootstrap?.defaults[setting[0]]?.[setting[1]] ?? "") : "summary";
    setLibraryTarget({ group, id });
    setModal("library");
  }
  async function refreshLibrary() {
    setBootstrap(await api<Bootstrap>("/bootstrap"));
  }
  /** Save some of a step's settings from its page; the service marks what they outdate. */
  async function saveSettings(section: string, patch: Record<string, unknown>) {
    if (!detail || jobLock || activeAgent) return false;
    let saved = false;
    await action(async () => {
      const updated = await api<Detail>(projectRoute(detail.id) + "/settings", { settings: { [section]: patch } });
      if (projectRef.current === detail.id) setDetail(updated);
      saved = true;
    });
    return saved;
  }
  useEffect(() => {
    const refresh = (event: Event) => {
      const voices = (event as CustomEvent<Bootstrap["voices"]>).detail;
      setBootstrap((current) => current && { ...current, voices });
    };
    window.addEventListener("grist-voices-changed", refresh);
    return () => window.removeEventListener("grist-voices-changed", refresh);
  }, []);
  function voiceReferenceChanged(updated: Detail) {
    if (projectRef.current === updated.id) setDetail(updated);
  }
  const saveCoverSetting = (key: string, value: string | number | string[]) => saveSettings("step6", { [key]: value });
  /** Redraw only the 3:4 copy around the current 16:9 video. */
  async function buildPortrait() {
    if (!detail) return;
    await action(async () => {
      if (unsaved) throw new Error(t("Save changes before generating."));
      const job = await api<Job>(projectRoute(detail.id) + "/job", { step: "5", mode: "three_by_four" });
      setJobs((jobs) => [...jobs, job]);
      setExportVariant("portrait");
      setPortraitView(null);
      notice("Building the 3:4 copy from the landscape video…");
    });
  }
  /** Copy a music file into Grist's music folder and use it for this video. */
  async function addMusic() {
    if (!detail) return;
    if (!isTauri()) {
      notice("Open the desktop app to add music.");
      return;
    }
    const picked = await open({
      multiple: false,
      directory: false,
      title: t("Add background music"),
      filters: [{ name: t("Audio"), extensions: ["mp3", "wav", "m4a", "aac", "flac"] }],
    }).catch((e) => {
      notice(String(e));
      return null;
    });
    if (typeof picked !== "string") return;
    let name = "";
    await action(async () => {
      const added = await api<{ name: string; music: string[]; user_music: string[] }>("/music/import", { path: picked });
      setBootstrap((b) => (b ? { ...b, music: added.music, user_music: added.user_music } : b));
      name = added.name;
    });
    if (name && (await saveSettings("step5", { bgm_filename: name }))) notice("Music added and chosen for this video.");
  }
  async function generateVisuals() {
    if (!detail) return;
    await action(async () => {
      if (unsaved) throw new Error(t("Save changes before generating."));
      const numbers = visualScope === "selected"
        ? parseSegmentNumbers(visualNumbers, [...(openingEnabled ? [0] : []), ...detail.segments.map((s) => s.index)])
        : undefined;
      const targets = detail.segments.filter((s) => !s.binding && (numbers ? numbers.includes(s.index) : visualScope === "all" || !s.visual));
      const opening = openingEnabled && (numbers ? numbers.includes(0) : visualScope === "all" || !detail.opening.visual);
      if (!opening && !targets.length) throw new Error(t("No unlocked visuals need generation."));
      const needs: NeedId[] = [];
      if (opening || targets.some((s) => s.visualizer !== "hf")) needs.push("images");
      if (!String(detail.summary.summary || "").trim() || detail.state.summary_stale) needs.push("direction");
      if (!keysReady(needs)) return;
      const job = await api<Job>(projectRoute(detail.id) + "/job", {
        step: "4", mode: "segments", batch: visualScope,
        indices: numbers?.filter((i) => i !== 0), opening,
      });
      setJobs((jobs) => [...jobs, job]);
      setModal(null);
      notice("Generating segment visuals. You can keep reviewing.");
    });
  }
  async function startVisualJob(body: { mode: string; batch?: string; indices?: number[]; opening?: boolean; take?: string; visualizer?: "hf" }, message: string) {
    if (!detail) return;
    // Rendering a saved composition runs locally and needs no provider key.
    const needs: NeedId[] = body.visualizer === "hf"
      ? (!String(detail.summary.summary || "").trim() || detail.state.summary_stale ? ["direction"] : [])
      : body.mode === "summary" ? ["direction"] : visualNeeds();
    if (body.mode !== "render" && !keysReady(needs)) return;
    await action(async () => {
      if (unsaved) throw new Error(t("Save changes before generating."));
      const job = await api<Job>(projectRoute(detail.id) + "/job", { step: "4", ...body });
      setJobs((jobs) => [...jobs, job]);
      notice(message);
    });
  }
  /** Use one of a part's images or motion clips; every other version is kept. */
  async function selectTake(index: number, take: Take) {
    if (!detail) return;
    if (dirty) {
      notice("Save your narration edit before changing the visual.");
      return;
    }
    const current = index === 0 ? detail.opening.take : detail.segments.find((s) => s.index === index)?.take;
    if (current === take.id) return;
    await action(async () => {
      const updated = await api<Detail>(projectRoute(detail.id) + "/take", { index, take: take.id });
      setDetail(updated);
      initializeDraft(updated, step);
      if (take.kind === "motion" && !take.motion?.video)
        notice("This clip is not rendered yet, so the segment has no video until you render it.");
    });
  }
  /** Delete a version a part no longer needs; Revision history keeps a copy. */
  async function deleteTake(index: number, take: Take) {
    if (!detail) return;
    await action(async () => {
      setDetail(await api<Detail>(projectRoute(detail.id) + "/delete-take", { index, take: take.id }));
      notice("Version deleted. Revision history keeps a copy.");
    });
  }
  async function deleteCover(path: string) {
    if (!detail) return;
    await action(async () => {
      const updated = await api<Detail>(projectRoute(detail.id) + "/delete-cover", { path });
      setDetail(updated);
      setCoverIndex(Math.max(0, updated.covers.indexOf(chosenCover(updated))));
      notice("Cover deleted. Revision history keeps a copy.");
    });
  }
  /** Why a part's visual cannot change right now, or "" when it can. */
  function takeLock(index: number) {
    if (detail?.segments.find(s=>s.index===index)?.binding) return "Release the library visual before switching versions.";
    if (autoRunning) return "Wait for auto production to finish.";
    if (activeJob) return "Wait for the running job to finish.";
    if (agentSegments.includes(index) || (activeAgent && detail?.state.agent_active?.step !== "4"))
      return "Finish the Agent session first.";
    if (dirty) return "Save your narration edit first.";
    // Not locked while a choice is being saved: a double-click's second click must still land.
    return "";
  }
  /** Why a new image cannot be made or queued right now, or "" when it can. */
  function imageLock() {
    if (activeAgent) return "Finish the Agent session first.";
    if (unsaved) return "Save your changes first.";
    return busy ? "Working…" : "";
  }
  /** Why a new image or clip cannot be made right now, or "" when it can. */
  function makeLock() {
    if (autoRunning) return "Wait for auto production to finish.";
    if (activeJob) return "Wait for the running job to finish.";
    return imageLock();
  }
  const closePicker = useCallback(() => setPicker(null), []);
  function newImage(index: number) {
    setPicker(null);
    // While a job (or auto production) runs, the image waits in the queue instead.
    if (jobLock || queuedJob) queueImage(index);
    else if (index === 0) startVisualJob({ mode: "opening", opening: true, indices: [] }, "Generating a new opening background.");
    else startVisualJob({ mode: "static", indices: [index] }, `Generating a new image for segment ${index}.`);
  }
  /** Add a part's new image to the queue, or take it out again. */
  async function queueImage(index: number, remove = false) {
    if (!detail) return;
    if (!remove && !keysReady(visualNeeds())) return;
    const project = detail.id;
    await action(async () => {
      if (!remove && unsaved) throw new Error(t("Save changes before generating."));
      const job = await api<Job | null>(projectRoute(project) + "/queue-image", { index, remove });
      setJobs((jobs) => [...jobs.filter((j) => !(j.project === project && j.status === "queued")), ...(job ? [job] : [])]);
      const part = partName(index);
      notice(remove ? t("{part} removed from the queue.", { part })
        : job?.status === "queued" ? t("{part} queued. Queued images start together when the running job finishes.", { part })
        : t("Generating a new image for {part}.", { part }));
    });
  }
  async function clearQueue() {
    if (!queuedJob) return;
    const id = queuedJob.id;
    await action(async () => {
      await api("/jobs/" + id + "/cancel", {});
      setJobs((jobs) => jobs.filter((j) => j.id !== id));
      notice("Queue cleared. The running job continues.");
    });
  }
  function newClip(index: number) {
    setPicker(null);
    startVisualJob({ mode: "segments", batch: "selected", indices: [index], visualizer: "hf" },
      `Generating a new motion clip for segment ${index}.`);
  }
  /** Open a clip's preview. It does not switch the segment to it: the preview has "Use this clip". */
  function openClip(index: number, take: Take) {
    setPicker(null);
    setClipView({ index, take: take.id });
  }
  /** Show a project file selected in Finder or Explorer, or a folder in the project ("" is the project folder). */
  async function showFiles(path: string) {
    if (!detail) return;
    if (!isTauri()) {
      notice("Open the desktop app to show files in Finder or Explorer.");
      return;
    }
    await invoke("reveal_project_path", { project: detail.id, path }).catch((e) => notice(String(e)));
  }
  async function saveDirection(summary: string, expected: string) {
    if (!detail) return false;
    let saved = false;
    await action(async () => {
      setDetail(await api<Detail>(projectRoute(detail.id) + "/save", {
        kind: "summary", value: { ...detail.summary, summary }, expected_hash: expected }));
      saved = true;
      notice("Content summary saved. Visuals are marked for generation.");
    });
    return saved;
  }
  async function pickFolder(title: string, current: string) {
    const picked = await open({
      directory: true,
      multiple: false,
      title,
      defaultPath: current.trim() || undefined,
    });
    return typeof picked === "string" ? picked : null;
  }
  // A production folder from a backup, another computer, or the CLI.
  async function openExisting() {
    const path = await pickFolder(t("Open project folder"), bootstrap?.default_location || "");
    if (!path) return;
    await action(async () => {
      const opened = await api<{ id: string }>("/projects/open", { path });
      setProjects(await api<Project[]>("/projects"));
      onOpenProject(tab.key, opened.id);
    });
  }
  function openManage() {
    setRemoveTargets(null);
    setRemoveFiles(false);
    setModal("manage");
  }
  // Takes projects off the list; with deleteFiles it also deletes their folders.
  async function removeProjects(ids: string[], deleteFiles: boolean) {
    await action(async () => {
      const problem = mayRemove(ids);
      if (problem) throw new Error(t(problem));
      const removesCurrent = Boolean(detail && ids.includes(detail.id));
      if (removesCurrent && (writingPending || unsaved))
        throw new Error(t("Save your edits before removing this project."));
      if (removesCurrent && (activeAgent || jobLock))
        throw new Error(t("Finish the active job or agent before removing this project."));
      await api("/projects/remove", { ids, delete_files: deleteFiles });
      const list = await api<Project[]>("/projects");
      setProjects(list);
      setRemoveTargets(null);
      setRemoveFiles(false);
      onRemoved(ids);
      notice(
        deleteFiles
          ? t("Deleted {count} with their files.", { count: ids.length })
          : t("Removed {count} from the list.", { count: ids.length }),
      );
    });
  }
  function openNewProject(mode: StartMode = "direct") {
    if (detail) { onNewTab(true); return; }
    setStartMode(mode);
    setNewSource("");
    setNewName("");
    // Start from the last location used, else the Grist projects folder.
    setNewLocation(localStorage.getItem("studio-location") || bootstrap?.default_location || "");
    setModal("new");
  }
  async function pickSource(directory: boolean) {
    try {
      const path = await open({ directory, multiple: false });
      if (typeof path !== "string") return;
      setNewSource(path);
      if (!newName.trim()) setNewName(folderName(path).replace(/\.[^.]+$/, ""));
    } catch (error) { notice(String(error)); }
  }
  async function newProject() {
    await action(async () => {
      if (!newName.trim()) throw new Error(t("Enter a project name."));
      const fromSource = startMode === "source";
      const created = await api<{ id: string }>("/projects", {
        source: fromSource ? newSource.trim() : "", name: newName, location: newLocation,
        settings: { step1: { writing_mode: fromSource ? "source" : "direct" } },
      });
      if (startMode === "paste") {
        focusDraft.current = "body";
        if (initialText.trim()) pastedDraft.current = {project:created.id,text:initialText};
      }
      setProjects(await api<Project[]>("/projects"));
      onOpenProject(tab.key, created.id, "1");
      localStorage.setItem("studio-location", newLocation.trim());
      setModal(null);
      setInitialText("");
      setLaunch(null);
      notice(startMode === "paste" ? initialText.trim() ? "Draft ready. Save it when you finish editing." : "Paste your text in the manuscript editor." :
        fromSource ? "Source attached. Check the writing mode or start writing." : "Project created. Activate Agent to begin writing.");
    });
  }
  function resizeAgent(e: React.PointerEvent) {
    e.preventDefault();
    const initial = e.clientX,
      // Start from the width on screen, which the stylesheet may have capped.
      width = (e.currentTarget.nextElementSibling as HTMLElement | null)?.offsetWidth || agentWidth;
    // The terminal would otherwise take pointer events (and text selection) mid-drag.
    document.body.style.cursor = "col-resize";
    document.body.style.userSelect = "none";
    const move = (m: PointerEvent) =>
      setAgentWidth(
        Math.max(285, Math.min(650, window.innerWidth * 0.46, width + initial - m.clientX)),
      );
    const up = () => {
      document.body.style.cursor = "";
      document.body.style.userSelect = "";
      window.removeEventListener("pointermove", move);
      window.removeEventListener("pointerup", up);
    };
    window.addEventListener("pointermove", move);
    window.addEventListener("pointerup", up);
  }
  const editSegment = (key: string, value: unknown, index = selected) =>
    edit({
      ...draft,
      segments: draft.segments?.map((s) =>
        s.index === index ? { ...s, [key]: value } : s,
      ),
    });
  // A segment using a motion clip previews its video, else (labelled) one of its keyframes.
  const motion = step === "4" && selected !== 0 ? segment?.motion ?? undefined : undefined;
  const motionPreview = (() => {
    if (!motion) return null;
    const frames = motion.keyframes;
    if (motion.video)
      return { path: motion.video, note: motion.video_current ? "" : t("Rendered from an earlier composition") };
    if (frames.length)
      return { path: frames[Math.floor(frames.length / 2)], note: t("Keyframe preview · render the clip to see the motion") };
    return { path: null, note: "" };
  })();
  // The selected part's versions, and how the one it uses is named ("Image 2 of 3", "Clip 1 of 2").
  const takesOf = (index: number) => (index === 0 ? detail?.opening.takes : detail?.segments.find((s) => s.index === index)?.takes) || [];
  const takeOf = (index: number) => (index === 0 ? detail?.opening.take : detail?.segments.find((s) => s.index === index)?.take) ?? null;
  const partName = (index: number) => (index === 0 ? t("Opening") : t("Segment {index}", { index }));
  const selectedTakes = takesOf(selected);
  const selectedTake = selectedTakes.find((take) => take.id === takeOf(selected));
  const takeName = (takes: Take[], take: Take) =>
    take.kind === "still" ? t("Image {index}", { index: numbers(takes).get(take.id)! }) : t("Clip {index}", { index: numbers(takes).get(take.id)! });
  const visualName = selectedTake ? takeName(selectedTakes, selectedTake) : "";
  const visualLabel = !selectedTake
    ? segment?.visualizer === "hf" && selected !== 0 ? t("Motion · no clip yet") : t("No image yet")
    : selectedTake.kind === "still"
      ? t("Image {index} of {count}", { index: numbers(selectedTakes).get(selectedTake.id)!, count: selectedTakes.filter((x) => x.kind === "still").length })
      : `${t("Clip {index} of {count}", { index: numbers(selectedTakes).get(selectedTake.id)!, count: selectedTakes.filter((x) => x.kind === "motion").length })} · ${t(clipStateLabel[clipState(selectedTake.motion)])}`;
  const selectedMedia =
    step === "3"
      ? reviewAudio?.audio
      : step === "5"
        ? exportVariant === "landscape"
          ? landscapeFile
          : portraitShows === "video"
            ? portraitFile
            : currentLayout?.path
        : step === "6"
          ? detail?.covers[coverIndex]
          : selected === 0
            ? detail?.opening.visual
            : motionPreview
              ? motionPreview.path
              : segment?.visual;
  const previewMedia =
    selectedMedia && detail ? media(detail.id, selectedMedia, showingLayout && currentLayout ? currentLayout.stamp : version) : null;
  // The selected segment's place in Voice or Visuals work: why it is outdated, and what is running on it.
  const stepStale = ["3", "4"].includes(step) ? detail?.state.stale[step] : undefined;
  const selectedStale =
    stepStale && (!stepStale.segments.length || stepStale.segments.includes(selected)) ? stepStale.reason : null;
  const agentSegments = detail?.state.agent_active?.step === "4" ? detail.state.agent_active.indices || [] : [];
  const jobCovers = (mode: string) =>
    Boolean(
      activeJob && activeJob.step === "4" && activeJob.mode === mode &&
        (selected === 0 ? activeJob.opening || mode === "opening" : !activeJob.scope || activeJob.scope.includes(selected)),
    );
  // Voice review sits over a dimmed copy of the part's picture: its still, or a frame of its clip.

  return (
    <div
      ref={shell}
      className="studio-shell"
      style={{ "--agent-width": `${agentWidth}px` } as React.CSSProperties}
    >
      <header className="app-header">
        <div className="brand">
          <BrandMark size={26} />
          {/* The Chinese name leads in Chinese, with the English one beside it. */}
          <span>
            {locale === "zh-CN" ? <>万物成片<span className="brand-studio">Grist</span></> : "Grist"}
          </span>
        </div>
        <span className="header-divider" />
        <div className="project-title" title={detail?.path}>
          <span>{detail?.raw.source_name || projects.find((p) => p.id === detail?.id)?.source_name || t("Production workspace")}</span>
        </div>
        <div className="header-spacer" />
        {(unsaved || writingPending) ? (
          <span className="header-save-state unsaved">
            <span className="status-dot" />
            {t("Unsaved changes")}
          </span>
        ) : runningJobs.length || autoRunning ? (
          <span className="header-save-state running">
            <Loader2 size={12} className="spin" />
            {t(autoRunning ? "Auto production running" : "Production running")}
          </span>
        ) : null}
        {detail && missingKeys.length > 0 && (
          <button className="key-reminder" onClick={() => openSettings("keys")}
            title={missingKeys.map((n) => `${t(n.use)}: ${n.key ? t(providerName(n.key)) : t("unsupported provider")}`).join("\n")}>
            <KeyRound size={13} /> {distinctGaps(missingKeys) === 1 ? t("1 API key missing") : t("{count} API keys missing", { count: distinctGaps(missingKeys) })}
          </button>
        )}
        <div className="header-actions">
          <button
            className="icon-button"
            title={t("Revision history")}
            aria-label={t("Revision history")}
            disabled={!detail}
            onClick={() => setModal("history")}
          >
            <History size={17} />
          </button>
          <button
            className="icon-button"
            title={t("Settings")}
            aria-label={t("Settings")}
            onClick={() => openSettings()}
          >
            <Settings2 size={17} />
          </button>
          {agentStep && !agentVisible && (
            <button
              className="icon-button"
              title={t("Show Agent pane")}
              aria-label={t("Show Agent pane")}
              onClick={() => setAgentVisible(true)}
            >
              <PanelRightOpen size={17} />
            </button>
          )}
        </div>
      </header>
      <div className="workspace">
        <nav className="sidebar">
          <div className="sidebar-section-label project-label">
            {t("PROJECTS")}
            <button
              className="icon-button"
              aria-label={t("New project")}
              title={t("New project")}
              disabled={!bootstrap}
              onClick={() => openNewProject()}
            >
              <Plus size={15} />
            </button>
            <button
              className="icon-button"
              aria-label={t("Open project folder")}
              title={t("Open project folder")}
              disabled={!bootstrap || !isTauri()}
              onClick={openExisting}
            >
              <FolderOpen size={15} />
            </button>
            <button
              className="icon-button"
              aria-label={t("Manage projects")}
              title={t("Manage projects")}
              disabled={!bootstrap || !projects.length}
              onClick={openManage}
            >
              <Trash2 size={15} />
            </button>
          </div>
          <select
            className="project-select"
            aria-label={t("Project")}
            value={detail?.id || ""}
            onChange={(e) => {
              onOpenProject(tab.key, e.target.value);
            }}
          >
            <option value="" disabled>
              {t("Select project")}
            </option>
            {projects.map((p) => (
              <option key={p.id} value={p.id}>
                {folderName(p.path)}{p.problem ? ` · ${t(p.problem)}` : ""}
              </option>
            ))}
          </select>
          {detail && (
            <div className="project-path" title={detail.path}>
              <FolderOpen size={11} />
              <span>{folderTail(detail.path, 2)}</span>
            </div>
          )}
          {detail && <>
          <div className="sidebar-section-label production-label">
            {t("PRODUCTION")}
          </div>
          <div className="stage-list">
            {stages.map((s) => {
              const stale = detail.state.stale[s.id],
                ready = detail.ready[s.id] && !stale,
                working = runningJobs.some((j) => j.step === s.id) || (autoRunning && autoRun?.current === s.id);
              return (
                <button
                  key={s.id}
                  className={`stage-item${step === s.id && !autoView ? " active" : ""}${stale ? " stale" : ""}${ready ? " done" : ""}`}
                  aria-current={step === s.id && !autoView ? "step" : undefined}
                  title={stale ? t(stale.reason) : undefined}
                  onClick={() => changeStage(s.id)}
                >
                  <span className="stage-number">{s.number}</span>
                  <span className="stage-text">
                    <strong>{t(s.name)}</strong>
                    <small>{t(s.description)}</small>
                  </span>
                  {stale && !working && <span className="stale-dot" title={t(stale.reason)} />}
                  {working ? (
                    <Loader2 size={13} className="spin stage-working" aria-label={t("Running")} />
                  ) : ready ? (
                    <Check size={13} className="stage-check" />
                  ) : !stale && (
                    <span className="stage-empty-dot" />
                  )}
                </button>
              );
            })}
          </div>
          <button
            className={`autorun-entry${autoView ? " active" : ""}${autoRunning ? " running" : ""}`}
            aria-current={autoView ? "page" : undefined}
            disabled={!detail}
            onClick={openAuto}
          >
            <span className="autorun-icon" aria-hidden="true">
              {autoRunning ? <Loader2 size={13} className="spin" /> : <Zap size={13} />}
            </span>
            <span className="stage-text">
              <strong>{t("Auto production")}</strong>
              <small>
                {autoRun?.status === "stopping"
                  ? t("Stopping…")
                  : autoRunning
                    ? t("Running · {step}", { step: t(stages.find((s) => s.id === autoRun?.current)?.name || "Starting…") })
                    : autoRun
                      ? t(autoRun.status === "succeeded" ? "Last run finished" : autoRun.status === "stopped" ? "Last run was stopped" : "Last run failed")
                      : t("Steps 2–6 in one run")}
              </small>
            </span>
          </button>
          </>}
          <div className="sidebar-bottom">
            <button disabled={!detail} title={detail?.path} onClick={() => showFiles("")}>
              <FolderOpen size={14} /> {t("Show project folder")}
            </button>
            <button disabled={!bootstrap} onClick={() => setModal("system")}>
              <ShieldCheck size={14} /> {t("System check")}
            </button>
          </div>
        </nav>
        <main className="production-main">
          {error ? (
            <div className="connection-error">
              <ShieldCheck size={32} />
              <h1>{t("The production service could not start")}</h1>
              <p>{t(error)}</p>
              <button className="button primary" onClick={() => action(initialize)}>
                <RefreshCw size={14} /> {t("Try again")}
              </button>
            </div>
          ) : !detail ? (
            <CreationStart disabled={!bootstrap} projects={projects} onCreate={openNewProject}
              onProject={id=>onOpenProject(tab.key,id)} onTopics={onTopics} openFolder={openExisting}/>
          ) : autoView ? (
            <>
              <div className="production-heading">
                <div className="production-name">
                  <Zap size={18} />
                  <h1>{t("Auto production")}</h1>
                  <span className={`stage-status ${autoRunning ? "running" : autoRun?.status === "succeeded" ? "ready" : autoRun ? "needs-rebuild" : ""}`}>
                    <span className="status-dot" />
                    {t(autoRun?.status === "stopping" ? "Stopping…" : autoRunning ? "Running" : autoRun
                      ? autoRun.status === "succeeded" ? "Last run finished" : autoRun.status === "stopped" ? "Last run was stopped" : "Last run failed"
                      : "Ready to set up")}
                  </span>
                </div>
                <div className="production-actions">
                  <button className="icon-button" aria-label={t("Refresh project outputs")} title={t("Refresh project outputs")}
                    onClick={() => action(async () => { await load(detail.id); notice("Outputs refreshed."); })}>
                    <RefreshCw size={15} />
                  </button>
                </div>
              </div>
              {/* Its own scroll position: the page opens at the top, not where the step page was. */}
              <div className="stage-content" key="auto-production">
                <AutoProduction detail={detail} bootstrap={bootstrap} settings={keySettings} run={autoRun} jobs={jobs}
                  keysChecked={!!keyStatus} onEditCopy={editCoverTitle}
                  locked={busy || activeAgent || jobLock || unsaved || writingPending}
                  lockReason={activeAgent ? "Finish the Agent session first." : jobLock ? "Wait for the running job to finish."
                    : unsaved || writingPending ? "Save your changes first." : busy ? "Working…" : ""}
                  gaps={(plan) => {
                    const ids = autoNeeds(plan, { summary: Boolean(String(detail.summary.summary || "").trim()) });
                    return missingKeys.filter((n) => ids.includes(n.id));
                  }}
                  onSettings={saveSettings} onOpenStep={changeStage} onLibrary={openLibrary} onSettingsModal={openSettings}
                  onAddMusic={addMusic} onToggleOpening={toggleOpening} onStart={startAuto} onStop={stopAuto}
                  musicUrl={musicUrl} onError={notice} />
              </div>
            </>
          ) : (
            <>
              <div className={`production-heading${step === "4" ? " visual-generation-heading" : ""}`}>
                <div className="production-name">
                  <current.icon size={18} />
                  <h1>{t(current.name)}</h1>
                  <span
                    className={`stage-status ${statusKind}`}
                    title={detail.state.stale[step] ? t(detail.state.stale[step].reason) : undefined}
                  >
                    <span className="status-dot" />
                    {status}
                  </span>
                  {canKeepOutputs(detail, step, openingEnabled) && (
                    <button
                      className="button small"
                      disabled={busy || jobLock || activeAgent}
                      title={t("Keep these outputs as they are. Nothing is regenerated.")}
                      onClick={() =>
                        action(async () => {
                          const updated = await api<Detail>(projectRoute(detail.id) + "/keep-current", { step, summary: true, three_by_four: true });
                          setDetail(updated);
                          notice(updated.ready[step] && !updated.state.stale[step] ? "Kept the current outputs. This step no longer needs a rebuild." : "Existing outputs kept. Missing segments still need to be made.");
                        })
                      }
                    >
                      <CheckCircle2 size={13} /> {t("Keep current")}
                    </button>
                  )}
                </div>
                <div className="production-actions">
                  {["1", "4", "6"].includes(step) && <button className="icon-button"
                    aria-label={t("Edit skills & templates")} title={t("Edit skills & templates")}
                    onClick={() => openLibrary()}><FileText size={15} /></button>}
                  <button
                    className="icon-button"
                    aria-label={t("Refresh project outputs")}
                    title={t("Refresh project outputs")}
                    onClick={() =>
                      action(async () => {
                        await load(detail.id);
                        notice(
                          dirty
                            ? "Outputs refreshed. Your draft is preserved."
                            : "Outputs refreshed.",
                        );
                      })
                    }
                  >
                    <RefreshCw size={15} />
                  </button>
                  <span className="action-divider" />
                  {(dirty || (step === "1" && writingPending)) && (
                    <button
                      className="button small primary"
                      onClick={saveEverything}
                      disabled={busy || jobLock || activeAgent}
                    >
                      <Save size={13} /> {t("Save changes")}
                    </button>
                  )}
                  {["1","2","4","5"].includes(step) && <button className="button small project-media" onClick={()=>setMediaOpen("local")}
                    disabled={busy || !!unsaved || jobLock || activeAgent}>
                    {(step==="2" || step==="4") && segment
                      ? t(segment.binding ? "Locked · {index}" : "Media for {index}", {index:segment.index}) : t("Project media")}
                  </button>}
                  {step === "2" && <SegmentationControls settings={keySettings.step2 || {}} disabled={busy || activeAgent || jobLock}
                    onChange={(patch) => saveSettings("step2", patch)} />}
                  {step === "4" && <select className="visual-generation-scope" aria-label={t("Generation scope")}
                    disabled={busy || unsaved || jobLock || activeAgent} value={visualScope}
                    onChange={(e) => {
                      setVisualScope(e.target.value);
                      if (e.target.value === "selected" && !visualNumbers.trim()) setVisualNumbers(String(selected));
                    }}>
                    <option value="missing">{t("Generate missing segments")}</option>
                    <option value="all">{t("Generate all segments")}</option>
                    <option value="selected">{t("Generate selected segments")}</option>
                  </select>}
                  {step === "4" && visualScope === "selected" && <input className="visual-generation-numbers"
                    aria-label={t("Segment numbers")} value={visualNumbers} placeholder="2, 5-8"
                    title={t(visualSelectionError || (openingEnabled ? "Enter numbers or ranges, for example 2, 5-8. Use 0 for the opening." : "Enter numbers or ranges, for example 2, 5-8."))}
                    aria-invalid={Boolean(visualSelectionError)} disabled={busy || unsaved || jobLock || activeAgent}
                    onChange={(e) => setVisualNumbers(e.target.value)} />}
                  {step !== "1" && <button
                    className="button small"
                    disabled={busy || jobLock || activeAgent || (step === "4" && (unsaved || Boolean(visualSelectionError)))}
                    onClick={() => {
                      if (step === "4") {
                        generateVisuals();
                        return;
                      }
                      if ((step === "6" && coverAgent) || (step === "5" && assemblyAgent)) {
                        activateFor();
                        return;
                      }
                      // Outdated segments are the usual next work when there are some.
                      setScope(!["3", "4"].includes(step) ? "all" : detail.state.stale[step]?.segments.length ? "outdated" : "selected");
                      setWithOpening(selected === 0);
                      setModal("generate");
                    }}
                  >
                    <RefreshCw size={13} /> {t(step === "6" ? coverAgent ? "New cover design" : "Generate covers" :
                      step === "5" ? assemblyAgent ? "New video edit" : "Assemble video" :
                      step === "2" ? "Generate segments" : step === "3" ? "Generate voice" : "Generate visuals")}
                  </button>}
                </div>
              </div>
              <div className="stage-content" key={step}>
                {step === "1" ? (
                  <div className="manuscript-workspace">
                    {manuscriptConflict && <ManuscriptConflict key={detail.hashes.raw}
                      draft={draft} disk={detail.raw} selections={draftSelections}
                      disabled={busy || activeAgent || jobLock} onResolve={resolveManuscript}/>}
                    {detail.state.brief && <BriefPanel key={detail.state.brief.created} brief={detail.state.brief}
                      id={detail.id} review={detail.state.brief_review} disabled={busy||!!unsaved||jobLock||activeAgent} updated={setDetail}/>}
                    {detail.state.brief && <TopicMedia id={active && !mediaOpen ? detail.id : undefined}
                      disabled={busy || unsaved || jobLock || activeAgent} open={setMediaOpen}/>}
                    {writing && <WritingSetup value={writing} bootstrap={bootstrap} hasBrief={!!detail.state.brief}
                      disabled={busy || activeAgent || jobLock} pending={writingPending}
                      onChange={editWriting} onEditSkill={() => openLibrary()}
                      onSave={() => action(async () => { await saveWriting(); notice("Writing setup saved."); })} />}
                    <div className="draft-toolbar">
                      <button className={"button small" + (!String(draft.content || "").trim() ? " primary" : "")}
                        disabled={dirty || busy || activeAgent || jobLock} onClick={activate}>
                        <TerminalSquare size={14}/>
                        {t(detail.state.brief && writing?.mode === "direct" ? "Start Agent with brief" :
                          writing?.mode === "source" ? "Start Agent with sources" : "Open writing assistant")}
                      </button>
                      {String(draft.content || "").trim() && <>
                        <button className="button small draft-next" disabled={busy || activeAgent || jobLock}
                          onClick={()=>dirty || writingPending ? saveAndContinue("2") : changeStage("2")}>
                          {t(dirty || writingPending ? "Save and go to segments" : "Adjust step by step")}<ArrowRight size={14}/>
                        </button>
                        <button className="button small primary" disabled={busy || activeAgent || jobLock}
                          onClick={()=>dirty || writingPending ? saveAndContinue("auto") : openAuto()}>
                          <Zap size={14}/>{t(dirty || writingPending ? "Save and set up production" : "Auto production")}
                        </button>
                      </>}
                    </div>
                    <div className="editor-heading">
                      <span>{t("Manuscript")}</span>
                      <span className="mono muted">
                        {t("{lines} lines · {sentences} sentences · {characters} characters", {
                          ...textCounts(String(draft.content || "")),
                          characters: String(draft.content || "").length.toLocaleString(locale),
                        })}
                      </span>
                    </div>
                    <NumberedText
                      className="manuscript-editor"
                      ariaLabel={t("Manuscript editor")}
                      value={String(draft.content || "")}
                      placeholder={t("Type or paste your manuscript here. You can also start the writing assistant above.")}
                      onChange={(content) => edit({ ...draft, content })}
                      disabled={activeAgent || busy || jobLock}
                    />
                    <details ref={metadata} className="draft-extras">
                      <summary>{t("Titles, opening and source")}
                        <small>{openingSummary}</small>
                      </summary>
                      <div className="cover-fields">
                    <MetadataCandidates
                      value={draft}
                      fields={["cover_titles", "cover_subtitles"]}
                      selections={draftSelections}
                      disabled={activeAgent || busy || jobLock}
                      onChange={(value, selections) => {
                        edit(value);
                        setDraftSelections(selections);
                      }}
                    />
                      </div>
                    <label className="field source-name-field">
                      <span>{t("Source name")}</span>
                      <input value={String(draft.source_name || "")} aria-label={t("Source name")}
                        placeholder={t("For example: The Wealth of Nations | Adam Smith")}
                        disabled={activeAgent || busy || jobLock}
                        onChange={(e) => edit({ ...draft, source_name: e.target.value })} />
                      <small className="field-hint">{t("The book or source this video is about. The opening clip shows it under the quote.")}</small>
                    </label>
                    <MetadataCandidates value={draft} selections={draftSelections}
                      fields={["video_titles"]} showHeading={false} className="title-candidates"
                      disabled={activeAgent || busy || jobLock}
                      onChange={(value, selections) => { edit(value); setDraftSelections(selections); }} />
                    <section className={"opening-quote-panel" + (openingEnabled ? "" : " excluded") + (openingCollapsed ? " collapsed" : "")} aria-label={t("Opening quote")}>
                      <div className="opening-quote-heading">
                        <button type="button" className="collapse-toggle" aria-expanded={!openingCollapsed}
                          aria-controls={`${uid}-opening-quote-body`} title={t(openingCollapsed ? "Expand" : "Collapse")}
                          onClick={toggleOpeningPanel}>
                          {openingCollapsed ? <ChevronRight size={15} /> : <ChevronDown size={15} />}
                          <span>{t("Opening quote")}</span>
                        </button>
                        {openingCollapsed && <span className="collapse-summary" title={openingSummary}>{openingSummary}</span>}
                        <label className="checkbox">
                          <input type="checkbox" checked={openingEnabled}
                            disabled={activeAgent || busy || jobLock}
                            onChange={(e) => toggleOpening(e.target.checked)} />
                          {t("Use opening quote")}
                        </label>
                      </div>
                      <div id={`${uid}-opening-quote-body`} className="opening-quote-body" hidden={openingCollapsed}>
                        <p className="small-muted">{t(openingEnabled
                          ? "Plays before the manuscript. Choose a quote and save the manuscript; the switch is saved automatically."
                          : "The video will start with the manuscript. Your quote candidates and existing opening media are kept.")}</p>
                        <MetadataCandidates value={draft} selections={draftSelections}
                          fields={["golden_quotes"]} showHeading={false} hideLegend
                          disabled={activeAgent || busy || jobLock}
                          onChange={(value, selections) => { edit(value); setDraftSelections(selections); }} />
                        {openingEnabled && !openingQuote &&
                          <p className="opening-quote-hint" role="status">{t("Enter and save an opening quote, or turn it off to continue without one.")}</p>}
                      </div>
                    </section>
                    </details>
                  </div>
                ) : step === "2" ? (
                  <>
                  <SegmentEditor
                    segments={detail.segments}
                    draft={draft.segments || []}
                    selected={selected}
                    search={search}
                    locked={busy || activeAgent || jobLock}
                    onSearch={setSearch}
                    onSelect={changeSegment}
                    onEdit={(index, key, value) => editSegment(key, value, index)}
                  />
                  </>
                ) : (
                  <div className={`media-workspace${step === "3" ? " voice-workspace" : step === "4" ? " visuals-workspace" : step === "6" ? " covers-workspace" : ""}`}>
                    {step==="4" && detail.state.brief && <TopicMedia id={active && !mediaOpen ? detail.id : undefined}
                      disabled={busy || unsaved || jobLock || activeAgent} open={setMediaOpen}/>}
                    {(step==="5" || step==="6") && <Delivery detail={detail} chosen={chosenCover(detail)}
                      disabled={busy || !!unsaved || jobLock || activeAgent} show={showFiles}
                      credits={()=>setMediaOpen("ledger")} covers={step==="5" ? ()=>changeStage("6") : undefined}/>}
                    {(step==="4" || step==="5") && !!detail.state.media_issues?.length && <div className="desk-error">
                      {detail.state.media_issues.map(m=>m.index+" · "+t(m.reason)).join(" / ")}
                    </div>}
                    {step==="5" && detail.state.brief_review && <div className="desk-error">
                      {t("Check your manuscript against the updated brief before assembly.")}
                    </div>}
                    {step==="5" && assemblyAgent && detail.segments.some(s=>s.binding) && <div className="desk-error">
                      {t("Choose standard assembly for library media.")}
                    </div>}
                    {step === "5" && <AssemblyEditing settings={step5Settings} edit={detail.assembly_edit} library={bootstrap?.library}
                      active={detail.state.agent_active?.step === "5"} locked={busy || unsaved || jobLock || (activeAgent && detail.state.agent_active?.step !== "5")}
                      onChange={(patch) => saveSettings("step5", patch)} onDesign={(revise) => activateFor(undefined, undefined, revise)}
                      onFinish={() => agentHandle.current?.stop()} onLibrary={() => openLibrary("assembly_skills")}>
                      {assemblyAgent && <AssemblySetup key={detail.id} variant="brief" step5={step5Settings} panels={panelSettings}
                        music={bootstrap?.music || []} userMusic={bootstrap?.user_music || []} copy={coverCopy} opening={openingStatus}
                        disabled={busy || jobLock || activeAgent} musicUrl={musicUrl} onChange={saveSettings} onAddMusic={addMusic} />}
                    </AssemblyEditing>}
                    {step === "6" && <>
                      <CoverSetup key={detail.id} settings={keySettings.step6 || {}} library={bootstrap?.library} onEditCopy={editCoverTitle}
                        disabled={busy || activeAgent || jobLock} copy={coverCopy}
                        agentMode={agentNames[selectedAgent(keySettings, "6")]}
                        onChange={saveCoverSetting} onEditStyles={() => openLibrary("cover_styles")} />
                      {coverAgent && <section className="cover-design-actions" aria-label={t("HTML cover design")}>
                        <div><strong>{t("HTML cover design")}</strong>
                          <p className="small-muted">{t(activeAgent && detail.state.agent_active?.step === "6"
                            ? "Agent is designing covers in the right pane. Review its snapshots below, then finish to render candidates."
                            : "Design, review snapshots, then render. Your existing cover candidates stay available.")}</p></div>
                        <div className="cover-design-buttons">
                          {activeAgent && detail.state.agent_active?.step === "6" ? <button className="button small primary"
                            disabled={busy || !detail.cover_design?.complete} onClick={() => agentHandle.current?.stop()}>
                            <Play size={13} />{t("Finish & render covers")}</button> : <>
                            <button className="button small primary" disabled={busy || unsaved || activeAgent || jobLock} onClick={activate}>
                              <TerminalSquare size={13} />{t("New cover design")}</button>
                            <button className="button small" disabled={busy || unsaved || activeAgent || jobLock || !detail.cover_design?.files.length}
                              onClick={() => activateFor(undefined, undefined, true)}>{t("Revise HTML design")}</button>
                            <button className="button small" disabled={busy || unsaved || activeAgent || jobLock || !detail.cover_design?.complete || !detail.cover_design.current}
                              onClick={() => action(async () => {
                                const job = await api<Job>(projectRoute(detail.id) + "/job", { step: "6", mode: "cover_render" });
                                setJobs((jobs) => [...jobs, job]);
                                notice("Rendering covers from Agent's HTML designs…");
                              })}>{t("Render saved HTML")}</button>
                          </>}
                        </div>
                        {detail.cover_design && !detail.cover_design.current && <p className="small-muted">{t("Cover copy or setup changed. Revise the HTML design before rendering.")}</p>}
                        {!!detail.cover_design?.previews.length && <div className="cover-design-previews">
                          {detail.cover_design.previews.map((file) => <img key={file} src={media(detail.id, file, version)}
                            alt={t("HTML cover snapshot")} loading="lazy" />)}
                        </div>}
                      </section>}
                    </>}
                    {step === "4" && <>
                      <VisualDirection key={detail.id} handle={directionHandle} summary={String(detail.summary.summary || "")}
                        hash={detail.hashes.summary} outdated={Boolean(detail.state.summary_stale)}
                        disabled={busy || activeAgent || jobLock} onSave={saveDirection}
                        generating={Boolean(activeJob?.mode === "summary")} generationBlocked={unsaved}
                        onGenerate={() => startVisualJob({ mode: "summary" }, "Generating the content summary…")}
                        onEditInstructions={() => openLibrary("summary")} onDirtyChange={setDirectionDirty} />
                      <VisualImageControls settings={keySettings.step4 || {}} library={bootstrap?.library}
                        disabled={busy || activeAgent || jobLock}
                        onChange={(patch) => saveSettings("step4", patch)} onEdit={openLibrary} />
                    </>}
                    <div className={`preview-toolbar${step === "5" ? " output-toolbar" : ""}`}>
                      {step === "5" ? (
                        <div className="output-variants" role="group" aria-label={t("Outputs")}>
                          {(["landscape", "portrait"] as const).map((variant) => {
                            const [label, kind] = variantStatus(variant);
                            const portrait = variant === "portrait";
                            return (
                              <div key={variant} className={`output-variant${exportVariant === variant ? " selected" : ""}${portrait && !portraitEnabled ? " off" : ""}`}>
                                <button type="button" className="variant-select" aria-pressed={exportVariant === variant}
                                  onClick={() => { setExportVariant(variant); setPortraitView(null); }}>
                                  <span className={`variant-frame ${variant}`} aria-hidden="true" />
                                  <span className="variant-text">
                                    <strong>{portrait ? t("3:4 copy") : (() => {
                                      const [w, h] = String(step5Settings.video_size ?? "1280x720").toLowerCase().replace("×", "x").split("x").map(Number);
                                      if (w && h && w * 16 === h * 9) return t("9:16 video");
                                      if (w && h && w * 4 === h * 3) return t("3:4 video");
                                      return t("16:9 video");
                                    })()}</strong>
                                    <small>
                                      {!portrait && <>{t("Always made")} · </>}
                                      <span className={`variant-status ${kind}`}>{t(label)}</span>
                                    </small>
                                  </span>
                                </button>
                                {portrait && (
                                  <label className="switch" title={t(portraitEnabled ? "Stop making the 3:4 copy" : "Also make the 3:4 copy")}>
                                    <input type="checkbox" role="switch" checked={portraitEnabled} aria-label={t("Make the 3:4 copy")}
                                      disabled={jobLock || activeAgent}
                                      onChange={(e) => saveSettings("three_by_four", e.target.checked
                                        ? (panelSettings.top_content === "none" && panelSettings.bottom_content === "none"
                                          ? { enabled: true, top_content: "title_subtitle", bottom_content: "quote" }
                                          : { enabled: true })
                                        : { enabled: false, top_content: "none", bottom_content: "none" })} />
                                    <span aria-hidden="true" />
                                  </label>
                                )}
                              </div>
                            );
                          })}
                          {portraitEnabled && (() => {
                            // The 3:4 copy is drawn around the 16:9 video, so that video must exist and be current.
                            const missing = !landscapeFile || assemblyStale;
                            const needed = !missing && (portraitStale || !portraitFile);
                            return (
                              <button type="button" className={`button small build-portrait${needed ? " primary" : ""}`}
                                disabled={missing || busy || jobLock || activeAgent}
                                title={t(missing
                                  ? "Generate the 16:9 video first. The 3:4 copy is made from it."
                                  : "Redraws only the 3:4 copy around the current 16:9 video, much faster than generating the video.")}
                                onClick={buildPortrait}>
                                <RefreshCw size={13} /> {portraitFile && !portraitStale ? t("Rebuild 3:4 copy") : t("Build 3:4 copy")}
                              </button>
                            );
                          })()}
                        </div>
                      ) : (
                      <div>
                        <span className="mono">
                          {step === "6"
                              ? t("COVER")
                              : selected === 0
                                ? t("OPENING")
                                : t("SEGMENT {index}", {
                                    index: String(selected).padStart(3, "0"),
                                  })}
                        </span>
                        <span className="muted">
                          {step === "6"
                              ? t("{count} candidates", {
                                  count: detail.covers.length,
                                })
                              : selected === 0
                                ? t(step === "4" ? "Background · Assembly adds the quote" : "Opening quote")
                                : step === "3"
                                  ? t("Recording")
                                  : visualLabel}
                        </span>
                        {selectedStale && (
                          <span className="toolbar-flag" title={t(selectedStale)}>{t("Out of date")}</span>
                        )}
                      </div>
                      )}
                      <div>
                        {step === "4" && (
                          <>
                            {selectedTake?.kind === "motion" && (
                              <button className="button small" onClick={() => setClipView({ index: selected, take: selectedTake.id })}>
                                <Film size={13} /> {t("Open clip")}
                              </button>
                            )}
                            <button className="button small takes-button" data-picker-toggle aria-haspopup="dialog" aria-expanded={Boolean(picker)}
                              onClick={(e) => {
                                const rect = e.currentTarget.getBoundingClientRect();
                                setPicker(picker ? null : { index: selected, rect, placement: "below" });
                              }}>
                              <Layers size={13} /> {t("Versions")} <span className="takes-count">{selectedTakes.length}</span>
                              <ChevronDown size={12} />
                            </button>
                            <span className="action-divider" />
                          </>
                        )}
                        {step === "5" && exportVariant === "portrait" && portraitFile && (
                          <div className="view-toggle" role="group" aria-label={t("3:4 view")}>
                            {(["video", "layout"] as const).map((view) => (
                              <button key={view} type="button" aria-pressed={portraitShows === view} onClick={() => setPortraitView(view)}>
                                {view === "video" ? t("Video") : t("Layout")}
                              </button>
                            ))}
                          </div>
                        )}
                        {step === "6" && detail.covers.length > 0 && (
                          <select
                            aria-label={t("Cover candidate")}
                            value={coverIndex}
                            onChange={(e) => {
                              const i = Number(e.target.value);
                              setCoverIndex(i);
                              action(async () => {
                                setDetail(
                                  await api<Detail>(
                                    projectRoute(detail.id) + "/select-cover",
                                    { path: detail.covers[i] },
                                  ),
                                );
                              });
                            }}
                          >
                            {detail.covers.map((f, i) => (
                              <option key={f} value={i}>
                                {t("Cover {index}", { index: i + 1 })}
                              </option>
                            ))}
                          </select>
                        )}
                        <button
                          className="icon-button"
                          aria-label={t("Show in Finder or Explorer")}
                          title={t("Show in Finder or Explorer")}
                          // The 3:4 layout preview is a working file, not a project output.
                          disabled={!selectedMedia || showingLayout}
                          onClick={() => selectedMedia && showFiles(selectedMedia)}
                        >
                          <FolderSearch size={15} />
                        </button>
                        {step !== "3" && (
                          <button
                            className="icon-button"
                            aria-label={t("Fullscreen preview")}
                            title={t("Fullscreen preview")}
                            disabled={!previewMedia}
                            onClick={() =>
                              (video.current || shell.current?.querySelector(".preview-image"))
                                ?.requestFullscreen()
                                .catch(() => {})
                            }
                          >
                            <Maximize2 size={15} />
                          </button>
                        )}
                      </div>
                    </div>
                    {step === "4" && agentSegments.includes(selected) && (
                      <div className="agent-banner" role="status">
                        <Loader2 size={14} className="spin" />
                        <span>
                          {selectedTake
                            ? t("Agent is working on {clip} in the right pane. Keyframes appear as it saves them.", { clip: visualName })
                            : t("Agent is designing a new motion clip in the right pane.")}
                        </span>
                        <button className="button small primary" disabled={!segment?.motion?.composition} onClick={() => agentHandle.current?.stop()}
                          title={segment?.motion?.composition ? undefined : t("Available once Agent saves its composition.")}>
                          <Play size={13} /> {t("Finish session")}
                        </button>
                      </div>
                    )}
                    <div
                      className={`preview-canvas ${step === "3" ? "audio-preview" : ""}`}
                    >
                      {step === "3" ? (
                        <div className="voice-preview">
                          <div className="voice-player-heading">
                            <Music2 size={20} />
                            <div>
                              <h2>{t("Audio preview")}</h2>
                              <p>{selected === 0 ? t("Opening") : t("Segment {index}", { index: selected })}
                                {reviewAudio?.duration ? <> · {t("{seconds} seconds", { seconds: reviewAudio.duration.toFixed(1) })}</> : null}
                              </p>
                            </div>
                          </div>
                          {reviewAudio?.audio ? (
                            <audio key={reviewAudio.audio} controls
                              src={media(detail.id, reviewAudio.audio, version)}
                              aria-label={t("Segment recording")} />
                          ) : <div className="voice-empty-note">
                            <strong>{t("No recording yet.")}</strong>
                            <span>{t("Generate a recording to review.")}</span>
                          </div>}
                        </div>
                      ) : previewMedia ? (
                        /\.(mp4|mov|webm)$/i.test(selectedMedia!) ? (
                          <video
                            key={`${selectedMedia}-${version}`}
                            ref={video}
                            controls
                            src={previewMedia}
                            onError={() =>
                              notice(
                                "This export codec may not play in the embedded viewer. Use H.264 for a compatible preview.",
                              )
                            }
                            aria-label={t("Production video preview")}
                          />
                        ) : (
                          <img
                            className="preview-image"
                            src={previewMedia}
                            alt={
                              step === "6"
                                ? t("Generated cover")
                                : t("Visual for segment {index}", {
                                    index: selected,
                                  })
                            }
                          />
                        )
                      ) : (
                        <div className="preview-empty">
                          {showingLayout && layoutBusy ? <Loader2 size={30} className="spin" /> : <Film size={30} />}
                          <h2>
                            {showingLayout
                              ? t(layoutBusy ? "Drawing the 3:4 layout…" : "The 3:4 layout appears here.")
                              : step === "5"
                              ? t("Your assembled story appears here.")
                              : step === "6"
                                ? t("Your cover appears here.")
                                : motion
                                  ? t("This motion clip is not designed yet.")
                                  : step === "4" && selectedTakes.length
                                    ? t("No version is in use.")
                                    : t("A frame for this part of the story.")}
                          </h2>
                          <p>
                            {showingLayout
                              ? t("Its panels follow the 3:4 settings on the right.")
                              : step === "5"
                              ? t(
                                  "Generate assembly after recordings and visuals are ready.",
                                )
                              : step === "6"
                                ? t(
                                    "Generate cover candidates from your chosen title.",
                                  )
                                : motion
                                  ? t("Open the clip to revise it with Agent.")
                                  : step === "4" && selectedTakes.length
                                    ? t("Choose one of this part's versions, or make a new one.")
                                    : t(
                                        "Generate visuals using each segment's saved image or motion type.",
                                      )}
                          </p>
                          {step === "4" && (
                            <div className="preview-empty-actions">
                              {selectedTakes.length > 0 && (
                                <button className="button small" data-picker-toggle onClick={(e) =>
                                  setPicker({ index: selected, rect: e.currentTarget.getBoundingClientRect(), placement: "below" })}>
                                  <Layers size={13} /> {t("Versions")}
                                </button>
                              )}
                            </div>
                          )}
                        </div>
                      )}
                      {motionPreview?.note && previewMedia && (
                        <span className="preview-note">{motionPreview.note}</span>
                      )}
                      {step === "4" && selected === 0 && previewMedia && (
                        <span className="preview-note">{t("Opening background · Assembly draws the opening quote over it")}</span>
                      )}
                      {showingLayout && previewMedia && (
                        <span className="preview-note">
                          {layoutBusy && <Loader2 size={11} className="spin" />}
                          {t(currentLayout?.source === "video"
                            ? "Layout preview · a frame of the 16:9 video"
                            : currentLayout?.source === "segment"
                              ? "Layout preview · the first segment's picture"
                              : "Layout preview")}
                          {(!portraitFile || portraitStale || !portraitEnabled) && <> · {t(portraitEnabled ? "build the 3:4 copy to see it move" : "the 3:4 copy is off")}</>}
                        </span>
                      )}
                    </div>
                    <div className="preview-caption">
                      <span title={selectedMedia || undefined}>
                        {selectedMedia || t("Awaiting production")}
                      </span>
                      <span className="mono">
                        {step === "5"
                          ? formatTime(totalDuration)
                          : step === "6"
                            ? ""
                            : reviewAudio?.duration
                              ? t("{seconds}s", {
                                  seconds: reviewAudio.duration!.toFixed(1),
                                })
                              : t("Estimated")}
                      </span>
                    </div>
                    {["3", "4"].includes(step) && (
                      <div className="narration-inspector">
                        <div className="narration-heading">
                          <span>
                            <FileText size={14} /> {t("Narration")}
                          </span>
                          {selected === 0 && (
                            <span className="small-muted">{t("Edit the opening quote in Writing.")}</span>
                          )}
                        </div>
                        <textarea
                          aria-label={t("Narration editor")}
                          value={narration}
                          onChange={(e) =>
                            editSegment("content", e.target.value)
                          }
                          disabled={
                            selected === 0 || jobLock || activeAgent
                          }
                        />
                        <div className="narration-footer">
                          <span>
                            {narration.length} {t("characters ·")}{" "}
                            {reviewAudio?.duration
                              ? t("Recorded duration")
                              : t("Estimated duration")}
                          </span>
                          {reviewAudio?.audio && step === "4" && (
                            <audio
                              controls
                              src={media(detail.id, reviewAudio.audio, version)}
                              aria-label={t("Preview narration")}
                            />
                          )}
                          <button
                            className="text-button"
                            disabled={
                              Boolean(detail.state.stale[step]) ||
                              !detail.ready[step]
                            }
                            onClick={() =>
                              action(async () => {
                                setDetail(
                                  await api<Detail>(
                                    projectRoute(detail.id) + "/review",
                                    { step },
                                  ),
                                );
                                notice("This stage is marked as reviewed.");
                              })
                            }
                          >
                            <CheckCircle2 size={13} /> {t("Mark reviewed")}
                          </button>
                        </div>
                      </div>
                    )}
                    {step === "3" && <VoiceControls detail={detail} voices={bootstrap?.voices} onReference={voiceReferenceChanged}
                      settings={keySettings.step3 || {}} disabled={busy || activeAgent || jobLock}
                      onChange={(patch) => saveSettings("step3", patch)} />}
                    {step === "6" && detail.covers.length > 0 && (
                      <div className="cover-grid">
                        {detail.covers.map((f, i) => (
                          <div className="cover-item" key={f}>
                          <button
                            className={`cover-tile${coverIndex === i ? " selected" : ""}`}
                            onClick={() =>
                              action(async () => {
                                setCoverIndex(i);
                                setDetail(
                                  await api<Detail>(
                                    projectRoute(detail.id) + "/select-cover",
                                    { path: f },
                                  ),
                                );
                              })
                            }
                          >
                            <img
                              loading="lazy"
                              src={media(detail.id, f, version)}
                              alt={t("Cover candidate {index}", {
                                index: i + 1,
                              })}
                            />
                            <span>{t("Cover {index}", { index: i + 1 })}</span>
                          </button>
                          <DeleteControl item={t("Cover {index}", { index: i + 1 })}
                            blocked={jobLock ? "Wait for the running job to finish." : activeAgent ? "Finish the Agent session first." : busy ? "Working…" : ""}
                            onDelete={() => deleteCover(f)} />
                          </div>
                        ))}
                      </div>
                    )}
                  </div>
                )}
              </div>
              {/* Writing and Covers do not work per segment, so the sequence stays out of their way. */}
              {detail.segments.length > 0 && !["1", "6"].includes(step) && (
                <Timeline
                  openingEnabled={
                    openingEnabled && ["2", "3", "4", "5"].includes(step)
                  }
                  detail={detail}
                  selected={selected}
                  onSelect={changeSegment}
                  version={version}
                  focus={step === "3" ? "voice" : step === "4" ? "visual" : "both"}
                  queued={step === "4" ? queuedParts : undefined}
                  onPick={step === "4" ? (index, rect) => {
                    // A segment with an unsaved narration edit cannot be left, so its list does not open either.
                    if (dirty && index !== selected) return;
                    setPicker({ index, rect, placement: "above" });
                  } : undefined}
                />
              )}
            </>
          )}
          {detail && runningJobs.map((job) => {
            // The automatic run's job: stopping it stops the run; its page shows it already.
            const own = autoRunning && job.id === autoRun?.job;
            if (own && autoView) return null;
            return (
              <div className={`job-strip${own ? " auto" : ""}`} key={job.id}>
                <Loader2 size={14} className="spin" />
                <span>
                  {own && <>{t("Auto production")} · </>}
                  {t("Step")} {stageNumber(job.step)} ·{" "}
                  {t(job.log.at(-1) || "Starting production…")}
                </span>
                {own && <button onClick={openAuto}>{t("View")}</button>}
                <button
                  disabled={job.status === "cancelling" || autoRun?.status === "stopping"}
                  onClick={() =>
                    own ? stopAuto() : api("/jobs/" + job.id + "/cancel", {}).catch((e) => notice(String(e)))
                  }
                >
                  {t(own ? "Stop auto production" : "Stop job")}
                </button>
              </div>
            );
          })}
          {detail && queuedJob && (
            <div className="job-strip queued">
              <ListPlus size={14} />
              <span title={queuedParts.map(partName).join(", ")}>
                {t("Queued new images: {parts}", { parts: queuedParts.map(partName).join(", ") })}
              </span>
              <button disabled={busy} onClick={clearQueue}>{t("Clear queue")}</button>
            </div>
          )}
        </main>
        {detail && step === "5" && !assemblyAgent && !autoView && <aside className="cover-inspector" aria-label={t("Assembly setup")}>
          <AssemblySetup key={detail.id} step5={step5Settings} panels={panelSettings}
            music={bootstrap?.music || []} userMusic={bootstrap?.user_music || []} copy={coverCopy} opening={openingStatus}
            disabled={jobLock || activeAgent} musicUrl={musicUrl}
            onChange={saveSettings} onAddMusic={addMusic} />
        </aside>}
        {detail && (
          <>
            <div
              className={`pane-resizer ${agentShown ? "" : "hidden"}`}
              onPointerDown={resizeAgent}
            />
            <div
              className={
                agentShown ? "agent-container" : "agent-container hidden"
              }
            >
              <AgentPane
                handle={agentHandle}
                target={step === "4" && selected !== 0 ? t("Segment {index}", { index: selected }) : undefined}
                step={step}
                launch={launch}
                onActivate={activate}
                onFinished={finished}
                onClose={() => setAgentVisible(false)}
                onError={notice}
                hasCoverTitle={!!coverCopy.title}
                directWriting={step === "1" && writing?.mode === "direct"}
                hasBrief={step==="1" && !!detail.state.brief && writing?.mode==="direct"}
                noWritingSkill={step === "1" && writing?.agent_skill === ""}
                agent={selectedAgent(keySettings, step)}
                disabled={busy || unsaved || activeAgent || jobLock}
              />
            </div>
          </>
        )}
      </div>
      <footer className="app-statusbar">
        <span>
          <span className={`status-dot ${error ? "error" : bootstrap ? "live" : ""}`} />
          {error
            ? t("The production service could not start")
            : bootstrap
              ? t("Production service ready")
              : t("Starting production service")}
        </span>
        <span>
          {detail?.segments.length
            ? t("{count} segments · {duration}", {
                count: detail.segments.length,
                duration: formatTime(totalDuration),
              })
            : t("Document → story → video")}
        </span>
        <span>
          {activeAgent
            ? t("Agent · interactive")
            : autoRunning
              ? t("Auto production running")
              : busy
              ? t("Working…")
              : t("All files stay on your computer")}
        </span>
      </footer>
      {toast && (
        <div className="toast" role="status">
          <span>{t(toast)}</span>
          <button
            className="icon-button"
            aria-label={t("Dismiss notification")}
            onClick={() => setToast("")}
          >
            <X size={14} />
          </button>
        </div>
      )}
      {modal === "settings" && (
        <SettingsPanel
          detail={detail}
          bootstrap={bootstrap}
          sharedPreferences={sharedPreferences}
          initialTab={settingsTab}
          onKeyStatus={setKeyStatus}
          onDirtyChange={setModalDirty}
          onVoiceReference={voiceReferenceChanged}
          onLibraryChanged={refreshLibrary}
          onClose={() => setModal(null)}
          onSave={(settings: Settings) =>
            action(async () => {
              if (detail) {
                setDetail(await api<Detail>(projectRoute(detail.id) + "/settings", { settings }));
              } else {
                setSharedPreferences(await api<Settings>("/settings", { settings }));
              }
              setModal(null);
              notice("Production settings saved across projects.");
            })
          }
        />
      )}
      {modal === "library" && <LibraryPanel initialGroup={libraryTarget.group} initialId={libraryTarget.id}
        onDirtyChange={setModalDirty}
        onClose={() => setModal(null)} onChanged={refreshLibrary}
        onUse={detail && !unsaved && !jobLock && !activeAgent ? (group, id) => {
          action(async () => {
            if (group === "writing_skills" && writing) {
              await saveWriting({ ...writing, agent_skill: id });
              setModal(null); notice("Writing setup saved."); return;
            }
            const [section, key] = librarySettings[group];
            const settings = { [section]: { [key]: id } };
            setDetail(await api<Detail>(projectRoute(detail.id) + "/settings", { settings }));
            setModal(null); notice("Production settings saved across projects.");
          });
        } : undefined} />}
      {detail && step === "4" && picker && (
        <TakePicker key={picker.index} project={detail.id} anchor={picker} label={partName(picker.index)}
          takes={takesOf(picker.index)} selected={takeOf(picker.index)} version={version}
          opening={picker.index === 0} locked={Boolean(takeLock(picker.index))} lockReason={takeLock(picker.index)}
          generating={jobCovers("static") || jobCovers("opening")}
          newImageLock={detail.segments.find(s=>s.index===picker.index)?.binding ? takeLock(picker.index) : imageLock()}
          queue={queuedParts.includes(picker.index) ? "queued" : jobLock || queuedJob ? "add" : ""}
          newImageLabel={queuedParts.includes(picker.index) ? "Remove from queue"
            : jobLock || queuedJob ? (picker.index === 0 ? "Queue new background" : "Queue new image")
            : picker.index === 0 ? "New background" : "New image"}
          newImageHint={queuedParts.includes(picker.index)
            ? "Queued: a new image starts when the running job finishes. Click to take it out of the queue"
            : jobLock || queuedJob ? "Starts when the running job finishes; every queued image is generated together"
            : picker.index === 0
            ? "Generates a new background for the opening; earlier backgrounds are kept"
            : "Generated by the image service, guided by the content summary"}
          onSelect={(take) => selectTake(picker.index, take)}
          onOpenClip={(take) => openClip(picker.index, take)}
          onNewImage={() => {
            if (imageLock()) return notice(imageLock());
            if (queuedParts.includes(picker.index)) queueImage(picker.index, true);
            else newImage(picker.index);
          }}
          onNewClip={() => (makeLock() ? notice(makeLock()) : newClip(picker.index))}
          deleteLock={takeLock(picker.index) === "Save your narration edit first." ? "" : takeLock(picker.index)}
          onDelete={(take) => deleteTake(picker.index, take)}
          onClose={closePicker} />
      )}
      {detail && step === "4" && clipView && (() => {
        const takes = takesOf(clipView.index);
        const take = takes.find((x) => x.id === clipView.take);
        if (!take) return null;
        const elsewhere = agentSegments.length && !agentSegments.includes(clipView.index) ? agentSegments[0] : null;
        const lock = makeLock();
        return (
          <ClipPreview project={detail.id} take={take} version={version}
            title={`${partName(clipView.index)} · ${takeName(takes, take)}`}
            inUse={takeOf(clipView.index) === take.id}
            narration={clipView.index === 0 ? "" : detail.segments.find((s) => s.index === clipView.index)?.content || ""}
            revisable={clipView.index !== 0 && !take.library}
            agentHere={agentSegments.includes(clipView.index) && takeOf(clipView.index) === take.id}
            agentElsewhere={elsewhere}
            locked={Boolean(lock)} lockReason={lock}
            rendering={Boolean(activeJob && activeJob.step === "4" && activeJob.mode === "render" && activeJob.scope?.includes(clipView.index))}
            onUse={() => selectTake(clipView.index, take)}
            onRevise={() => {
              setClipView(null);
              if (clipView.index !== selected) changeSegment(clipView.index);
              activateFor([clipView.index], take.id);
            }}
            onRender={() => startVisualJob({ mode: "render", indices: [clipView.index], take: take.id }, `Rendering segment ${clipView.index}…`)}
            onFinish={() => agentHandle.current?.stop()}
            onShowFiles={showFiles}
            onClose={() => setClipView(null)} />
        );
      })()}
      {destination && <div className="modal-backdrop" onKeyDown={e=>{if(e.key==="Escape") setDestination(null);}}>
        <section className="modal stage-confirm" role="alertdialog" aria-modal="true" aria-labelledby={uid+"-continue"}>
          <div className="modal-heading"><h2 id={uid+"-continue"}>{t("Save changes before moving on?")}</h2></div>
          <div className="modal-content">
            <p>{unsavedItems.split("\n").map(key=>t(key)).join(" · ")}</p>
            <p className="small-muted">{t("Affected outputs will be marked for update. Nothing will be generated yet.")}</p>
          </div>
          <div className="modal-actions">
            <button className="button" onClick={()=>setDestination(null)}>{t("Keep editing")}</button>
            <button className="button primary" autoFocus disabled={busy || jobLock || activeAgent} onClick={()=>saveAndContinue(destination)}>
              <Save size={14}/>{t("Save and go to {step}", {step:t(destination==="auto" ? "Auto production" : stages.find(s=>s.id===destination)!.name)})}
            </button>
          </div>
        </section>
      </div>}
      {mediaOpen && detail && <MediaDesk initialTab={mediaOpen} close={()=>{setMediaOpen(null); void load(detail.id);}}
        project={{detail,segment:step==="2" || step==="4" ? segment : undefined,
          update:(updated,index,stay)=>{
            setDetail(updated);
            initializeDraft(updated,step);
            setVersion(v=>v+1);
            setSelected(index);
            setSearch("");
            if (!stay) {
              setMediaOpen(null);
              notice(t(updated.segments.find(s=>s.index===index)?.binding ? "Media locked to segment {index}" : "Media released from segment {index}",{index}));
            }
          }}}/>}
      {modal && modal !== "settings" && modal !== "library" && (
        <div className="modal-backdrop">
          <section
            className={`modal ${modal === "history" ? "history-modal" : ""}`}
            role="dialog"
            aria-modal="true"
            aria-labelledby={`${uid}-modal-title`}
          >
            <div className="modal-heading">
              <h2 id={`${uid}-modal-title`}>
                {modal === "new"
                  ? t("New production")
                  : modal === "generate"
                      ? t("Generate {stage}", {
                          stage: current.name.toLowerCase(),
                        })
                      : modal === "history"
                        ? t("Revision history")
                        : modal === "manage"
                          ? t("Manage projects")
                          : t("System check")}
              </h2>
              <button
                className="icon-button"
                aria-label={t("Close dialog")}
                onClick={() => setModal(null)}
              >
                <X size={18} />
              </button>
            </div>
            <div className="modal-content">
              {modal === "new" && (
                <>
                  <div className="start-mode" role="group" aria-label={t("Writing mode")}>
                    {(["source","paste","direct"] as const).map(mode =>
                      <button key={mode} type="button" disabled={busy || (pendingPaste && mode!=="paste")} aria-pressed={startMode===mode} onClick={()=>setStartMode(mode)}>
                        {t(mode==="source" ? "Import sources" : mode==="paste" ? "Paste a manuscript" : "Free writing")}
                      </button>)}
                  </div>
                  {startMode==="paste" && <label className="field">
                    <span>{t("Manuscript")}</span>
                    <textarea rows={5} autoFocus value={initialText} disabled={busy}
                      placeholder={t("Paste your text here or open the editor first.")}
                      onChange={e=>{
                        const next = e.target.value;
                        setInitialText(next);
                        if (!newName.trim() || newName===initialText.trim().split(/\r?\n/)[0].slice(0,40))
                          setNewName(next.trim().split(/\r?\n/)[0].slice(0,40));
                      }}/>
                    {pendingPaste && <small className="field-hint">{t("This will open as an editable draft. Clear the text to switch modes.")}</small>}
                  </label>}
                  {startMode==="source" && <div className="field">
                    <label htmlFor={uid+"-source"}>{t("Source document or folder")}</label>
                    <div className="input-action">
                      <input id={uid+"-source"} value={newSource} placeholder={t("Source document path")} onChange={e=>setNewSource(e.target.value)}/>
                      {isTauri() && <>
                        <button className="button small" onClick={()=>pickSource(false)}>{t("Choose file")}</button>
                        <button className="button small" onClick={()=>pickSource(true)}>{t("Choose folder")}</button>
                      </>}
                    </div>
                  </div>}
                  <label className="field">
                    <span>{t("Project name")}</span>
                    <input
                      autoFocus={startMode!=="paste"}
                      value={newName}
                      onChange={(e) => setNewName(e.target.value)}
                      placeholder={t("Name your production")}
                    />
                  </label>
                  {modal === "new" && (
                    <>
                      <label className="field">
                        <span>{t("Project location")}</span>
                        <div className="input-action">
                          <input
                            value={newLocation}
                            spellCheck={false}
                            onChange={(e) => setNewLocation(e.target.value)}
                            placeholder={t("Choose a folder for this project")}
                          />
                          {isTauri() && (
                            <button
                              type="button"
                              className="button"
                              onClick={async () => {
                                try {
                                  const folder = await pickFolder(
                                    t("Choose project location"),
                                    newLocation,
                                  );
                                  if (folder) setNewLocation(folder);
                                } catch (e) {
                                  notice(String(e));
                                }
                              }}
                            >
                              <FolderOpen size={14} /> {t("Browse")}
                            </button>
                          )}
                        </div>
                      </label>
                      {newLocation.trim() && (
                        <p className="small-muted project-destination">
                          {t("The project folder will be created at")}
                          <code title={projectDestination(newLocation, newName)}>
                            {projectDestination(newLocation, newName)}
                          </code>
                        </p>
                      )}
                    </>
                  )}
                </>
              )}
              {modal === "generate" && (
                <>
                  <p className="muted">
                    {t(
                      "Keep a revision of the current outputs, then generate new work using your saved project settings.",
                    )}
                  </p>
                  {step === "3" && (
                    <label className="field">
                      <span>{t("Scope")}</span>
                      <select
                        aria-label={t("Generation scope")}
                        value={scope}
                        onChange={(e) => setScope(e.target.value)}
                      >
                        <option value="selected">
                          {selected === 0
                            ? t("Opening only")
                            : t("Selected segment · {index}", {
                                index: selected,
                              })}
                        </option>
                        <option value="missing">{t("Missing segments")}</option>
                        {Boolean(detail?.state.stale[step]?.segments.length) && (
                          <option value="outdated">
                            {t("Outdated segments · {count}", { count: detail!.state.stale[step].segments.length })}
                          </option>
                        )}
                        <option value="all">{t("Entire step")}</option>
                      </select>
                    </label>
                  )}
                  {step === "3" && openingEnabled && (
                    <label className="checkbox">
                      <input
                        type="checkbox"
                        checked={withOpening}
                        onChange={(e) => setWithOpening(e.target.checked)}
                      />{" "}
                      {t("Also generate the opening")}
                    </label>
                  )}
                  {step !== "6" && (
                    <p className="small-muted">
                      {t("Auto production can update the later steps too, in one run.")}{" "}
                      <button type="button" className="link-button" onClick={() => { setModal(null); openAuto(); }}>
                        {t("Open Auto production")}
                      </button>
                    </p>
                  )}

                </>
              )}
              {modal === "history" && (
                <>
                  {detail?.state.events.length ? (
                    detail.state.events.map((e) => (
                      <div className="history-row" key={e.id}>
                        <div>
                          <strong>{t(e.label)}</strong>
                          <span>
                            {new Date(e.time).toLocaleString(locale)} ·{" "}
                            {e.files.length} {t("files")}
                          </span>
                        </div>
                        <button
                          className="button small"
                          disabled={
                            busy ||
                            activeAgent ||
                            jobLock ||
                            e.files.length === 0
                          }
                          onClick={() =>
                            action(async () => {
                              const d = await api<Detail>(
                                projectRoute(detail!.id) + "/restore",
                                { revision: e.id },
                              );
                              setDetail(d);
                              initializeDraft(d, step);
                              setVersion((v) => v + 1);
                              notice(
                                "Revision restored. Affected later outputs need rebuilding.",
                              );
                            })
                          }
                        >
                          <Undo2 size={12} /> {t("Restore")}
                        </button>
                      </div>
                    ))
                  ) : (
                    <p className="muted">
                      {t(
                        "Your revisions will appear here when you save edits or generate a step.",
                      )}
                    </p>
                  )}
                </>
              )}
              {modal === "manage" && (
                <>
                  {removeTargets ? (
                    <div className="remove-confirm" role="alertdialog" aria-labelledby={`${uid}-remove-question`}>
                      <p id={`${uid}-remove-question`} className="muted">
                        {removeTargets.length === 1
                          ? t("Remove this project from the list?")
                          : removeTargets.length === projects.length
                            ? t("Remove all projects from the list?")
                            : t("Remove {count} projects from the list?", { count: removeTargets.length })}
                      </p>
                      <ul className="manage-names">
                        {removeTargets.slice(0, 5).map((id) => (
                          <li key={id}>{folderName(projects.find((p) => p.id === id)?.path) || id}</li>
                        ))}
                        {removeTargets.length > 5 && (
                          <li className="small-muted">{t("and {count} more", { count: removeTargets.length - 5 })}</li>
                        )}
                      </ul>
                      <label className="checkbox">
                        <input
                          type="checkbox"
                          checked={removeFiles}
                          onChange={(e) => setRemoveFiles(e.target.checked)}
                        />
                        {t("Also permanently delete the project files from this computer")}
                      </label>
                      <p className={"small-muted" + (removeFiles ? " remove-warning" : "")}>
                        {removeFiles
                          ? t("The folders and everything in them (manuscripts, recordings, images, videos) will be deleted. This cannot be undone.")
                          : t("The files stay on this computer. Use Open project folder to add one back.")}
                      </p>
                    </div>
                  ) : (
                    <>
                      <p className="muted">
                        {t("Remove projects you no longer need from the list. Their files stay on this computer unless you choose to delete them.")}
                      </p>
                      {projects.length ? (
                        <ul className="manage-list">
                          {projects.map((p) => (
                            <li key={p.id} className="manage-row">
                              <div className="manage-row-text" title={p.path}>
                                <strong>{folderName(p.path)}</strong>
                                <small>
                                  {t("{count} segments", { count: p.segments })} · {folderTail(p.path, 2) || folderName(p.path)}
                                </small>
                              </div>
                              {p.id === detail?.id && <span className="manage-current">{t("Current")}</span>}
                              <button
                                className="icon-button danger"
                                aria-label={t("Remove {name}", { name: folderName(p.path) })}
                                title={t("Remove {name}", { name: folderName(p.path) })}
                                disabled={busy}
                                onClick={() => {
                                  setRemoveFiles(false);
                                  setRemoveTargets([p.id]);
                                }}
                              >
                                <Trash2 size={14} />
                              </button>
                            </li>
                          ))}
                        </ul>
                      ) : (
                        <p className="muted">{t("No projects yet.")}</p>
                      )}
                    </>
                  )}
                </>
              )}
              {modal === "system" && bootstrap && (
                <>
                  <p className="muted">
                    {t("Everything production needs is included with Grist. Nothing else has to be installed.")}
                  </p>
                  <div className="runtime-tools">
                    {bootstrap.components.map((c) => (
                      <div key={c.name} title={c.path || undefined}>
                        <span>{c.name}</span>
                        <span className={c.path ? "tool-ready" : "tool-missing"}>
                          {c.bundled ? t("Included") : c.path ? t("Found on this computer") : t("Missing")}
                        </span>
                      </div>
                    ))}
                  </div>
                  {[
                    { folder: "workspace", label: t("Projects folder"), path: bootstrap.default_location },
                    { folder: "library", label: t("Skills and templates folder"), path: bootstrap.library_folder },
                  ].map((f) => (
                    <label className="field" key={f.folder}>
                      <span>{f.label}</span>
                      <div className="input-action">
                        <input value={f.path} readOnly />
                        {isTauri() && (
                          <button
                            className="icon-button"
                            aria-label={t("Show in Finder or Explorer")}
                            title={t("Show in Finder or Explorer")}
                            onClick={() => invoke("open_folder", { folder: f.folder }).catch((e) => notice(String(e)))}
                          >
                            <FolderOpen size={16} />
                          </button>
                        )}
                      </div>
                    </label>
                  ))}
                </>
              )}
            </div>
            <div className="modal-actions">
              <button
                className="button"
                disabled={busy && Boolean(removeTargets)}
                onClick={() => (modal === "manage" && removeTargets ? setRemoveTargets(null) : setModal(null))}
              >
                {modal === "manage" && removeTargets
                  ? t("Back")
                  : modal === "history" || modal === "system" || modal === "manage"
                    ? t("Close")
                    : t("Cancel")}
              </button>
              {modal === "manage" && !removeTargets && projects.length > 0 && (
                <button
                  className="button danger"
                  disabled={busy}
                  onClick={() => {
                    setRemoveFiles(false);
                    setRemoveTargets(projects.map((p) => p.id));
                  }}
                >
                  <Trash2 size={14} />
                  {t("Remove all")}
                </button>
              )}
              {modal === "manage" && removeTargets && (
                <button
                  className="button danger solid"
                  disabled={busy}
                  onClick={() => removeProjects(removeTargets, removeFiles)}
                >
                  <Trash2 size={14} />
                  {removeFiles ? t("Delete permanently") : t("Remove from list")}
                </button>
              )}
              {modal === "new" && (
                <button
                  className="button primary"
                  disabled={busy || !newName.trim() || !newLocation.trim() || (startMode==="source" && !newSource.trim())}
                  onClick={() => newProject()}
                >
                  {t("Create project")}
                  <ArrowRight size={14} />
                </button>
              )}
              {modal === "generate" && (
                <button
                  className="button primary"
                  disabled={busy}
                  onClick={generate}
                >
                  {step === "1" ? t("Activate Agent") : t("Generate")}
                  <RefreshCw size={14} />
                </button>
              )}
            </div>
          </section>
        </div>
      )}
    </div>
  );
}
