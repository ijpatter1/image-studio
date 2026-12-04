"""Files and state shared by every server process: locks, atomic writes, jobs, uploads, the output index,
the project registry and the daily spend ledger."""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import subprocess
import sys
import threading
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path

from .config import KEEP_AWAKE, STATE_DIR, log

JOBS_FILE = STATE_DIR / "jobs.json"
UPLOADS_FILE = STATE_DIR / "uploads.json"
INDEX_FILE = STATE_DIR / "outputs.json"
PROJECTS_FILE = STATE_DIR / "projects.json"
SPEND_FILE = STATE_DIR / "spend.json"
ACTIVE = ("uploading", "submitting", "running")


@contextmanager
def locked(name: str):
    """Exclusive lock across threads and processes. Each holder opens its own file description, so flock
    excludes other threads of this process as well as other server processes. Not re-entrant."""
    path = STATE_DIR / "locks" / f"{name}.lock"
    with path.open("w") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fh, fcntl.LOCK_UN)


def atomic_write(path: Path, data: bytes | str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    tmp.write_bytes(data.encode("utf-8") if isinstance(data, str) else data)
    os.replace(tmp, path)


def load_json(path: Path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return default


def save_json(path: Path, data) -> None:
    atomic_write(path, json.dumps(data, indent=2, ensure_ascii=False, default=str))


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def now() -> datetime:
    return datetime.now(timezone.utc)


def parse_time(value) -> datetime:
    try:
        t = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        return t if t.tzinfo else t.replace(tzinfo=timezone.utc)
    except Exception:
        return datetime.min.replace(tzinfo=timezone.utc)


# ---------------------------------------------------------------- jobs

def jobs() -> dict:
    with locked("jobs"):
        return load_json(JOBS_FILE, {})


def update_job(job_id: str, **fields) -> dict:
    with locked("jobs"):
        state = load_json(JOBS_FILE, {})
        job = state.setdefault(job_id, {})
        preds = fields.pop("prediction_updates", None)
        append = fields.pop("append", None) or {}
        attempt = fields.pop("attempt_update", None)
        job.update(fields)
        job["updated_at"] = now().isoformat()
        if preds:
            ps = job.setdefault("prediction_status", {})
            for pid, upd in preds.items():
                ps.setdefault(pid, {}).update(upd)
        for key, item in append.items():
            job.setdefault(key, []).append(item)
        if attempt:  # (index, fields) for an entry of job["attempts"]
            i, upd = attempt
            if 0 <= i < len(job.get("attempts", [])):
                job["attempts"][i].update(upd)
        cutoff = now() - timedelta(days=7)
        state = {k: v for k, v in state.items()
                 if v.get("status") in ACTIVE or parse_time(v.get("created_at")) > cutoff}
        save_json(JOBS_FILE, state)
        return state.get(job_id, {})


# ---------------------------------------------------------------- uploads

def cached_upload(digest: str) -> str | None:
    with locked("uploads"):
        hit = load_json(UPLOADS_FILE, {}).get(digest)
    if hit and parse_time(hit.get("expires_at")) > now() + timedelta(hours=1):
        return hit["url"]
    return None


def remember_upload(digest: str, url: str, expires_at: str) -> None:
    with locked("uploads"):
        cache = {k: v for k, v in load_json(UPLOADS_FILE, {}).items() if parse_time(v.get("expires_at")) > now()}
        cache[digest] = {"url": url, "expires_at": expires_at}
        save_json(UPLOADS_FILE, cache)


# ---------------------------------------------------------------- output index

def index() -> dict:
    with locked("index"):
        return load_json(INDEX_FILE, {})


def index_add(entries: dict) -> None:
    with locked("index"):
        data = load_json(INDEX_FILE, {})
        data.update(entries)
        save_json(INDEX_FILE, data)


# ---------------------------------------------------------------- projects registry

def registered_projects() -> list[str]:
    with locked("projects"):
        return load_json(PROJECTS_FILE, [])


def register_project(path: Path) -> None:
    with locked("projects"):
        items = load_json(PROJECTS_FILE, [])
        if str(path) not in items:
            items.append(str(path))
            save_json(PROJECTS_FILE, items)


# ---------------------------------------------------------------- spend ledger

def spend_today() -> dict:
    day = datetime.now().strftime("%Y-%m-%d")
    with locked("spend"):
        return load_json(SPEND_FILE, {}).get(day, {"images": 0, "known_cost": 0.0, "unpriced_images": 0})


def add_spend(images: int, cost: float | None) -> None:
    day = datetime.now().strftime("%Y-%m-%d")
    with locked("spend"):
        data = load_json(SPEND_FILE, {})
        entry = data.setdefault(day, {"images": 0, "known_cost": 0.0, "unpriced_images": 0})
        entry["images"] += images
        if cost is None:
            entry["unpriced_images"] += images
        else:
            entry["known_cost"] = round(entry["known_cost"] + cost, 3)
        save_json(SPEND_FILE, dict(sorted(data.items())[-90:]))


# ---------------------------------------------------------------- keep the Mac awake while jobs run

class KeepAwake:
    """Runs macOS caffeinate -i while any job is active, so idle sleep does not stop polling. It cannot stop
    sleep when the lid is closed."""

    def __init__(self) -> None:
        self.active: set[int] = set()
        self.proc: subprocess.Popen | None = None
        self.lock = threading.Lock()
        self.counter = 0

    def start(self) -> int:
        with self.lock:
            self.counter += 1
            token = self.counter
            self.active.add(token)
            if KEEP_AWAKE and sys.platform == "darwin" and (self.proc is None or self.proc.poll() is not None):
                try:
                    self.proc = subprocess.Popen(["caffeinate", "-i", "-w", str(os.getpid())],
                                                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                except Exception as e:  # pragma: no cover
                    log.warning("caffeinate not started: %s", e)
            return token

    def stop(self, token: int) -> None:
        with self.lock:
            self.active.discard(token)
            if not self.active and self.proc and self.proc.poll() is None:
                self.proc.terminate()
                self.proc = None


keep_awake = KeepAwake()
