"""Generate each selected visual using its saved type, with isolated motion sessions."""
from concurrent.futures import ThreadPoolExecutor, as_completed
import json
from pathlib import Path

from headless import first_message, run_agent
from local_agents import NAMES, discover, selected


MAX_MOTION_CONCURRENCY = 4


def generate_motion(launch, program, env, max_turns):
    """A separate CLI process, prompt, output and render report for one segment."""
    work = Path(launch["cwd"])
    payload = json.loads((work / "studio-payload.json").read_text(encoding="utf-8"))
    index = payload["segmentIndex"]
    name = NAMES[launch["agent"]]
    print(f"Generating motion for segment {index} with {name}…", flush=True)
    # A failed take can be removed, so retain its CLI diagnostics with the session.
    run_agent(program, env, launch, launch.get("first_message") or first_message(),
              max_turns, 1800, Path(launch["context"]).parent)
    if not (work / "index.html").is_file():
        raise ValueError(f"{name} ended without saving the composition for segment {index}.")
    from core.infra.motion.renderer import render_clip
    # Cached verified output is reused; unfinished or stale output is rendered and verified here.
    render_clip(work, payload, work / "video.mp4", fps=int(payload.get("fps", 30)))
    report = json.loads((work / "render-report.json").read_text(encoding="utf-8"))
    if not report.get("verified"):
        raise ValueError(f"Motion verification failed for segment {index}.")
    print(f"Motion segment {index} complete and verified.", flush=True)
    return index


def run(request, params, steps, call):
    from context import prepare
    from server import Studio
    project = Path(request["project"])
    script = json.loads((project / "text/script.json").read_text(encoding="utf-8"))
    targets = set(request["indices"])
    if request.get("visualizer") == "hf":
        script["segments"] = [{**s, "visualizer": "hf"} if s["index"] in targets else s for s in script["segments"]]
    images = [s["index"] for s in script["segments"] if s["index"] in targets and s.get("visualizer", "image") != "hf"]
    motions = [s["index"] for s in script["segments"] if s["index"] in targets and s.get("visualizer") == "hf"]
    launches = []
    if motions:
        program, env = discover(selected(request["settings"], "4"))
        studio = Studio(Path(request["engine"]), Path(request["studio_data"]), Path(request["workspace"]))
        for index in motions:
            work = Path(request["motion_folders"][str(index)])
            launch = prepare(studio, project, {"step": "4", "indices": [index], "folders": {index: work},
                                               "headless": True, "instructions": request.get("instructions", "")},
                             state={"settings": request["settings"]})
            launches.append((index, launch))

    processed, failed, errors = [], [], []
    opening_done = False
    # One image pipeline owns the opening background and the image pool, so the provider cap covers both.
    if images or request.get("opening"):
        from runner import check_image_model
        check_image_model(params["image_server"], params["image_model"])
        print(f"Generating {len(images)} image segment(s)…", flush=True)
        try:
            result = call(steps.run_step_4, {**params, "project_output_dir": str(project), "target_segments": images,
                "regenerate_opening": bool(request.get("opening")), "opening_quote": bool(request.get("opening")),
                "visual_mode": "static_image", "llm_server": params["llm_server_step4"],
                "llm_model": params["llm_model_step4"], "llm_base_url": params["llm_base_url_step4"]})
            failed_images = set(result.get("failed_segments", []))
            if not result.get("success") and not failed_images:
                failed_images = set(images)
            processed.extend(i for i in images if i not in failed_images)
            failed.extend(sorted(failed_images))
            opening_done = bool(request.get("opening") and result.get("opening_generated"))
            if not result.get("success"):
                errors.append(result.get("message", "Image generation failed."))
        except Exception as exc:
            failed.extend(images)
            errors.append(str(exc))

    workers = min(MAX_MOTION_CONCURRENCY, max(1, int(request.get("settings", {}).get("step4", {}).get("motion_concurrency", 3))))
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = {pool.submit(generate_motion, launch, program, env, max(1, int(params.get("motion_max_turns", 60)))): index
                   for index, launch in launches}
        for future in as_completed(futures):
            index = futures[future]
            try:
                processed.append(future.result())
            except Exception as exc:
                failed.append(index)
                errors.append(str(exc))
                print(f"Motion segment {index} failed: {exc}", flush=True)
    success = not failed and not errors and (not request.get("opening") or opening_done)
    return {"success": success, "processed_segments": sorted(processed), "failed_segments": sorted(failed),
            "opening_generated": opening_done,
            "message": f"Generated {len(processed)} segment(s)." if success else " ".join(errors) or "The opening background could not be generated."}
