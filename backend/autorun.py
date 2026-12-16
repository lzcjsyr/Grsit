"""Automatic production: run the selected steps in order in the background.

Each step runs the same jobs its page would, with the project's saved settings. What a step needs is
decided when it starts, from the state the steps before it left: with the "missing" scope only missing
and outdated outputs are made, so finished work is kept; "all" makes everything again (Revision history
keeps the previous outputs). A failed or stopped job ends the run, and the steps after it do not start.
Agent steps (motion clips, Agent editing, HTML covers) run without a terminal.
"""
from __future__ import annotations

import threading
import time
import uuid

import production_cli as cli
import auto_footage
import footage_sources

STEPS = ["2", "3", "4", "5", "6"]
ACTIVE = {"running", "stopping"}
# Why a step that ran still is not ready for the steps after it.
INCOMPLETE = {
    "1": "Agent writing finished without a valid manuscript.",
    "2": "Segmentation finished without segments.",
    "3": "Some recordings are still missing. Open Voice to see which.",
    "4": "Some visuals are still missing. Open Visuals to see which.",
    "5": "The video was not made.",
    "6": "No cover was made.",
}
# A step is planned with the steps before it that change its inputs.
INPUTS = {"2": {"1"}, "3": {"2"}, "4": {"2"}, "5": {"2", "3", "4"}, "6": {"1"}}


def active(studio, project_id) -> bool:
    return any(r["project"] == project_id and r["status"] in ACTIVE for r in studio.autoruns.values())


def public(run):
    return {k: v for k, v in run.items() if not k.startswith("_")}


def options_from(body):
    scope = body.get("scope", "missing")
    if scope not in {"missing", "all"}:
        raise ValueError("Choose whether to make missing and outdated outputs or everything again.")
    refresh, covers = body.get("refresh_summary", False), body.get("covers", True)
    if type(refresh) is not bool or type(covers) is not bool:
        raise ValueError("Invalid automatic production options.")
    chosen = body.get("steps", STEPS)
    if not isinstance(chosen, list) or not chosen or any(not isinstance(s, str) or s not in cli.STEPS for s in chosen):
        raise ValueError("Choose at least one production step.")
    instructions = body.get("instructions", "")
    revise = body.get("revise", False)
    if not isinstance(instructions, str) or type(revise) is not bool:
        raise ValueError("Invalid automatic writing or revision options.")
    result = {"scope": scope, "refresh_summary": refresh, "covers": covers,
              "steps": sorted(set(chosen)), "instructions": instructions, "revise": revise}
    if footage := footage_sources.options(body.get("footage")):
        if "4" not in chosen:
            raise ValueError("Invalid automatic footage options.")
        result["footage"] = footage
    return result


def run_settings(studio, state, body, options):
    patch = cli.validate_settings(studio, body.get("settings", {}), studio.effective(state))
    if options.get("footage"):
        patch = cli.merge(patch, {"step5": {"assembly_method": "standard"}})
    return patch


def blocked(studio, detail, options):
    """Why automatic production cannot start from this manuscript, or None."""
    from server import first_text
    if options.get("footage") and (problem := footage_sources.problem(studio, options["footage"])):
        return problem
    if "5" in options["steps"] and detail["state"].get("media_issues"):
        return "Review library media before assembly."
    if "1" in options["steps"] and next_job(studio, detail["id"], "1", options, set(), detail):
        if studio.writing_options(detail["state"])["mode"] == "direct" and not options["instructions"].strip() and not detail["state"].get("brief"):
            return "Supply a topic and writing instructions for direct Agent writing."
        return None
    if not detail["ready"]["1"]:
        return "Write and save the manuscript before automatic production."
    if detail["state"]["stale"].get("1"):
        return detail["state"]["stale"]["1"]["reason"]
    opening = studio.opening_on(detail["state"])
    if opening and set(options["steps"]).intersection({"3", "4", "5"}) and not first_text(detail["raw"].get("golden_quotes")):
        return "Choose an opening quote in Writing, or turn the opening off."
    return None


def next_job(studio, project_id, step, options, done, d=None):
    """The next job this step needs, as (kind, job request), or None when the step has nothing more to do.
    `done` holds the kinds this run already ran for the step, so a kind never runs twice. `d` is the
    project's detail when the caller has it."""
    d = d or studio.detail(project_id)
    state, everything = d["state"], options["scope"] == "all"
    stale = state["stale"].get(step)
    settings = studio.effective(state)
    opening = studio.opening_on(state)
    if step == "1":
        if "manuscript" not in done and (everything or not d["ready"]["1"] or stale):
            return "manuscript", {"step": "1", "mode": "agent", "instructions": options["instructions"]}
        return None
    if step == "2":
        if "segments" not in done and (everything or not d["ready"]["2"] or stale):
            return "segments", {"step": "2"}
        return None
    if step in {"3", "4"}:
        if step == "4" and options.get("footage"):
            outdated = set(stale["segments"]) if stale else set()
            if "footage" not in done:
                ids = [s["index"] for s in d["segments"] if not s.get("binding") and
                       (everything or options["footage"]["replace"] or not s["visual"] or
                        (stale and (not outdated or s["index"] in outdated)))]
                if ids:
                    return "footage", {"indices": ids}
            # Opening backgrounds are made by the usual image job, independently of narration cuts.
            if opening and "visuals" not in done and (everything or not d["opening"]["visual"]
                    or (stale and (not outdated or 0 in outdated))):
                return "visuals", {"step":"4", "mode":"segments", "batch":"selected", "indices":[], "opening":True}
            return None
        if step == "4" and not opening and all(s.get("binding") for s in d["segments"]) and d["segments"]:
            return None
        # A missing content summary is written by the visuals job itself; an existing one only on request,
        # since a new summary outdates every visual.
        if step == "4" and "summary" not in done and str(d["summary"].get("summary", "")).strip() \
                and (everything or (options["refresh_summary"] and state.get("summary_stale"))):
            return "summary", {"step": "4", "mode": "summary"}
        kind, made = ("voice", "audio") if step == "3" else ("visuals", "visual")
        if kind in done:
            return None
        whole = everything or (stale is not None and not stale["segments"])
        outdated = set(stale["segments"]) if stale else set()
        indices = [s["index"] for s in d["segments"] if (whole or not s[made] or s["index"] in outdated)
                   and not (step == "4" and s.get("binding"))]
        with_opening = bool(opening and (whole or not d["opening"][made] or 0 in outdated))
        if not indices and not with_opening:
            return None
        if step == "3":
            return kind, {"step": "3", "indices": indices, "opening": with_opening}
        return kind, {"step": "4", "mode": "segments", "batch": "selected", "indices": indices, "opening": with_opening}
    if step == "5":
        if "assembly" not in done and (everything or not d["ready"]["5"] or stale):
            body = {"step": "5"}
            if settings.get("step5", {}).get("assembly_method") == "agent":
                body["mode"] = "agent"
                body["instructions"] = options.get("agent_instructions", "")
                edit = d.get("assembly_edit")
                resumable = (not everything and edit and edit["current"] and not edit["delivered"]
                             and edit.get("skill") == settings.get("step5", {}).get("agent_skill", "content-led"))
                if options.get("revise") or resumable:
                    body["revise"] = True
            return "assembly", body
        # Agent delivers only the 16:9 video; Studio draws the 3:4 copy around it.
        if settings.get("three_by_four", {}).get("enabled", True) is not False and "three_by_four" not in done and d["ready"]["5"] \
                and (state.get("three_by_four_stale") or "final_video_3x4.mp4" not in d["exports"]):
            return "three_by_four", {"step": "5", "mode": "three_by_four"}
        return None
    if settings.get("step6", {}).get("cover_method") == "agent":
        design = d.get("cover_design")
        needed = everything or not d["ready"]["6"] or stale
        # A complete design that still matches the cover copy and setup (one whose render failed, or that was
        # never rendered) is rendered, not designed again. Everything again designs anew.
        saved = bool(design and design["complete"] and design["current"] and not everything)
        if "design" not in done and not saved and needed:
            return "design", {"step": "6", "mode": "agent", "revise": options.get("revise", False),
                              "instructions": options.get("agent_instructions", "")}
        if "covers" not in done and ("design" in done or (saved and needed)):
            return "covers", {"step": "6", "mode": "cover_render"}
        return None
    if "covers" not in done and (everything or not d["ready"]["6"] or stale):
        return "covers", {"step": "6"}
    return None


def plan(studio, project_id, body):
    """What a run with these options would do now, step by step, for the setup page."""
    options = options_from(body)
    with studio.lock:
        state = studio.state(studio.project(project_id))
        patch = run_settings(studio, state, body, options)
        with cli.using(patch):
            return plan_with_settings(studio, project_id, options)


def plan_with_settings(studio, project_id, options):
    d = studio.detail(project_id)
    steps, running = [], set()
    for step in options["steps"]:
        if step == "6" and not options["covers"]:
            steps.append({"step": step, "run": False, "off": True})
            continue
        dependencies = INPUTS.get(step, set())
        if step == "4" and options.get("footage"):
            dependencies = dependencies | {"3"}
        after = sorted(dependencies & running)
        if after:
            # Its work depends on what the steps before it make.
            entry = {"step": step, "run": True, "after": after}
            if step == "4" and options.get("footage"):
                entry.update(footage=True, opening=studio.opening_on(d["state"]))
            steps.append(entry)
            running.add(step)
            continue
        jobs, done = [], set()
        while (found := next_job(studio, project_id, step, options, done, d)) and len(jobs) < 3:
            done.add(found[0])
            jobs.append(found)
        entry = {"step": step, "run": bool(jobs), "jobs": [kind for kind, _ in jobs]}
        work = dict(jobs)
        if step in {"3", "4"}:
            kinds = {s["index"]: s.get("visualizer", "image") for s in d["segments"]}
            job = work.get("voice") or work.get("visuals")
            # A new content summary outdates every visual, so all of them follow it.
            if "summary" in work:
                indices, opening = [s["index"] for s in d["segments"] if not s.get("binding")], studio.opening_on(d["state"])
            else:
                indices, opening = (job["indices"], job["opening"]) if job else ([], False)
            entry.update(segments=len(indices), opening=bool(opening))
            if step == "4":
                entry.update(images=sum(kinds[i] != "hf" for i in indices), motion=sum(kinds[i] == "hf" for i in indices),
                             summary="rewrite" if "summary" in work else "write" if job and not str(d["summary"].get("summary", "")).strip() else None)
                if options.get("footage"):
                    entry.update(footage=True, segments=len(work.get("footage", {}).get("indices", [])))
        steps.append(entry)
        if jobs:
            running.add(step)
    problem = blocked(studio, d, options)
    if not problem:
        scheduled = {entry["step"] for entry in steps if not entry.get("off")}
        inputs = {part for step in scheduled for part in INPUTS.get(step, set()) if part not in scheduled}
        if options.get("footage") and "3" not in scheduled:
            inputs.add("3")
        missing = sorted(part for part in inputs if not d["ready"][part])
        if missing:
            problem = "Required outputs are missing. Run these steps first: " + ", ".join(cli.STEPS[part]["name"] for part in missing) + "."
    if not problem and "3" in running:
        problem = studio.voice_problem(d)
    return {"steps": steps, "blocked": problem, "segments": len(d["segments"])}


def start(studio, project_id, body, *, agent_instructions=""):
    from server import Conflict
    options = options_from(body)
    if agent_instructions:
        options["agent_instructions"] = agent_instructions
    with studio.lock:
        project = studio.project(project_id)
        if studio.stopping or studio.busy(project_id):
            raise Conflict("Finish the running job or Agent session first.")
        state = studio.state(project)
        patch = run_settings(studio, state, body, options)
        with cli.using(patch):
            problem = plan_with_settings(studio, project_id, options)["blocked"]
        if problem:
            raise ValueError(problem)
        # Only the latest run of a project is listed.
        for old in [r["id"] for r in studio.autoruns.values() if r["project"] == project_id]:
            del studio.autoruns[old]
        run = {"id": uuid.uuid4().hex, "project": project_id, "status": "running", "options": options,
               "steps": [{"step": s, "status": "pending", "jobs": [], "message": "", "note": ""} for s in options["steps"] if s != "6" or options["covers"]],
               "current": None, "job": None, "started": time.time(), "ended": None, "message": ""}
        run["_overrides"] = patch
        if patch or "steps" in body:
            with cli.using(patch):
                run["configuration"] = cli.public_config(studio, state)
        studio.autoruns[run["id"]] = run
    threading.Thread(target=drive, args=(studio, run), daemon=True).start()
    return public(run)


def stop(studio, run_id):
    with studio.lock:
        run = studio.autoruns[run_id]
        if run["status"] == "running":
            run["status"] = "stopping"
            # The job it waits for stops too; between jobs, the run stops before the next one.
            if run["job"]:
                studio.cancel_job(run["job"])
        return public(run)


def finish(run, status, entry=None, message=""):
    run.update(status=status, ended=time.time(), job=None, message=message)
    if entry:
        entry.update(status="stopped" if status == "stopped" else "failed", message=message)


def wait(studio, job_id):
    while studio.jobs[job_id]["status"] in {"running", "cancelling"}:
        time.sleep(0.5)
    return studio.jobs[job_id]


def drive(studio, run):
    with cli.using(run.get("_overrides", {})):
        drive_with_settings(studio, run)
    # Queued images use their own settings once the run releases the project.
    studio.start_queued(run["project"])


def drive_with_settings(studio, run):
    project, entry = run["project"], None
    try:
        for entry in run["steps"]:
            step, done = entry["step"], set()
            while True:
                with studio.lock:
                    if run["status"] == "stopping":
                        return finish(run, "stopped", entry)
                    found = next_job(studio, project, step, run["options"], done)
                    if not found:
                        break
                    kind, body = found
                    done.add(kind)
                    entry["status"], run["current"] = "running", step
                    if kind != "footage":
                        job = studio.run_job(project, body, own=True)
                        entry["jobs"].append(job["id"])
                        run["job"] = job["id"]
                if kind == "footage":
                    auto_footage.produce(studio, run, body["indices"])
                    continue
                job = wait(studio, job["id"])
                with studio.lock:
                    run["job"] = None
                    if job["status"] != "succeeded":
                        stopped = job["status"] == "cancelled" or run["status"] == "stopping"
                        message = "" if stopped else (job.get("result") or {}).get("message") or (job["log"][-1] if job["log"] else "")
                        return finish(run, "stopped" if stopped else "failed", entry, message)
            with studio.lock:
                if not entry["jobs"] and "footage" not in done:
                    entry["status"] = "skipped"
                    continue
                d = studio.detail(project)
                if not d["ready"][step]:
                    return finish(run, "failed", entry, INCOMPLETE[step])
                entry["status"] = "done"
                # Finished, though some outputs are still marked outdated (for example by a new content summary).
                if stale := d["state"]["stale"].get(step):
                    entry["note"] = stale["reason"]
        with studio.lock:
            finish(run, "succeeded")
    except Exception as exc:
        with studio.lock:
            if run["status"] == "stopping" or isinstance(exc, auto_footage.Stopped):
                finish(run, "stopped", entry)
            else:
                finish(run, "failed", entry, str(exc))
