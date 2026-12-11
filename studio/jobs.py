"""Jobs: submit predictions, follow them in the background, save outputs with their records.

Life of a job (status in jobs.json):
  uploading   recorded before anything is uploaded, so a retried tool call can find it
  submitting  inputs uploaded; predictions being created (each create attempt is recorded first)
  running     at least one prediction exists; followed in the background until every prediction ends
  saved       every requested image saved
  partial     some saved, some failed, expired or were never created
  failed      nothing saved
Each prediction has its own status under prediction_status, and its images are saved as soon as it succeeds.
"""

from __future__ import annotations

import asyncio
import hashlib
import io
import json
import os
import re
import secrets
import string
import time
from datetime import datetime, timedelta
from pathlib import Path

from PIL import Image as PILImage

from . import store
from . import faults
from .config import CREATE_TIMEOUT, JOB_LIFETIME_MINUTES, OUTPUT_DIR, POLL_SECONDS, RETRY_BASE, STALE_MINUTES, log
from .images import difference
from . import adapters
from .adapters import REPLICATE, NetworkDown, Permanent, client, fetch_output, output_urls

OUTPUT_ID = re.compile(r"^[a-z0-9][a-z0-9_-]*_\d{8}-\d{6}_(gen|edit|pix|ext|up|crop|trace|svg)_[a-z0-9]{8}_\d{1,2}$")
TERMINAL = ("saved", "failed", "canceled", "aborted", "expired")
FINISHED = ("succeeded", "failed", "canceled", "aborted")  # Replicate statuses that end a prediction
HEARTBEAT_SECONDS = min(60.0, STALE_MINUTES * 60 / 4)
TASKS: dict[str, asyncio.Task] = {}
SUBMITS: dict[str, asyncio.Task] = {}


class JobPaused(Exception):
    """Polling stopped; the job is still collectable with check_job."""


class DuplicateJob(ValueError):
    pass


def new_job_id() -> str:
    return "".join(secrets.choice(string.ascii_lowercase + string.digits) for _ in range(8))


def sidecar(png: Path) -> Path:
    return png.with_suffix(".json")


# ---------------------------------------------------------------- finding outputs

def output_roots() -> list[Path]:
    from .projects import all_projects
    return [OUTPUT_DIR] + [p.output_dir for p in all_projects().values()]


def rebuild_index() -> None:
    found = {}
    for root in output_roots():
        if not root.exists():
            continue
        for js in root.rglob("*.json"):
            if OUTPUT_ID.match(js.stem) and js.with_suffix(".png").exists() and "_selects" not in js.parts:
                recorded = store.load_json(js, {}).get("file")
                here = js.with_suffix(".png")
                if recorded and Path(recorded).exists() and not os.path.samefile(recorded, here):
                    continue  # a copy; the original is still where its record says
                found[js.stem] = str(js.with_suffix(".png"))
    store.index_add(found)


def find_output(output_id: str) -> Path | None:
    if not OUTPUT_ID.match(output_id or ""):
        return None
    for attempt in range(2):
        raw = store.index().get(output_id)
        if raw:
            p = Path(raw).resolve()
            if (p.is_file() and sidecar(p).is_file() and p.stem == output_id
                    and any(p.is_relative_to(r) for r in output_roots())):
                return p
        if attempt == 0:
            rebuild_index()
    return None


def read_record(output_id: str) -> tuple[Path, dict]:
    p = find_output(output_id)
    if not p:
        raise ValueError(f"No output with id '{output_id}'. Call list_outputs.")
    return p, store.load_json(sidecar(p), {})


def write_record(png: Path, record: dict) -> None:
    store.atomic_write(sidecar(png), json.dumps(record, indent=2, ensure_ascii=False, default=str))


# ---------------------------------------------------------------- submitting

UNCERTAIN = "may have been created"


def fingerprint(slug: str, runs: list[dict], inputs: list) -> str:
    data = {"slug": slug, "runs": runs, "inputs": [(role, ref.id, str(ref.path)) for role, ref in inputs]}
    return hashlib.sha256(json.dumps(data, sort_keys=True, default=str).encode()).hexdigest()[:16]


def _unanswered(job: dict) -> bool:
    """A create request of this job may have made a prediction that the job never recorded."""
    return any(not a.get("prediction") and (a.get("uncertain") or not a.get("error")) for a in job.get("attempts", []))


def new_job(spec: dict, repeat: bool) -> str:
    """Record the job before any upload, refusing an identical request that is still in flight or whose
    create request got no answer within the hour (it may exist on Replicate)."""
    fp = fingerprint(spec["model"].slug, spec["runs"], spec["inputs"] + ([("mask", spec["mask"])] if spec.get("mask") else []))
    with store.locked("new-job"):
        if not repeat:
            hour = store.now() - timedelta(minutes=JOB_LIFETIME_MINUTES)
            for jid, j in store.jobs().items():
                if j.get("fingerprint") != fp:
                    continue
                young = store.parse_time(j.get("created_at")) > hour
                if j.get("status") in store.ACTIVE and (not _stale(j) or (j.get("predictions") and young)):
                    raise DuplicateJob(f"An identical request is already job {jid} ({j.get('status')}). Collect it "
                                       "with check_job, or pass repeat=true to run it again and pay twice.")
                if _unanswered(j) and store.parse_time(j.get("created_at")) > hour:
                    raise DuplicateJob(f"An identical request, job {jid}, sent a create request that got no answer, so "
                                       "it may already be running on Replicate. Call check_job() to look for it and "
                                       "collect_prediction to attach it; pass repeat=true only to pay for a new one.")
        job_id = new_job_id()
        created = datetime.now()
        per = int(spec["runs"][0].get(spec["model"].count_field, 1)) if spec["model"].count_field else 1
        store.update_job(job_id, status="uploading", created_at=store.now().isoformat(),
                         created_local=created.strftime("%Y%m%d-%H%M%S"), kind=spec["kind"],
                         project=spec["record"]["project"], project_root=spec["record"].get("project_root"),
                         slot=spec["record"].get("slot"), label=spec["record"].get("label"),
                         folder=str(spec["folder"]), scope=spec["scope"], fingerprint=fp, model=spec["model"].slug,
                         runs=len(spec["runs"]), per_prediction=per, predictions=[], attempts=[], outputs=[],
                         prompt=spec["record"].get("prompt"),
                         estimated_cost=spec["record"].get("estimated_cost"), submitted=False)
    faults.point("after_new_job")
    return job_id


async def _heartbeat(job_id: str) -> None:
    while True:
        await asyncio.sleep(HEARTBEAT_SECONDS)
        await asyncio.to_thread(store.update_job, job_id)


async def submit(job_id: str, spec: dict) -> str:
    """Check the request against the model's live schema, upload inputs, create the predictions one by one
    (each attempt recorded first), then follow them."""
    beat = asyncio.get_running_loop().create_task(_heartbeat(job_id))
    try:
        return await _submit(job_id, spec)
    finally:
        beat.cancel()


async def _submit(job_id: str, spec: dict) -> str:
    from . import models  # imported here to keep module start-up light
    m = spec["model"]
    try:
        schema = await models.schema_for(m)
        probe = dict(spec["runs"][0])
        if spec["inputs"]:
            fake = [f"https://replicate.delivery/x/{i}.png" for i in range(len(spec["inputs"]))]
            probe[m.images_field] = fake if m.images_kind == "list" else fake[0]
        only = {}
        for run in spec["runs"]:
            for name, keys in models.direct_only(m, run, schema).items():
                only.setdefault(name, {}).update(keys)
        skip = {k for keys in only.values() for k in keys} | {k for k in probe if k.startswith("_")}
        models.check_against_schema(m, {k: v for k, v in probe.items() if k not in skip}, schema)
        uploads = []
        async with client() as c:
            adapter, route_note = await adapters.route(c, m, spec["runs"], only)
            for _, ref in spec["inputs"]:
                exact = bool(spec.get("exact"))  # an upscaler's source goes at its own size
                uploads.append(await adapter.upload(c, ref.path, full_size=ref.kind == "output" or exact,
                                            inline=m.images_inline,
                                            background=spec.get("background", "#FFFFFF"),
                                            min_side=0 if exact else m.input_min_side,
                                            max_mp=0 if exact else m.input_max_mp,
                                            exact=exact, max_bytes=m.input_max_bytes))
                faults.point("after_upload")
            mask = None
            if spec.get("mask") is not None:  # sized to the source exactly as it was sent, black and white, PNG
                from .images import prepare_mask
                ref = spec["mask"]
                data = await asyncio.to_thread(prepare_mask, ref.path, tuple(uploads[0]["sent_size"]))
                digest = store.sha256_bytes(data)
                mask = {"id": ref.id, "file": str(ref.path), "sent_sha256": digest,
                        "url": await adapter.store_input(c, data, "mask.png", "image/png", digest)}
        originals = await asyncio.to_thread(lambda: [store.sha256_file(ref.path) for _, ref in spec["inputs"]])
    except Exception as e:
        await asyncio.to_thread(store.update_job, job_id, status="failed", submitted=True,
                                error=f"before any prediction was created: {e}")
        raise
    job = await asyncio.to_thread(lambda: store.jobs()[job_id])
    record = {
        **spec["record"],
        "job_id": job_id,
        "created_local": job["created_local"],
        "created_at": job["created_at"],
        "model": {"key": m.key, "slug": m.slug},
        "route": {"provider": adapter.name, "provider_model": adapter.entry(m).get("model"), "note": route_note},
        **({"mask": {k: v for k, v in mask.items() if k != "url"}} if mask else {}),
        "model_inputs": {k: v for k, v in spec["runs"][0].items() if k not in ("prompt", m.byok_field)},
        "inputs": [
            {"n": n, "role": role, "id": ref.id, "kind": ref.kind, "file": str(ref.path), "subject": ref.subject,
             "shows": ref.shows, "license": ref.license, "item_rights": ref.item_rights, "notes": ref.notes,
             "notes_verified": ref.notes_verified, "original_sha256": orig,
             **{k: u[k] for k in ("sent_sha256", "sent_size", "sent_format")}}
            for n, ((role, ref), u, orig) in enumerate(zip(spec["inputs"], uploads, originals), 1)
        ],
    }

    def to_submitting() -> None:
        # another server process may have given up on this job while the uploads were slow
        with store.locked("new-job"):
            current = store.jobs().get(job_id, {})
            if current.get("status") != "uploading":
                raise RuntimeError(f"Job {job_id} was marked {current.get('status')} by another server process "
                                   "while uploading; nothing was created. Run the request again.")
            store.update_job(job_id, status="submitting", record=record, input_urls=[u["url"] for u in uploads],
                             provider=adapter.name, route_note=route_note)

    await asyncio.to_thread(to_submitting)
    urls = [u["url"] for u in uploads]
    created = 0
    cost_each = (spec["record"].get("estimated_cost") or 0) / max(1, len(spec["runs"]))
    try:
        async with client() as c:
            for i, run_input in enumerate(spec["runs"]):
                model_input = dict(run_input)
                if urls:
                    model_input[m.images_field] = urls if m.images_kind == "list" else urls[0]
                if mask:
                    model_input["_mask"] = mask["url"]
                await asyncio.to_thread(store.update_job, job_id,
                                        append={"attempts": {"run": i, "slug": m.slug, "at": store.now().isoformat()}})
                faults.point("before_create")
                try:
                    pred = await adapter.create(c, m, model_input, fallback=not only)
                    faults.point("after_create")
                except Exception as e:
                    uncertain = UNCERTAIN in str(e)
                    await asyncio.to_thread(store.update_job, job_id,
                                            attempt_update=(i, {"error": str(e)[:300], "uncertain": uncertain}))
                    raise
                created += 1
                await asyncio.to_thread(_record_prediction, job_id, i, pred["id"])
                await asyncio.to_thread(store.add_spend, int(job["per_prediction"]),
                                        cost_each if spec["record"].get("estimated_cost") is not None else None)
    except Exception as e:
        if not created:
            await asyncio.to_thread(store.update_job, job_id, status="failed", submitted=True, error=str(e))
            raise
        await asyncio.to_thread(store.update_job, job_id, submitted=True,
                                error=f"only {created} of {len(spec['runs'])} predictions were created: {e}")
        start(job_id)
        raise RuntimeError(f"Job {job_id}: only {created} of {len(spec['runs'])} predictions were created ({e}). "
                           "Those will still be saved; collect them with check_job.") from e
    await asyncio.to_thread(store.update_job, job_id, status="running", submitted=True)
    start(job_id)
    return job_id


def _record_prediction(job_id: str, attempt: int, pid: str) -> None:
    with store.locked("new-job"):  # the lock collect_prediction takes, so an id is never listed twice
        job = store.jobs().get(job_id, {})
        if pid in job.get("predictions", []):
            store.update_job(job_id, status="running", attempt_update=(attempt, {"prediction": pid}))
        else:
            store.update_job(job_id, status="running", append={"predictions": pid},
                             attempt_update=(attempt, {"prediction": pid}))


def _has_pending(job: dict) -> bool:
    ps = job.get("prediction_status") or {}
    return any(ps.get(p, {}).get("status") not in TERMINAL for p in job.get("predictions", []))


def start(job_id: str) -> asyncio.Task:
    current = TASKS.get(job_id)
    if current and not current.done():
        return current
    task = asyncio.get_running_loop().create_task(run(job_id))
    TASKS[job_id] = task
    token = store.keep_awake.start()

    def done(t: asyncio.Task) -> None:
        store.keep_awake.stop(token)
        if not t.cancelled() and t.exception():
            log.warning("job %s stopped: %s", job_id, t.exception())

    task.add_done_callback(done)
    return task


def _stale(job: dict) -> bool:
    return store.parse_time(job.get("updated_at") or job.get("created_at")) < store.now() - timedelta(minutes=STALE_MINUTES)


def ensure(job_id: str) -> asyncio.Task | None:
    """The live task for a job, restarting it if it stopped on the network, a pause or a server restart."""
    task = TASKS.get(job_id) or SUBMITS.get(job_id)
    if task and not task.done():
        return task
    job = store.jobs().get(job_id, {})
    status = job.get("status")
    if task and not task.cancelled() and not task.exception() and not (status in store.ACTIVE and _has_pending(job)):
        return task
    if status in ("uploading", "submitting") and not job.get("predictions"):
        if _stale(job):
            interrupted(job_id)
        return None
    if status in ("running", "submitting") and job.get("record") and job.get("predictions"):
        if not job.get("submitted"):
            if not _stale(job):
                return None  # another server process may still be creating predictions
            store.update_job(job_id, submitted=True, error=f"the server stopped after creating "
                             f"{len(job['predictions'])} of {job.get('runs')} predictions; the rest were not created")
        return start(job_id)
    return task


def interrupted(job_id: str) -> None:
    with store.locked("new-job"):  # the same lock submit takes before it moves on to creating predictions
        job = store.jobs().get(job_id, {})
        if job.get("status") not in ("uploading", "submitting") or job.get("predictions") or not _stale(job):
            return
        msg = "interrupted before any prediction was recorded"
        if _unanswered(job):
            msg += ("; a create request may have reached Replicate: check_job() lists matching predictions and "
                    "collect_prediction attaches one")
        store.update_job(job_id, status="failed", submitted=True, error=msg)


# ---------------------------------------------------------------- following

def _deadline(job: dict) -> datetime:
    return store.parse_time(job.get("created_at")) + timedelta(minutes=JOB_LIFETIME_MINUTES)


async def run(job_id: str) -> dict:
    """Follow every prediction of a job at once; save each as soon as it succeeds."""
    job = await asyncio.to_thread(lambda: store.jobs()[job_id])
    deadline = _deadline(job)
    per = int(job.get("per_prediction") or 1)

    def mark(pid: str, **fields) -> None:
        with store.locked(f"save-{job_id}"):  # never overwrite a final status, e.g. "saved" by another process
            if (store.jobs().get(job_id, {}).get("prediction_status") or {}).get(pid, {}).get("status") not in TERMINAL:
                store.update_job(job_id, prediction_updates={pid: fields})

    async def handle(c, idx: int, pid: str, pred: dict | None) -> None:
        if pred and pred.get("fallback"):  # a direct provider refused it and Replicate made it instead
            await asyncio.to_thread(store.update_job, job_id, fallback=f"{pred['fallback']}; Replicate made it instead")
        if pred is None:
            await asyncio.to_thread(mark, pid, status="expired",
                                    error="Replicate no longer has this prediction (it keeps them about an hour).")
            return
        if pred["status"] != "succeeded":
            await asyncio.to_thread(mark, pid, status=pred["status"], error=str(pred.get("error"))[:500])
            return
        if pred.get("data_removed"):
            await asyncio.to_thread(mark, pid, status="expired", error="Replicate removed the output files before they were saved.")
            return
        urls = output_urls(pred.get("output"))
        if not urls:
            await asyncio.to_thread(mark, pid, status="failed",
                                    error=f"succeeded but returned no image URLs: {str(pred.get('output'))[:200]}")
            return
        blobs = []
        for u in urls:
            try:
                blobs.append(await fetch_output(c, u))
            except Permanent as e:
                await asyncio.to_thread(mark, pid, status="failed", error=str(e))
                return
            # NetworkDown propagates: this prediction stays pending and is tried again on the next pass
        await asyncio.to_thread(save_prediction, job_id, idx, pred, blobs)

    last_beat = 0.0
    async with client() as c:
        while True:
            state = await asyncio.to_thread(lambda: store.jobs().get(job_id, {}))
            done_status = state.get("prediction_status") or {}
            pending = [(i, p) for i, p in enumerate(state.get("predictions", []))
                       if done_status.get(p, {}).get("status") not in TERMINAL]
            if not pending:
                result_now = await asyncio.to_thread(finish, job_id)
                if result_now["status"] in store.ACTIVE and await asyncio.to_thread(
                        lambda: _has_pending(store.jobs().get(job_id, {}))):
                    continue  # a prediction was attached meanwhile; follow it too
                return result_now
            if time.monotonic() - last_beat > HEARTBEAT_SECONDS:  # so an identical request is still seen as in flight
                last_beat = time.monotonic()
                await asyncio.to_thread(store.update_job, job_id)
            problems = []
            finished = []
            reasons: dict[str, str] = {}
            for idx, pid in pending:
                try:
                    pred = await adapters.for_prediction(pid).get(c, pid)
                    faults.point("after_poll")
                except NetworkDown as e:
                    problems.append(f"Replicate unreachable: {e}")
                    reasons[pid] = problems[-1]
                    continue
                except Exception as e:  # e.g. 401 after a token change: keep the job collectable, report it
                    problems.append(str(e)[:300])
                    reasons[pid] = problems[-1]
                    continue
                if pred is None or pred.get("status") in FINISHED:
                    finished.append(handle(c, idx, pid, pred))
            # downloads run side by side, so one slow or failing output never holds up another
            for outcome in await asyncio.gather(*finished, return_exceptions=True):
                if isinstance(outcome, NetworkDown):
                    problems.append(f"downloads failing: {outcome}")
                elif isinstance(outcome, BaseException):
                    problems.append(f"saving failed: {type(outcome).__name__}: {outcome}"[:300])
            if problems:
                log.warning("job %s: %s", job_id, "; ".join(problems))
                await asyncio.to_thread(store.update_job, job_id, last_problem=problems[0])
            elif state.get("last_problem") and store.now() <= deadline:
                await asyncio.to_thread(store.update_job, job_id, last_problem=None)
            if store.now() > deadline + timedelta(minutes=10):
                # Replicate has deleted the outputs by now; end the job with the reason
                for _, pid in pending:
                    reason = f"not collected before Replicate deleted it ({reasons.get(pid, 'still unfinished')})"
                    await asyncio.to_thread(mark, pid, status="expired", error=reason)
                continue
            if store.now() > deadline:
                msg = (f"past its deadline with {len(pending)} prediction(s) unfinished"
                       + (f" ({problems[0]})" if problems else ""))
                await asyncio.to_thread(store.update_job, job_id, last_problem=msg)
                raise JobPaused(f"Job {job_id} {msg}; call check_job again later.")
            await asyncio.sleep(POLL_SECONDS if not problems else min(30.0, max(POLL_SECONDS, RETRY_BASE * 8)))


def result(job_id: str) -> dict:
    job = store.jobs().get(job_id, {})
    problems = [f"{pid}: {s.get('status')} ({s.get('error')})" for pid, s in (job.get("prediction_status") or {}).items()
                if s.get("status") not in ("saved", None)]
    if job.get("error"):
        problems.insert(0, job["error"])
    out = {"job_id": job_id, "status": job.get("status"), "problems": problems or None,
           "outputs": [{"id": o, "path": find_output(o)} for o in job.get("outputs", [])]}
    if job.get("provider") and job["provider"] != "replicate":
        out["route"] = job["provider"] + (f" (fell back: {job['fallback']})" if job.get("fallback") else "")
    elif job.get("route_note"):
        out["route"] = job["route_note"]
    failed = [s for s in (job.get("prediction_status") or {}).values() if s.get("status") == "failed"]
    if failed:  # providers rarely say which input they rejected; the sizes sent are the first thing to check
        out["inputs_sent"] = [{"n": x.get("n"), "id": x.get("id"), "size": "x".join(map(str, x.get("sent_size") or []))}
                              for x in (job.get("record") or {}).get("inputs", [])] or None
    return out


def finish(job_id: str) -> dict:
    with store.locked(f"save-{job_id}"):
        job = store.jobs()[job_id]
        statuses = [(job.get("prediction_status") or {}).get(p, {}).get("status") for p in job.get("predictions", [])]
        if job.get("status") in ("running", "submitting") and all(s in TERMINAL for s in statuses):
            all_made = len(set(job.get("predictions", []))) >= int(job.get("runs") or 0)
            if statuses and all(s == "saved" for s in statuses) and all_made:
                status = "saved"
            elif any(s == "saved" for s in statuses):
                status = "partial"
            else:
                status = "failed"
            store.update_job(job_id, status=status, last_problem=None)
            log.info("job %s %s", job_id, status)
    return result(job_id)


def already_done(job_id: str) -> dict | None:
    job = store.jobs().get(job_id, {})
    if job.get("status") in ("saved", "partial", "failed"):
        return result(job_id)
    return None


def save_prediction(job_id: str, idx: int, pred: dict, blobs: list[bytes]) -> None:
    pid = pred["id"]
    # decode everything first, so an unreadable image leaves no half-saved prediction behind
    images, svgs = [], []
    for data in blobs:
        if data[:512].lstrip().startswith((b"<svg", b"<?xml")) and b"<svg" in data[:4096]:
            svgs.append(data)  # an editable SVG (layered SVG from a direct route), kept beside its PNG preview
            continue
        try:
            im = PILImage.open(io.BytesIO(data))
            im.load()
        except Exception as e:
            with store.locked(f"save-{job_id}"):
                store.update_job(job_id, prediction_updates={pid: {"status": "failed",
                                 "error": f"output is not a readable raster image ({e})"}})
            return
        if im.format != "PNG":  # masters are PNG; a PNG is never re-encoded (keeps its C2PA data)
            buf = io.BytesIO()
            im.save(buf, "PNG")
            data = buf.getvalue()
        images.append((data, im.width, im.height))
    if svgs and not images:
        with store.locked(f"save-{job_id}"):
            store.update_job(job_id, prediction_updates={pid: {"status": "failed",
                             "error": "output is not a readable raster image (an SVG with no PNG preview)"}})
        return
    with store.locked(f"save-{job_id}"):  # one writer per job across processes
        job = store.jobs()[job_id]
        if (job.get("prediction_status") or {}).get(pid, {}).get("status") == "saved":
            return
        rec, folder = job["record"], Path(job["folder"])
        per = int(job.get("per_prediction") or 1)
        used = {int(o.rsplit("_", 1)[1]) for o in job.get("outputs", [])}
        parent_file = rec.get("parent_file")
        saved, index = [], {}
        for k, (data, width, height) in enumerate(images):
            i = idx * per + k + 1
            while i in used:
                i += 1
            used.add(i)
            oid = f"{job['scope']}_{job['created_local']}_{rec['kind']}_{job_id}_{i}"
            png = folder / f"{oid}.png"
            store.atomic_write(png, data)
            faults.point("mid_save")
            record = {
                "id": oid, **rec, "file": str(png), "index": i, "of": int(job.get("runs") or 1) * per,
                "sha256": store.sha256_bytes(data), "width": width, "height": height,
                "picks": {"concept": False, "final": False}, "reviews": [], "note": "",
                "prediction": {"id": pid, "version": pred.get("version"), "metrics": pred.get("metrics"),
                               "created_at": pred.get("created_at"), "completed_at": pred.get("completed_at"),
                               **{k: pred[k] for k in ("provider", "provider_model", "replicate_id", "fallback")
                                  if pred.get(k)}},
            }
            if (rec.get("settings") or {}).get("output") == "layers":
                record["layer"] = {"n": k + 1, "of": len(images), "background": k == 0}
            elif len(images) > per:
                record["note"] = f"the model returned {len(images)} images where {per} were requested"
            if svgs and k == 0:  # the SVG belongs with the first image, its flattened preview
                for n, svg in enumerate(svgs, 1):  # same fields as the trace tool's SVGs
                    path = png.with_name(f"{oid}{'' if n == 1 else f'-{n}'}.svg")
                    store.atomic_write(path, svg)
                    if n == 1:
                        record.update(svg=str(path), svg_bytes=len(svg))
                    else:
                        record.setdefault("svg_more", []).append(str(path))
            if parent_file and Path(parent_file).exists():
                try:
                    from .images import image_size
                    pw, ph = image_size(Path(parent_file))
                    if abs((pw / ph) / (width / height) - 1) > 0.02:
                        raise ValueError("different shape")
                    stats, _ = difference(Path(parent_file), png)
                    record["change_from_parent"] = {"parent": rec.get("parent"), **stats}
                except Exception as e:  # pragma: no cover
                    log.warning("change measurement skipped: %s", e)
            if rec.get("fit"):
                record.update(fitted_copy(png, rec["fit"], width, height, rec.get("parent"), rec["model"]["key"]))
            write_record(png, record)
            index[oid] = str(png)
            saved.append({"id": oid, "path": png})
        store.index_add(index)
        log_path = folder.parent / "log.jsonl" if rec.get("project") != "one-off" else OUTPUT_DIR / "log.jsonl"
        with log_path.open("a", encoding="utf-8") as f:
            for s in saved:
                f.write(json.dumps({"id": s["id"], "file": str(s["path"]), "job_id": job_id, "kind": rec["kind"],
                                    "project": rec.get("project"), "slot": rec.get("slot"), "model": rec["model"]["key"],
                                    "parent": rec.get("parent"), "inputs": [x["id"] for x in rec["inputs"]],
                                    "created_at": rec["created_at"]}, ensure_ascii=False) + "\n")
        outputs = sorted(job.get("outputs", []) + [s["id"] for s in saved], key=lambda o: int(o.rsplit("_", 1)[1]))
        store.update_job(job_id, outputs=outputs,
                         prediction_updates={pid: {"status": "saved", "outputs": [s["id"] for s in saved]}})
    faults.point("after_save")
    log.info("saved %s outputs of %s for job %s", len(saved), pid, job_id)


def ai_note(parent: str | None, how: str) -> str:
    """The Description written into upscaled and fitted files, which carry no C2PA of their own."""
    return (f"AI-generated or AI-processed image (image-studio); upscaled by {how}" +
            (f" from {parent}" if parent else "") + ". The original output carries C2PA Content Credentials.")


def fitted_copy(png: Path, fit: dict, width: int, height: int, parent: str | None = None, how: str = "") -> dict:
    """For an upscale: the copy at exactly the asked size (a print size with its DPI), saved beside the output as
    <id>@<w>x<h>.png. Returns the record fields to add. An output smaller than the size gets no copy; a slightly
    different shape is trimmed evenly from the edges, never stretched, and the trim is recorded."""
    from .images import fit_exact
    w, h = (int(v) for v in fit["size"])
    if width < w or height < h:
        return {"fitted": None, "note": f"the model returned {width}x{height}, smaller than the {w}x{h} asked for; "
                                        "no fitted copy was made"}
    try:
        data, cropped = fit_exact(png, (w, h), fit.get("dpi"), fit.get("sharpen") or "none", ai_note(parent, how))
    except Exception as e:  # pragma: no cover
        log.warning("fitted copy skipped: %s", e)
        return {"fitted": None, "note": f"the fitted copy could not be made ({e})"}
    out = png.with_name(f"{png.stem}@{w}x{h}.png")
    store.atomic_write(out, data)
    fields = {"fitted": {"file": str(out), "size": [w, h], "dpi": fit.get("dpi"),
                         "sharpen": fit.get("sharpen") or "none", "for": fit.get("for"), "cropped_px": cropped,
                         "sha256": store.sha256_bytes(data)}}
    if max(cropped.values()) > 0.02 * max(w, h):
        fields["note"] = (f"the model returned {width}x{height}, a different shape from {w}x{h}; the fitted copy "
                          f"trims {cropped['width']} px across and {cropped['height']} px down from the edges")
    return fields


# ---------------------------------------------------------------- restart and recovery

def resume_all() -> None:
    cutoff = store.now() - timedelta(minutes=JOB_LIFETIME_MINUTES + 15)
    loop = asyncio.get_running_loop()
    for job_id, job in store.jobs().items():
        if store.parse_time(job.get("created_at")) < cutoff:
            if job.get("status") in store.ACTIVE:  # nothing was running it when Replicate deleted the outputs
                store.update_job(job_id, status="partial" if job.get("outputs") else "failed",
                                 error="the server was not running when Replicate deleted this job's outputs; "
                                       "images saved before then are kept")
            continue
        if job.get("status") in store.ACTIVE:
            log.info("checking %s (%s)", job_id, job.get("status"))
            if ensure(job_id) is None and job.get("status") in store.ACTIVE:
                # not stale yet: another process may own it; look again once it would count as stale
                loop.call_later(STALE_MINUTES * 60 + 5, ensure, job_id)


def _same_inputs(job: dict, pred: dict) -> bool:
    """Whether a prediction's inputs name an image this job uploaded (false when unknown)."""
    urls = job.get("input_urls") or []
    sent = json.dumps(pred.get("input") or {})
    return bool(urls) and any(u in sent for u in urls)


async def orphans() -> dict:
    """Predictions on Replicate that may belong to a create request whose answer never arrived: same model,
    created within three minutes after the attempt, the same prompt when the listing includes it. Each
    prediction is offered to one job only (the closest attempt in time)."""
    state = await asyncio.to_thread(store.jobs)
    known = {pid for j in state.values() for pid in j.get("predictions", [])}
    settled = store.now() - timedelta(seconds=CREATE_TIMEOUT + 30)
    attempts = [(jid, j, a) for jid, j in state.items() for a in j.get("attempts", [])
                if not a.get("prediction") and (a.get("uncertain") or not a.get("error"))
                and (a.get("uncertain") or store.parse_time(a.get("at")) < settled
                     or j.get("status") not in store.ACTIVE or _stale(j))]
    async with client() as c:
        recent = await REPLICATE.recent(c, pages=2)
    hour = store.now() - timedelta(hours=1)
    unknown = [p for p in recent if p["id"] not in known and store.parse_time(p.get("created_at")) > hour]
    best: dict[str, tuple[float, dict]] = {}
    for jid, j, a in attempts:
        at = store.parse_time(a.get("at"))
        for p in unknown:
            gap = (store.parse_time(p.get("created_at")) - at).total_seconds()
            prompt = (p.get("input") or {}).get("prompt")
            if p.get("model") != a.get("slug") or not -10 < gap < 180:
                continue
            if prompt is not None and j.get("prompt") is not None and prompt != j.get("prompt"):
                continue
            if j.get("prompt") is None and not _same_inputs(j, p):
                continue  # a job with no prompt (an upscale) is matched on the image it uploaded
            if p["id"] not in best or abs(gap) < best[p["id"]][0]:
                best[p["id"]] = (abs(gap), {"job_id": jid, "label": j.get("label"), "prediction_id": p["id"],
                                            "model": p.get("model"), "status": p.get("status"),
                                            "created_at": p.get("created_at")})
    matched = [m for _, m in best.values()]
    others = len({p["id"] for p in unknown} - set(best))
    return {"matching_unanswered_requests": matched or None,
            "other_unknown_predictions_last_hour": others,
            "note": "Other unknown predictions usually come from the Replicate website or other tools." if others else None}


async def collect_prediction(job_id: str, prediction_id: str, confirm: bool = False) -> asyncio.Task:
    """Attach a prediction that was created but never recorded (a lost create response) to its job."""
    job = await asyncio.to_thread(lambda: store.jobs().get(job_id))
    if not job or not job.get("record"):
        raise ValueError(f"Job {job_id} is unknown or never got as far as creating predictions.")
    async with client() as c:
        pred = await REPLICATE.get(c, prediction_id, attempts=2)
    if pred is None:
        raise ValueError(f"Replicate has no prediction {prediction_id} (or it expired).")
    if pred.get("model") and pred["model"] != job.get("model"):
        raise ValueError(f"Prediction {prediction_id} is from {pred['model']}, not {job.get('model')}.")
    sent = (pred.get("input") or {}).get("prompt")
    if sent is not None and sent != job["record"].get("prompt") and not confirm:
        raise ValueError(f"Prediction {prediction_id} was made from a different prompt than job {job_id}; it belongs "
                         "to some other request. Pass confirm=true only if you are sure.")
    if job["record"].get("prompt") is None and not _same_inputs(job, pred) and not confirm:
        raise ValueError(f"Prediction {prediction_id} was not made from the image job {job_id} uploaded (or Replicate "
                         "did not say which image it used). Pass confirm=true only if you are sure.")

    def attach() -> None:
        with store.locked("new-job"):
            state = store.jobs()
            owner = next((jid for jid, j in state.items() if prediction_id in j.get("predictions", [])), None)
            if owner:
                raise ValueError(f"Prediction {prediction_id} already belongs to job {owner}.")
            current = state[job_id]
            if not current.get("submitted") and not _stale(current):
                raise ValueError(f"Job {job_id} is still sending its create requests; wait a minute and call "
                                 "check_job() again before attaching anything to it.")
            i = next((n for n, a in enumerate(current.get("attempts", [])) if not a.get("prediction")), None)
            store.update_job(job_id, status="running", submitted=True, append={"predictions": prediction_id},
                             **({"attempt_update": (i, {"prediction": prediction_id})} if i is not None else {}))

    await asyncio.to_thread(attach)
    return start(job_id)


# ---------------------------------------------------------------- images made here, not by a model

def save_derived(png_data: bytes, width: int, height: int, folder: Path, scope: str, record: dict,
                 kind: str = "pix") -> tuple[str, Path]:
    """Save an image made without a model (snapped to a pixel grid here, or made elsewhere and added) as an output
    with its own record, so it can be listed, reviewed, selected and used as an input like any generated image."""
    job_id = new_job_id()
    created = datetime.now()
    oid = f"{scope}_{created.strftime('%Y%m%d-%H%M%S')}_{kind}_{job_id}_1"
    png = folder / f"{oid}.png"
    store.atomic_write(png, png_data)
    rec = {"id": oid, **record, "job_id": job_id, "kind": kind, "created_local": created.strftime("%Y%m%d-%H%M%S"),
           "created_at": store.now().isoformat(), "file": str(png), "index": 1, "of": 1,
           "sha256": store.sha256_bytes(png_data), "width": width, "height": height,
           "picks": {"concept": False, "final": False}, "reviews": [], "note": ""}
    write_record(png, rec)
    store.index_add({oid: str(png)})
    log_path = folder.parent / "log.jsonl" if rec.get("project") != "one-off" else OUTPUT_DIR / "log.jsonl"
    with log_path.open("a", encoding="utf-8") as f:
        f.write(json.dumps({"id": oid, "file": str(png), "kind": kind, "project": rec.get("project"),
                            "slot": rec.get("slot"), "parent": rec.get("parent"), "created_at": rec["created_at"]},
                           ensure_ascii=False) + "\n")
    return oid, png


def add_to_record(output_id: str, fields: dict) -> dict:
    """Merge fields into an output's record."""
    with store.locked(f"record-{output_id}"):
        png, rec = read_record(output_id)
        rec.update(fields)
        write_record(png, rec)
    return rec
