"""image-studio MCP server: tools for Claude desktop."""

from __future__ import annotations

import asyncio
import io
import json
import re
import shutil
import sys
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Annotated, Literal

import httpx
from mcp.server.fastmcp import FastMCP
from pydantic import BaseModel, Field

from . import jobs, library, models, projects, prompts, review, store
from .config import (API, CODE_ROOT, DAILY_MAX_COST, DAILY_MAX_IMAGES, DEFAULT_MODEL, DEFAULT_UPSCALER, DEFAULT_WAIT,
                     LIBRARY_DIR, OUTPUT_DIR, RELEASES_URL, STATE_DIR, TOKEN, TOKEN_SOURCE, UNPRICED_CONFIRM_ABOVE, user_path)
from . import images
from .images import contact_sheet, crop, difference, image_size, preview
from .adapters.replicate import headers

Role = Literal["auto", "base", "subject", "layout", "style", "prop", "background", "other"]
Aspect = Literal["1:1", "3:2", "2:3", "4:3", "3:4", "4:5", "5:4", "16:9", "9:16", "21:9", "auto", "match_input_image"]
Resolution = Literal["1k", "2k", "4k"]
Profile = Literal["general", "photo", "diagram", "product", "illustration"]
Wait = Annotated[float, Field(ge=0, le=50, description="Seconds to wait before returning a job id to collect "
                                                        "later with check_job. The job keeps running either way.")]
STATUS_WORDS = {"uploading": "Checking the request and uploading inputs.",
                "submitting": "Creating the predictions on Replicate.",
                "running": "Generating; images save themselves as each prediction finishes."}


class InputRef(BaseModel):
    id: str = Field(description="Reference id, subject photo (subject/photo), output id, or a file path under home.")
    role: Role = Field("auto", description="What the image is for. auto uses the reference's folder role.")
    shows: list[str] | None = Field(None, description="Subjects visible in this image (subject names). Subject photos "
                                    "and generated images fill this in themselves; say it for base photos. An empty list "
                                    "means no subject: nothing is assumed and no description is added for it.")


@asynccontextmanager
async def lifespan(_server):
    from .adapters.base import prune
    await asyncio.to_thread(prune)
    jobs.resume_all()
    yield


mcp = FastMCP(
    "image-studio",
    instructions=(
        "Start here. Before the first image-studio action in a conversation, call studio_info (free). If its update "
        "field says an update is available, tell the person in your reply, with what's new and how to update. If it shows "
        "no Replicate token, the person is new to image-studio: read guide('setup') and follow it with them one step "
        "at a time; it covers creating the accounts and where to paste the token. If the person says they are setting up "
        "image-studio or continuing its setup, read guide('setup') too. When something fails, or they ask "
        "about updates, read guide('check'). Before a round of image work in a project, read guide('workflows'). "
        "Money: Replicate's API reports no balance, charges or free runs left, so never state what a run cost or why "
        "a run was refused beyond what image-studio's results and messages say (each result carries a cost_note). "
        "Models marked free_trial run a limited number of times on a new account without billing; offer those first "
        "to someone who hasn't set up billing. "
        "Generates and edits images through Replicate with a choice of models (list_models). Never recommend or "
        "choose a model that list_models marks deprecated; suggest its replaced_by instead. Run a deprecated model "
        "only when the person names it, and pass on the warning its result carries. "
        "Works with no project for one-offs (saved to ~/Pictures/Claude/<date>/) or inside a project "
        "(list_projects), which adds its subjects, briefs, rules, rubric and guards. "
        "Inputs carry roles: base (a photo whose subject and pose to keep), subject (identity photos of a "
        "recurring subject), layout (an approved composition), style, prop, background, other; and 'shows' names "
        "the subjects visible in each. Generations usually outlast a tool call and save themselves; collect them "
        "with check_job. If a generation call fails with a timeout or network error, call check_job() with no id "
        "before trying again: it lists recent jobs and any prediction that matches a request whose answer was "
        "lost (attach it with collect_prediction), so nothing is paid for twice. "
        "The person judges the images: after a round, check them yourself at 100% (inspect_image) and build their "
        "review page. An independent review (a subagent that has not seen the conversation, calling review_packet) "
        "is optional: run one only when the person asks, or when the project sets independent_review = true. "
        "For the person, review_page writes a page with every image under a code (A1, B2) and pick, reject and a "
        "note on each; publish it as an Artifact and read their choices back. project_status lists everything "
        "still waiting on them (unchecked notes and descriptions, unreviewed images, slots without a pick). "
        "Inputs: SVG, pixel art and small images are prepared automatically (enlarged with hard edges, "
        "transparency put on the project's input_background), so references need no preparation; images in "
        "the inspiration folder are never sent to a model. Images made elsewhere (a hand clean-up, a retouch, "
        "art drawn in code) come back in with add_output so they can be reviewed and picked. Pixel art: generate "
        "it large, snap it with pixelate, then clean up. SVG: make a clean line drawing, then trace it. Print and delivery sizes: upscale a settled final once, as "
        "the last step, with a faithful upscaler (list_models shows each upscaler's behaviour); it also saves a copy "
        "at the exact print size."
    ),
    lifespan=lifespan,
)


def _text(data) -> str:
    return json.dumps(data, indent=2, ensure_ascii=False, default=str)


def _record_project(rec: dict):
    return projects.get_project(rec.get("project"), rec.get("project_root"))


def _resolve(raw: str, p) -> library.Ref:
    return library.resolve(raw, p.collection(), p.root, jobs.find_output)


def _numbering(record_inputs: list[dict]) -> list[dict]:
    return [{"n": x.get("n"), "role": x.get("role"), "id": x.get("id"), "shows": x.get("shows") or None}
            for x in record_inputs]


def _report(result: dict, warnings: list[str] | None = None) -> list:
    outs = [o for o in result["outputs"] if o.get("path") and Path(o["path"]).exists()]
    items, inputs = [], None
    for i, o in enumerate(outs, 1):
        rec = store.load_json(Path(o["path"]).with_suffix(".json"), {})
        inputs = inputs or _numbering(rec.get("inputs", []))
        item = {"label": str(i), "id": o["id"], "file": str(o["path"]), "size": f"{rec.get('width')}x{rec.get('height')}"}
        if rec.get("svg"):
            item["svg"] = rec["svg"]
        if rec.get("kind") == "up":
            item["fitted_copy"] = rec.get("fitted")
            if rec.get("note"):
                item["note"] = rec["note"]
        if rec.get("change_from_parent"):
            item["change_from_parent"] = rec["change_from_parent"]
            if rec.get("kind") == "up":
                pass
            elif (rec["change_from_parent"].get("mean_difference_blurred") or 0) > 5:
                item["note"] = ("Large change: either the requested change covers much of the image, or the model "
                                "redrew more than asked. compare_images shows where it changed. For a pure colour or "
                                "light change, a photo editor keeps the original pixels.")
        pf = rec.get("parent_file")
        if pf and Path(pf).exists():
            try:
                sw, sh = image_size(Path(pf))
                if max(rec.get("width") or 0, rec.get("height") or 0) < 0.5 * max(sw, sh):
                    item["size_note"] = (f"The source is {sw}x{sh}; this result is {rec.get('width')}x{rec.get('height')}. "
                                         "Ask for a larger resolution if the size matters.")
            except Exception:
                pass
        items.append(item)
    if inputs is None:
        job = store.jobs().get(result["job_id"], {})
        inputs = _numbering((job.get("record") or {}).get("inputs", []))
    job_rec = (store.jobs().get(result["job_id"], {}).get("record") or {})
    text = {"status": result.get("status", "saved"), "job_id": result["job_id"], "outputs": items,
            "inputs": inputs or None, "problems": result.get("problems"), "warnings": warnings or None,
            "prompt_sent": job_rec.get("prompt")}
    if items and job_rec.get("project") not in (None, "one-off"):
        try:
            wants_review = projects.get_project(job_rec.get("project"), job_rec.get("project_root")).independent_review
        except Exception:
            wants_review = False
        text["next"] = (("Hand these ids to a fresh subagent that has not seen this conversation, telling it to call "
                         "review_packet with them, before anything is picked; then build the review page.")
                        if wants_review else
                        "Check them at 100% (inspect_image), then build the person's review page (review_page) so they can pick.")
    if result.get("inputs_sent"):
        text["inputs_sent"] = result["inputs_sent"]
    if result.get("route"):
        text["route"] = result["route"]
    if any("change_from_parent" in it for it in items):
        text["how_to_read_change"] = ("blurred difference under ~3 means the layout was kept; raw difference above ~5 "
                                      "everywhere means the whole image was redrawn even where it looks the same")
        if job_rec.get("kind") == "up":
            text["how_to_read_change"] = UPSCALE_CHANGE
    out: list = [_text(text)]
    if len(outs) == 1:
        out.append(preview(Path(outs[0]["path"])))
    elif outs:
        out.append(contact_sheet([(str(i), Path(o["path"])) for i, o in enumerate(outs, 1)]))
    return out


def _pending(job_id: str, warnings: list[str] | None = None, info: dict | None = None) -> list:
    job = store.jobs().get(job_id, {})
    status = job.get("status")
    info = info or {}
    message = (STATUS_WORDS[status] + " Collect it with check_job(job_id).") if status in STATUS_WORDS else None
    return [_text({"status": status, "job_id": job_id, "message": message, "error": job.get("error"),
                   "last_problem": job.get("last_problem"),
                   "inputs": _numbering((job.get("record") or {}).get("inputs", [])) or info.get("inputs") or None,
                   "prompt_sent": info.get("prompt") or (job.get("record") or {}).get("prompt"),
                   "warnings": warnings or None})]


async def _wait(job_id: str, task: asyncio.Task, deadline: float, warnings: list[str], info: dict | None = None) -> list:
    """Wait for the submit task and then the follow task, until the deadline (time.monotonic())."""
    try:
        res = await asyncio.wait_for(asyncio.shield(task), timeout=max(0.0, deadline - time.monotonic()))
        if isinstance(res, str):  # the submit task finished; now follow the job
            follow = jobs.TASKS.get(job_id)
            if follow is None:
                return _pending(job_id, warnings, info)
            res = await asyncio.wait_for(asyncio.shield(follow), timeout=max(0.0, deadline - time.monotonic()))
    except (asyncio.TimeoutError, jobs.JobPaused):
        return _pending(job_id, warnings, info)
    return await asyncio.to_thread(_report, res, warnings)


def _project_refs(p) -> list[dict]:
    c = p.collection()
    if not c:
        return []
    rows, _, _, _ = library.sync(c)
    return list(rows.values())


def _is_pixel_art(path: Path) -> bool:
    try:
        with images.open_image(path) as im:
            return images.is_pixel_art(im)
    except Exception:
        return False


def _edit_depth(ref: library.Ref) -> int:
    depth, seen = 0, set()
    while ref.kind == "output" and ref.id not in seen:
        seen.add(ref.id)
        rec = store.load_json(ref.path.with_suffix(".json"), {})
        if rec.get("kind") not in ("edit", "pix", "ext", "up", "crop", "trace", "svg") or not rec.get("parent"):
            break
        depth += rec.get("kind") == "edit"  # snapping to a grid or upscaling is not counted as a redraw
        parent = jobs.find_output(rec["parent"])
        if not parent:
            break
        ref = library.Ref(id=rec["parent"], path=parent, role="output", kind="output")
    return depth


_WARNED: dict[tuple, float] = {}   # reminder -> when it last went out with a job that started
REMIND_AFTER = 4 * 3600          # Claude desktop keeps one server across chats, so reminders come back


def _once(key: tuple, text: str, warnings: list[str], pending: list | None) -> None:
    if time.time() - _WARNED.get(key, 0) > REMIND_AFTER:
        warnings.append(text + " (said once every few hours; project_status lists everything still to check)")
        if pending is not None:
            pending.append(key)


def _check_inputs(p, inputs: list[tuple[str, library.Ref]], subjects: dict, names: list[str],
                  pending: list | None = None) -> list[str]:
    g, warnings = p.guards, []
    for role, ref in inputs:
        if ref.role == "inspiration" or role not in prompts.SENDABLE_ROLES:
            raise ValueError(f"'{ref.id}' is an inspiration image; those are for planning only and are never sent "
                             "to a model. Describe what you want from it in the request.")
        if g["require_license"] and ref.kind in ("ref", "subject") and not ref.license.strip():
            raise ValueError(f"'{ref.id}' has no license recorded (set_ref_info). Project {p.name} requires one.")
        if g["require_license"] and ref.kind == "path":
            raise ValueError(f"Project {p.name} requires licensed inputs; import {ref.id} with import_images and "
                             "record its license first.")
        if ref.notes and not ref.notes_verified:
            _once((p.name, "note", ref.id), f"{ref.id}: its note has not been checked against the image.", warnings, pending)
        if ref.kind == "ref" and role in ("prop", "background", "style") and not ref.item_rights.strip():
            warnings.append(f"{ref.id}: no item rights recorded for what it shows (set_ref_info item_rights).")
        elif ref.item_rights and any(w in ref.item_rights.lower() for w in ("pending", "unknown", "designer", "brand")):
            warnings.append(f"{ref.id}: item rights are '{ref.item_rights}'.")
        if role == "style" and ref.shows:
            warnings.append(f"{ref.id}: this style reference shows {', '.join(ref.shows)}; models often copy what a "
                            "style image shows, not just its style.")
    for s in names:
        if s in subjects and subjects[s].identity() and not subjects[s].identity_verified:
            _once((p.name, "identity", s), f"{s}: its identity description has not been checked against current "
                  "photos (set_subject_info identity_verified).", warnings, pending)
    if not inputs and p.root:
        refs = _project_refs(p)
        if any(r["role"] == "inspiration" for r in refs) and not any(r["role"] == "style" for r in refs):
            _once((p.name, "style"), "This request has no inputs, and the project's look exists only in inspiration "
                  "images, which are never sent to a model. To steer the style, import some into styles and pass "
                  "them as inputs.", warnings, pending)
    return warnings


def _check_spend(p, m, runs: list[dict], resolution: str, n_inputs: int, confirm: bool) -> float | None:
    n = models.images_requested(m, runs)
    cost = models.estimate_cost(m, runs, resolution, n_inputs)
    return _spend_guard(p, m, n, cost, resolution == "4k", f"at {resolution}", confirm)


def _spend_guard(p, m, n: int, cost: float | None, large: bool, size_words: str, confirm: bool) -> float | None:
    g = p.guards
    if confirm:
        return cost
    if n > g["max_images_per_call"]:
        raise ValueError(f"{n} images is above the limit of {g['max_images_per_call']} per call for {p.name}; "
                         "pass confirm=true to go ahead.")
    if cost is not None and cost > g["max_cost_per_call"]:
        raise ValueError(f"Estimated cost ${cost} is above the limit of ${g['max_cost_per_call']} per call for "
                         f"{p.name}; pass confirm=true to go ahead.")
    if cost is None and (n > UNPRICED_CONFIRM_ABOVE or large):
        raise ValueError(f"{m.key} has no known price, so its cost cannot be checked; {n} image(s) {size_words} "
                         "needs confirm=true.")
    today = store.spend_today()
    if today["images"] + n > DAILY_MAX_IMAGES:
        raise ValueError(f"{today['images']} images made today; {n} more passes the daily limit of "
                         f"{DAILY_MAX_IMAGES} (DAILY_MAX_IMAGES). Pass confirm=true to go ahead.")
    if cost is not None and today["known_cost"] + cost > DAILY_MAX_COST:
        raise ValueError(f"About ${today['known_cost']} spent today on priced models; this would pass the daily "
                         f"limit of ${DAILY_MAX_COST} (DAILY_MAX_COST). Pass confirm=true to go ahead.")
    return cost


async def _launch(t0: float, p, m, inputs: list[tuple[str, library.Ref]], request: str, subjects: dict,
                  extra_subjects: list[str], editing: bool, use_briefs: bool, placeholders: bool, aspect: str,
                  resolution: str, quality: str | None, count: int, seed: int | None, extra: dict | None,
                  slot: str | None, label: str | None, parent: library.Ref | None, confirm: bool,
                  wait_seconds: float, warnings: list[str], repeat: bool = False,
                  describe: bool | list[str] = True, transparent: bool = False, output: str = "image",
                  mask: library.Ref | None = None) -> list:
    inputs = prompts.order_inputs(inputs)
    pending: list[tuple] = []  # reminders count as given only if this call starts a job
    if p.root:
        p = p.for_slot(p.slot_folder(slot).name)  # the slot's own briefs and rubric, if its group sets any

    def prepare():
        prompt, names = prompts.assemble(p, inputs, request, subjects, extra_subjects, editing, use_briefs, placeholders,
                                         describe)
        if isinstance(describe, list):
            for s in describe:
                if s not in names:
                    warnings.append(f"describe_subjects names {s}, but no input shows {s} and it is not in subjects, "
                                    "so no description was added.")
        return prompt, names, _check_inputs(p, inputs, subjects, prompts.described(names, describe), pending), \
            models.cached_schema(m)

    prompt, names, checked, schema_cache = await asyncio.to_thread(prepare)
    warnings = warnings + checked
    asked = resolution
    aspect, resolution, fitted = models.fit_aspect(m, aspect, resolution, schema_cache)
    if fitted:
        if models.RESOLUTIONS.index(resolution) > models.RESOLUTIONS.index(asked) and not confirm:
            raise ValueError(f"{fitted} That is a larger, costlier image than asked for: pass resolution='{resolution}' "
                             f"or confirm=true to accept it, or choose an aspect {m.key} has at {asked}: "
                             f"{', '.join(m.aspects(asked))}.")
        warnings.append(fitted)
    runs, notes = models.build_inputs(m, prompt, len(inputs), aspect, resolution, quality, count, seed, extra,
                                      transparent, output, mask is not None)
    warnings += notes
    cost = await asyncio.to_thread(_check_spend, p, m, runs, resolution, len(inputs), confirm)
    folder = p.slot_folder(slot)
    scope = folder.name if p.root else "img"
    kind = "edit" if editing else "gen"
    spec = {"model": m, "runs": runs, "inputs": inputs, "folder": folder, "scope": scope, "kind": kind, "mask": mask,
            "background": None if transparent else p.background(),  # transparent work keeps its inputs' alpha
            "record": {"project": p.name, "project_root": str(p.root) if p.root else None,
                       "slot": folder.name if p.root else None, "kind": kind, "label": label, "request": request,
                       "prompt": prompt, "subjects": names, "described": prompts.described(names, describe),
                       "placeholders": placeholders,
                       "parent": parent.id if parent else None, "parent_file": str(parent.path) if parent else None,
                       "estimated_cost": cost, "cost_note": models.cost_note(m, cost),
                       "settings": {"model": m.key, "aspect": aspect, "resolution": resolution, "quality": quality,
                                    "count": count, "seed": seed, "transparent": transparent, "output": output,
                                    "mask": mask.id if mask else None}}}
    job_id = await asyncio.to_thread(jobs.new_job, spec, repeat)
    for key in pending:  # only reminders that went out with a job that started count as given
        _WARNED[key] = time.time()
    sub = asyncio.get_running_loop().create_task(jobs.submit(job_id, spec))
    jobs.SUBMITS[job_id] = sub
    sub.add_done_callback(lambda t: t.cancelled() or t.exception())  # errors are reported via the job
    numbering = [{"n": n, "role": role, "id": ref.id, "shows": ref.shows or None} for n, (role, ref) in enumerate(inputs, 1)]
    return await _wait(job_id, sub, t0 + wait_seconds, warnings, {"inputs": numbering, "prompt": prompt})


def _inputs_from(p, subjects: dict, inputs: list[InputRef], subject_set: str | None) -> tuple[list, list[str]]:
    out, warnings = [], []
    for item in inputs:
        ref = _resolve(item.id, p)
        role = item.role
        if role == "auto":
            role = ref.role if ref.role in prompts.SENDABLE_ROLES else ("other" if ref.kind != "output" else "layout")
            if ref.role == "inspiration":
                role = "inspiration"
        if role == "subject" and not ref.subject and ref.kind == "ref":
            raise ValueError(f"'{ref.id}' is not one of a subject's identity photos (ids like subject/photo). If it shows "
                             "the subject in the pose to keep, pass it with role 'base' (and shows=[subject]).")
        unknown = [s for s in (item.shows or []) if s not in subjects]
        if unknown:
            raise ValueError(f"Unknown subject(s) {', '.join(unknown)} in shows. Subjects: {', '.join(subjects) or 'none'}.")
        if item.shows == [] and ref.subject:
            warnings.append(f"{ref.id}: an identity photo always shows {ref.subject}; the empty shows was ignored. "
                            "To leave out the written description, pass describe_subjects=false.")
        elif item.shows is not None:  # said explicitly, even when empty
            ref.shows = list(item.shows)
            out.append((role, ref))
            continue
        shows = list(ref.shows)
        if not shows and ref.kind == "output":
            shows = [s for s in store.load_json(ref.path.with_suffix(".json"), {}).get("subjects", []) if s in subjects]
        if not shows and role == "base":
            if len(p.subjects) == 1 and p.subjects[0] in subjects:
                shows = [p.subjects[0]]
                warnings.append(f"{ref.id}: assumed this base photo shows {p.subjects[0]}; pass shows to be explicit "
                                "(an empty list only if no subject is in it; to leave out the written description, "
                                "pass describe_subjects=false instead).")
            else:
                warnings.append(f"{ref.id}: this base photo does not say which subject it shows; pass shows so its "
                                "description is included.")
        ref.shows = shows
        out.append((role, ref))
    if subject_set:
        name, _, set_name = subject_set.partition(":")
        if name not in subjects:
            raise ValueError(f"No subject '{name}'. Subjects: {', '.join(subjects) or 'none'}.")
        s = subjects[name]
        set_name = set_name or s.default_set
        if not set_name or set_name not in s.sets:
            raise ValueError(f"Subject {name} sets: {', '.join(s.sets) or 'none defined (set_subject_info sets=...)'}.")
        out += [("subject", _resolve(f"{name}/{stem}", p)) for stem in s.sets[set_name]]
    return out, warnings


def _check_subject_names(names: list[str], subjects: dict) -> None:
    unknown = [s for s in names if s not in subjects]
    if unknown:
        raise ValueError(f"Unknown subject(s): {', '.join(unknown)}. Subjects: {', '.join(subjects) or 'none'}.")


# ---------------------------------------------------------------- generation

@mcp.tool()
async def generate(
    request: Annotated[str, Field(description="What to make. Refer to inputs by their image numbers (inputs are "
                                              "numbered in role order: base, subject, layout, style, prop, background, other; "
                                              "the result lists the numbering).")],
    project: Annotated[str | None, Field(description="Project name, or omit for a one-off.")] = None,
    slot: Annotated[str | None, Field(description="Project slot (page, shot) the image is for.")] = None,
    inputs: Annotated[list[InputRef], Field(description="Images to send. Each item: {\"id\": reference id, subject photo "
                  "(subject/photo), output id or file path; \"role\": base, subject, layout, style, prop, background, other "
                  "or auto; \"shows\": [subject names visible in it]}. base = a photo of the subject in the pose to keep "
                  "(e.g. a pose photo from the shoot); subject = identity photos; layout = an approved concept to match.")] = [],
    subject_set: Annotated[str | None, Field(description="Add a subject's photo set as subject inputs: 'name:set' or 'name' for its default set.")] = None,
    subjects: Annotated[list[str], Field(description="Subjects whose description to include even without their photos.")] = [],
    model: Annotated[str | None, Field(description="Model key from list_models; defaults to the project's.")] = None,
    aspect: Annotated[Aspect, Field(description="If the model has no size at this aspect, the result uses the nearest "
                                                "one it has and says so (list_models shows each model's sizes).")] = "1:1",
    resolution: Resolution = "1k",
    quality: Annotated[str | None, Field(description="Model-specific quality word (see list_models), e.g. low for drafts.")] = None,
    count: Annotated[int, Field(ge=1, le=10)] = 1,
    seed: int | None = None,
    placeholders: Annotated[bool, Field(description="The base photo contains stand-in objects to replace with the prop images.")] = False,
    label: Annotated[str | None, Field(description="Your own label for the record; never sent to the model.")] = None,
    use_briefs: Annotated[bool, Field(description="Add the project's brief text to the prompt.")] = True,
    describe_subjects: Annotated[bool | list[str], Field(description="Add the written description of each subject "
                  "the image is about. false leaves every description out, so the photos alone carry the likeness (for "
                  "example with pose photos shot the same day); a list of subject names keeps only those.")] = True,
    transparent: Annotated[bool, Field(description="A transparent background (PNG with alpha), or a subject cut out of an "
                  "input photo. Only models with transparent in list_models; inputs keep their own transparency.")] = False,
    output: Annotated[Literal["image", "svg", "layers"], Field(description="image: a normal picture. svg: also an "
                  "editable layered SVG (named layers, live text) saved beside the PNG, for removing or recolouring "
                  "groups of elements (svg_layers). layers: the picture split into a filled-in background plus one "
                  "transparent PNG per group of elements, each saved as its own output. svg and layers need a model "
                  "with that feature (list_models) and its direct route; they never fall back to Replicate.")] = "image",
    extra: Annotated[dict | None, Field(description="Model-specific inputs passed through as is (checked against the model's schema).")] = None,
    confirm: Annotated[bool, Field(description="Go ahead past a count, cost, daily or size guard.")] = False,
    repeat: Annotated[bool, Field(description="Run it even though an identical request is still running or may exist "
                                              "unrecorded (that pays twice). Once the first has finished, running it "
                                              "again needs no flag.")] = False,
    wait_seconds: Wait = DEFAULT_WAIT,
) -> list:
    """Make new images. With no inputs this is plain text-to-image (diagrams, mood boards, one-offs)."""
    t0 = time.monotonic()

    def prepare():
        p = projects.get_project(project)
        subj = library.find_subjects(p.root)
        _check_subject_names(subjects, subj)
        _check_subject_names(describe_subjects if isinstance(describe_subjects, list) else [], subj)
        m, dep = models.choose_model(model, None, p.default_model)
        ins, warns = _inputs_from(p, subj, inputs, subject_set)
        return p, subj, m, ins, ([dep] if dep else []) + warns

    p, subj, m, ins, warns = await asyncio.to_thread(prepare)
    return await _launch(t0, p, m, ins, request, subj, list(subjects), False, use_briefs, placeholders, aspect,
                         resolution, quality, count, seed, extra, slot, label, None, confirm, wait_seconds, warns, repeat,
                         describe_subjects, transparent, output)


def _legacy_aspect_resolution(m, rec: dict) -> tuple[str, str]:
    """Aspect and resolution for records made before generic settings were stored, or for photos."""
    old = rec.get("model_inputs") or rec.get("settings") or {}
    if m.size_table:
        value = old.get(m.aspect_field)
        for key, v in m.size_table.items():
            if v == value:
                return tuple(key.split("/"))  # type: ignore[return-value]
    w, h = rec.get("width") or 1024, rec.get("height") or 1024
    res = "4k" if max(w, h) > 2600 else "2k" if max(w, h) > 1300 else "1k"
    ratio = w / h
    aspect = min(models.ASPECTS, key=lambda a: abs(int(a.split(":")[0]) / int(a.split(":")[1]) - ratio))
    return aspect, res


@mcp.tool()
async def edit(
    source: Annotated[str, Field(description="The image to change: an output id, a reference id, or a photo's path.")],
    instructions: Annotated[str, Field(description="The change to make, and what must stay the same.")],
    project: Annotated[str | None, Field(description="Project for a source that is not a generated image.")] = None,
    slot: Annotated[str | None, Field(description="Slot for the result; defaults to the source's slot.")] = None,
    inputs: Annotated[list[InputRef], Field(description="Extra references, e.g. the original subject photos so likeness is "
                  "kept. Each item: {\"id\", \"role\", \"shows\"} as in generate.")] = [],
    source_shows: Annotated[list[str] | None, Field(description="Subjects visible in the source, if it is not a generated "
                  "image. An empty list means none.")] = None,
    describe_subjects: Annotated[bool | list[str], Field(description="Add the written description of each subject "
                  "the image is about. false leaves every description out, so the photos alone carry the likeness (for "
                  "example with pose photos shot the same day); a list of subject names keeps only those.")] = True,
    model: Annotated[str | None, Field(description="Defaults to the model that made the source (its replacement, "
                                               "if that model is now deprecated).")] = None,
    aspect: Annotated[Aspect | Literal["same"], Field(description="'same' keeps the source's aspect.")] = "same",
    resolution: Annotated[Resolution | Literal["same"], Field(description="'same' keeps the source's resolution.")] = "same",
    quality: str | None = None,
    transparent: Annotated[bool | None, Field(description="A transparent background (PNG with alpha), as in generate. "
                  "Omit to keep the source's setting.")] = None,
    output: Annotated[Literal["image", "svg", "layers"], Field(description="image: a normal picture. svg: also an "
                  "editable layered SVG (named layers, live text) saved beside the PNG, for removing or recolouring "
                  "groups of elements (svg_layers). layers: the picture split into a filled-in background plus one "
                  "transparent PNG per group of elements, each saved as its own output. svg and layers need a model "
                  "with that feature (list_models) and its direct route; they never fall back to Replicate.")] = "image",
    mask: Annotated[str | None, Field(description="A mask image (an output id, a reference id or a file path): white "
                  "where the image may change, black where it must stay exactly as it is. It is resized to the source. "
                  "Needs a model with the mask feature (list_models) and its direct route.")] = None,
    extra: Annotated[dict | None, Field(description="Model-specific inputs passed through as is (checked against the model's schema).")] = None,
    count: Annotated[int, Field(ge=1, le=10)] = 1,
    label: str | None = None,
    confirm: Annotated[bool, Field(description="Go ahead past the edit-depth, count, cost, daily or size guard.")] = False,
    repeat: Annotated[bool, Field(description="Run it even though an identical edit is still running (pays twice).")] = False,
    wait_seconds: Wait = DEFAULT_WAIT,
) -> list:
    """Change one image. Every edit is generative: the model redraws the whole image, so even 'keep everything else'
    changes textures and detail. The result reports how much changed. For pure colour, exposure or white-balance
    changes, a photo editor is the better tool."""
    t0 = time.monotonic()

    def prepare():
        out_path = jobs.find_output(source)
        if out_path:
            rec = store.load_json(out_path.with_suffix(".json"), {})
            p = _record_project(rec)
            src = library.Ref(id=source, path=out_path, role="output", kind="output",
                              license="generated by image-studio")
        else:
            p = projects.get_project(project)
            src = _resolve(source, p)
            if src.kind == "output":  # a generated image given by its path: use its own record and project
                rec = store.load_json(src.path.with_suffix(".json"), {})
                p = _record_project(rec)
            else:
                w, h = image_size(src.path)
                rec = {"width": w, "height": h}
        subj = library.find_subjects(p.root)
        _check_subject_names(source_shows or [], subj)
        _check_subject_names(describe_subjects if isinstance(describe_subjects, list) else [], subj)
        depth = _edit_depth(src) + 1 if src.kind == "output" else 1
        if src.kind == "output" and depth > p.guards["max_edit_depth"] and not confirm:
            raise ValueError(f"This would be edit number {depth} on the same image; {p.name} allows "
                             f"{p.guards['max_edit_depth']}. Regenerate from the original inputs, finish in an image "
                             "editor, or pass confirm=true.")
        rec_model = rec.get("model")
        rec_key = rec_model.get("key") if isinstance(rec_model, dict) else rec_model
        if rec.get("kind") in ("pix", "ext", "up", "crop", "trace", "svg"):
            rec_key = None  # not made by an image model; edit with the project's default model
        m, dep = models.choose_model(model, rec_key, p.default_model)
        settings = rec.get("settings") or {}
        warns: list[str] = [dep] if dep else []
        if rec.get("kind") == "up":
            warns.append(f"{source} is an upscale. Upscaling is meant to be the last step: edit its source "
                         f"({rec.get('parent')}) and upscale the result again, so the image is enlarged once.")
        if "aspect" in settings and settings.get("model") in (m.key, None):
            a, r = settings["aspect"], settings["resolution"]
        else:
            a, r = _legacy_aspect_resolution(m, rec)
            if src.kind != "output" and r == "4k":
                r = "2k"  # a camera photo is big; 4k output is rarely wanted from a correction
        a = a if aspect == "same" else aspect
        r = r if resolution == "same" else resolution
        q = quality or (settings.get("quality") if settings.get("model") == m.key else None)
        t = transparent
        if t is None:
            t = bool(settings.get("transparent")) and bool(m.transparent_field)
            if settings.get("transparent") and not t:
                warns.append(f"{source} has a transparent background, but {m.key} cannot make one; this edit is opaque.")
        src.shows = (list(source_shows) if source_shows is not None
                     else [s for s in rec.get("subjects", []) if s in subj] or list(src.shows))
        extra_ins, w2 = _inputs_from(p, subj, inputs, None)
        mask_ref = None
        if mask:
            mpath = jobs.find_output(mask)
            mask_ref = (library.Ref(id=mask, path=mpath, role="other", kind="output") if mpath else _resolve(mask, p))
        return p, subj, m, src, [("source", src)] + extra_ins, warns + w2, a, r, q, t, rec, mask_ref

    p, subj, m, src, ins, warns, a, r, q, t, rec, mask_ref = await asyncio.to_thread(prepare)
    extra_subj = [] if source_shows == [] else list(rec.get("subjects") or [])
    return await _launch(t0, p, m, ins, instructions, subj, extra_subj, True, True, False, a,
                         r, q, count, None, extra, slot or rec.get("slot"), label, src, confirm, wait_seconds, warns, repeat,
                         describe_subjects, t, output, mask_ref)


def _inherited_review(rec: dict) -> dict | None:
    """For a faithful upscale or a crop (nothing repainted): the latest independent review of the image it was made
    from."""
    faithful = rec.get("kind") == "crop" or (rec.get("kind") == "up" and (rec.get("settings") or {}).get("behaviour") == "faithful")
    if not faithful or not rec.get("parent"):
        return None
    parent = jobs.find_output(rec["parent"])
    if not parent:
        return None
    prec = store.load_json(parent.with_suffix(".json"), {})
    found = [r for r in prec.get("reviews") or [] if review.is_independent(str(r.get("reviewer", "")))]
    return found[-1] if found else None


UPSCALE_CHANGE = ("For an upscale, change_from_parent compares the result shrunk back to the source's size. Raw "
                  "difference is how much fine detail moved; blurred difference is how much shapes and colour moved. "
                  "A faithful upscale keeps both low; a high raw difference means the model repainted detail, which is "
                  "where a face can stop looking like its subject. Check faces at 100% with inspect_image.")


@mcp.tool()
async def upscale(
    source: Annotated[str, Field(description="The image to enlarge: an output id (usually a settled final), a reference id or a photo's path.")],
    target: Annotated[str | None, Field(description="'print' for the project's [print] size (bleed included), or exact pixels such as '2475x2475'. Omit both target and factor to use the print size.")] = None,
    factor: Annotated[float | None, Field(gt=1, le=16, description="Enlarge by this factor (e.g. 2) instead of to a target size.")] = None,
    model: Annotated[str | None, Field(description="An upscaler from list_models (kind upscale), or 'local' for a free resample here, which adds no detail (fine up to about 1.5x). Defaults to the project's default_upscaler, then DEFAULT_UPSCALER.")] = None,
    mode: Annotated[str | None, Field(description="The upscaler's own mode, for models that have them (list_models).")] = None,
    creativity: Annotated[float | None, Field(description="For upscalers that take it: lower stays closer to the source.")] = None,
    sharpen: Annotated[Literal["none", "light"] | None, Field(description="Output sharpening on the fitted copy, after resizing. Defaults to the project's [print] sharpen for print, else none.")] = None,
    extra: Annotated[dict | None, Field(description="Model-specific inputs passed through as is (checked against the model's schema).")] = None,
    project: Annotated[str | None, Field(description="Project for a source that is not a generated image.")] = None,
    slot: str | None = None,
    label: str | None = None,
    confirm: Annotated[bool, Field(description="Go ahead past the cost, daily or unpriced-model guard.")] = False,
    again: Annotated[bool, Field(description="Upscale an image that is already an upscale (normally refused: enlarge once, from the original).")] = False,
    repeat: Annotated[bool, Field(description="Run it even though an identical upscale is still running (pays twice).")] = False,
    wait_seconds: Wait = DEFAULT_WAIT,
) -> list:
    """Enlarge one image for print or delivery. The upscaler's result is saved as a new output linked to its source
    (kind up), and a copy at exactly the asked size beside it (<id>@<w>x<h>.png, sRGB profile embedded, the print
    DPI written in). The factor is the smallest the upscaler offers that reaches the size; the exact size comes
    from resampling that result down. Upscale once, last: fix and pick first, then upscale the original, not an
    upscale. Faithful upscalers sharpen what is there; generative ones repaint detail and can change a face, so
    compare at 100% (inspect_image) and read change_from_parent."""
    t0 = time.monotonic()
    if factor is not None and target is not None:
        raise ValueError("Give target or factor, not both.")

    def prepare():
        out_path = jobs.find_output(source)
        rec: dict = {}
        if out_path:
            rec = store.load_json(out_path.with_suffix(".json"), {})
            p = _record_project(rec)
            src = library.Ref(id=source, path=out_path, role="output", kind="output",
                              license="generated by image-studio")
        else:
            p = projects.get_project(project)
            src = _resolve(source, p)
            if src.kind == "output":
                out_path = src.path
                rec = store.load_json(src.path.with_suffix(".json"), {})
                p = _record_project(rec)
        if rec.get("kind") == "up" and not again:
            raise ValueError(f"{src.id} is already an upscale (of {rec.get('parent')}). Upscale the original instead, "
                             "so the image is enlarged once; pass again=true to go ahead anyway.")
        sw, sh = image_size(src.path)
        spec = p.print_spec
        if factor is not None:
            tw, th, used_for, dpi = round(sw * factor), round(sh * factor), "factor", None
        else:
            t = (target or "print").strip().lower()
            if t == "print":
                px = p.print_px()
                if not px:
                    raise ValueError(f"{p.name} has no [print] size in project.toml (width_in, height_in, bleed_in, "
                                     "dpi). Add one, or give target as pixels ('2475x2475') or a factor."
                                     if p.root else "One-off images have no print size; give target as pixels "
                                     "('2475x2475') or a factor.")
                (tw, th), used_for, dpi = px, "print", spec["dpi"]
            else:
                mm = re.fullmatch(r"(\d{2,5})\s*[x×]\s*(\d{2,5})", t)
                if not mm:
                    raise ValueError("target is 'print' or pixels such as '2475x2475'.")
                tw, th, used_for, dpi = int(mm.group(1)), int(mm.group(2)), "exact", None
            # a small difference in shape is trimmed from the edges of the fitted copy: up to 1% for exact pixels,
            # and for print as much as stays inside the bleed
            k = max(tw / sw, th / sh)
            trim_w, trim_h = sw * k - tw, sh * k - th
            if used_for == "print":
                allow_w, allow_h = 2 * spec["bleed_in"] * spec["dpi"], 2 * spec["bleed_in"] * spec["dpi"]
            else:
                allow_w, allow_h = 0.01 * tw, 0.01 * th
            if trim_w > allow_w + 0.5 or trim_h > allow_h + 0.5:
                raise ValueError(f"{src.id} is {sw}x{sh} ({sw / sh:.3f}:1) but {tw}x{th} is {tw / th:.3f}:1, and fitting it "
                                 f"would cut {round(max(trim_w, trim_h))} px from the "
                                 + ("width" if trim_w > trim_h else "height")
                                 + (" (more than the bleed)" if used_for == "print" else "")
                                 + ". Crop the source to that shape first (in an image editor, then add_output).")
        needed = max(tw / sw, th / sh)
        if needed <= 1.0 + 1e-6:
            raise ValueError(f"{src.id} is already {sw}x{sh}, at least the {tw}x{th} asked for; nothing to upscale.")
        sharp = sharpen or (spec.get("sharpen") if used_for == "print" else None) or "none"
        folder = out_path.parent if (out_path and not slot) else p.slot_folder(slot)
        subj = library.find_subjects(p.root)
        pending: list = []
        warns = _check_inputs(p, [("source", src)], subj, [], pending)  # licence rules apply as to any input
        picks = rec.get("picks") or {}
        if rec and p.root and not (picks.get("final") or picks.get("concept")):
            warns.append(f"{src.id} is not picked as a concept or final. Upscaling is the last step; settle the image first.")
        dims = (sw, sh, tw, th, needed, used_for, dpi, sharp)
        key = (model or p.default_upscaler or DEFAULT_UPSCALER).strip()
        if key == "local":
            if needed > 1.5:
                warns.append("A resample adds no detail; above about 1.5x an AI upscaler usually holds up better in "
                             "print. Compare at 100% with inspect_image.")
            return "local", p, src, rec, folder, dims, warns, pending
        m = models.get_model(key, DEFAULT_UPSCALER)
        dep = models.deprecation_warning(m, "named" if model else "default", "default_upscaler")
        if dep:
            warns.append(dep)
        if not m.is_upscaler:
            ups = [k for k, x in models.load_models().items() if x.is_upscaler]
            raise ValueError(f"{m.key} is an image model, not an upscaler. Upscalers: {', '.join(ups + ['local'])}.")
        if (m.input_max_side and max(sw, sh) > m.input_max_side) or (m.input_max_mp and sw * sh > m.input_max_mp * 1e6):
            limit = " and ".join(x for x in (f"{m.input_max_side} px on the long side" if m.input_max_side else "",
                                             f"{m.input_max_mp:g} MP" if m.input_max_mp else "") if x)
            raise ValueError(f"{m.key} takes inputs up to {limit}; {src.id} is {sw}x{sh}. Choose another upscaler.")
        f, value, notes = models.pick_scale(m, needed, sw, sh)
        run, notes2 = models.upscale_input(m, value, mode, creativity, extra)
        out_w, out_h = (round(sw * f), round(sh * f)) if f else (None, None)
        cost = models.upscale_cost(m, out_w, out_h)
        large = not out_w or out_w * out_h > 40_000_000  # an unknown output size counts as large
        cost = _spend_guard(p, m, 1, cost, large, f"at {out_w}x{out_h}" if out_w else "of unknown size", confirm)
        if m.images_inline:
            raise ValueError(f"{m.key} takes images inline, which shrinks them; it cannot be used as an upscaler.")
        if m.behaviour == "generative":
            warns.append(f"{m.key} is a generative upscaler: it repaints fine detail (fur, skin, eyes, teeth) and can "
                         "change how a subject looks. Compare the face at 100% with inspect_image before using it.")
        scope = folder.name if p.root else "img"
        how = (f" ({f:g}x, then resampled to size)" if f and abs(f - needed) > 1e-6 else f" ({f:g}x)" if f else "")
        job = {"model": m, "runs": [run], "inputs": [("source", src)], "folder": folder, "scope": scope, "kind": "up",
               "exact": True, "background": p.background(),
               "record": {"project": p.name, "project_root": str(p.root) if p.root else None,
                          "slot": folder.name if p.root else None, "kind": "up", "label": label,
                          "request": f"upscale {sw}x{sh} to {tw}x{th} with {m.key}{how}", "prompt": None,
                          "subjects": rec.get("subjects", []), "placeholders": False, "parent": src.id,
                          "parent_file": str(src.path), "estimated_cost": cost,
                          "cost_note": models.cost_note(m, cost),
                          "settings": {"model": m.key, "factor": f,
                                       "behaviour": "generative" if (m.behaviour == "generative" or any(
                                           (extra or {}).get(k) for k in m.generative_inputs)) else m.behaviour,
                                       "exact_ratio": round(needed, 4),
                                       "mode": run.get(m.mode_field) if m.mode_field else None,
                                       "creativity": creativity, "target": f"{tw}x{th}", "for": used_for},
                          "fit": {"size": [tw, th], "dpi": dpi, "sharpen": sharp, "for": used_for}}}
        return "model", p, src, rec, folder, job, warns + notes + notes2, pending

    kind, p, src, rec, folder, payload, warns, pending = await asyncio.to_thread(prepare)
    if kind == "local":
        result = await asyncio.to_thread(_local_upscale, p, src, rec, folder, payload, label, warns)
        for key in pending:
            _WARNED[key] = time.time()
        return result
    job_id = await asyncio.to_thread(jobs.new_job, payload, repeat)
    for key in pending:
        _WARNED[key] = time.time()
    sub = asyncio.get_running_loop().create_task(jobs.submit(job_id, payload))
    jobs.SUBMITS[job_id] = sub
    sub.add_done_callback(lambda t: t.cancelled() or t.exception())  # errors are reported via the job
    numbering = [{"n": 1, "role": "source", "id": src.id, "shows": None}]
    return await _wait(job_id, sub, t0 + wait_seconds, warns, {"inputs": numbering, "prompt": None})


def _local_upscale(p, src: library.Ref, rec: dict, folder: Path, dims: tuple, label: str | None,
                   warnings: list[str]) -> list:
    """Resample to the exact size here (Lanczos): free and immediate, but it adds no detail."""
    sw, sh, tw, th, needed, used_for, dpi, sharp = dims
    data, cropped = images.fit_exact(src.path, (tw, th), dpi, sharp, jobs.ai_note(src.id, "local resample"))
    folder.mkdir(parents=True, exist_ok=True)
    scope = folder.name if p.root else "img"
    oid, png = jobs.save_derived(data, tw, th, folder, scope, {
        "project": p.name, "project_root": str(p.root) if p.root else None, "slot": folder.name if p.root else None,
        "label": label, "parent": src.id, "parent_file": str(src.path), "subjects": rec.get("subjects", []),
        "request": f"upscale {sw}x{sh} to {tw}x{th} by local resample", "prompt": None, "placeholders": False,
        "model": {"key": "local", "slug": "lanczos"}, "estimated_cost": 0.0,
        "settings": {"model": "local", "behaviour": "faithful", "factor": None, "exact_ratio": round(needed, 4),
                     "mode": None, "creativity": None, "target": f"{tw}x{th}", "for": used_for},
        "fit": {"size": [tw, th], "dpi": dpi, "sharpen": sharp, "for": used_for},
        "inputs": [{"n": 1, "role": "source", "id": src.id, "kind": src.kind, "file": str(src.path),
                    "license": src.license, "original_sha256": store.sha256_file(src.path)}]}, kind="up")
    fitted = {"file": str(png), "size": [tw, th], "dpi": dpi, "sharpen": sharp, "for": used_for,
              "cropped_px": cropped, "sha256": store.sha256_bytes(data)}
    stats, _ = difference(src.path, png)
    jobs.add_to_record(oid, {"fitted": fitted, "change_from_parent": {"parent": src.id, **stats}})
    item = {"label": "1", "id": oid, "file": str(png), "size": f"{tw}x{th}", "fitted_copy": fitted,
            "note": "A local resample: the output is itself the fitted copy.",
            "change_from_parent": {"parent": src.id, **stats}}
    out = {"status": "saved", "job_id": None, "outputs": [item],
           "inputs": [{"n": 1, "role": "source", "id": src.id, "shows": None}], "problems": None,
           "warnings": warnings or None, "how_to_read_change": UPSCALE_CHANGE}
    return [_text(out), preview(png)]


@mcp.tool()
async def check_job(
    job_id: Annotated[str | None, Field(description="Omit to list recent jobs and any predictions on Replicate that match a lost request.")] = None,
    wait_seconds: Wait = DEFAULT_WAIT,
) -> list:
    """Collect a job's images, or list recent jobs."""
    t0 = time.monotonic()
    state = await asyncio.to_thread(store.jobs)
    if not job_id:
        recent = sorted(state.items(), key=lambda kv: kv[1].get("created_at", ""), reverse=True)[:20]
        try:
            orphan = await asyncio.wait_for(jobs.orphans(), timeout=25)
        except asyncio.TimeoutError:
            orphan = {"error": "Replicate did not answer in time; call check_job() again shortly."}
        except Exception as e:
            orphan = {"error": f"could not list Replicate predictions: {e}"}
        return [_text({"jobs": [{"job_id": k, "status": v.get("status"), "project": v.get("project"),
                                 "slot": v.get("slot"), "kind": v.get("kind"), "label": v.get("label"),
                                 "created_at": v.get("created_at"), "outputs": v.get("outputs") or None,
                                 "error": v.get("error")} for k, v in recent],
                       "replicate": orphan})]
    job = state.get(job_id)
    if not job:
        raise ValueError(f"Unknown job {job_id}. Call check_job() to list jobs.")
    if done := await asyncio.to_thread(jobs.already_done, job_id):
        return await asyncio.to_thread(_report, done)
    task = jobs.ensure(job_id)
    if task is None:
        if done := await asyncio.to_thread(jobs.already_done, job_id):
            return await asyncio.to_thread(_report, done)
        return _pending(job_id)
    try:
        return await _wait(job_id, task, t0 + wait_seconds, [])
    except Exception as e:
        job = store.jobs().get(job_id, {})
        return [_text({"status": job.get("status"), "job_id": job_id, "error": str(e),
                       "message": "If the status is still running, call check_job again to retry."})]


@mcp.tool()
async def collect_prediction(
    job_id: Annotated[str, Field(description="The job whose create request got no answer (from check_job()).")],
    prediction_id: Annotated[str, Field(description="The matching prediction listed by check_job().")],
    confirm: Annotated[bool, Field(description="Attach it even though its prompt differs from the job's.")] = False,
    wait_seconds: Wait = DEFAULT_WAIT,
) -> list:
    """Attach a prediction that Replicate created but this server never recorded, and save its images."""
    t0 = time.monotonic()
    task = await asyncio.wait_for(jobs.collect_prediction(job_id, prediction_id, confirm), timeout=25)
    return await _wait(job_id, task, t0 + wait_seconds, [])


# ---------------------------------------------------------------- outputs

@mcp.tool()
async def list_outputs(
    project: Annotated[str | None, Field(description="Project name; omit for one-offs.")] = None,
    slot: str | None = None,
    picks: Literal["any", "concepts", "finals"] = "any",
    verdict: Annotated[Literal["any", "pass", "fix", "reject", "unreviewed"], Field()] = "any",
    show: Annotated[bool, Field(description="Also return a contact sheet of the newest 12, numbered by each output's n.")] = True,
    limit: Annotated[int, Field(ge=1, le=200)] = 50,
) -> list:
    """List generated images, newest first, with picks and the latest review."""
    def scan():
        p = projects.get_project(project)
        roots = [p.slot_folder(slot)] if (slot and p.root) else [p.output_dir]
        items = []
        for root in roots:
            if not root.exists():
                continue
            for js in root.rglob("*.json"):
                png = js.with_suffix(".png")
                if not jobs.OUTPUT_ID.match(js.stem) or not png.exists() or "_selects" in js.parts:
                    continue
                rec = store.load_json(js, {})
                pk = rec.get("picks") or {"concept": rec.get("concept_pick"), "final": rec.get("final_pick")}
                rv = review.latest(rec)
                if picks == "concepts" and not pk.get("concept") or picks == "finals" and not pk.get("final"):
                    continue
                if verdict == "unreviewed" and rv or verdict not in ("any", "unreviewed") and (not rv or rv["verdict"] != verdict):
                    continue
                items.append({"id": js.stem, "slot": rec.get("slot") or rec.get("month") or js.parent.name,
                              "kind": rec.get("kind"), "label": rec.get("label"),
                              "model": (rec.get("model") or {}).get("key") if isinstance(rec.get("model"), dict) else rec.get("model"),
                              "size": f"{rec.get('width')}x{rec.get('height')}", "picks": pk, "review": rv,
                              "parent": rec.get("parent"), "created_at": rec.get("created_at", ""), "_path": png})
        items.sort(key=lambda it: (it["created_at"], it["id"]), reverse=True)
        return items

    items = await asyncio.to_thread(scan)
    listed = items[:limit]
    out: list = [_text({"count": len(items), "shown": len(listed),
                        "outputs": [{**{k: v for k, v in it.items() if k != "_path"}, "n": i}
                                    for i, it in enumerate(listed, 1)]})]
    if show and listed:
        sheet = await asyncio.to_thread(contact_sheet, [(str(i), it["_path"]) for i, it in enumerate(listed[:12], 1)])
        if sheet:
            out.append(sheet)
    return out


@mcp.tool()
async def view_image(
    id: Annotated[str, Field(description="Output id, reference id, subject photo or path.")],
    project: str | None = None,
    max_side: Annotated[int, Field(ge=256, le=1024)] = 768,
) -> list:
    """Look at one image whole."""
    def run():
        ref = _resolve(id, projects.get_project(project))
        info = {"id": id, "kind": ref.kind, "role": ref.role, "file": str(ref.path), "notes": ref.notes or None,
                "license": ref.license or None}
        if ref.kind == "output":
            rec = store.load_json(ref.path.with_suffix(".json"), {})
            info.update({k: rec.get(k) for k in ("width", "height", "request", "parent", "picks", "change_from_parent")})
            info["review"] = review.latest(rec)
        return [_text(info), preview(ref.path, max_side)]
    return await asyncio.to_thread(run)


@mcp.tool()
async def inspect_image(
    id: str,
    region: Annotated[list[float] | None, Field(description="[left, top, right, bottom] as fractions 0-1; omit for the whole image.")] = None,
    project: str | None = None,
    max_side: Annotated[int, Field(ge=256, le=1536)] = 1024,
) -> list:
    """Zoom into part of an image, up to 100% (one image pixel per screen pixel), to check faces, hands, text and
    edges. A region larger than max_side pixels is scaled down; the result says the scale."""
    def run():
        ref = _resolve(id, projects.get_project(project))
        img, info = crop(ref.path, region, max_side)
        if info.get("shown_at_percent", 100) < 100:
            info["note"] = "Scaled down; choose a smaller region to see it at 100%."
        return [_text({"id": id, **info}), img]
    return await asyncio.to_thread(run)


@mcp.tool()
async def compare_images(a: str, b: str, project: str | None = None) -> list:
    """Measure how much image b differs from image a (raw, blurred, brightness), with a heat map of changes."""
    def run():
        p = projects.get_project(project)
        pa, pb = _resolve(a, p).path, _resolve(b, p).path
        (wa, ha), (wb, hb) = image_size(pa), image_size(pb)
        if abs((wa / ha) / (wb / hb) - 1) > 0.02:
            raise ValueError(f"{a} is {wa}x{ha} and {b} is {wb}x{hb}: different shapes cannot be compared pixel by pixel.")
        stats, heat = difference(pa, pb)
        return [_text({"a": a, "b": b, **stats,
                       "how_to_read": "blurred difference under ~3 means layout kept; raw difference above ~5 "
                                      "everywhere means the whole image was redrawn even if it looks the same"}), heat]
    return await asyncio.to_thread(run)


@mcp.tool()
async def select_output(
    id: str,
    stage: Annotated[Literal["concept", "final"], Field(description="concept: approved layout for its slot. final: copied to <slot>/_selects/.")],
    selected: bool = True,
    note: str | None = None,
) -> str:
    """Mark an image as an approved concept or a final pick, or remove the mark."""
    def run():
        png, rec = jobs.read_record(id)
        p = _record_project(rec)
        short = min(rec.get("width") or 0, rec.get("height") or 0)
        small_by_design = (rec.get("kind") in ("pix", "trace")  # sprites, icons; a trace's SVG has no pixel size
                           or (rec.get("kind") == "ext" and _is_pixel_art(png)))
        if stage == "final" and selected and not small_by_design and short < p.guards["final_min_px"]:
            raise ValueError(f"{id} is {rec.get('width')}x{rec.get('height')} px; both sides of a final in {p.name} "
                             f"must be at least {p.guards['final_min_px']} px. Generate at a higher resolution.")
        if (stage == "final" and selected and rec.get("kind") == "trace"
                and (rec.get("settings") or {}).get("stage") != "named"):
            raise ValueError(f"{id} is a first-pass trace (paths numbered, canvas not cropped). Name its groups with "
                             "trace(source=..., groups=...) and mark that result as the final.")
        reviews = rec.get("reviews") or []
        independent = [r for r in reviews if review.is_independent(str(r.get("reviewer", "")))]
        inherited = None if independent else _inherited_review(rec)
        last = independent[-1] if independent else None
        overrules = last if selected and last and last.get("verdict") == "reject" and not any(
            o.get("review_at") == last.get("at") for o in rec.get("overrules") or []) else None
        with store.locked(f"record-{id}"):
            rec = store.load_json(png.with_suffix(".json"), rec)
            rec.setdefault("picks", {"concept": False, "final": False})[stage] = selected
            if note is not None:
                rec["note"] = note
            if overrules:  # the person disagreed with the reviewer: the evidence for tuning a rubric
                rec.setdefault("overrules", []).append({"stage": stage, "at": store.now().isoformat(),
                                                        "review_verdict": "reject", "review_at": overrules.get("at"),
                                                        "reviewer": overrules.get("reviewer"), "note": note})
            jobs.write_record(png, rec)
        result = {"id": id, "stage": stage, "selected": selected}
        if overrules:
            result["overrules_review"] = ("The latest independent review rejected this image; the pick is recorded as "
                                          "overruling it. If a criterion keeps being overruled, the rubric may need changing.")
        if selected and inherited:
            result["review"] = (f"A faithful upscale of {rec.get('parent')}, whose independent review is "
                                f"'{inherited.get('verdict')}'. Check the face at 100% (inspect_image) if in doubt.")
        elif selected and not independent and p.independent_review:
            result["warning_review"] = ("No independent review is recorded for this image. Hand it to a subagent that "
                                        "has not seen this conversation (review_packet) before relying on it.")
        fitted = (rec.get("fitted") or {}).get("file")
        if stage == "final" and fitted and Path(fitted).exists():
            ftarget = png.parent / "_selects" / Path(fitted).name
            if Path(fitted) == png:
                pass  # a local upscale: the output itself is the fitted copy
            elif selected and not ftarget.exists():
                store.atomic_write(ftarget, Path(fitted).read_bytes())
                result["copied_fitted_to"] = str(ftarget)
            elif not selected and ftarget.exists() and store.sha256_file(ftarget) == rec["fitted"].get("sha256"):
                ftarget.unlink()
                result["removed_fitted"] = str(ftarget)
            elif not selected and ftarget.exists():
                result["warning_fitted"] = f"{ftarget} has been edited; not deleted."
        if rec.get("kind") == "trace" and stage == "final":  # the SVG is the deliverable
            svg = png.with_suffix(".svg")
            starget = png.parent / "_selects" / svg.name
            same_svg = starget.exists() and store.sha256_file(starget) == rec.get("svg_sha256")
            if selected and starget.exists() and not same_svg:
                result["warning_svg"] = f"{starget} has been edited since it was copied; left as is."
            elif selected and not starget.exists() and svg.exists():
                store.atomic_write(starget, svg.read_bytes())
                result["copied_svg_to"] = str(starget)
            elif not selected and same_svg:
                starget.unlink()
                result["removed_svg"] = str(starget)
            elif not selected and starget.exists():
                result["warning_svg"] = f"{starget} has been edited; not deleted."
        if stage == "final":
            target = png.parent / "_selects" / png.name
            same = target.exists() and store.sha256_file(target) == rec.get("sha256")
            if selected and not target.exists():
                store.atomic_write(target, png.read_bytes())
                result["copied_to"] = str(target)
            elif selected and not same:
                result["warning"] = f"{target} has been edited since it was copied; left as is."
            elif not selected and same:
                target.unlink()
                result["removed"] = str(target)
            elif not selected and target.exists():
                result["warning"] = f"{target} has been edited; not deleted."
        return _text(result)
    return await asyncio.to_thread(run)


@mcp.tool()
async def pixelate(
    source: Annotated[str, Field(description="The image to snap: an output id, a reference id or a file path.")],
    grid: Annotated[str, Field(description="Target size in pixels, e.g. '24x24' for a prop, '48x48' for a sprite, '32x32' for an icon.")],
    palette: Annotated[list[str] | None, Field(description="Exact colours to use, e.g. ['#4A2338', '#F7A6C6'].")] = None,
    palette_from: Annotated[list[str] | str | None, Field(description="References (ids or paths) whose colours to use instead: all colours of pixel art, or `colours` distinct colours of a painting or photo (small accents kept).")] = None,
    colours: Annotated[int | None, Field(ge=2, le=256, description="With no palette: how many colours to use, the background colour included when details inside the subject share it. With palette_from: how many to take from each image that is not pixel art.")] = None,
    method: Annotated[Literal["average", "majority", "centre"], Field(description="average: each cell's mean colour. majority: map every pixel to the palette, then each cell's most common colour; keeps one-block outlines and flat colours when the source has many more blocks than the grid. centre: the middle pixel of each cell, for art already drawn on this grid.")] = "average",
    trim: Annotated[bool, Field(description="Crop away a plain border first, so the subject fills the grid.")] = True,
    transparent: Annotated[bool, Field(description="Clear the background around the subject (sprites, props); background-coloured details inside it stay unless the palette leaves that colour out. Use false for tiles and backgrounds.")] = True,
    padding: Annotated[int, Field(ge=0, le=64, description="Cells to keep empty on each side, e.g. 1 so an outline is not cut.")] = 0,
    scale: Annotated[float | None, Field(gt=0, description="Pixels of the source file per cell, instead of filling the grid. Snap the largest of a set first, then pass its reported scale to the rest so the set keeps its relative sizes.")] = None,
    despeckle: Annotated[bool, Field(description="Replace lone cells that share their colour with none of their eight neighbours (one-cell diagonal lines stay).")] = False,
    outline: Annotated[str | None, Field(description="Add a one-cell outline in this colour around the shape, e.g. '#4A2338'. Only for sources drawn without one; needs transparent=true.")] = None,
    export_scale: Annotated[int | None, Field(ge=2, le=64, description="Also save a copy enlarged by this whole number with hard edges, e.g. 32 for a 32x32 icon delivered at 1024.")] = None,
    export_background: Annotated[str | None, Field(description="Flatten the enlarged copy onto this colour (no transparency), e.g. for an app icon.")] = None,
    project: Annotated[str | None, Field(description="Project for a source that is not a generated image.")] = None,
    slot: str | None = None,
    label: str | None = None,
) -> list:
    """Turn art into a real pixel-art asset: snap it to an exact grid and a fixed set of colours. Local, free and
    deterministic. Image models only imitate pixel art, so the route is: generate the asset large on a plain
    background (asking for chunky pixel art with few, large blocks helps), approve it, snap it here, then clean up
    any remaining cells by hand or script and bring the result back with add_output. Shrinking a lot (the source
    has about twice as many blocks as the grid or more) loses one-block details with 'average'; try 'majority'.
    The result is a new output linked to its source."""
    def run():
        m = re.fullmatch(r"\s*(\d{1,4})\s*[xX×]\s*(\d{1,4})\s*", grid)
        if not m:
            raise ValueError("grid looks like '48x48'.")
        w, h = int(m.group(1)), int(m.group(2))
        if not (4 <= w <= 1024 and 4 <= h <= 1024):
            raise ValueError("Grid sides must be between 4 and 1024 pixels.")
        out_path = jobs.find_output(source)
        if out_path:
            rec = store.load_json(out_path.with_suffix(".json"), {})
            p = _record_project(rec)
            src = library.Ref(id=source, path=out_path, role="output", kind="output")
            folder = out_path.parent if not slot else p.slot_folder(slot)
        else:
            p = projects.get_project(project)
            src = _resolve(source, p)
            if src.kind == "output":
                rec = store.load_json(src.path.with_suffix(".json"), {})
                p = _record_project(rec)
                folder = src.path.parent if not slot else p.slot_folder(slot)
            else:
                folder = p.slot_folder(slot)
        sources = [palette_from] if isinstance(palette_from, str) else list(palette_from or [])
        if palette_from is not None and not any(x.strip() for x in sources):
            raise ValueError("palette_from is empty; name one or more references or leave it out.")
        if palette is not None and palette_from:
            raise ValueError("Pass either palette or palette_from, not both.")
        if palette is not None and not 1 <= len(palette) <= 256:
            raise ValueError("palette needs between 1 and 256 colours.")
        if outline and not transparent:
            raise ValueError("outline needs transparent=true: it is drawn on the empty cells around the shape.")
        pal = list(dict.fromkeys(images.hex_colour(c) for c in palette)) if palette is not None else None
        if sources:
            pal = images.palette_from_images([_resolve(x, p).path for x in sources if x.strip()], colours)
        line = images.hex_colour(outline) if outline else None
        if line and pal and line not in pal:
            pal = pal + [line]
        bgcol = images.hex_colour(export_background) if export_background else None
        im, notes, used_scale = images.pixelate(src.path, w, h, pal, None if sources else colours, method, trim,
                                                transparent, padding, scale, despeckle, line)
        folder.mkdir(parents=True, exist_ok=True)
        buf = io.BytesIO()
        im.save(buf, "PNG")
        scope = folder.name if p.root else "img"
        settings = {"grid": f"{w}x{h}", "palette": [f"#{r:02X}{g:02X}{b:02X}" for r, g, b in pal] if pal else None,
                    "palette_from": sources or None, "colours": colours, "method": method, "trim": trim,
                    "transparent": transparent, "padding": padding, "scale": scale, "scale_used": used_scale,
                    "despeckle": despeckle, "outline": outline}
        oid, png = jobs.save_derived(buf.getvalue(), w, h, folder, scope, {
            "project": p.name, "project_root": str(p.root) if p.root else None,
            "slot": folder.name if p.root else None, "label": label, "parent": src.id, "parent_file": str(src.path),
            "subjects": rec.get("subjects", []) if src.kind == "output" else [],
            "request": f"pixelate to {w}x{h}", "model": {"key": "pixelate", "slug": "local"},
            "settings": settings, "inputs": [{"n": 1, "role": "source", "id": src.id, "file": str(src.path)}]})
        info = {"id": oid, "file": str(png), "size": f"{w}x{h}", "scale_used": used_scale}
        if export_scale:
            big = im.resize((w * export_scale, h * export_scale), images.PILImage.NEAREST)
            if bgcol:
                big = images.flatten(big, "#%02X%02X%02X" % bgcol).convert("RGB")
            exp = png.with_name(f"{oid}@{export_scale}x.png")
            ebuf = io.BytesIO()
            big.save(ebuf, "PNG")
            store.atomic_write(exp, ebuf.getvalue())
            jobs.add_to_record(oid, {"export": {"file": str(exp), "scale": export_scale, "background": export_background}})
            info["export"] = {"file": str(exp), "size": f"{big.width}x{big.height}"}
        used = sorted({c[:3] for _, c in im.getcolors(maxcolors=w * h) if c[3]})
        info.update({"colours_used": len(used), "colours": [f"#{r:02X}{g:02X}{b:02X}" for r, g, b in used],
                     "notes": notes or None, "shown": "enlarged with hard edges; the file is at native grid size"})
        return [_text(info), images.preview(png, 512)]
    return await asyncio.to_thread(run)


@mcp.tool()
async def svg_layers(
    source: Annotated[str, Field(description="An output that carries an SVG: one made with output='svg', a named trace, or an earlier svg_layers result.")],
    remove: Annotated[list[str] | None, Field(description="Layers to take out, by name or number. A name also matches layers whose name starts with it as a word, so 'dots' takes out 'dots-red' and 'dots-green'.")] = None,
    keep: Annotated[list[str] | None, Field(description="Instead of remove: the only layers to keep.")] = None,
    label: str | None = None,
) -> list:
    """List the layers of an output's SVG, or save a copy without some of them. Without remove or keep, it lists
    each top-level layer with its number, name, what it holds and any text, and changes nothing. With them, it
    writes the new SVG beside a PNG drawn from it as a new output (kind svg, linked to its source), so a whole group
    of elements, such as every dot, comes out in one call with nothing else redrawn. Free: no model runs."""
    from . import svg_layers as sl
    from . import trace as tr

    def run():
        out_path = jobs.find_output(source)
        rec = store.load_json(out_path.with_suffix(".json"), {}) if out_path else {}
        svg_file = Path(rec["svg"]) if rec.get("svg") else None
        if not svg_file or not svg_file.is_file():
            raise ValueError(f"{source} carries no SVG. Make one with generate or edit and output='svg' (a model with "
                             "the svg feature), or with trace.")
        text = svg_file.read_text(encoding="utf-8")
        if not remove and not keep:
            _, _, found = sl.layers(text)
            return [_text({"id": source, "svg": str(svg_file), "layers": sl.public(found),
                           "next": "Pass remove=[names or numbers] (or keep=[...]) to save a copy without them."})]
        svg, gone, kept = sl.without(text, remove, keep)
        w, h = rec.get("width") or 1024, rec.get("height") or 1024
        drawn = tr.render(svg, w, h)
        buf = io.BytesIO()
        drawn.save(buf, "PNG")
        p = _record_project(rec)
        folder = out_path.parent
        new = {"project": p.name, "project_root": str(p.root) if p.root else None, "slot": rec.get("slot"),
               "label": label, "parent": source, "parent_file": str(out_path), "subjects": rec.get("subjects", []),
               "request": "svg_layers: remove " + ", ".join(gone), "prompt": None,
               "model": {"key": "svg_layers", "slug": "local"}, "estimated_cost": 0.0,
               "settings": {"removed": gone, "kept": kept},
               "inputs": [{"n": 1, "role": "source", "id": source, "file": str(out_path)}]}
        oid, png = jobs.save_derived(buf.getvalue(), w, h, folder, folder.name if p.root else "img", new, kind="svg")
        svg_path = png.with_suffix(".svg")
        store.atomic_write(svg_path, svg.encode("utf-8"))
        jobs.add_to_record(oid, {"svg": str(svg_path), "svg_bytes": len(svg.encode("utf-8")),
                                 "svg_sha256": store.sha256_bytes(svg.encode("utf-8"))})
        return [_text({"id": oid, "png": str(png), "svg": str(svg_path), "removed": gone, "kept": kept,
                       "parent": source}), preview(png)]

    return await asyncio.to_thread(run)


@mcp.tool()
async def trace(
    source: Annotated[str, Field(description="First pass: the image to trace (an output id, a reference id or a file path). Second pass: the id of the first pass's trace output, with groups.")],
    groups: Annotated[dict[str, list[int]] | None, Field(description="Second pass only: names for the numbered paths of a first-pass trace, e.g. {'outline': [0], 'eyes': [6, 7, 13]}. Names are lower case with hyphens. Paths no group names go into 'other'.")] = None,
    title: Annotated[str | None, Field(description="Second pass: a short description of the drawing, saved as the SVG's title for screen readers.")] = None,
    mode: Annotated[Literal["lines", "colour"], Field(description="lines: black line art on a light background, traced as one colour that the page or app sets (currentColor). colour: flat-colour art such as a logo or sticker, each shape keeping its colour.")] = "lines",
    threshold: Annotated[int, Field(ge=1, le=254, description="lines: grey levels darker than this become line (0 black to 255 white). Lower it if shadows or paper texture trace as specks; raise it if thin lines break.")] = 140,
    speckle: Annotated[int, Field(ge=0, le=64, description="Drop shapes smaller than this many pixels across.")] = 4,
    colours: Annotated[int, Field(ge=2, le=32, description="colour: the most colours to keep.")] = 8,
    project: Annotated[str | None, Field(description="Project for a source that is not a generated image.")] = None,
    slot: str | None = None,
    label: str | None = None,
) -> list:
    """Turn line art or flat-colour art into an SVG, locally and for free (vtracer, no model). Image models draw
    pixels, so the route is: generate or edit the drawing (a clean black line drawing on white works best), fix it
    there until it is right, then trace. First pass: trace(source) saves the trace as an output (a PNG drawn from
    the SVG, with the SVG beside it) and returns a preview with every path numbered. Look at it, work out which
    numbers are which parts, then call trace(source=<that trace's id>, groups={...}, title=...) to write the final
    SVG with named groups, the canvas cropped to the drawing and coordinates rounded. Never write or change path
    data yourself: the geometry comes only from the tracer, so the SVG cannot drift from the drawing. Photos and
    shaded drawings do not trace well; the result warns when the source looks like one."""
    from . import trace as tr

    def run():
        if groups is not None:
            out_path = jobs.find_output(source)
            rec = store.load_json(out_path.with_suffix(".json"), {}) if out_path else {}
            if not out_path or rec.get("kind") != "trace" or (rec.get("settings") or {}).get("stage") != "first":
                raise ValueError("groups names the paths of a first-pass trace: pass that trace's output id as "
                                 "source (call trace(source) without groups first).")
            st = rec["settings"]
            svg_file = out_path.with_suffix(".svg")
            if not svg_file.is_file():
                raise ValueError(f"The first pass's SVG is missing ({svg_file}); trace the source again.")
            if store.sha256_file(svg_file) != rec.get("svg_sha256"):
                raise ValueError(f"{svg_file.name} has been changed since it was traced, and the geometry must come "
                                 "from the tracer only; trace the source again.")
            text = svg_file.read_text(encoding="utf-8")
            t = {"paths": tr.paths_of(text), "width": st["width"], "height": st["height"], "scale": st["scale"]}
            order, rest = tr.check_groups(groups, len(t["paths"]))
            md = st["mode"]
            svg, vb = tr.grouped_svg(t, md, order, rest, title)
            # the named file must redraw the first pass: compare inside the cropped canvas
            box = (max(0, round(vb[0])), max(0, round(vb[1])), min(st["width"], round(vb[0] + vb[2])),
                   min(st["height"], round(vb[1] + vb[3])))
            first = images.open_rgb(out_path).crop(box)
            crop_vb = [box[0], box[1], box[2] - box[0], box[3] - box[1]]
            check_svg = re.sub(r'viewBox="[^"]*"', 'viewBox="%g %g %g %g"' % tuple(crop_vb), svg, count=1)
            off = tr.match(first, tr.render(check_svg, first.width, first.height), md, 128)
            if off > 0.02:
                raise ValueError(f"The named SVG differs from the first pass on {off:.1%} of pixels; this is a bug in "
                                 "trace. The first pass's SVG is still good to use.")
            p = _record_project(rec)
            folder = out_path.parent if not slot else p.slot_folder(slot)
            parent_id, parent_file, subj = source, str(out_path), rec.get("subjects", [])
            settings = {**st, "stage": "named", "groups": {n: k for n, k in order}, "other": rest or None,
                        "title": title, "viewbox": vb}
            request = "trace: name groups " + ", ".join(n for n, _ in order)
            side = max(vb[2], vb[3])
            k = min(1.0, 2048 / side) if side else 1.0
            w, h = max(1, round(vb[2] * k)), max(1, round(vb[3] * k))
            src_img = None
        else:
            out_path = jobs.find_output(source)
            if out_path:
                rec = store.load_json(out_path.with_suffix(".json"), {})
                if rec.get("kind") == "trace":
                    raise ValueError(f"{source} is already a trace. Pass groups to name its paths, or trace its "
                                     f"source ({rec.get('parent')}) again with other settings.")
                p = _record_project(rec)
                src = library.Ref(id=source, path=out_path, role="output", kind="output")
                folder = out_path.parent if not slot else p.slot_folder(slot)
            else:
                p = projects.get_project(project)
                src = _resolve(source, p)
                rec = store.load_json(src.path.with_suffix(".json"), {}) if src.kind == "output" else {}
                if rec.get("kind") == "trace":
                    raise ValueError(f"{source} is already a trace. Pass its output id with groups to name its paths, "
                                     f"or trace its source ({rec.get('parent')}) again with other settings.")
                if src.kind == "output":
                    p = _record_project(rec)
                    folder = src.path.parent if not slot else p.slot_folder(slot)
                else:
                    folder = p.slot_folder(slot)
            with images.open_image(src.path) as im0:
                src_img = images.to_srgb(im0).convert("RGBA")
                src_img.load()
            t = tr.trace(src_img, mode, threshold, speckle, colours)
            if not t["paths"]:
                raise ValueError("Nothing to trace: the image has no dark lines" +
                                 (f" below the threshold ({threshold})." if mode == "lines" else "."))
            svg = tr.raw_svg(t, mode)
            vb = [0, 0, t["width"], t["height"]]
            w, h = t["width"], t["height"]
            parent_id, parent_file = src.id, str(src.path)
            subj = rec.get("subjects", []) if src.kind == "output" else []
            settings = {"stage": "first", "mode": mode, "threshold": threshold if mode == "lines" else None,
                        "speckle": speckle, "colours": colours if mode == "colour" else None,
                        "width": t["width"], "height": t["height"], "scale": t["scale"], "paths": len(t["paths"])}
            request = f"trace ({mode})"
        drawn = tr.render(svg, w, h)
        flat = tr.on_white(drawn)
        buf = io.BytesIO()
        flat.save(buf, "PNG")
        folder.mkdir(parents=True, exist_ok=True)
        scope = folder.name if p.root else "img"
        new = {"project": p.name, "project_root": str(p.root) if p.root else None,
               "slot": folder.name if p.root else None, "label": label, "parent": parent_id,
               "parent_file": parent_file, "subjects": subj, "request": request, "prompt": None,
               "model": {"key": "trace", "slug": "vtracer"}, "estimated_cost": 0.0, "settings": settings,
               "inputs": [{"n": 1, "role": "source", "id": parent_id, "file": parent_file}]}
        oid, png = jobs.save_derived(buf.getvalue(), w, h, folder, scope, new, kind="trace")
        svg_path = png.with_suffix(".svg")
        store.atomic_write(svg_path, svg.encode("utf-8"))
        jobs.add_to_record(oid, {"svg": str(svg_path), "svg_bytes": len(svg.encode("utf-8")),
                                 "svg_sha256": store.sha256_bytes(svg.encode("utf-8"))})
        info = {"id": oid, "svg": str(svg_path), "png": str(png), "svg_kb": round(len(svg.encode("utf-8")) / 1024, 1),
                "paths": len(t["paths"]), "parent": parent_id}
        warns = []
        if src_img is not None:
            info["differs_from_source"] = f"{tr.match(src_img.resize((w, h)) if src_img.size != (w, h) else src_img, drawn, mode, threshold):.2%} of pixels"
            tone = tr.tone_check(src_img)
            if mode == "lines" and tone["mid_tone_share"] > 0.15:
                warns.append(f"{tone['mid_tone_share']:.0%} of the source is mid-grey: it looks like a photo or a shaded "
                             "drawing, which traces into blobs. Make a clean black line drawing of it first (edit), "
                             "then trace that.")
            if len(t["paths"]) > tr.MANY_PATHS:
                warns.append(f"{len(t['paths'])} paths: too many to name by hand. Raise speckle, or simplify the "
                             "drawing first" + (" (fewer colours, flat fills)." if mode == "colour" else "."))
            if t["scale"] != 1.0:
                warns.append(f"The source is larger than {tr.MAX_SIDE} px; it was traced at {t['width']}x{t['height']}.")
            info["path_boxes"] = {f"p{i}": q["box"] for i, q in enumerate(t["paths"])}
            info["next"] = ("Look at the numbered preview, then call trace(source='" + oid + "', groups={name: "
                            "[numbers]}, title=...) to write the final SVG. Check the drawing itself first: a fix "
                            "belongs on the drawing (edit it), then trace again.")
            shown = [_text({**info, "warnings": warns or None}), images.to_jpeg(tr.numbered(drawn, t["paths"]), 80)]
        else:
            info["groups"] = {n: len(k) for n, k in order} | ({"other": len(rest)} if rest else {})
            info["viewbox"] = vb
            if rest:
                warns.append(f"Paths {rest} are in no group and went into 'other'.")
            info["next"] = "Check it at 100% (inspect_image). The SVG file is the deliverable; the PNG is its preview."
            shown = [_text({**info, "warnings": warns or None}), images.to_jpeg(images.fit(flat, 768), 80)]
        return shown
    return await asyncio.to_thread(run)


@mcp.tool()
async def crop_output(
    source: Annotated[str, Field(description="The output to crop (an output id). Crop before upscaling: crop the generated image, then upscale the crop.")],
    box: Annotated[list[float], Field(description="[left, top, right, bottom] as fractions 0-1 of the straightened image (after rotate is applied, before cropping).")],
    rotate: Annotated[float, Field(ge=-45, le=45, description="Straighten by this many degrees, clockwise positive, about the image centre, before cropping. The box must stay inside the turned picture.")] = 0.0,
    slot: Annotated[str | None, Field(description="Slot for the result; defaults to the source's folder.")] = None,
    label: str | None = None,
    note: Annotated[str | None, Field(description="Where the crop came from, e.g. 'crop marked on the review board, 28 Oct'.")] = None,
    again: Annotated[bool, Field(description="Crop an upscale (normally refused: crop the original, then upscale once).")] = False,
) -> list:
    """Crop and straighten an output without repainting anything: the result is saved as a new output linked to
    its source (kind crop), the source is untouched, and a crop inherits its source's independent review. Exact
    and free. A crop has fewer pixels, so the print upscale that follows is larger; the result says by how much."""
    def run():
        if len(box) != 4 or not all(0 <= v <= 1 for v in box) or box[0] >= box[2] or box[1] >= box[3]:
            raise ValueError("box is [left, top, right, bottom] as fractions between 0 and 1, left < right and top < bottom.")
        out_path = jobs.find_output(source)
        if not out_path:
            raise ValueError(f"No output with id '{source}'. crop_output works on outputs; call list_outputs.")
        rec = store.load_json(out_path.with_suffix(".json"), {})
        if rec.get("kind") == "up" and not again:
            raise ValueError(f"{source} is an upscale (of {rec.get('parent')}). Crop the original instead and upscale the "
                             "crop, so the image is enlarged once; pass again=true to crop the upscale anyway.")
        p = _record_project(rec)
        folder = out_path.parent if not slot else p.slot_folder(slot)
        im = images.open_rgb(out_path)
        w, h = im.size
        if w * h > 150_000_000:
            raise ValueError(f"{source} is {w}x{h}; crop_output handles up to 150 MP.")
        import math
        # round inward, so a box drawn right up to the edge of the turned picture still fits
        x0, y0 = math.ceil(box[0] * w - 1e-6), math.ceil(box[1] * h - 1e-6)
        x1, y1 = math.floor(box[2] * w + 1e-6), math.floor(box[3] * h + 1e-6)
        if abs((box[2] - box[0]) * w - (box[3] - box[1]) * h) <= 0.01 * max(1.0, (box[2] - box[0]) * w):
            side = min(x1 - x0, y1 - y0)  # a square box stays square after rounding
            x1, y1 = x0 + side, y0 + side
        if x1 - x0 < 16 or y1 - y0 < 16:
            raise ValueError(f"The box is only {x1 - x0}x{y1 - y0} px; draw a larger crop.")
        if rotate:
            # every corner of the box, turned back into the original picture, must land inside it
            a = math.radians(rotate)
            cx, cy = w / 2, h / 2
            for x, y in ((x0, y0), (x1, y0), (x0, y1), (x1, y1)):
                dx, dy = x - cx, y - cy
                ox, oy = cx + dx * math.cos(a) + dy * math.sin(a), cy - dx * math.sin(a) + dy * math.cos(a)
                if not (-0.5 <= ox <= w + 0.5 and -0.5 <= oy <= h + 0.5):
                    raise ValueError(f"With a {rotate} degree turn, the box reaches past the picture's edge (corner at "
                                     f"{x / w:.3f}, {y / h:.3f}). Make the box smaller or move it inward.")
            from PIL import Image as _Image
            im = im.rotate(-rotate, resample=_Image.Resampling.BICUBIC, expand=False)
        out = im.crop((x0, y0, x1, y1))
        cw, ch = out.size
        buf = io.BytesIO()
        out.save(buf, "PNG")
        folder.mkdir(parents=True, exist_ok=True)
        scope = folder.name if p.root else "img"
        settings = {"model": "crop", "behaviour": "faithful", "box": [round(v, 5) for v in box], "rotate": rotate,
                    "source_size": [w, h], "crop_px": [x0, y0, x1, y1]}
        new = {"project": p.name, "project_root": str(p.root) if p.root else None,
               "slot": folder.name if p.root else None, "label": label, "parent": source, "parent_file": str(out_path),
               "subjects": rec.get("subjects", []), "described": rec.get("described"),
               "request": f"crop {x0},{y0} to {x1},{y1} of {w}x{h}" + (f", turned {rotate} degrees" if rotate else ""),
               "prompt": None, "placeholders": False, "model": {"key": "crop", "slug": "pillow"}, "estimated_cost": 0.0,
               "made_by": note or "crop_output", "settings": settings,
               "inputs": [{"n": 1, "role": "source", "id": source, "kind": "output", "file": str(out_path)}]}
        oid, png = jobs.save_derived(buf.getvalue(), cw, ch, folder, scope, new, kind="crop")
        info = {"id": oid, "file": str(png), "size": f"{cw}x{ch}", "parent": source, "rotate": rotate,
                "box_px": [x0, y0, x1, y1]}
        warns = []
        if abs(cw / ch - 1) > 0.01:
            warns.append(f"The crop is {cw}x{ch}, not square; the print pages are square.")
        px = p.print_px() if p.root else None
        if px:
            need = max(px[0] / cw, px[1] / ch)
            info["print_upscale"] = round(need, 2)
            if need > 2:
                warns.append(f"Reaching print size ({px[0]}x{px[1]}) needs a {need:.1f}x upscale; check the face at 100% after upscaling.")
        info["warnings"] = warns or None
        info["next"] = "Check it at 100% (inspect_image); for print, upscale this crop."
        return [_text(info), preview(png, 512)]
    return await asyncio.to_thread(run)


@mcp.tool()
async def add_output(
    file: Annotated[str, Field(description="The image to add: a file under your home folder (PNG, JPEG, WebP, TIFF, HEIC, SVG).")],
    made_by: Annotated[str, Field(min_length=3, description="How it was made, e.g. 'hand clean-up in Aseprite', 'drawn by the game's rig code (render_critters.py)', 'retouched in Photoshop'.")],
    parent: Annotated[str | None, Field(description="The output it was made from, if any (e.g. the snap that was cleaned up).")] = None,
    project: Annotated[str | None, Field(description="Project; taken from the parent when one is given.")] = None,
    slot: str | None = None,
    label: str | None = None,
    subjects: Annotated[list[str] | None, Field(description="Subjects the image shows.")] = None,
) -> list:
    """Bring an image made outside image-studio into a slot as an output with its own record, so it can be
    reviewed, picked and used as an input like a generated one: a hand clean-up of a snapped sprite, a retouch
    from a photo editor, art drawn in code. The file is copied (as PNG); the original stays where it is."""
    def run():
        src = user_path(file)
        if not src.is_file():
            raise ValueError(f"No file at {src}.")
        par = None
        if parent:
            ppath = jobs.find_output(parent)
            if not ppath:
                raise ValueError(f"No output with id '{parent}'. Call list_outputs.")
            par = store.load_json(ppath.with_suffix(".json"), {})
            p = _record_project(par)
            folder = ppath.parent if not slot else p.slot_folder(slot)
        else:
            p = projects.get_project(project)
            folder = p.slot_folder(slot)
        if src.stat().st_size > 200_000_000:
            raise ValueError(f"{src.name} is over 200 MB.")
        with images.open_image(src) as im0:
            if im0.width * im0.height > 100_000_000:
                raise ValueError(f"{src.name} is {im0.width}x{im0.height}; outputs are limited to 100 megapixels.")
            im = images.to_srgb(im0)
            im.load()
        folder.mkdir(parents=True, exist_ok=True)
        buf = io.BytesIO()
        im.save(buf, "PNG")
        scope = folder.name if p.root else "img"
        subj = list(subjects or (par or {}).get("subjects") or [])
        rec = {"project": p.name, "project_root": str(p.root) if p.root else None,
               "slot": folder.name if p.root else None, "label": label, "parent": parent,
               "parent_file": (par or {}).get("file"), "subjects": subj, "request": f"added: {made_by}",
               "model": {"key": "outside", "slug": made_by}, "made_by": made_by, "original_file": str(src),
               "original_sha256": store.sha256_file(src), "settings": {},
               "inputs": [{"n": 1, "role": "source", "id": parent, "file": (par or {}).get("file")}] if parent else []}
        oid, png = jobs.save_derived(buf.getvalue(), im.width, im.height, folder, scope, rec, kind="ext")
        info = {"id": oid, "file": str(png), "size": f"{im.width}x{im.height}", "made_by": made_by, "parent": parent}
        if par and par.get("file") and Path(par["file"]).exists():
            try:
                pw, ph = image_size(Path(par["file"]))
                if abs((pw / ph) / (im.width / im.height) - 1) <= 0.02:
                    stats, _ = difference(Path(par["file"]), png)
                    jobs.add_to_record(oid, {"change_from_parent": {"parent": parent, **stats}})
                    info["change_from_parent"] = stats
            except Exception:
                pass
        return [_text(info), preview(png, 512)]
    return await asyncio.to_thread(run)


@mcp.tool()
async def project_status(
    project: Annotated[str | None, Field(description="Project name; omit for the one-off folder.")] = None,
) -> str:
    """Everything in a project still waiting on a person or a reviewer, in one list: reference notes and subject
    descriptions not yet checked against their pictures, missing licences, outputs with no independent review,
    slots with no approved concept or final, and picks that overruled a reviewer. Use it to tell the person
    exactly what needs them, instead of repeating warnings."""
    def run():
        p = projects.get_project(project)
        out: dict = {"project": p.name}
        refs = _project_refs(p)
        out["notes_unchecked"] = [r["id"] for r in refs if r.get("notes") and not r.get("notes_verified")
                                  and r.get("role") != "inspiration"] or None
        if p.guards["require_license"]:
            out["licence_missing"] = [r["id"] for r in refs if not (r.get("license") or "").strip()
                                      and r.get("role") != "inspiration"] or None
        subj = library.find_subjects(p.root)
        mine = {k: v for k, v in subj.items() if k in (p.subjects or []) or (p.root and v.root.is_relative_to(p.root))}
        out["descriptions_unchecked"] = [k for k, v in mine.items() if v.identity() and not v.identity_verified] or None
        if refs and any(r["role"] == "inspiration" for r in refs) and not any(r["role"] == "style" for r in refs):
            out["style_note"] = "All style images are in inspiration, which is never sent to a model."
        unreviewed, picked_unreviewed, overruled = [], [], []
        slots = {sl: {"outputs": 0, "concept": None, "final": None} for sl in (p.slots if p.root else [])}
        root = p.output_dir if p.root else OUTPUT_DIR
        for js in sorted(root.rglob("*.json")) if root.exists() else []:
            if "_selects" in js.parts or not jobs.OUTPUT_ID.match(js.stem):
                continue
            rec = store.load_json(js, {})
            if rec.get("project") != p.name:
                continue
            slot = rec.get("slot") or "(none)"
            st = slots.setdefault(slot, {"outputs": 0, "concept": None, "final": None})
            st["outputs"] += 1
            for stage in ("concept", "final"):
                if (rec.get("picks") or {}).get(stage):
                    st[stage] = rec["id"]
            if not any(review.is_independent(str(r.get("reviewer", ""))) for r in rec.get("reviews") or []) \
                    and not _inherited_review(rec):
                unreviewed.append(rec["id"])
                if any((rec.get("picks") or {}).values()):
                    picked_unreviewed.append(rec["id"])
            if rec.get("overrules"):
                overruled.append(rec["id"])
        if p.independent_review or not p.root:
            out["picked_without_independent_review"] = picked_unreviewed or None
            out["not_independently_reviewed"] = {"count": len(unreviewed), "latest": unreviewed[-12:]} if unreviewed else None
        out["slots"] = {k: v for k, v in slots.items()}
        current = set(p.slots) if p.root and p.slots else set(slots)
        out["slots_without_pick"] = [k for k, v in slots.items() if k in current and not v["concept"] and not v["final"]] or None
        out["archived_slots"] = sorted(k for k in slots if k not in current and k != "(none)") or None
        out["picks_overruling_review"] = overruled or None
        return _text({k: v for k, v in out.items() if v is not None})
    return await asyncio.to_thread(run)


def _region_crops(recs: list, region: list[float], folder: Path) -> dict:
    """The same region of every image at one common size, for a pixel-for-pixel comparison: upscales by their
    fitted copy, everything else resampled (Lanczos) to the largest of those sizes."""
    if len(region) != 4 or not all(0 <= v <= 1 for v in region) or region[0] >= region[2] or region[1] >= region[3]:
        raise ValueError("region must be [left, top, right, bottom] as fractions between 0 and 1.")
    files = {}
    for oid, png, rec in recs:
        fitted = (rec.get("fitted") or {}).get("file")
        files[oid] = (Path(fitted), "print copy") if fitted and Path(fitted).exists() else (png, "")
    sizes = [image_size(f) for f, _ in files.values()]
    if len({round(w / h, 3) for w, h in sizes}) > 1:
        raise ValueError("region compares images of one shape; these differ.")
    common = max(sizes, key=lambda s: s[0] * s[1])
    (folder / "crops").mkdir(parents=True, exist_ok=True)
    out = {}
    for n, (oid, (f, what)) in enumerate(files.items()):
        im = images.open_rgb(f)
        note = what or (f"resampled from {im.width}x{im.height}" if im.size != common else "")
        if im.size != common:
            im = im.resize(common, images.PILImage.LANCZOS)
        box = (int(region[0] * common[0]), int(region[1] * common[1]), int(region[2] * common[0]), int(region[3] * common[1]))
        if (box[2] - box[0]) * (box[3] - box[1]) > 1600 * 1600:
            raise ValueError("That region is too large to show at 100%; choose a smaller one (at most about 1600 px a side).")
        path = folder / "crops" / f"{n}.png"
        im.crop(box).save(path, "PNG")
        out[oid] = {"file": str(path), "note": f"100% of {common[0]}x{common[1]}" + (f", {note}" if note else "")}
    return out


def _page_folder(p, title: str) -> Path:
    base = (p.root / "review") if p.root else (OUTPUT_DIR / "review")
    slug = re.sub(r"[^a-z0-9]+", "-", title.lower()).strip("-")[:40] or "review"
    return base / f"{slug}-{time.strftime('%Y%m%d-%H%M%S')}-{jobs.new_job_id()[:4]}"  # created when the page is written


PUBLISH_NOTE = ("Publish it as an Artifact: file_path is the page, files maps each image (pass it as given), "
                "capabilities {\"db\": {}, \"user\": {}}. The page itself is small; the images are pictures you "
                "have seen through image-studio. ")


def _check_page(items: list[str], project: str | None, title: str | None) -> str:
    """A page for checking notes and subject descriptions against their pictures."""
    p = projects.get_project(project)
    subj = library.find_subjects(p.root)
    cells, rows, row_text = [], [], {}
    plain = [x for x in items if not x.startswith("subject:")]
    for x in items:
        if x.startswith("subject:"):
            name = x.split(":", 1)[1]
            if name not in subj:
                raise ValueError(f"No subject '{name}'. Subjects: {', '.join(subj) or 'none'}.")
            rows.append(f"{subj[name].display_name or name} (description)")
            row_text[len(rows) - 1] = subj[name].identity() or "(no description written yet)"
            col = subj[name].collection()
            prow, _, _, _ = library.sync(col)
            for i, r in enumerate(sorted((r for r in prow.values() if not r.get("missing")), key=lambda r: r["id"])[:12], 1):
                cells.append({"row": len(rows) - 1, "col": str(i), "id": f"{name}/{r['id']}", "file": str(col.root / r["file"]),
                              "caption": r.get("notes") or None, "meta": "subject photo", "review": None})
    if plain:
        rows.append("Reference notes")
        for i, rid in enumerate(plain, 1):
            ref = _resolve(rid, p)
            cells.append({"row": len(rows) - 1, "col": str(i), "id": rid, "file": str(ref.path),
                          "caption": ref.notes or "(no note)", "meta": f"{ref.role} · " + (
                              f"checked: {ref.notes_verified}" if ref.notes_verified else "not checked yet"),
                          "review": None})
    if not cells:
        raise ValueError("Nothing to check.")
    from . import review_page as rp
    page_title = title or f"{p.name} notes check"
    out = rp.build(_page_folder(p, page_title), page_title,
                   "Is each description right for the picture it sits with? Mark it, and note what is wrong.",
                   rows, cells, None, row_text, (("right", "Right"), ("wrong", "Wrong")))
    return _text({**out, "next": PUBLISH_NOTE + (
        "Then read back the \"decisions\" collection (verdict right or wrong, with a note; doc_ids shows how ids "
        "that cannot be document ids were written). For each right one record the check with "
        "set_ref_info(notes_verified=...) or set_subject_info(identity_verified=...); fix the wrong ones from the notes.")})


@mcp.tool()
async def review_page(
    ids: Annotated[list[str] | None, Field(max_length=48, description="Output ids to show the person.")] = None,
    title: Annotated[str | None, Field(description="A short name for the round, e.g. 'Key art, three models'.")] = None,
    check: Annotated[list[str] | None, Field(max_length=48, description="Instead of outputs: reference ids to check each note against its picture, or 'subject:<name>' to check a subject's description against its photos. Answers are right or wrong.")] = None,
    project: Annotated[str | None, Field(description="Project, for check.")] = None,
    rows: Annotated[Literal["request", "slot", "label", "job", "none"], Field(description="What each row groups: the same request (default), slot, label or job.")] = "request",
    columns: Annotated[Literal["model", "none"], Field(description="model: one column per model, so a comparison reads across; none: in order. Rows wider than six wrap.")] = "model",
    sizes: Annotated[list[int] | None, Field(description="Also show each image at these sizes in pixels on light and dark, with rounded corners, e.g. [180, 60, 29] for an app icon.")] = None,
    region: Annotated[list[float] | None, Field(description="Show only this part of every image, [left, top, right, bottom] as fractions, pixel for pixel at a common size: upscales by their fitted (print) copy, other images resampled to that same size. For comparing detail such as a face across upscalers.")] = None,
) -> str:
    """A review page for the person: the images in a fixed grid with a code per image (row letter, column number),
    and pick, reject and a note on each. Writes a small HTML page and its images into the project's review folder.
    Publish it as an Artifact with the files it lists and capabilities {"db": {}, "user": {}}; the person's choices
    are saved in its "decisions" collection (one document per image: verdict pick or reject, note), which you read
    back with the Artifact database tools and apply with select_output. The person can also answer in chat with
    the codes."""
    def run():
        if bool(ids) == bool(check):
            raise ValueError("Pass either ids (outputs to pick from) or check (references or subjects to check).")
        if check:
            return _check_page(check, project, title)
        recs = []
        for oid in dict.fromkeys(ids):
            png, rec = jobs.read_record(oid)
            recs.append((oid, png, rec))
        p = _record_project(recs[0][2])

        def row_key(rec):
            if rows == "slot":
                return rec.get("slot") or "(no slot)"
            if rows == "label":
                return rec.get("label") or "(no label)"
            if rows == "job":
                return rec.get("job_id") or "?"
            if rows == "none":
                return ""
            return " ".join(str(rec.get("request") or "").split())

        order, groups = [], {}
        for item in recs:
            k = row_key(item[2])
            if k not in groups:
                order.append(k)
                groups[k] = []
            groups[k].append(item)

        def short(t):
            return t if len(t) <= 70 else t[:67] + "..."

        labels = []
        for k in order:
            names = {m[2].get("label") for m in groups[k]}
            labels.append(short(names.pop() if rows == "request" and len(names) == 1 and None not in names else (k or title or "Images")))
        def model_of(rec):
            return (rec.get("model") or {}).get("key") if isinstance(rec.get("model"), dict) else rec.get("model")

        # model columns only when they line up: every row has each model at most once and the same set of models
        # (a comparison grid). Otherwise columns are positions and the model is shown on each image.
        sets = [[model_of(m[2]) for m in groups[k]] for k in order]
        by_model = columns == "model" and all(len(x) == len(set(x)) for x in sets) and len({frozenset(x) for x in sets}) == 1
        page_title = title or (f"{p.name} review" if p.root else "Image review")
        folder = _page_folder(p, page_title)
        crops = _region_crops(recs, region, folder) if region else {}
        cells = []
        for ri, k in enumerate(order):
            for ci, (oid, png, rec) in enumerate(groups[k]):
                model = model_of(rec)
                col = model if by_model else str(ci + 1)
                rv = review.latest(rec)
                meta = f"{model} · {rec.get('width')}x{rec.get('height')}" + (" · edit" if rec.get("kind") == "edit" else "")
                if oid in crops:
                    meta = f"{model} · {crops[oid]['note']}"
                cells.append({"row": ri, "col": col, "id": oid, "file": crops[oid]["file"] if oid in crops else str(png),
                              "exact": oid in crops, "caption": rec.get("label"), "meta": meta,
                              "review": rv["verdict"] if rv else None})
        from . import review_page as rp
        out = rp.build(folder, page_title,
                       f"{len(cells)} images" + (", the same region of each at 100%" if region else "")
                       + ". Pick or reject each and add a note; choices save for Claude to read.",
                       labels, cells, sizes)
        return _text({**out, "next": PUBLISH_NOTE + (
            "Later, read the artifact's \"decisions\" collection (one document per image with verdict and note) and "
            "apply picks with select_output; the codes map translates answers given in chat.")})
    return await asyncio.to_thread(run)


# ---------------------------------------------------------------- review

@mcp.tool()
async def review_packet(
    ids: Annotated[list[str], Field(min_length=1, max_length=12, description="Output ids to review.")],
    profile: Annotated[Profile | None, Field(description="Rubric profile; defaults to the project's (general for one-offs).")] = None,
    blind: Annotated[bool, Field(description="Hide which model made each image, e.g. when comparing models.")] = False,
) -> list:
    """For an independent reviewer: the candidates, their references, the request, the rubric and measurements.
    The main conversation should not call this itself; it should give the ids to a fresh subagent."""
    def run():
        _, rec = jobs.read_record(ids[0])
        p = _record_project(rec)
        if p.root and p.groups:
            views = {}
            for oid in ids:
                _, r = jobs.read_record(oid)
                v = p.for_slot(r.get("slot"))
                views[(tuple(map(str, v.briefs)), v.rubric, v.rubric_profile)] = v
            if len(views) > 1:
                raise ValueError("These images come from slots with different briefs or rubrics (slot groups); "
                                 "review each group's images in a separate packet.")
            p = next(iter(views.values()))
        text, images = review.packet(ids, p, library.find_subjects(p.root), profile, blind)
        return [_text(text)] + images
    return await asyncio.to_thread(run)


@mcp.tool()
async def record_review(
    id: str,
    verdict: Literal["pass", "fix", "reject"],
    scores: Annotated[dict[str, Annotated[int, Field(ge=1, le=5)]], Field(min_length=1, description="Criterion name to score 1-5.")],
    findings: Annotated[list[str], Field(min_length=1, description="Specific problems, each with a place; or one entry saying nothing was found at 100%.")],
    reviewer: Annotated[str, Field(description="Who reviewed, honestly: e.g. 'independent subagent, fresh context' or "
                                               "'main conversation (made these images)'.")],
) -> str:
    """Save a review in the image's record."""
    return _text(await asyncio.to_thread(review.record, id, verdict, scores, findings, reviewer))


# ---------------------------------------------------------------- models, projects, subjects, references

async def _check_models() -> list[dict]:
    out = []
    for m in models.load_models().values():
        item = m.summary()
        try:
            schema = await models.schema_for(m, refresh=True)
            problems = models.check_entry(m, schema)
            item["check"] = "ok" if not problems else "problem: " + "; ".join(problems)
        except Exception as e:
            item["check"] = f"problem: {e}"
        out.append(item)
    return out


@mcp.tool()
async def list_models(check: Annotated[bool, Field(description="Check every size, resolution and quality of every entry against its live schema on Replicate.")] = False) -> str:
    """The models available, what each supports, and (with check) whether each entry matches Replicate."""
    if check:
        return _text(await _check_models())
    return _text([m.summary() for m in models.load_models().values()])


GUIDES_DIR = Path(__file__).resolve().parent / "guides"
GUIDES = {
    "setup": ("Set up image-studio", "Connect your Replicate account and set image-studio up for what you are making."),
    "check": ("Check image-studio", "Check the token, every model, and whether a newer version exists."),
    "workflows": ("Work through a round", "The order of work: generate, check at 100%, pick on a review page, finals."),
}


PROMPT_LEADS = {
    "setup": "Help me set up image-studio. Follow this guide with me, one step at a time.",
    "check": "Check that my image-studio is working and up to date, following this guide.",
    "workflows": "Work with me on images using image-studio, following this guide.",
}


def guide_text(name: str) -> str:
    if name not in GUIDES:
        raise ValueError(f"No guide called {name}. Guides: {', '.join(GUIDES)}.")
    return (GUIDES_DIR / f"{name}.md").read_text(encoding="utf-8")


@mcp.tool()
async def guide(name: Annotated[Literal["setup", "check", "workflows"], Field(
        description="setup: a new person, or no Replicate token. check: something fails, or questions about updates. "
                    "workflows: the order of work in a round of images.")]) -> str:
    """The step-by-step guide for setting up image-studio, checking it, or running a round of image work. Read it
    and follow it with the person."""
    return guide_text(name)


def _register_prompt(name: str, title: str, description: str) -> None:
    @mcp.prompt(name=name, title=title, description=description)
    def _prompt() -> str:
        return f"{PROMPT_LEADS[name]}\n\n{guide_text(name)}"


for _name, (_title, _description) in GUIDES.items():
    _register_prompt(_name, _title, _description)


def version() -> str:
    """image-studio's version, from pyproject.toml (the single source; the extension manifest must match it)."""
    import tomllib
    try:
        return tomllib.loads((CODE_ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]["version"]
    except Exception:
        return "unknown"


DOWNLOAD_URL = "https://github.com/ijpatter1/image-studio/releases/latest/download/image-studio.mcpb"
_latest: dict = {}  # the latest release, looked up once per server start


def _version_key(v: str) -> tuple:
    return tuple(int(x) for x in re.findall(r"\d+", v)[:3])


async def update_status(current: str) -> dict:
    """Whether a newer release exists, from GitHub's latest-release API. Never raises: a lookup that fails
    says so, and the server works the same either way."""
    if "tag" not in _latest:
        try:
            async with httpx.AsyncClient(timeout=8, follow_redirects=True) as c:
                r = await c.get(RELEASES_URL, headers={"Accept": "application/vnd.github+json",
                                                        "User-Agent": "image-studio"})
            r.raise_for_status()
            d = r.json()
            _latest.update(tag=str(d.get("tag_name") or ""), notes=str(d.get("body") or "")[:1500],
                           page=str(d.get("html_url") or ""))
        except (httpx.HTTPError, ValueError) as e:
            return {"status": f"could not check for a newer version ({type(e).__name__}); the releases are at "
                              "https://github.com/ijpatter1/image-studio/releases"}
    latest = _latest["tag"].lstrip("v")
    try:
        newer = _version_key(latest) > _version_key(current)
    except ValueError:
        newer = False
    if not newer:
        return {"status": f"up to date ({current} is the latest release)", "latest": latest}
    return {"status": "update available", "installed": current, "latest": latest, "whats_new": _latest["notes"],
            "how_to_update": (f"Tell the person version {latest} is out and what it changes (whats_new). To update: "
                              f"download {DOWNLOAD_URL}, double-click it (or right-click it, then Open With, then "
                              "Claude), confirm the update in Claude desktop, paste the Replicate token again if it "
                              "asks, then start a new chat.")}


def _direct_routes() -> dict:
    """Each direct provider, whether it is on, and the models it serves (the rest run on Replicate)."""
    from .adapters import DIRECT, direct_enabled
    known = models.load_models()
    out = {}
    for name, a in DIRECT.items():
        served = [k for k, m in known.items() if name in m.direct and not m.is_deprecated]
        state = "switched off (DIRECT_ROUTES)" if not direct_enabled() else a.missing() if not a.configured() else "on"
        out[name] = {"state": state, "models": served,
                     "note": "Runs fall back to Replicate when this route is off or refuses a request."}
    return out


@mcp.tool()
async def studio_info() -> str:
    """image-studio's version and whether a newer one is out (`update`), whether the Replicate token works (and
    the account it belongs to), and where one-off images, the shared library and image-studio's own state are
    kept. Free: it bills nothing. When `update` says an update is available, tell the person."""
    info = {"version": version(), "update": await update_status(version()), "one_offs": f"{OUTPUT_DIR}/<date>/", "library": str(LIBRARY_DIR),
            "state": str(STATE_DIR), "daily_limits": {"images": DAILY_MAX_IMAGES, "cost_usd": DAILY_MAX_COST},
            "spend_today": store.spend_today(), "token_from": TOKEN_SOURCE if TOKEN else None,
            "spend_note": ("image-studio's own estimate from published prices; models without a price and free runs "
                           "are not counted. Replicate's API reports no balance or charges: the real figures are at "
                           f"{models.BILLING_PAGE}"),
            "free_trial_models": {k: m.label for k, m in models.load_models().items()
                                  if m.free_trial and not m.is_deprecated},
            "direct_routes": _direct_routes()}
    if not TOKEN:
        info["replicate"] = ("no token set: if the person has no Replicate account yet, read guide('setup'), which "
                             "walks them through it; the token goes in Claude desktop under Settings, then Plugins, "
                             "then image-studio's Settings")
        return _text(info)
    try:
        async with httpx.AsyncClient(timeout=20) as c:
            r = await c.get(f"{API}/account", headers=headers())
        if r.status_code == 401:
            info["replicate"] = ("Replicate rejected the token (401): paste it again in Claude desktop under Settings, "
                                 "then Plugins, then image-studio")
        elif r.status_code >= 400:
            info["replicate"] = f"Replicate answered with an error ({r.status_code}): {r.text[:200]}"
        else:
            info["replicate"] = f"ok, account {r.json().get('username')}"
    except httpx.HTTPError as e:
        info["replicate"] = f"could not reach Replicate ({type(e).__name__}): check the Mac is online"
    return _text(info)


@mcp.tool()
async def list_projects() -> str:
    """Registered projects and their settings, plus any project or subject files that could not be read."""
    def run():
        problems: list[str] = []
        found = projects.all_projects(problems)
        known = models.load_models()
        by_slug = {x.slug: x for x in known.values()}
        out = []
        for p in found.values():
            s = p.summary()
            subj = library.find_subjects(p.root, problems)
            missing = [x for x in p.subjects if x not in subj]
            if missing:
                s["problems"] = (s.get("problems") or []) + [f"subjects not found: {', '.join(missing)}"]
            for key in (p.default_model, p.default_upscaler):
                dm = known.get(key) or by_slug.get(key)
                if dm and dm.is_deprecated:
                    s["problems"] = (s.get("problems") or []) + [models.deprecation_warning(dm, "project").replace(
                        "default_model", "default_upscaler" if dm.is_upscaler else "default_model")]
            out.append(s)
        library.find_subjects(None, problems)
        return _text({"projects": out, "problems": list(dict.fromkeys(problems)) or None,
                      "spend_today": store.spend_today()})
    return await asyncio.to_thread(run)


@mcp.tool()
async def create_project(
    folder: Annotated[str, Field(description="Folder for the project, under your home folder.")],
    name: str,
    description: str = "",
    subjects: list[str] = [],
    slots: Annotated[list[str], Field(description="Optional slots such as ['01-hero', '02-detail'].")] = [],
    default_model: Annotated[str | None, Field(description="Model key; defaults to the server's default model.")] = None,
    output_dir: Annotated[str, Field(description="Where outputs go: relative to the project, or a folder under home.")] = "out",
    rubric_profile: Annotated[Profile, Field(description="Default review rubric for the project.")] = "general",
) -> str:
    """Create a project folder with project.toml, brief files, refs/ and specs/ folders, and register it."""
    def run():
        m = models.get_model(default_model, DEFAULT_MODEL)
        p, existed = projects.create_project(folder, name, description, subjects, slots, m.key, output_dir, rubric_profile)
        out = p.summary()
        dep = models.deprecation_warning(m, "project")
        if dep and not existed:
            out["warning"] = dep
        if existed:
            out["note"] = "A project.toml already existed here; it was registered as is and not changed."
        missing = [s for s in p.subjects if s not in library.find_subjects(p.root)]
        if missing:
            out["next"] = f"create the subjects {', '.join(missing)} with create_subject"
        return _text(out)
    return await asyncio.to_thread(run)


@mcp.tool()
async def register_project(folder: str) -> str:
    """Register an existing folder that has a project.toml."""
    def run():
        root = user_path(folder)
        if not (root / "project.toml").exists():
            raise ValueError(f"No project.toml in {root}.")
        p = projects.load_project(root)  # refuses an invalid file before registering it
        projects.check_name_free(p.name, root)
        store.register_project(root)
        return _text(p.summary())
    return await asyncio.to_thread(run)


@mcp.tool()
async def unregister_project(
    project: Annotated[str, Field(description="Project name or folder.")],
) -> str:
    """Stop listing a project. Its folder and files are left exactly as they are."""
    folder = await asyncio.to_thread(projects.unregister, project)
    return f"Unregistered {folder}. Nothing was deleted."


@mcp.tool()
async def create_subject(
    name: Annotated[str, Field(description="Folder-safe name, e.g. 'rex' or 'blue-mug'.")],
    display_name: str,
    kind: Annotated[str, Field(description="What it is, e.g. 'dog', 'product', 'person (consented)'.")] = "",
    project: Annotated[str | None, Field(description="Keep the subject inside this project; omit for the shared library so every project can use it.")] = None,
    default_license: Annotated[str, Field(description="License recorded for new photos, e.g. 'own photo'.")] = "",
) -> str:
    """Create a subject folder (photos/, identity.md, subject.toml)."""
    def run():
        where = projects.get_project(project).root / "subjects" if project else LIBRARY_DIR / "subjects"
        s, existed = library.create_subject(name, display_name, kind, where, default_license)
        out = {"subject": s.name, "folder": str(s.root),
               "next": "add photos with import_images, write identity.md from current photos (write_text "
                       "file='identity'), then set_subject_info with sets and identity_verified"}
        if existed:
            out["note"] = "This subject already existed; its settings were not changed."
        return _text(out)
    return await asyncio.to_thread(run)


@mcp.tool()
async def set_subject_info(
    subject: str,
    project: str | None = None,
    display_name: str | None = None,
    kind: str | None = None,
    default_license: str | None = None,
    sets: Annotated[dict[str, list[str]] | None, Field(description="Named photo sets, e.g. {'core': ['face-front', 'body-side']}; replaces all sets.")] = None,
    default_set: str | None = None,
    identity_verified: Annotated[str | None, Field(description="Who checked identity.md against current photos, e.g. 'Ian 2026-10-23'. Empty to clear.")] = None,
) -> str:
    """Change a subject's settings: name, kind, default license, photo sets, and whether its description was checked."""
    def run():
        subj = library.find_subjects(projects.get_project(project).root)
        if subject not in subj:
            raise ValueError(f"No subject '{subject}'. Subjects: {', '.join(subj) or 'none'}.")
        s = subj[subject]
        if sets is not None:
            rows, _, _, _ = library.sync(s.collection())
            bad = [f"{k}:{x}" for k, xs in sets.items() for x in xs if x not in rows]
            if bad or not all(library.STEM.match(k) for k in sets):  # set names; the photo ids in them may start with "_"
                raise ValueError(f"Unknown photo ids or bad set names: {', '.join(bad) or ', '.join(sets)}. "
                                 f"Photos: {', '.join(rows)}.")
            s.sets = sets
        if default_set is not None:
            if default_set and default_set not in s.sets:
                raise ValueError(f"No set '{default_set}'. Sets: {', '.join(s.sets) or 'none'}.")
            s.default_set = default_set
        for attr, value in (("display_name", display_name), ("kind", kind), ("default_license", default_license),
                            ("identity_verified", identity_verified)):
            if value is not None:
                setattr(s, attr, value)
        s.save()
        return _text({"subject": s.name, **s.config()})
    return await asyncio.to_thread(run)


@mcp.tool()
async def import_images(
    paths: Annotated[list[str], Field(description="Image files under your home folder or /Volumes (JPEG, PNG, HEIC, TIFF, WebP, SVG). Camera raw files must be developed and exported first.")],
    to_role_folder: Annotated[str, Field(description="Role folder name: bases, props, backgrounds, styles, other, inspiration, or a project's extra folder. Ignored for subjects.")] = "other",
    project: str | None = None,
    subject: Annotated[str | None, Field(description="Import as photos of this subject instead.")] = None,
) -> str:
    """Copy images into a project's or the shared library's reference folders, or into a subject's photos."""
    def run():
        p = projects.get_project(project)
        if subject:
            subj = library.find_subjects(p.root)
            if subject not in subj:
                raise ValueError(f"No subject '{subject}'. Subjects: {', '.join(subj) or 'none'}.")
            dest = subj[subject].root / "photos"
        else:
            allowed = {**library.ROLE_FOLDERS, **p.role_folders}
            if to_role_folder not in allowed:
                raise ValueError(f"Role folders: {', '.join(allowed)}.")
            dest = (p.root / "refs" if p.root else LIBRARY_DIR / "refs") / to_role_folder
        dest.mkdir(parents=True, exist_ok=True)
        coll = (subj[subject].collection() if subject else
                (p.collection() or library.library_collection()))
        taken = {library.stem_id(f) for folder in coll.folders for f in (coll.root / folder).rglob("*") if f.is_file()}
        copied, refused = [], []
        for raw in paths:
            try:
                src = user_path(raw, allow_volumes=True)
                image_size(src)
            except Exception as e:
                refused.append(f"{raw}: {e}")
                continue
            name = src.name
            if jobs.OUTPUT_ID.match(src.stem):  # a generated image keeps a distinct id as a reference
                name = f"{src.stem}-ref{src.suffix}"
            target = dest / name
            i = 2
            while target.exists() or library.stem_id(target) in taken:
                target = dest / f"{Path(name).stem}-{i}{src.suffix}"
                i += 1
            taken.add(library.stem_id(target))
            shutil.copy2(src, target)
            copied.append(str(target))
        return _text({"copied": copied, "refused": refused or None,
                      "next": "call list_refs to see their ids, then set_ref_info for license, item rights and notes"})
    return await asyncio.to_thread(run)


@mcp.tool()
async def list_refs(
    project: str | None = None,
    subject: Annotated[str | None, Field(description="List a subject's photos instead.")] = None,
    role: Literal["all", "base", "subject", "layout", "style", "prop", "background", "other", "inspiration"] = "all",
    show: Annotated[bool, Field(description="Also return a numbered contact sheet (first 24).")] = False,
) -> list:
    """List reference images with ids, roles, license, item rights and notes. New files are added to the manifest."""
    def run():
        p = projects.get_project(project)
        problems: list[str] = []
        subj = library.find_subjects(p.root, problems)
        if subject:
            if subject not in subj:
                raise ValueError(f"No subject '{subject}'. Subjects: {', '.join(subj) or 'none'}.")
            cols = [(subject + "/", subj[subject].collection())]
        else:
            cols = [("", c) for c in [p.collection()] if c] + [("lib:", library.library_collection())]
        rows_out, added = [], []
        for prefix, c in cols:
            rows, new, probs, _ = library.sync(c)
            problems += probs
            added += [prefix + a for a in new]
            for r in rows.values():
                if role == "all" or r["role"] == role:
                    rows_out.append({"id": prefix + r["id"], "role": r["role"], "license": r.get("license"),
                                     "item_rights": r.get("item_rights") or None, "notes": r.get("notes") or None,
                                     "notes_verified": r.get("notes_verified") or None,
                                     "size": f"{r.get('width')}x{r.get('height')}", "missing": bool(r.get("missing")),
                                     "_path": c.root / r["file"]})
        text = {"count": len(rows_out), "new": added or None, "problems": problems or None,
                "subjects": {k: {"display_name": v.display_name, "kind": v.kind, "sets": v.sets,
                                 "identity_verified": v.identity_verified or None} for k, v in subj.items()},
                "refs": [{"label": str(i), **{k: v for k, v in r.items() if k != "_path"}} for i, r in enumerate(rows_out, 1)]}
        out: list = [_text(text)]
        if show and rows_out:
            sheet = contact_sheet([(str(i), r["_path"]) for i, r in enumerate(rows_out[:24], 1) if not r["missing"]])
            if sheet:
                out.append(sheet)
        return out
    return await asyncio.to_thread(run)


@mcp.tool()
async def set_ref_info(
    id: Annotated[str, Field(description="Reference id (stem, lib:stem or subject/stem).")],
    project: str | None = None,
    license: Annotated[str | None, Field(description="Rights to the photo itself, e.g. 'own photo', 'Shutterstock Enhanced #123'.")] = None,
    item_rights: Annotated[str | None, Field(description="Rights to what the photo shows, e.g. 'own item', 'friend's item, permission given', 'designer product'.")] = None,
    notes: Annotated[str | None, Field(description="Short description used in prompts. Check it against the photo.")] = None,
    notes_verified: Annotated[str | None, Field(description="Who checked the note against the photo, e.g. 'Ian 2026-10-23'. Empty to clear.")] = None,
) -> str:
    """Record license, item rights and notes for a reference. Changing a note clears its verified mark."""
    def run():
        p = projects.get_project(project)
        nv = notes_verified
        if "/" in id:
            name, stem = id.split("/", 1)
            subj = library.find_subjects(p.root)
            if name not in subj:
                raise ValueError(f"No subject '{name}'.")
            c = subj[name].collection()
        elif id.startswith("lib:"):
            c, stem = library.library_collection(), id[4:]
        else:
            c, stem = p.collection() or library.library_collection(), id
        if notes is not None and nv is None:
            nv = ""
        return _text(library.update_row(c, stem, license=license, item_rights=item_rights, notes=notes,
                                        notes_verified=nv))
    return await asyncio.to_thread(run)


@mcp.tool()
async def read_text(
    file: Annotated[str, Field(description="A project file under brief/, review/ or specs/ (e.g. specs/01-jan.md), or 'identity' for a subject.")],
    project: str | None = None,
    subject: str | None = None,
) -> str:
    """Read a project brief, rubric or spec sheet, or a subject's identity description."""
    def run():
        path = _text_path(file, project, subject)
        if not path.exists():
            if subject:
                raise ValueError(f"{subject} has no identity.md yet.")
            root = projects.get_project(project).root
            have = sorted(str(f.relative_to(root)) for d in projects.SPEC_DIRS for f in (root / d).rglob("*")
                          if f.suffix in (".md", ".txt")) if root else []
            raise ValueError(f"No file {file}. Files: {', '.join(have) or 'none'}.")
        return path.read_text(encoding="utf-8")
    return await asyncio.to_thread(run)


@mcp.tool()
async def write_text(
    file: Annotated[str, Field(description="A project file under brief/, review/ or specs/ (.md or .txt), or 'identity' for a subject.")],
    content: str,
    project: str | None = None,
    subject: str | None = None,
) -> str:
    """Replace a project brief, rubric or spec sheet, or a subject's identity description. The old version is kept.
    Rewriting an identity clears its verified mark until someone checks it against current photos."""
    def run():
        path = _text_path(file, project, subject)
        if path.exists():
            store.atomic_write(STATE_DIR / "history" / f"{path.parent.name}-{path.name}-{int(time.time())}",
                               path.read_bytes())
        store.atomic_write(path, content.rstrip() + "\n")
        msg = f"Saved {path} ({len(content)} characters)."
        if subject:
            s = library.find_subjects(projects.get_project(project).root)[subject]
            if s.identity_verified:
                s.identity_verified = ""
                s.save()
                msg += " Its verified mark was cleared; record a new check with set_subject_info."
        return msg
    return await asyncio.to_thread(run)


def _text_path(file: str, project: str | None, subject: str | None) -> Path:
    p = projects.get_project(project)
    if subject:
        subj = library.find_subjects(p.root)
        if subject not in subj:
            raise ValueError(f"No subject '{subject}'.")
        return subj[subject].root / "identity.md"
    if not p.root:
        raise ValueError("Pass a project (or a subject) to read or write text files.")
    rel = Path(file)
    if rel.is_absolute() or ".." in rel.parts or not file.startswith(projects.SPEC_DIRS) or rel.suffix not in (".md", ".txt"):
        raise ValueError("Files must be .md or .txt under brief/, review/ or specs/ in the project.")
    full = (p.root / rel).resolve()
    if not full.is_relative_to(p.root.resolve()):
        raise ValueError(f"{file} leads outside the project folder (a symlink?); refused.")
    return full


def self_check() -> int:
    """Used by setup.sh: confirm the token works (exit 1 if not) and every model entry matches its live schema
    (exit 2 if one does not; the other models still work)."""
    try:
        with httpx.Client(timeout=30) as c:
            acct = c.get(f"{API}/account", headers=headers())
            if acct.status_code == 401:
                print("Check failed: Replicate rejected the token (401). Run ./setup.sh --new-token.")
                return 1
            acct.raise_for_status()
        print(f"Replicate account: {acct.json().get('username')}")
        result = asyncio.run(_check_models())
        for item in result:
            print(f"  {item['model']:<16} {item['check']}")
        print(f"State: {STATE_DIR}\nOne-offs: {OUTPUT_DIR}/<date>/\nLibrary: {LIBRARY_DIR}")
        bad = [i["model"] for i in result if i["check"] != "ok"]
        if bad:
            print(f"Problems with: {', '.join(bad)}. Those models will refuse requests until models.toml is fixed.")
            return 2
        return 0
    except Exception as e:
        print(f"Check failed: {e}")
        return 1


def main() -> None:
    if "--check" in sys.argv:
        sys.exit(self_check())
    mcp.run()


if __name__ == "__main__":
    main()
